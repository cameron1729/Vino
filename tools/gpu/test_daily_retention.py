# SPDX-License-Identifier: GPL-2.0-or-later
"""Exercise daily log retention with simulated ownership in a private tree."""
import importlib.util
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("daily_metrics", Path(__file__).with_name("daily_metrics.py"))
metrics = importlib.util.module_from_spec(spec)
spec.loader.exec_module(metrics)
UID = 1001


class Retention(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = self.root / "data"
        self.data.mkdir(mode=0o711)
        self.ownership = {}
        self.sockets = set()
        fstat = os.fstat

        def fake_owner(fd):
            info = fstat(fd)
            details = list(info)
            details[4] = self.ownership.get(info.st_ino, 0)
            if info.st_ino in self.sockets:
                details[0] = stat.S_IFSOCK | 0o600
            return os.stat_result(details, {"st_mtime_ns": info.st_mtime_ns})

        self.enterContext(patch.object(os, "geteuid", return_value=0))
        self.enterContext(patch.object(os, "fstat", new=fake_owner))

    def session(self, index, *, recovery="complete", marker=True):
        path = self.data / f"run-a_{index:06d}"
        path.mkdir(mode=0o711)
        original = dict(uid=UID, daily=True, dual=True, shared_capture=True)
        (path / "original.json").write_text(json.dumps(original))
        (path / "original.json").chmod(0o400)
        for name in ("state.json", "selection.json", "trial-session.py", "recovery.lock"):
            (path / name).touch(mode=0o600)
        worker = path / "desktop"
        worker.mkdir(mode=0o750)
        for name in ("helper.py", "daily_module.py", "display_state.py", "trial-session.py",
                     "state.json", "selection.json", "metrics.json", "events.jsonl"):
            (worker / name).touch(mode=0o600)
        (worker / "runtime").mkdir(mode=0o700)
        (worker / "notify").touch(mode=0o600)
        self.sockets.add((worker / "notify").stat().st_ino)
        for name in ("events.jsonl", "notify", "runtime"):
            self.ownership[(worker / name).stat().st_ino] = UID
        # Newer handbacks have larger indices, regardless of directory mtime.
        if recovery:
            outcome = dict(recovery=recovery, restored=recovery == "complete",
                           errors=["failed"] if recovery == "failed" else [])
            (path / "recovery.json").write_text(json.dumps(outcome))
            (path / "recovery.json").chmod(0o640)
            os.utime(path / "recovery.json", (index, index))
        if marker:
            (path / "complete").touch(mode=0o600)
            os.utime(path / "complete", (index, index))
        return path

    def test_keep_latest_eight_by_handback_time_even_if_created_out_of_order(self):
        paths = [self.session(i) for i in range(10, 0, -1)]
        self.assertEqual(metrics.prune(self.data), 2)
        self.assertEqual(set(self.data.iterdir()), set(paths[:8]))
        self.assertEqual(metrics.prune(self.data), 0)

    def test_lock_and_sleep_files_and_handback_after_disconnect(self):
        old = self.session(1, recovery=None)
        (old / "sleep-hook-message").touch(mode=0o600)
        (old / ".lock-pending").touch(mode=0o600)
        marker = old / "desktop/runtime/.lock-pending"
        marker.touch(mode=0o600)
        self.ownership[marker.stat().st_ino] = UID
        self.session(2, recovery="partial", marker=False)
        self.session(3, marker=False)
        newest = self.session(4)
        self.assertEqual(metrics.prune(self.data, keep=1), 3)
        self.assertEqual(list(self.data.iterdir()), [newest])

    def test_pending_failed_unknown_and_unrelated_records_are_untouched(self):
        self.session(1, recovery=None, marker=False)
        self.session(2, recovery="failed", marker=False)
        self.session(3, recovery="failed")
        (self.session(4) / "recovery.json").write_text("{}")
        (self.session(5) / "original.json").unlink()
        original = self.session(6) / "original.json"
        original.chmod(0o600)
        original.write_text('{"uid":1001,"daily":false}')
        (self.session(7) / "desktop/runtime/notes").touch()
        (self.session(8) / "desktop/unknown").mkdir()
        (self.session(9) / "unrelated").touch()
        self.session(10).rename(self.data / "run-a_000010x")
        (self.data / "enabled.json").write_text("{}")
        self.session(11)
        before = set(self.data.rglob("*"))
        self.assertEqual(metrics.prune(self.data, keep=1), 0)
        self.assertEqual(set(self.data.rglob("*")), before)

    def test_untrusted_ownership_and_permissions(self):
        for i, name in enumerate((".", "original.json", "complete", "recovery.json", "desktop",
                                  "desktop/runtime", "desktop/events.jsonl")):
            self.ownership[(self.session(i) / name).stat().st_ino] = 2001
        (self.session(8) / "desktop").chmod(0o770)
        (self.session(9) / "complete").chmod(0o622)
        self.session(10)
        self.assertEqual(metrics.prune(self.data, keep=1), 0)
        self.session(11)
        self.data.chmod(0o777)
        self.assertEqual(metrics.prune(self.data, keep=1), 0)
        self.data.chmod(0o711)
        with patch.object(os, "geteuid", return_value=UID):
            self.assertEqual(metrics.prune(self.data, keep=1), 0)
        self.assertEqual(metrics.prune(self.data, keep=0), 0)
        self.assertEqual(metrics.prune(self.data, keep=1), 1)

    def test_no_symlink_hardlink_or_special_file_traversal(self):
        external = self.root / "outside"
        self.session(1).rename(external)
        (self.data / "run-00000001").symlink_to(external)
        for i, name in enumerate(("desktop", "desktop/runtime", "recovery.json", "complete",
                                  "original.json", "desktop/events.jsonl"), start=2):
            link = self.session(i) / name
            link.rename(self.root / f"saved-{i}")
            link.symlink_to(external / name)
        (self.session(8) / "desktop/runtime/.lock-pending").symlink_to(external / "original.json")
        os.link(external / "complete", self.session(9) / ".lock-pending")
        os.mkfifo(self.session(10) / ".lock-pending")
        self.session(11)
        before = set(self.root.rglob("*"))
        self.assertEqual(metrics.prune(self.data, keep=1), 0)
        self.assertEqual(set(self.root.rglob("*")), before)

    def test_mount_boundary_and_changed_run_are_skipped_before_deletion(self):
        old = self.session(1)
        self.session(2)
        self.session(3)
        mount = metrics._mount
        mounted = (old / "desktop/runtime").stat().st_ino

        def bind_mount(fd):
            device, number = mount(fd)
            return device, number + int(os.fstat(fd).st_ino == mounted)

        with patch.object(metrics, "_mount", new=bind_mount):
            self.assertEqual(metrics.prune(self.data, keep=1), 1)
        self.assertTrue(old.exists())
        check = metrics._daily_run

        def changed(*args, **kwargs):
            if kwargs.get("remove"):
                os.utime(old / "complete", (4, 4))
            return check(*args, **kwargs)

        with patch.object(metrics, "_daily_run", new=changed):
            self.assertEqual(metrics.prune(self.data, keep=1), 0)
        self.assertTrue((old / "desktop/events.jsonl").is_file())


if __name__ == "__main__":
    unittest.main()
