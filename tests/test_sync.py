import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import sync as memory_sync


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.source = self.base / "source"
        self.worktree = self.base / "worktree"
        self.remote = self.base / "remote.git"
        self.source.mkdir()
        subprocess.run(["git", "init", "--bare", "-b", "main", str(self.remote)], check=True, stdout=subprocess.DEVNULL)
        (self.source / "MEMORY.md").write_text("記憶\n", encoding="utf-8")
        (self.source / "memory").mkdir()
        (self.source / "memory" / "2027-01-01.md").write_text("日次\n", encoding="utf-8")
        (self.source / "private.txt").write_text("対象外\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def config(self, **overrides):
        data = {
            "source_root": str(self.source),
            "worktree": str(self.worktree),
            "remote_url": str(self.remote),
            "include_files": ["MEMORY.md"],
            "include_globs": ["memory/*.md"],
        }
        data.update(overrides)
        path = self.base / "config.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return memory_sync.load_config(path)

    def remote_files(self):
        result = subprocess.run(
            ["git", "--git-dir", str(self.remote), "ls-tree", "-r", "--name-only", "main"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        )
        return result.stdout.splitlines()

    def test_syncs_only_allowed_files(self):
        result = memory_sync.sync(self.config())
        self.assertTrue(result["committed"])
        self.assertEqual(self.remote_files(), ["MEMORY.md", "memory/2027-01-01.md"])

    def test_no_diff_does_not_commit_again(self):
        config = self.config()
        first = memory_sync.sync(config)
        second = memory_sync.sync(config)
        self.assertTrue(first["committed"])
        self.assertFalse(second["committed"])
        self.assertEqual(first["head"], second["head"])

    def test_secret_aborts_before_copy(self):
        (self.source / "MEMORY.md").write_text("api_key: abcdefghijklmnop\n", encoding="utf-8")
        with self.assertRaises(memory_sync.SyncError):
            memory_sync.sync(self.config())
        self.assertFalse((self.worktree / "MEMORY.md").exists())

    def test_deleted_managed_file_is_removed(self):
        config = self.config()
        memory_sync.sync(config)
        (self.source / "memory" / "2027-01-01.md").unlink()
        memory_sync.sync(config)
        self.assertEqual(self.remote_files(), ["MEMORY.md"])

    def test_push_failure_keeps_commit_and_next_run_resends(self):
        bad = self.config(remote_url=str(self.base / "missing.git"))
        with self.assertRaises(memory_sync.SyncError):
            memory_sync.sync(bad)
        self.assertTrue((self.worktree / ".git").exists())

        result = memory_sync.sync(self.config())
        self.assertFalse(result["committed"])
        self.assertEqual(self.remote_files(), ["MEMORY.md", "memory/2027-01-01.md"])

    def test_path_traversal_is_rejected(self):
        with self.assertRaises(memory_sync.SyncError):
            memory_sync.sync(self.config(include_files=["../secret.md"]))

    def test_avatar_hash_mismatch_aborts(self):
        avatar = self.source / "workspace/avatars/avatar.webp"
        avatar.parent.mkdir(parents=True)
        avatar.write_bytes(b"image")
        manifest = self.source / "avatar-manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "files": [
                        {
                            "path": "workspace/avatars/avatar.webp",
                            "bytes": 5,
                            "sha256": hashlib.sha256(b"other").hexdigest(),
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(memory_sync.SyncError):
            memory_sync.sync(self.config(avatar_manifest_source="avatar-manifest.json"))

    def test_symlink_include_file_is_rejected(self):
        outside = self.base / "outside.md"
        outside.write_text("外\n", encoding="utf-8")
        (self.source / "linked.md").symlink_to(outside)
        with self.assertRaises(memory_sync.SyncError):
            memory_sync.sync(self.config(include_files=["linked.md"], include_globs=[]))

    def test_avatar_manifest_requires_hash(self):
        avatar = self.source / "avatar.webp"
        avatar.write_bytes(b"image")
        manifest = self.source / "avatar-manifest.json"
        manifest.write_text(json.dumps({"files": [{"path": "avatar.webp", "bytes": 5}]}), encoding="utf-8")
        with self.assertRaises(memory_sync.SyncError):
            memory_sync.sync(self.config(avatar_manifest_source="avatar-manifest.json"))

    def test_target_parent_symlink_is_rejected(self):
        outside = self.base / "outside"
        outside.mkdir()
        self.worktree.mkdir()
        (self.worktree / "memory").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(memory_sync.SyncError):
            memory_sync.sync(self.config())
        self.assertFalse((outside / "2027-01-01.md").exists())

    def test_last_successful_push_at_only_updates_after_push(self):
        config = self.config()
        memory_sync.sync(config)
        state = json.loads(config.state_path.read_text(encoding="utf-8"))
        first_success = state["last_successful_push_at"]
        self.assertTrue(first_success.endswith("Z"))
        self.assertEqual(state["last_successful_head"], subprocess.run(["git", "-C", str(self.worktree), "rev-parse", "HEAD"], check=True, text=True, stdout=subprocess.PIPE).stdout.strip())

        (self.source / "MEMORY.md").write_text("更新\\n", encoding="utf-8")
        bad = self.config(remote_url=str(self.base / "missing.git"))
        with self.assertRaises(memory_sync.SyncError):
            memory_sync.sync(bad)
        state = json.loads(config.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["last_successful_push_at"], first_success)
        self.assertIn("MEMORY.md", state["managed_paths"])

    def test_worktree_root_symlink_is_rejected_before_git(self):
        outside = self.base / "outside-repo"
        outside.mkdir()
        subprocess.run(["git", "init", "-b", "main", str(outside)], check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(outside), "config", "user.name", "before"], check=True)
        self.worktree.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(memory_sync.SyncError):
            memory_sync.sync(self.config())
        name = subprocess.run(["git", "-C", str(outside), "config", "user.name"], check=True, text=True, stdout=subprocess.PIPE).stdout.strip()
        self.assertEqual(name, "before")
        self.assertFalse((outside / "MEMORY.md").exists())

    def test_git_entry_symlink_or_file_is_rejected(self):
        self.worktree.mkdir()
        outside = self.base / "outside-git"
        outside.mkdir()
        (self.worktree / ".git").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(memory_sync.SyncError):
            memory_sync.sync(self.config())
        (self.worktree / ".git").unlink()
        (self.worktree / ".git").write_text("gitdir: elsewhere\\n", encoding="utf-8")
        with self.assertRaises(memory_sync.SyncError):
            memory_sync.sync(self.config())


if __name__ == "__main__":
    unittest.main()
