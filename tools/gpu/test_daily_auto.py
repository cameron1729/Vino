# SPDX-License-Identifier: GPL-2.0-or-later
"""Timer and retry policy without changing services, devices or desktop state."""

import fcntl
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


def module(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


auto = module("daily_auto")
display = module("display_state")
SERIAL = "abc123def456"
LOGIN = dict(Id="22", User="1001", Type="x11", Display=":0", Leader="1417", TimestampMonotonic="10001",
             Active="yes", LockedHint="no", Seat="seat0", Class="user", Desktop="KDE", Remote="no", State="active")
SESSION = {k: LOGIN[k] for k in auto.SESSION_KEYS}
IDENTITY = dict(serial=SERIAL, product="4307", instance=18)
STATE = dict(uid=1001, session=SESSION, dock="8-1.2", identity=IDENTITY)
ACCOUNT = SimpleNamespace(pw_uid=1001, pw_gid=1002, pw_name="test")


class RetryPolicy(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.clock = self.enterContext(patch.object(auto.time, "monotonic_ns", return_value=0))
        self.suspends = self.enterContext(patch.object(auto, "_suspends", return_value=9))

    def advance(self, seconds):
        self.clock.return_value += seconds * auto.SECOND

    def two_crashes(self):
        auto.arm(self.directory, STATE)
        self.advance(180)
        auto.finish(self.directory, STATE)
        self.advance(59)
        self.assertTrue(auto.blocked(self.directory, STATE))
        self.assertIn("in 1s", auto.reason(self.directory))
        self.advance(1)
        self.assertFalse(auto.blocked(self.directory, STATE))
        auto.arm(self.directory, STATE)
        auto.finish(self.directory, STATE)
        self.advance(600)
        self.assertTrue(auto.blocked(self.directory, STATE))
        self.assertIn("retry failed", auto.reason(self.directory))

    def test_only_one_retry_then_explicit_start_resets_budget(self):
        self.two_crashes()
        auto.arm(self.directory, STATE, manual=True)
        auto.finish(self.directory, STATE)
        self.advance(60)
        self.assertFalse(auto.blocked(self.directory, STATE))

    def test_confirmed_suspend_can_clear_hold_and_successful_stop_rearms(self):
        self.two_crashes()
        self.suspends.return_value = None
        self.assertTrue(auto.blocked(self.directory, STATE))
        self.suspends.return_value = 10
        self.assertFalse(auto.blocked(self.directory, STATE))
        auto.arm(self.directory, STATE)
        auto.finish(self.directory, STATE, clean_stop=True)
        self.assertFalse(auto.blocked(self.directory, STATE))
        auto.arm(self.directory, STATE)
        self.suspends.return_value = 11
        auto.finish(self.directory, STATE)
        self.assertFalse(auto.blocked(self.directory, STATE))

    def test_return_requires_observed_absence_and_new_usb_instance(self):
        self.two_crashes()
        changed = dict(STATE, identity=dict(IDENTITY, instance=19))
        self.assertTrue(auto.blocked(self.directory, changed))
        auto._observe(self.directory, 1001, SERIAL, absent=True)
        self.assertTrue(auto.blocked(self.directory, STATE))
        self.assertFalse(auto.blocked(self.directory, changed))
        auto.arm(self.directory, changed)
        auto.finish(self.directory, changed)
        self.advance(60)
        self.assertFalse(auto.blocked(self.directory, changed))

    def test_disconnect_rearms_with_bounded_backoff_for_flapping_cable(self):
        for delay in (20, 40, 80, 160, 320, 600, 600):
            auto.arm(self.directory, STATE)
            auto.finish(self.directory, STATE, disconnected=True)
            self.assertIn("settle", auto.reason(self.directory))
            self.advance(delay - 1)
            self.assertTrue(auto.blocked(self.directory, STATE))
            self.advance(1)
            self.assertFalse(auto.blocked(self.directory, STATE))

    def test_stable_session_replenishes_budget_without_immediate_retry(self):
        auto.arm(self.directory, STATE)
        auto.finish(self.directory, STATE)
        self.advance(60)
        auto.arm(self.directory, STATE)
        self.advance(600)
        auto.finish(self.directory, STATE)
        self.assertTrue(auto.blocked(self.directory, STATE))
        self.advance(60)
        self.assertFalse(auto.blocked(self.directory, STATE))

    def test_preparation_kill_is_recorded_once(self):
        auto.arm(self.directory, STATE)
        auto._observe(self.directory, 1001, SERIAL, absent=False)
        self.advance(59)
        auto._observe(self.directory, 1001, SERIAL, absent=False)
        self.assertTrue(auto.blocked(self.directory, STATE))
        self.advance(1)
        self.assertFalse(auto.blocked(self.directory, STATE))
        auto.arm(self.directory, STATE)
        auto._observe(self.directory, 1001, SERIAL, absent=False)
        self.advance(600)
        self.assertTrue(auto.blocked(self.directory, STATE))

    def test_status_is_separate_and_contains_no_identity(self):
        self.assertIsNone(auto.reason(self.directory))
        auto.arm(self.directory, STATE)
        auto.finish(self.directory, STATE)
        path = self.directory / auto.STATUS
        self.assertEqual(path.stat().st_mode & 0o777, 0o644)
        self.assertEqual(json.loads(path.read_text()), {"phase": "retry", "until": 60 * auto.SECOND})
        path.write_text("broken")
        self.assertIn("unavailable", auto.reason(self.directory))
        self.assertTrue(auto.blocked(self.directory, STATE))
        auto.reset(self.directory)
        self.assertIsNone(auto.reason(self.directory))

    def test_arm_survives_crash_and_usb_renumbering(self):
        self.assertFalse(auto.blocked(self.directory, STATE))
        auto.arm(self.directory, STATE)
        self.assertTrue(auto.blocked(self.directory, STATE))
        self.assertEqual((self.directory / auto.LATCH).stat().st_mode & 0o777, 0o600)
        changed = dict(STATE, dock="8-2", identity=dict(IDENTITY, instance=33))
        auto.finish(self.directory, STATE, clean_lock=False)
        self.assertTrue(auto.blocked(self.directory, changed))
        auto.reset(self.directory)
        self.assertFalse(auto.blocked(self.directory, STATE))

    def test_new_login_can_start_and_stale_cleanup_does_not_clear_it(self):
        auto.arm(self.directory, STATE)
        new = dict(STATE, session=dict(SESSION, TimestampMonotonic="20002"))
        self.assertFalse(auto.blocked(self.directory, new))
        auto.arm(self.directory, new)
        auto.finish(self.directory, STATE, clean_lock=True)
        self.assertTrue(auto.blocked(self.directory, new))
        auto.finish(self.directory, new, clean_lock=True)
        self.assertFalse(auto.blocked(self.directory, new))

    def test_corrupt_or_unsafe_latch_fails_closed(self):
        file = self.directory / auto.LATCH
        for data in (b"broken", b"{}", b"null", b"1" * 2048):
            file.write_bytes(data)
            file.chmod(0o600)
            self.assertTrue(auto.blocked(self.directory, STATE))
        auto.arm(self.directory, STATE, manual=True)
        file.chmod(0o666)
        self.assertTrue(auto.blocked(self.directory, dict(STATE, uid=1002)))
        file.unlink()
        file.symlink_to("absent")
        self.assertTrue(auto.blocked(self.directory, STATE))
        self.directory.chmod(0o777)
        with self.assertRaises(RuntimeError):
            auto.arm(self.directory, STATE)

    def test_trial_lock_is_a_nonblocking_observation(self):
        lock = self.directory / "trial"
        self.enterContext(patch.object(auto, "TRIAL_LOCK", lock))
        self.assertTrue(auto._idle())
        self.assertFalse(lock.exists())
        with lock.open("w") as owner:
            # Only the system lock is root-owned on a real host.
            seen = os.fstat(owner.fileno())
            info = SimpleNamespace(st_uid=0, st_nlink=1, st_mode=seen.st_mode)
            with patch.object(auto.os, "fstat", return_value=info):
                self.assertTrue(auto._idle())
                fcntl.flock(owner, fcntl.LOCK_EX)
                self.assertFalse(auto._idle())
        lock.unlink()
        lock.symlink_to("absent")
        with self.assertRaises(OSError):
            auto._idle()


class Candidate(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.trial = Mock(MASK=self.directory / "mask")
        self.trial.display.select_dock = display.select_dock
        self.trial.display.docks.return_value = {"8-1.2": IDENTITY}
        self.trial.display.select_displays.return_value = dict(monitors=[{}, {}])
        self.trial.command.side_effect = self.command
        self.trial.properties.return_value = LOGIN
        self.trial.login_session.return_value = SESSION
        self.enterContext(patch.object(auto, "_idle", return_value=True))
        self.enterContext(patch.object(auto.pwd, "getpwuid", return_value=ACCOUNT))
        self.authority = self.enterContext(patch.object(auto, "_authority", return_value="/tmp/xauth_test"))
        self.units = ""
        self.sid = "22"

    def command(self, args, **kwargs):
        if args[0] == "/usr/bin/loginctl":
            return SimpleNamespace(stdout=self.sid)
        self.assertEqual(args[:2], ["/usr/bin/systemctl", "list-units"])
        return SimpleNamespace(stdout=self.units)

    def candidate(self, uid=1001, serial=SERIAL):
        with patch.object(auto.os, "geteuid", return_value=0):
            return auto.candidate(self.trial, uid, serial, directory=self.directory / "missing")

    def test_matching_session(self):
        selected = self.candidate()
        self.assertEqual(selected, dict(STATE, display=":0", user="test", xauthority="/tmp/xauth_test",
                                        runtime_dir="/run/user/1001"))
        self.trial.require_official.assert_called_once_with()
        self.trial.official_interfaces.assert_called_once_with("8-1.2")
        self.trial.session_guard.assert_called_once_with(selected, "check")
        self.trial.require_display_power.assert_called_once_with(selected, "On")
        self.trial.display.dual_cards.assert_called_once()

    def test_reject_wrong_or_missing_opt_in_and_other_user(self):
        for uid, serial in ((0, SERIAL), (-1, SERIAL), (True, SERIAL), (1001, None), (1001, "bad"),
                            (1001, "123456789abc"), (2222, SERIAL)):
            self.assertIsNone(self.candidate(uid, serial))
        self.authority.assert_not_called()

    def test_no_dock_unsupported_or_ambiguous(self):
        for inventory in ({}, {"8-1": dict(IDENTITY, product="1234")}, {"8-1": IDENTITY, "8-2": IDENTITY}):
            self.trial.display.docks.return_value = inventory
            self.assertIsNone(self.candidate())
        self.trial.command.assert_not_called()

    def test_mask_busy_trial_and_missing_official(self):
        self.trial.MASK.symlink_to("absent")
        self.assertIsNone(self.candidate())
        self.trial.MASK.unlink()
        self.units = "vino-recover-example.service"
        self.assertIsNone(self.candidate())
        self.units = ""
        self.trial.require_official.side_effect = RuntimeError("not running")
        self.assertIsNone(self.candidate())
        self.authority.assert_not_called()
        with patch.object(auto, "_idle", return_value=False):
            self.trial.require_official.reset_mock()
            self.assertIsNone(self.candidate())
            self.trial.require_official.assert_not_called()

    def test_session_identity_and_timing_guards(self):
        for field, value in (("Type", "wayland"), ("User", "1222"), ("Seat", "seat1"), ("LockedHint", "yes"),
                             ("Active", "no"), ("State", "closing"), ("Remote", "yes"), ("Class", "greeter"),
                             ("Display", "remote:0"), ("Desktop", "GNOME"), ("TimestampMonotonic", ""),
                             ("Leader", "0"), ("Id", "23")):
            with self.subTest(field):
                self.trial.properties.return_value = dict(LOGIN, **{field: value})
                self.assertIsNone(self.candidate())
        self.sid = "--all"
        self.trial.properties.return_value = LOGIN
        self.assertIsNone(self.candidate())
        self.authority.assert_not_called()
        self.sid = "22"
        self.trial.login_session.return_value = dict(SESSION, LockedHint="yes")
        self.assertIsNone(self.candidate())

    def test_live_kde_guard_or_power_check_stops_start(self):
        self.trial.session_command.side_effect = RuntimeError("suspending")
        self.assertIsNone(self.candidate())
        self.trial.require_display_power.assert_not_called()
        self.trial.session_command.side_effect = None
        self.trial.require_display_power.side_effect = subprocess.TimeoutExpired("xset", 2)
        self.assertIsNone(self.candidate())

    def test_incomplete_layout_deferred_without_consuming_attempt(self):
        self.trial.display.dual_cards.side_effect = RuntimeError("only one screen ready")
        self.assertIsNone(self.candidate())
        self.trial.display.dual_cards.side_effect = None
        self.assertIsNotNone(self.candidate())
        self.assertFalse((self.directory / "missing").exists())

    def test_latch_checked_before_contacting_desktop(self):
        with patch.object(auto, "blocked", return_value=True):
            self.assertIsNone(self.candidate())
        self.authority.assert_not_called()

    def test_timer_handles_crash_and_actual_dock_absence_without_hardware_changes(self):
        uid = os.geteuid() or 1001
        self.trial.properties.return_value = dict(LOGIN, User=str(uid))
        self.trial.login_session.return_value = dict(SESSION, User=str(uid))
        self.enterContext(patch.object(auto, "_suspends", return_value=0))
        clock = self.enterContext(patch.object(auto.time, "monotonic_ns", return_value=0))

        def attempt():
            return auto.candidate(self.trial, uid, SERIAL, directory=self.directory)

        for _ in range(2):
            target = attempt()
            self.assertIsNotNone(target)
            auto.arm(self.directory, target)
            auto.finish(self.directory, target)
            self.assertIsNone(attempt())
            clock.return_value += 61 * auto.SECOND
        self.assertIsNone(attempt())
        self.trial.display.docks.return_value = {"8-1.2": dict(IDENTITY, instance=19)}
        self.assertIsNone(attempt())
        self.trial.display.docks.return_value = {}
        self.assertIsNone(attempt())
        self.trial.display.docks.return_value = {"8-1.2": dict(IDENTITY, instance=20)}
        self.assertEqual(attempt()["identity"]["instance"], 20)


class Authority(unittest.TestCase):
    def test_no_shell_environment_credentials_or_root_user_bus(self):
        with patch.object(auto.os, "geteuid", return_value=0), patch.object(auto.subprocess, "run") as run:
            run.return_value.stdout = b"/tmp/xauth_example\n"
            self.assertEqual(auto._authority(ACCOUNT, SESSION), "/tmp/xauth_example")
            options = run.call_args.kwargs
            self.assertEqual((options["user"], options["group"], options["extra_groups"]), (1001, 1002, []))
            self.assertEqual(options["env"], dict(PATH="/usr/bin:/bin", XDG_RUNTIME_DIR="/run/user/1001",
                                                DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/1001/bus"))
            for bad in (b"/etc/passwd", b"/tmp/xauth_a/../b", b"/run/user/2222/xauth_test", b"/tmp/xauth_A\nB"):
                run.return_value.stdout = bad
                with self.assertRaises(RuntimeError):
                    auto._authority(ACCOUNT, SESSION)

    def test_matching_manager_and_private_regular_authority_required(self):
        with patch.object(auto.os, "getuid", return_value=1001), patch.object(auto.os, "geteuid", return_value=1001):
            dbus = Mock()
            self.enterContext(patch.dict(sys.modules, dbus=dbus))
            get = dbus.Interface.return_value.Get
            fields = ["XDG_SESSION_ID=22", "DISPLAY=:0", "XDG_CURRENT_DESKTOP=KDE",
                      "XDG_SESSION_TYPE=x11", "XAUTHORITY=/tmp/xauth_test"]
            get.return_value = fields
            info = SimpleNamespace(st_uid=1001, st_nlink=1, st_mode=stat.S_IFREG | 0o600, st_size=10)
            with patch.object(auto.os, "lstat", return_value=info):
                self.assertEqual(auto._desktop_authority("22", ":0"), "/tmp/xauth_test")
                with self.assertRaises(RuntimeError):
                    auto._desktop_authority("23", ":0")
                get.return_value = fields + ["DISPLAY=:1"]
                with self.assertRaises(RuntimeError):
                    auto._desktop_authority("22", ":0")
                get.return_value = fields
                info.st_mode = stat.S_IFLNK | 0o600
                with self.assertRaises(RuntimeError):
                    auto._desktop_authority("22", ":0")


if __name__ == "__main__":
    unittest.main()
