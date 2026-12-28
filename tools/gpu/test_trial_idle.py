"""Temporary KDE lock timeout tests with a private config tree and mock buses."""

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location("trial_session", Path(__file__).with_name("trial-session.py"))
session = importlib.util.module_from_spec(spec)
spec.loader.exec_module(session)


@unittest.skipUnless(all(shutil.which(binary) for binary in ("kreadconfig5", "kwriteconfig5")),
                     "requires KDE 5 configuration tools")
class TemporaryIdleTests(unittest.TestCase):
    def setUp(self):
        import dbus

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.local = self.home / ".config" / "kscreenlockerrc"
        self.defaults = self.home / "defaults" / "kscreenlockerrc"
        self.local.parent.mkdir()
        self.defaults.parent.mkdir()
        self.defaults.write_text("[Daemon]\nAutolock=true\nTimeout=15\n")
        self.local.write_text("[Daemon]\nLockGrace=0\n")
        self.env = dict(HOME=str(self.home), PATH="/usr/bin:/bin",
                        XDG_CONFIG_HOME=str(self.local.parent), XDG_CONFIG_DIRS=str(self.defaults.parent))
        self.bus = Mock()
        self.kde = Mock()
        self.kde.Get.return_value = [f"{k}={v}" for k, v in self.env.items()]
        for change in (patch.object(session.pwd, "getpwuid", return_value=Mock(pw_dir=str(self.home))),
                       patch.object(session.os, "geteuid", return_value=1000),
                       patch.object(session, "subscribe"), patch.object(dbus, "SessionBus", self.bus),
                       patch.object(dbus, "SystemBus"), patch.object(dbus, "Interface", return_value=self.kde),
                       patch("dbus.mainloop.glib.DBusGMainLoop")):
            change.start()
            self.addCleanup(change.stop)

    def invoke(self, action, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            session.main(action, "test", "123", "456", *args)
        return json.loads(out.getvalue())

    def test_inherited_policy_round_trip_preserves_later_unrelated_edits(self):
        before = self.invoke("idle-snapshot")
        self.assertEqual(before, dict(original="inherited", autolock=True, timeout_s=900))
        self.assertEqual(self.invoke("idle-shorten", "inherited"),
                         dict(original="1", autolock=True, timeout_s=60))
        self.local.write_text(self.local.read_text() + "LockOnResume=true\n")
        self.assertEqual(self.invoke("idle-restore", "inherited"), before)
        self.assertNotIn("Timeout", self.local.read_text())
        self.assertIn("LockOnResume=true", self.local.read_text())
        self.assertIn("LockGrace=0", self.local.read_text())
        self.assertEqual(self.kde.configure.call_count, 2)
        self.kde.Lock.assert_not_called()
        self.assertEqual(self.invoke("idle-restore", "inherited"), before)

    def test_explicit_policy_including_default_and_one_minute(self):
        for value in ("3", "15", "1"):
            with self.subTest(value=value):
                self.local.write_text(f"[Daemon]\nTimeout={value}\n")
                saved = self.invoke("idle-snapshot")
                self.assertEqual(saved["original"], value)
                self.assertEqual(self.invoke("idle-shorten", value)["timeout_s"], 60)
                self.assertEqual(self.invoke("idle-restore", value), saved)
                self.assertIn(f"Timeout={value}\n", self.local.read_text())

    def test_changed_local_timeout_is_left_alone(self):
        for action in ("idle-restore", "idle-shorten"):
            self.local.write_text("[Daemon]\nTimeout=7\n")
            with self.assertRaisesRegex(RuntimeError, "changed separately"):
                self.invoke(action, "inherited")
            self.assertEqual(self.local.read_text(), "[Daemon]\nTimeout=7\n")
        self.kde.configure.assert_not_called()

    def test_non_persisting_write_fails_before_reload(self):
        run = session.subprocess.run

        def ignore_writes(args, **kwargs):
            if args[0] == "/usr/bin/kwriteconfig5":
                return Mock(returncode=0)
            return run(args, **kwargs)

        with patch.object(session.subprocess, "run", side_effect=ignore_writes):
            with self.assertRaisesRegex(RuntimeError, "did not persist"):
                self.invoke("idle-shorten", "inherited")
        self.kde.configure.assert_not_called()
        self.assertNotIn("Timeout", self.local.read_text())

    def test_failed_reload_can_be_recovered_while_locked(self):
        import dbus

        self.kde.configure.side_effect = dbus.DBusException("no reply")
        with self.assertRaisesRegex(RuntimeError, "reloaded"):
            self.invoke("idle-shorten", "inherited")
        self.assertIn("Timeout=1", self.local.read_text())
        self.kde.configure.side_effect = None
        session.subscribe.side_effect = RuntimeError("screen locked")
        self.assertEqual(self.invoke("idle-restore", "inherited")["timeout_s"], 900)
        self.assertNotIn("Timeout", self.local.read_text())

    def test_logout_restores_file_before_attempting_live_reload(self):
        import dbus

        self.invoke("idle-shorten", "inherited")
        self.bus.side_effect = dbus.DBusException("logged out")
        with self.assertRaisesRegex(RuntimeError, "restored on disk"):
            self.invoke("idle-restore", "inherited")
        self.assertNotIn("Timeout", self.local.read_text())

    def test_refuse_to_edit_for_wrong_session_disabled_policy_or_custom_path(self):
        session.subscribe.side_effect = RuntimeError("session changed")
        with self.assertRaisesRegex(RuntimeError, "session changed"):
            self.invoke("idle-shorten", "inherited")
        session.subscribe.side_effect = None
        self.kde.Get.return_value.append(f"XDG_CONFIG_HOME={self.home}/other")
        with self.assertRaisesRegex(RuntimeError, "requires a local"):
            self.invoke("idle-shorten", "inherited")
        self.kde.Get.return_value.pop()
        self.local.write_text("[Daemon]\nAutolock=false\n")
        with self.assertRaisesRegex(RuntimeError, "disabled"):
            self.invoke("idle-shorten", "inherited")
        self.assertNotIn("Timeout", self.local.read_text())
        self.kde.configure.assert_not_called()

    def test_timeout_actions_reject_unexpected_arguments_and_root(self):
        for action, args in (("idle-shorten", ()), ("idle-snapshot", ("inherited",)),
                             ("idle-restore", ("--delete",)), ("idle-restore", ("0",))):
            with self.assertRaises(RuntimeError):
                self.invoke(action, *args)
        with patch.object(session.os, "geteuid", return_value=0):
            with self.assertRaisesRegex(RuntimeError, "desktop account"):
                self.invoke("idle-shorten", "inherited")
        self.assertNotIn("Timeout", self.local.read_text())
        self.kde.configure.assert_not_called()


if __name__ == "__main__":
    unittest.main()
