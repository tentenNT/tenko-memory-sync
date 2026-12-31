import json
import subprocess
import sys
import tempfile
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
