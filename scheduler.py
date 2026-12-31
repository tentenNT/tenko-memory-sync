#!/usr/bin/env python3
"""フックから呼ばれ、記憶同期を実行すべきか判定する。

時刻比較と再試行・通知の条件はここへ集約し、フック側は結果を
silent / wake へ変換するだけにする。実パスと接続先はローカル設定JSONに置く。
"""

from __future__ import annotations

import argparse
import fcntl
import os
import tempfile
import json
import subprocess
import traceback
import sys
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str


class SchedulerError(Exception):
    pass


def parse_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def decide(
    now: datetime,
    last_success: datetime | None,
    last_attempt: datetime | None,
    *,
    timezone_name: str = "Asia/Tokyo",
    daily_time: time = time(23, 55),
    stale_after: timedelta = timedelta(hours=36),
    retry_after: timedelta = timedelta(hours=1),
) -> Decision:
    now_utc = now.astimezone(timezone.utc)
    local_now = now_utc.astimezone(ZoneInfo(timezone_name))
    due_by_clock = local_now.timetz().replace(tzinfo=None) >= daily_time
    if due_by_clock and last_success is not None:
        local_success = last_success.astimezone(ZoneInfo(timezone_name))
        if local_success.date() == local_now.date() and local_success.timetz().replace(tzinfo=None) >= daily_time:
            due_by_clock = False
    due_by_staleness = last_success is None or now_utc - last_success >= stale_after
    retry_pending = last_attempt is not None and (last_success is None or last_attempt > last_success)
    due_by_retry = retry_pending and now_utc - last_attempt >= retry_after
    if not (due_by_clock or due_by_staleness or due_by_retry):
        if retry_pending:
            return Decision("silent", "attempted-recently")
        return Decision("silent", "not-due")
    if last_attempt is not None and now_utc - last_attempt < retry_after:
        return Decision("silent", "attempted-recently")
    return Decision("run", "due")


def failure_decision(
    now: datetime,
    last_success: datetime | None,
    last_wake_date: str | None,
    *,
    timezone_name: str = "Asia/Tokyo",
    wake_after: timedelta = timedelta(hours=72),
) -> Decision:
    now_utc = now.astimezone(timezone.utc)
    stale = last_success is None or now_utc - last_success >= wake_after
    today = now_utc.astimezone(ZoneInfo(timezone_name)).date().isoformat()
    if stale and last_wake_date != today:
        return Decision("wake", "memory-sync-stale")
    return Decision("silent", "memory-sync-failure-will-retry")


def read_last_success(config_path: Path) -> datetime | None:
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(config, dict) or not isinstance(config.get("state_path"), str):
            raise SchedulerError("設定ファイルの形式が不正です")
        state_path = Path(config["state_path"]).expanduser()
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise SchedulerError(f"設定ファイルを読めません: {exc}") from exc
    if not state_path.exists():
        return None
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SchedulerError(f"状態ファイルを読めません: {exc}") from exc
    if not isinstance(state, dict):
        raise SchedulerError("状態ファイルの形式が不正です")
    value = state.get("last_successful_push_at")
    if value is not None and not isinstance(value, str):
        raise SchedulerError("last_successful_push_at の形式が不正です")
    parsed = parse_datetime(value)
    if value and parsed is None:
        raise SchedulerError("last_successful_push_at の形式が不正です")
    return parsed


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def read_epoch(path: Path) -> datetime | None:
    if not path.exists():
        return None
    try:
        return datetime.fromtimestamp(int(path.read_text(encoding="utf-8").strip()), timezone.utc)
    except (OSError, ValueError, OverflowError) as exc:
        raise SchedulerError(f"再試行記録ファイルが破損しています: {exc}") from exc


def error_decision_locked(now: datetime, wake_file: Path, error: Exception, reason: str = "scheduler-error") -> dict[str, str]:
    try:
        today = now.astimezone(ZoneInfo("Asia/Tokyo")).date().isoformat()
    except Exception:
        return {"decision": "silent", "reason": "scheduler-error-notification-suppressed", "error": str(error)}
    try:
        last_wake_date = wake_file.read_text(encoding="utf-8").strip() or None
    except FileNotFoundError:
        last_wake_date = None
    except (OSError, UnicodeDecodeError):
        return {"decision": "silent", "reason": "scheduler-error-notification-suppressed", "error": str(error)}
    if last_wake_date == today:
        return {"decision": "silent", "reason": "scheduler-error-notification-suppressed", "error": str(error)}
    try:
        atomic_write_text(wake_file, today + "\n")
    except OSError:
        return {"decision": "silent", "reason": "scheduler-error-notification-suppressed", "error": str(error)}
    return {"decision": "wake", "reason": reason, "error": str(error)}


def error_decision(now: datetime, state_dir: Path, wake_file: Path, error: Exception, reason: str = "scheduler-error") -> dict[str, str]:
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        lock_path = state_dir / "scheduler.lock"
        with lock_path.open("a+", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return error_decision_locked(now, wake_file, error, reason)
    except OSError:
        return {"decision": "silent", "reason": "scheduler-error-notification-suppressed", "error": str(error)}


def dry_run_error_decision(error: Exception, reason: str) -> dict[str, str]:
    return {"decision": "wake", "reason": reason, "error": str(error), "dry_run": "true"}


def unexpected_error(exc: Exception) -> RuntimeError:
    return RuntimeError(f"{type(exc).__name__}: {exc}")


def log_traceback(log_file: Path | None) -> None:
    try:
        text = f"[{datetime.now(timezone.utc).isoformat()} pid={os.getpid()}] scheduler unexpected error\n" + traceback.format_exc()
        if log_file is not None:
            log_file.parent.mkdir(parents=True, exist_ok=True)
            with log_file.open("a", encoding="utf-8") as log:
                log.write(text)
        else:
            sys.stderr.write(text)
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="記憶同期の実行要否を判定する")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--sync-script", type=Path, default=Path(__file__).with_name("sync.py"))
    parser.add_argument("--log-file", type=Path)
    parser.add_argument("--now", help="判定時刻（ISO 8601）。省略時は現在時刻")
    parser.add_argument("--dry-run", action="store_true", help="判定だけ行い、同期も状態更新もしない")
    args = parser.parse_args(argv)

    now = parse_datetime(args.now) if args.now else datetime.now(timezone.utc)
    if now is None:
        parser.error("--now の形式が不正です")

    attempt_file = args.state_dir / "last_attempt_epoch"
    wake_file = args.state_dir / "last_wake_date"
    try:
        last_success = read_last_success(args.config)
        decision = decide(now, last_success, read_epoch(attempt_file))
    except SchedulerError as exc:
        payload = dry_run_error_decision(exc, "scheduler-error") if args.dry_run else error_decision(now, args.state_dir, wake_file, exc)
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    except Exception as exc:
        if not args.dry_run:
            log_traceback(args.log_file)
        payload = dry_run_error_decision(unexpected_error(exc), "scheduler-unexpected-error") if args.dry_run else error_decision(now, args.state_dir, wake_file, unexpected_error(exc), "scheduler-unexpected-error")
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    if decision.action != "run" or args.dry_run:
        print(json.dumps({"decision": decision.action, "reason": decision.reason}, ensure_ascii=False))
        return 0

    try:
        args.state_dir.mkdir(parents=True, exist_ok=True)
        lock_path = args.state_dir / "scheduler.lock"
        lock = lock_path.open("a+", encoding="utf-8")
    except Exception as exc:
        log_traceback(args.log_file)
        print(json.dumps(error_decision(now, args.state_dir, wake_file, unexpected_error(exc), "scheduler-unexpected-error"), ensure_ascii=False))
        return 0
    with lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({"decision": "silent", "reason": "already-running"}, ensure_ascii=False))
            return 0
        except Exception as exc:
            log_traceback(args.log_file)
            print(json.dumps(error_decision(now, args.state_dir, wake_file, unexpected_error(exc), "scheduler-unexpected-error"), ensure_ascii=False))
            return 0
        try:
            return run_locked(args, now, attempt_file, wake_file)
        except SchedulerError as exc:
            print(json.dumps(error_decision_locked(now, wake_file, exc), ensure_ascii=False))
            return 0
        except Exception as exc:
            log_traceback(args.log_file)
            print(json.dumps(error_decision_locked(now, wake_file, unexpected_error(exc), "scheduler-unexpected-error"), ensure_ascii=False))
            return 0


def run_locked(args, now, attempt_file, wake_file) -> int:
    # ロック取得後に再判定し、多重起動時の競合を防ぐ。
    last_success = read_last_success(args.config)
    decision = decide(now, last_success, read_epoch(attempt_file))
    if decision.action != "run":
        print(json.dumps({"decision": decision.action, "reason": decision.reason}, ensure_ascii=False))
        return 0
    atomic_write_text(attempt_file, f"{int(now.timestamp())}\n")
    command = [sys.executable, str(args.sync_script), "--config", str(args.config)]
    try:
        if args.log_file is not None:
            args.log_file.parent.mkdir(parents=True, exist_ok=True)
            with args.log_file.open("a", encoding="utf-8") as log:
                result = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=False, timeout=600)
        else:
            result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, timeout=600)
        returncode = result.returncode
    except subprocess.TimeoutExpired:
        returncode = 124
    if returncode == 0:
        print(json.dumps({"decision": "silent", "reason": "memory-sync-success"}, ensure_ascii=False))
        return 0
    try:
        last_wake_date = wake_file.read_text(encoding="utf-8").strip() or None
    except OSError:
        last_wake_date = None
    decision = failure_decision(now, last_success, last_wake_date)
    payload = {"decision": decision.action, "reason": decision.reason, "last_successful_push_at": last_success.isoformat().replace("+00:00", "Z") if last_success else None}
    if decision.action == "wake":
        today = now.astimezone(ZoneInfo("Asia/Tokyo")).date().isoformat()
        try:
            atomic_write_text(wake_file, today + "\n")
        except OSError as exc:
            payload = {"decision": "silent", "reason": "memory-sync-failure-notification-suppressed", "error": f"通知記録を保存できません: {exc}", "last_successful_push_at": payload["last_successful_push_at"]}
            if args.log_file is not None:
                try:
                    with args.log_file.open("a", encoding="utf-8") as log:
                        log.write(payload["error"] + "\n")
                except OSError:
                    pass
    print(json.dumps(payload, ensure_ascii=False))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
