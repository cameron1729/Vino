# SPDX-License-Identifier: GPL-2.0-or-later
"""Exercise seat selection and greeter discovery using temporary files only."""
import importlib.util
import os
from pathlib import Path
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


def module(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


login = module("daily_login")
auto = module("daily_auto")
trial = module("live-trial")
ACCOUNT = SimpleNamespace(pw_uid=1001, pw_gid=1002, pw_name="test")
SDDM = SimpleNamespace(pw_uid=126, pw_gid=129, pw_name="sddm")
USER = dict(Id="52", User="1001", Name="test", Seat="seat0", Class="user", Desktop="KDE",
            Type="x11", Display=":0", Leader="1417", TimestampMonotonic="10001",
            Active="yes", LockedHint="no", Remote="no", State="active", Scope="session-52.scope")
GREETER = dict(USER, User="126", Name="sddm", Class="greeter", Service="sddm-greeter", Desktop="")


class Discovery(unittest.TestCase):
    def setUp(self):
        self.trial = Mock()
        self.trial.command.return_value.stdout = "52\n"
        self.trial.properties.return_value = USER.copy()
        self.trial.login_session.side_effect = lambda state: state["session"]
        self.trial.session_guard.side_effect = lambda state, action: [action]
        replace = lambda *args, **kw: self.enterContext(patch.object(*args, **kw))
        self.uid = replace(os, "geteuid", return_value=0)
        replace(login.pwd, "getpwuid", return_value=ACCOUNT)
        replace(login.pwd, "getpwnam", return_value=SDDM)
        self.authority = replace(auto, "_authority", return_value="/tmp/xauth_user")
        self.greeter = replace(login, "_greeter", return_value=(":0", "/tmp/xauth_login"))

    def discover(self, owner=1001):
        return login.discover(self.trial, auto, owner)

    def test_only_an_awake_stable_graphical_login_starts_the_grace_period(self):
        def replies(*lines):
            self.trial.command.side_effect = [SimpleNamespace(stdout=line) for line in lines]

        for flags, final, accepted in (("b false\nb false", "52", True), ("b false\nb false", "53", False),
                                       ("b true\nb false", "52", False), ("b false\nb true", "52", False)):
            replies("52", flags, final)
            self.assertEqual(bool(login.graphical_seat(self.trial)), accepted)
        for change in (dict(Remote="yes"), dict(Type="tty"), dict(Active="no"), dict(Seat="seat1")):
            self.trial.properties.return_value = USER | change
            replies("52")
            self.assertIsNone(login.graphical_seat(self.trial))

    def test_kde_discovery_rechecks_watcher_and_current_seat(self):
        self.uid.return_value = ACCOUNT.pw_uid
        for locked in (False, True):
            with self.subTest(locked=locked):
                self.trial.properties.return_value["LockedHint"] = "yes" if locked else "no"
                result = self.discover()
                self.assertEqual(result["uid"], ACCOUNT.pw_uid)
                self.assertEqual(set(result["session"]), set(auto.SESSION_KEYS))
                self.assertEqual(result["initially_locked"], locked)
                self.assertFalse(result["greeter"])
                self.assertEqual(result["xauthority"], "/tmp/xauth_user")
                self.trial.session_command.assert_called_with(result, ["check-daily"], timeout=5)
        self.greeter.assert_not_called()
        self.assertEqual(self.trial.command.call_count, 4)

    def test_greeter_uses_its_own_display_and_uid(self):
        for display in (":0", "", None):
            self.trial.properties.return_value = GREETER.copy()
            if display is None:
                del self.trial.properties.return_value["Display"]
            else:
                self.trial.properties.return_value["Display"] = display
            result = self.discover()
            self.assertTrue(result["greeter"])
            self.assertEqual(result["session"]["Display"], ":0")
            self.assertEqual(set(result["session"]), set(auto.SESSION_KEYS))
            self.assertEqual((result["uid"], result["gid"], result["user"]), (126, 129, "sddm"))
            self.assertEqual(result["runtime_dir"], "/run/user/126")
            self.assertEqual(result["xauthority"], "/tmp/xauth_login")
            self.trial.session_command.assert_called_with(result, ["check-greeter"], timeout=5)
        self.authority.assert_not_called()

    def test_unrelated_sessions_are_ignored(self):
        invalid = (dict(Seat="seat1"), dict(Class="manager"), dict(User="1555"), dict(Name="other"),
                   dict(Active="no"), dict(State="opening"), dict(Type="wayland"), dict(Remote="yes"),
                   dict(Leader="0"), dict(TimestampMonotonic="-2"), dict(LockedHint="maybe"), dict(Id="43"))
        for base in (USER, GREETER):
            for fields in invalid:
                with self.subTest(base=base["Class"], fields=fields):
                    self.trial.properties.return_value = dict(base, **fields)
                    self.assertIsNone(self.discover())
        for fields in (dict(Desktop="GNOME"), dict(Display="localhost:0"), dict(Display="")):
            self.trial.properties.return_value = dict(USER, **fields)
            self.assertIsNone(self.discover())
        for fields in (dict(Name="root"), dict(Service="lightdm"), dict(LockedHint="yes")):
            self.trial.properties.return_value = dict(GREETER, **fields)
            self.assertIsNone(self.discover())
        self.greeter.assert_not_called()
        self.authority.assert_not_called()

    def test_no_greeter_access_from_preflight_or_wrong_account(self):
        self.trial.properties.return_value = GREETER.copy()
        self.uid.return_value = 1001
        self.assertIsNone(self.discover())
        self.uid.return_value = 1010
        self.assertIsNone(self.discover())
        self.uid.return_value = 0
        for owner in (0, True, "1001", 126):
            self.assertIsNone(self.discover(owner))
        self.greeter.assert_not_called()

    def test_discovery_races_never_allow_takeover(self):
        self.trial.properties.return_value = dict(GREETER, Display=":1")
        self.assertIsNone(self.discover())
        self.trial.properties.return_value = GREETER.copy()
        self.trial.command.side_effect = [SimpleNamespace(stdout="52"), SimpleNamespace(stdout="53")]
        self.assertIsNone(self.discover())
        self.trial.command.side_effect = None
        self.trial.login_session.side_effect = lambda state: dict(state["session"], Leader="2411")
        self.assertIsNone(self.discover())
        self.trial.login_session.side_effect = lambda state: state["session"]
        self.trial.properties.return_value = USER.copy()
        self.trial.session_command.side_effect = subprocess.TimeoutExpired("check-daily", 5)
        self.assertIsNone(self.discover())
        self.trial.session_command.side_effect = RuntimeError("KDE lock state is changing")
        self.assertIsNone(self.discover())


class SessionRecheck(unittest.TestCase):
    def setUp(self):
        self.command = self.enterContext(patch.object(trial, "command"))
        self.command.return_value.stdout = "52\n"
        self.properties = self.enterContext(patch.object(trial, "properties"))
        self.state = dict(uid=126, greeter=True, display=":0",
                          session={k: GREETER[k] for k in auto.SESSION_KEYS})

    def test_same_greeter_without_user_display(self):
        for display in (":0", ""):
            self.properties.side_effect = lambda *args: dict(GREETER, Display=display)
            self.assertEqual(trial.login_session(self.state), self.state["session"])
            self.assertTrue(trial.same_session(self.state))
            self.command.assert_called_with(["loginctl", "show-seat", "seat0", "-p", "ActiveSession", "--value"],
                                            timeout=2)

    def test_handover_or_login_identity_change_invalidates_greeter(self):
        self.command.return_value.stdout = "53\n"
        self.assertFalse(trial.same_session(self.state))
        self.properties.assert_not_called()
        self.command.return_value.stdout = "52\n"
        for fields in (dict(Display=":1"), dict(Class="user"), dict(Active="no"), dict(Name="test"),
                       dict(User="1001"), dict(Leader="2711"), dict(TimestampMonotonic="10002"),
                       dict(Type="wayland"), dict(Seat="seat1"), dict(Remote="yes"),
                       dict(State="closing"), dict(Service="sddm"), dict(LockedHint="yes")):
            self.properties.return_value = dict(GREETER, **fields)
            with self.subTest(fields=fields):
                self.assertFalse(trial.same_session(self.state))

    def test_kde_still_uses_desktop_session(self):
        self.properties.return_value = {k: USER[k] for k in auto.SESSION_KEYS}
        self.assertEqual(trial.login_session(dict(uid=1001, display=":0")), self.properties.return_value)
        self.command.assert_called_once_with(["loginctl", "show-user", 1001, "-p", "Display", "--value"], timeout=2)


class GreeterAuthority(unittest.TestCase):
    def setUp(self):
        self.raw = (b"DISPLAY=:0.0\0XAUTHORITY=/tmp/xauth_greeter\0XDG_SESSION_ID=52\0"
                    b"XDG_SESSION_CLASS=greeter\0XDG_SESSION_TYPE=x11\0XDG_SEAT=seat0\0")

    def test_only_local_display_and_matching_session(self):
        invalid = ((b"=:0.0", b"=remote:0"), (b"=52", b"=51"), (b"=greeter", b"=user"),
                   (b"=x11", b"=wayland"), (b"=seat0", b"=seat1"),
                   (b"/tmp/", b"/run/sddm/"), (b"/tmp/", b"/run/user/1001/"),
                   (b"/tmp/", b"/tmp/../tmp/"))
        for old, new in invalid:
            with self.subTest(new=new), self.assertRaises(RuntimeError):
                login._environment(self.raw.replace(old, new), "52", 126, auto)
        with self.assertRaises(RuntimeError):
            login._environment(self.raw + b"DISPLAY=:0\0", "52", 126, auto)

    def test_authority_requires_unshared_private_regular_file(self):
        attrs = dict(st_uid=126, st_mode=stat.S_IFREG | 0o600, st_nlink=1, st_size=110)
        for override in (dict(st_uid=0), dict(st_mode=stat.S_IFLNK), dict(st_mode=stat.S_IFREG | 0o644),
                         dict(st_nlink=2), dict(st_size=0)):
            with patch.object(os, "lstat", return_value=SimpleNamespace(**(attrs | override))):
                with self.assertRaises(RuntimeError):
                    login._environment(self.raw, "52", 126, auto)
        with patch.object(os, "lstat", return_value=SimpleNamespace(**attrs)):
            self.assertEqual(login._environment(self.raw, "52", 126, auto), (":0", "/tmp/xauth_greeter"))

    def test_only_one_greeter_binary_in_the_matching_scope(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(login, CGROUP=root, PROC=root, GREETER=root / "greeter"))
        login.GREETER.touch(mode=0o755)
        uid = os.getuid()
        group = f"user-{uid}.slice/session-52.scope"
        scope = root / group
        scope.mkdir(parents=True)
        self.enterContext(patch.object(login, "_environment", return_value=(":0", "/tmp/xauth_greeter")))
        official = login.GREETER.lstat()
        trusted = SimpleNamespace(st_uid=0, st_mode=official.st_mode, st_ino=official.st_ino, st_dev=official.st_dev)
        self.enterContext(patch.object(Path, "lstat", return_value=trusted))
        for pid in ("1417", "1418", "1419"):
            proc = root / pid
            proc.mkdir()
            if pid == "1417":
                (proc / "exe").touch()
                continue
            (proc / "exe").symlink_to(login.GREETER)
            (proc / "cgroup").write_text(f"0::/user.slice/{group}\n")
            (proc / "environ").write_bytes(self.raw)
        pids = scope / "cgroup.procs"
        pids.write_text("1417\n1418\n1420\n")
        self.assertEqual(login._greeter(GREETER, uid, auto), (":0", "/tmp/xauth_greeter"))
        for members in ("1417\n", "1418\n1419\n", "../1418\n"):
            pids.write_text(members)
            with self.assertRaises(RuntimeError):
                login._greeter(GREETER, uid, auto)
        pids.write_text("1418\n")
        (root / "1418/cgroup").write_text("0::/user.slice/other.scope\n")
        with self.assertRaises(RuntimeError):
            login._greeter(GREETER, uid, auto)
        with self.assertRaises(RuntimeError):
            login._greeter(dict(GREETER, Scope="session-53.scope"), uid, auto)


if __name__ == "__main__":
    unittest.main()
