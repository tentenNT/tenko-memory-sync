import json
import subprocess
import sys
import tempfile
import threading
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import scheduler


JST = timezone(timedelta(hours=9))


class SchedulerTest(unittest.TestCase):
    def test_daily_time_boundary(self):
        last_success = datetime(2027, 1, 1, 12, 0, tzinfo=JST)
        before = datetime(2027, 1, 1, 23, 54, 59, tzinfo=JST)
        at = datetime(2027, 1, 1, 23, 55, 0, tzinfo=JST)
        self.assertEqual(scheduler.decide(before, last_success, None).reason, "not-due")
        self.assertEqual(scheduler.decide(at, last_success, None).action, "run")

    def test_staleness_boundary(self):
        now = datetime(2027, 1, 3, 10, 0, tzinfo=JST)
        self.assertEqual(
            scheduler.decide(now, now - timedelta(hours=35, minutes=59), None).reason,
            "not-due",
        )
        self.assertEqual(
            scheduler.decide(now, now - timedelta(hours=36), None).action,
            "run",
        )

    def test_retry_interval_boundary(self):
        now = datetime(2027, 1, 3, 10, 0, tzinfo=JST)
        self.assertEqual(
            scheduler.decide(now, None, now - timedelta(minutes=59)).reason,
            "attempted-recently",
        )
        self.assertEqual(
            scheduler.decide(now, None, now - timedelta(hours=1)).action,
            "run",
        )

    def test_failure_wake_boundary_and_daily_limit(self):
        now = datetime(2027, 1, 4, 10, 0, tzinfo=JST)
        self.assertEqual(
            scheduler.failure_decision(now, now - timedelta(hours=71, minutes=59), None).action,
            "silent",
        )
        self.assertEqual(
            scheduler.failure_decision(now, now - timedelta(hours=72), None).action,
            "wake",
        )
        self.assertEqual(
            scheduler.failure_decision(now, now - timedelta(hours=80), "2027-01-04").action,
            "silent",
        )
        self.assertEqual(
            scheduler.failure_decision(now, now - timedelta(hours=80), "2027-01-03").action,
            "wake",
        )

    def test_retry_after_midnight(self):
        last_success = datetime(2027, 1, 1, 12, 0, tzinfo=JST)
        failed_attempt = datetime(2027, 1, 1, 23, 55, tzinfo=JST)
        before = datetime(2027, 1, 2, 0, 54, tzinfo=JST)
        at = datetime(2027, 1, 2, 0, 55, tzinfo=JST)
        self.assertEqual(scheduler.decide(before, last_success, failed_attempt).reason, "attempted-recently")
        self.assertEqual(scheduler.decide(at, last_success, failed_attempt).action, "run")

    def test_corrupt_attempt_file_is_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "last_attempt_epoch"
            path.write_text("broken\n", encoding="utf-8")
            with self.assertRaises(scheduler.SchedulerError):
                scheduler.read_epoch(path)

    def test_non_dict_state_is_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state = base / "state.json"
            state.write_text("[]", encoding="utf-8")
            config = base / "config.json"
            config.write_text(json.dumps({"state_path": str(state)}), encoding="utf-8")
            with self.assertRaises(scheduler.SchedulerError):
                scheduler.read_last_success(config)

    def test_scheduler_error_wakes_once_per_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            config = base / "config.json"
            config.write_text("[]", encoding="utf-8")
            command = [sys.executable, str(Path(__file__).resolve().parents[1] / "scheduler.py"), "--config", str(config), "--state-dir", str(base / "hook-state"), "--now", "2027-01-01T01:00:00Z"]
            first = subprocess.run(command, check=True, text=True, stdout=subprocess.PIPE)
            second = subprocess.run(command, check=True, text=True, stdout=subprocess.PIPE)
            self.assertEqual(json.loads(first.stdout)["decision"], "wake")
            self.assertEqual(json.loads(second.stdout)["decision"], "silent")

    def test_scheduler_error_concurrent_only_one_wake(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            config = base / "config.json"
            config.write_text("[]", encoding="utf-8")
            command = [sys.executable, str(Path(__file__).resolve().parents[1] / "scheduler.py"), "--config", str(config), "--state-dir", str(base / "hook-state"), "--now", "2027-01-01T01:00:00Z"]
            processes = [subprocess.Popen(command, text=True, stdout=subprocess.PIPE) for _ in range(8)]
            decisions = [json.loads(process.communicate()[0])["decision"] for process in processes]
            self.assertEqual(decisions.count("wake"), 1)
            self.assertEqual(decisions.count("silent"), 7)

    def test_cli_retry_after_midnight(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state = base / "state.json"
            state.write_text(json.dumps({"last_successful_push_at": "2027-01-01T03:00:00Z"}), encoding="utf-8")
            config = base / "config.json"
            config.write_text(json.dumps({"state_path": str(state)}), encoding="utf-8")
            marker = base / "attempts.txt"
            fake_sync = base / "fake_sync.py"
            fake_sync.write_text(f"from pathlib import Path\nPath({str(marker)!r}).write_text(Path({str(marker)!r}).read_text() + 'x' if Path({str(marker)!r}).exists() else 'x')\nraise SystemExit(1)\n", encoding="utf-8")
            command = [sys.executable, str(Path(__file__).resolve().parents[1] / "scheduler.py"), "--config", str(config), "--state-dir", str(base / "hook-state"), "--sync-script", str(fake_sync), "--now", "2027-01-01T14:55:00Z"]
            subprocess.run(command, check=True, stdout=subprocess.DEVNULL)
            command[-1] = "2027-01-01T15:55:00Z"
            subprocess.run(command, check=True, stdout=subprocess.DEVNULL)
            self.assertEqual(marker.read_text(encoding="utf-8"), "xx")

    def test_failure_notification_write_error_is_suppressed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state = base / "state.json"
            state.write_text(json.dumps({"last_successful_push_at": "2026-12-28T00:00:00Z"}), encoding="utf-8")
            config = base / "config.json"
            config.write_text(json.dumps({"state_path": str(state)}), encoding="utf-8")
            hook_state = base / "hook-state"
            (hook_state / "last_wake_date").mkdir(parents=True)
            fake_sync = base / "fake_sync.py"
            fake_sync.write_text("raise SystemExit(1)\n", encoding="utf-8")
            result = subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / "scheduler.py"), "--config", str(config), "--state-dir", str(hook_state), "--sync-script", str(fake_sync), "--now", "2027-01-01T01:00:00Z"], check=True, text=True, stdout=subprocess.PIPE)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["decision"], "silent")
            self.assertEqual(payload["reason"], "memory-sync-failure-notification-suppressed")

    def test_error_after_lock_does_not_deadlock(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            config = base / "config.json"
            config.write_text("{}", encoding="utf-8")
            calls = {"count": 0}
            def flaky_read(_path):
                calls["count"] += 1
                if calls["count"] == 1:
                    return None
                raise scheduler.SchedulerError("broken after lock")
            output = StringIO()
            result = {}
            def run_main():
                with patch.object(scheduler, "read_last_success", side_effect=flaky_read), redirect_stdout(output):
                    result["code"] = scheduler.main(["--config", str(config), "--state-dir", str(base / "hook-state"), "--now", "2027-01-01T01:00:00Z"])
            thread = threading.Thread(target=run_main, daemon=True)
            thread.start()
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive(), "scheduler deadlocked after acquiring lock")
            self.assertEqual(result["code"], 0)
            self.assertEqual(json.loads(output.getvalue())["decision"], "wake")

    def test_cli_dry_run_does_not_record_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state = base / "state.json"
            state.write_text(
                json.dumps({"last_successful_push_at": "2027-01-01T03:00:00Z"}),
                encoding="utf-8",
            )
            config = base / "config.json"
            config.write_text(json.dumps({"state_path": str(state)}), encoding="utf-8")
            result = subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).resolve().parents[1] / "scheduler.py"),
                    "--config",
                    str(config),
                    "--state-dir",
                    str(base / "hook-state"),
                    "--now",
                    "2027-01-01T14:55:00Z",
                    "--dry-run",
                ],
                check=True,
                text=True,
                stdout=subprocess.PIPE,
            )
            self.assertEqual(json.loads(result.stdout)["action"] if "action" in json.loads(result.stdout) else json.loads(result.stdout)["decision"], "run")
            self.assertFalse((base / "hook-state").exists())

    def test_cli_failure_wakes_once_per_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state = base / "state.json"
            state.write_text(json.dumps({"last_successful_push_at": "2026-12-28T00:00:00Z"}), encoding="utf-8")
            config = base / "config.json"
            config.write_text(json.dumps({"state_path": str(state)}), encoding="utf-8")
            fake_sync = base / "fake_sync.py"
            fake_sync.write_text("raise SystemExit(1)\n", encoding="utf-8")
            command = [sys.executable, str(Path(__file__).resolve().parents[1] / "scheduler.py"), "--config", str(config), "--state-dir", str(base / "hook-state"), "--sync-script", str(fake_sync), "--now", "2027-01-01T01:00:00Z"]
            first = subprocess.run(command, check=True, text=True, stdout=subprocess.PIPE)
            self.assertEqual(json.loads(first.stdout)["decision"], "wake")
            command[-1] = "2027-01-01T02:00:00Z"
            second = subprocess.run(command, check=True, text=True, stdout=subprocess.PIPE)
            self.assertEqual(json.loads(second.stdout)["decision"], "silent")


if __name__ == "__main__":
    unittest.main()
