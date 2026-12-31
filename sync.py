#!/usr/bin/env python3
"""記憶ファイルの許可リスト分だけをGit作業ツリーへ同期し、pushする。

接続先、鍵の場所、実ファイル一覧はローカル設定JSONに置く。
このスクリプト自体には私的な実値を埋め込まない。
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Iterable


SECRET_PATTERNS = [
    re.compile(r"BEGIN (?:RSA |OPENSSH |EC )?PRIVATE KEY"),
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"AIza[0-9A-Za-z_-]{20,}"),
    re.compile(
        r"(?i)(?:api[_ -]?key|access[_ -]?token|password|secret)"
        r"\s*[:=]\s*[^\s]{8,}"
    ),
]


class SyncError(RuntimeError):
    pass


@dataclass(frozen=True)
class Config:
    source_root: Path
    worktree: Path
    remote_url: str
    branch: str
    include_files: tuple[str, ...]
    include_globs: tuple[str, ...]
    avatar_manifest_source: str | None
    avatar_manifest_target: str
    ssh_key: Path | None
    known_hosts: Path | None
    proxy_command: str | None
    git_name: str
    git_email: str
    commit_message: str
    state_path: Path
    lock_path: Path


def _required(data: dict, key: str):
    if key not in data or data[key] in (None, ""):
        raise SyncError(f"設定に {key} がありません")
    return data[key]


def _path(value: str | None) -> Path | None:
    return Path(value).expanduser() if value else None


def load_config(path: Path) -> Config:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SyncError(f"設定ファイルがありません: {path}") from exc
    except json.JSONDecodeError as exc:
        raise SyncError(f"設定ファイルのJSONが不正です: {exc}") from exc

    worktree = Path(_required(data, "worktree")).expanduser()
    state_path = _path(data.get("state_path")) or worktree.parent / ".tenko-memory-sync-state.json"
    lock_path = _path(data.get("lock_path")) or worktree.parent / ".tenko-memory-sync.lock"
    return Config(
        source_root=Path(_required(data, "source_root")).expanduser(),
        worktree=worktree,
        remote_url=str(_required(data, "remote_url")),
        branch=str(data.get("branch") or "main"),
        include_files=tuple(data.get("include_files") or ()),
        include_globs=tuple(data.get("include_globs") or ()),
        avatar_manifest_source=data.get("avatar_manifest_source"),
        avatar_manifest_target=str(data.get("avatar_manifest_target") or "avatar/manifest.json"),
        ssh_key=_path(data.get("ssh_key")),
        known_hosts=_path(data.get("known_hosts")),
        proxy_command=data.get("proxy_command"),
        git_name=str(data.get("git_name") or "てんこ"),
        git_email=str(data.get("git_email") or "tenko@muse.local"),
        commit_message=str(data.get("commit_message") or "記憶スナップショット {date}"),
        state_path=state_path,
        lock_path=lock_path,
    )


def validate_relative(path: str) -> str:
    pure = PurePosixPath(path)
    if pure.is_absolute() or ".." in pure.parts or not pure.parts:
        raise SyncError(f"許可できない相対パスです: {path}")
    return pure.as_posix()


def validate_source_file(config: Config, relative: str) -> Path:
    relative = validate_relative(relative)
    source = config.source_root / relative
    if source.is_symlink():
        raise SyncError(f"シンボリックリンクは同期しません: {relative}")
    if not source.is_file():
        raise SyncError(f"同期対象がありません: {relative}")
    root = config.source_root.resolve()
    if not source.resolve().is_relative_to(root):
        raise SyncError(f"同期元ルートの外を指しています: {relative}")
    return source


def collect_include_paths(config: Config) -> list[str]:
    paths: set[str] = set()
    for item in config.include_files:
        relative = validate_relative(str(item))
        validate_source_file(config, relative)
        paths.add(relative)
    for pattern in config.include_globs:
        pattern = validate_relative(str(pattern))
        for found in config.source_root.glob(pattern):
            if found.is_file() and not found.is_symlink():
                relative = found.relative_to(config.source_root).as_posix()
                validate_source_file(config, relative)
                paths.add(relative)
    return sorted(paths)


def scan_secrets(config: Config, relative_paths: Iterable[str]) -> None:
    for relative in relative_paths:
        source = config.source_root / relative
        if not source.is_file():
            continue
        try:
            text = source.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for pattern in SECRET_PATTERNS:
            if pattern.search(text):
                raise SyncError(f"秘密情報らしき文字列を検出したため中止します: {relative}")


def atomic_copy(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".sync-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as out, source.open("rb") as inp:
            shutil.copyfileobj(inp, out)
        shutil.copystat(source, tmp_name)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def avatar_paths(config: Config) -> tuple[list[str], Path | None]:
    if not config.avatar_manifest_source:
        return [], None
    manifest_relative = validate_relative(config.avatar_manifest_source)
    manifest_path = validate_source_file(config, manifest_relative)
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SyncError(f"アバター素材一覧がありません: {manifest_relative}") from exc
    except json.JSONDecodeError as exc:
        raise SyncError(f"アバター素材一覧のJSONが不正です: {exc}") from exc

    paths: list[str] = []
    for item in manifest.get("files") or []:
        relative = validate_relative(str(item.get("path") or ""))
        source = validate_source_file(config, relative)
        expected_bytes = item.get("bytes")
        expected_hash = item.get("sha256")
        if not isinstance(expected_bytes, int) or isinstance(expected_bytes, bool) or expected_bytes < 0:
            raise SyncError(f"アバター素材一覧に正しいbytesがありません: {relative}")
        if not isinstance(expected_hash, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", expected_hash):
            raise SyncError(f"アバター素材一覧に正しいsha256がありません: {relative}")
        if source.stat().st_size != expected_bytes:
            raise SyncError(f"アバター素材の大きさが一致しません: {relative}")
        if sha256(source) != expected_hash.lower():
            raise SyncError(f"アバター素材のハッシュが一致しません: {relative}")
        paths.append(relative)
    return sorted(set(paths)), manifest_path


def load_state(path: Path) -> dict[str, object]:
    if not path.exists():
        return {"managed_paths": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SyncError(f"同期状態ファイルのJSONが不正です: {exc}") from exc
    if not isinstance(data, dict):
        raise SyncError("同期状態ファイルの形式が不正です")
    data["managed_paths"] = [validate_relative(str(item)) for item in data.get("managed_paths") or []]
    return data


def save_state(
    path: Path,
    managed_paths: list[str],
    *,
    last_successful_push_at: str | None = None,
    last_successful_head: str | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, object] = {"managed_paths": managed_paths}
    if last_successful_push_at is not None:
        data["last_successful_push_at"] = last_successful_push_at
    if last_successful_head is not None:
        data["last_successful_head"] = last_successful_head
    fd, tmp_name = tempfile.mkstemp(prefix=".state-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False, indent=2)
            out.write("\n")
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def validate_target_path(config: Config, relative: str) -> None:
    relative = validate_relative(relative)
    if config.worktree.is_symlink():
        raise SyncError("作業ツリー自体がシンボリックリンクです")
    current = config.worktree
    for part in PurePosixPath(relative).parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise SyncError(f"同期先の親ディレクトリがシンボリックリンクです: {relative}")
        if current.exists() and not current.is_dir():
            raise SyncError(f"同期先の親がディレクトリではありません: {relative}")
    target = config.worktree / relative
    if target.is_symlink():
        raise SyncError(f"同期先ファイルがシンボリックリンクです: {relative}")


def _open_target_parent(config: Config, relative: str, *, create: bool) -> tuple[int, str]:
    validate_target_path(config, relative)
    parts = PurePosixPath(relative).parts
    fd = os.open(config.worktree, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            if create:
                try:
                    os.mkdir(part, 0o755, dir_fd=fd)
                except FileExistsError:
                    pass
            next_fd = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd, parts[-1]
    except BaseException:
        os.close(fd)
        raise


def atomic_copy_to_worktree(config: Config, source: Path, relative: str) -> None:
    parent_fd, filename = _open_target_parent(config, relative, create=True)
    tmp_name = f".sync-{os.getpid()}-{filename}"
    try:
        fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=parent_fd)
        try:
            with os.fdopen(fd, "wb") as out, source.open("rb") as inp:
                shutil.copyfileobj(inp, out)
        except BaseException:
            try:
                os.unlink(tmp_name, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
            raise
        shutil.copystat(source, f"/proc/self/fd/{parent_fd}/{tmp_name}", follow_symlinks=False)
        os.rename(tmp_name, filename, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
    finally:
        os.close(parent_fd)


def remove_from_worktree(config: Config, relative: str) -> None:
    validate_target_path(config, relative)
    try:
        parent_fd, filename = _open_target_parent(config, relative, create=False)
    except FileNotFoundError:
        return
    try:
        try:
            os.unlink(filename, dir_fd=parent_fd)
        except FileNotFoundError:
            pass
    finally:
        os.close(parent_fd)


def run_git(config: Config, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    ssh_parts = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20"]
    if config.ssh_key:
        ssh_parts += ["-i", str(config.ssh_key), "-o", "IdentitiesOnly=yes"]
    if config.known_hosts:
        ssh_parts += [
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={config.known_hosts}",
        ]
    if config.proxy_command:
        ssh_parts += ["-o", f"ProxyCommand={config.proxy_command}"]
    env["GIT_SSH_COMMAND"] = " ".join(_shell_quote(part) for part in ssh_parts)
    return subprocess.run(
        ["git", "-C", str(config.worktree), *args],
        check=check,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )


def _shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def validate_worktree_root(config: Config) -> None:
    if config.worktree.is_symlink():
        raise SyncError("作業ツリー自体がシンボリックリンクです")
    if config.worktree.exists() and not config.worktree.is_dir():
        raise SyncError("作業ツリーがディレクトリではありません")
    git_dir = config.worktree / ".git"
    if git_dir.is_symlink():
        raise SyncError(".git がシンボリックリンクです")
    if git_dir.exists() and not git_dir.is_dir():
        raise SyncError(".git がディレクトリではありません")


def ensure_worktree(config: Config) -> None:
    validate_worktree_root(config)
    config.worktree.mkdir(parents=True, exist_ok=True)
    if not (config.worktree / ".git").exists():
        subprocess.run(
            ["git", "init", "-b", config.branch, str(config.worktree)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    run_git(config, ["config", "user.name", config.git_name])
    run_git(config, ["config", "user.email", config.git_email])


def sync(config: Config, *, dry_run: bool = False) -> dict[str, object]:
    if not config.source_root.is_dir():
        raise SyncError(f"原稿ディレクトリがありません: {config.source_root}")

    include_paths = collect_include_paths(config)
    avatar_file_paths, avatar_manifest_path = avatar_paths(config)
    scan_paths = include_paths + avatar_file_paths
    if avatar_manifest_path is not None:
        scan_paths.append(validate_relative(config.avatar_manifest_source or ""))
    scan_secrets(config, scan_paths)
    manifest_target = validate_relative(config.avatar_manifest_target)
    managed = include_paths + avatar_file_paths
    if avatar_manifest_path is not None:
        managed.append(manifest_target)
    managed_paths = sorted(set(managed))
    state = load_state(config.state_path)
    previous_paths = list(state.get("managed_paths") or [])
    removed_paths = sorted(set(previous_paths) - set(managed_paths))

    if dry_run:
        return {
            "dry_run": True,
            "managed_paths": managed_paths,
            "removed_paths": removed_paths,
        }

    validate_worktree_root(config)
    ensure_worktree(config)
    for relative in managed_paths + removed_paths:
        validate_target_path(config, relative)

    for relative in include_paths + avatar_file_paths:
        source = validate_source_file(config, relative)
        atomic_copy_to_worktree(config, source, relative)

    if avatar_manifest_path is not None:
        atomic_copy_to_worktree(config, avatar_manifest_path, manifest_target)

    for relative in removed_paths:
        remove_from_worktree(config, relative)

    tracked = set(run_git(config, ["ls-files"]).stdout.splitlines())
    add_paths = [
        relative
        for relative in sorted(set(managed_paths + removed_paths))
        if (config.worktree / relative).exists() or relative in tracked
    ]
    if add_paths:
        run_git(config, ["add", "-A", "--", *add_paths])

    staged = run_git(config, ["diff", "--cached", "--quiet"], check=False)
    committed = False
    if staged.returncode == 1:
        message = config.commit_message.format(date=datetime.now().strftime("%Y-%m-%d"))
        run_git(config, ["commit", "-q", "-m", message])
        committed = True
    elif staged.returncode != 0:
        raise SyncError(f"git diffに失敗しました: {staged.stderr.strip()}")

    save_state(
        config.state_path,
        managed_paths,
        last_successful_push_at=state.get("last_successful_push_at"),
        last_successful_head=state.get("last_successful_head"),
    )

    # 新しいコミットが無くてもpushを試み、前回失敗分を再送する。
    push = run_git(
        config,
        ["push", config.remote_url, f"HEAD:{config.branch}"],
        check=False,
    )
    if push.returncode != 0:
        detail = (push.stderr or push.stdout).strip()
        raise SyncError(f"pushに失敗しました。ローカルコミットは保持されています: {detail}")

    head = run_git(config, ["rev-parse", "HEAD"]).stdout.strip()
    last_successful_push_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    save_state(
        config.state_path,
        managed_paths,
        last_successful_push_at=last_successful_push_at,
        last_successful_head=head,
    )
    return {
        "last_successful_push_at": last_successful_push_at,
        "dry_run": False,
        "committed": committed,
        "head": head,
        "managed_count": len(managed_paths),
        "removed_paths": removed_paths,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="記憶スナップショットを同期してpushします")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config.expanduser())
        config.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with config.lock_path.open("a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise SyncError("別の同期処理が実行中です") from exc
            result = sync(config, dry_run=args.dry_run)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (SyncError, subprocess.CalledProcessError, OSError) as exc:
        print(f"エラー: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
