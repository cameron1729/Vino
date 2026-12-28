# SPDX-License-Identifier: GPL-2.0-or-later
"""Standalone session guards with simulated logind, KDE and SDDM."""
from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location("trial_session", Path(__file__).with_name("trial-session.py"))
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)

ROOT = "/org/freedesktop/login1"
SID = "test"
SESSION_PATH = ROOT + "/session/test"
IDENTITY = SID, "123", "456"
ACTIVE = SID, SESSION_PATH
OTHER = "new", ROOT + "/session/new"
PROPS = "org.freedesktop.DBus.Properties"


class Bus:
    """Record exact subscriptions and dispatch only matching signals."""
    def __init__(self, service, objects):
        self.service = service
        self.objects = objects
        self.receivers = []

    def get_object(self, owner, path, *, introspect):
        assert owner == self.service and introspect is False
        return self.objects[path]

    def get_name_owner(self, name):
        assert name == self.service
        return name

    def call_on_disconnection(self, callback):
        self.disconnect = callback

    def add_signal_receiver(self, callback, **spec):
        self.receivers.append((spec, callback))

    def send(self, path, interface, signal, *args):
        for spec, callback in self.receivers:
            if (spec["path"] == path and spec["dbus_interface"] == interface and spec["signal_name"] == signal
                    and ("arg0" not in spec or spec["arg0"] == args[0])):
                callback(*args)


@unittest.skipUnless(importlib.util.find_spec("dbus") and importlib.util.find_spec("gi"), "requires D-Bus and GLib")
class StandaloneSession(unittest.TestCase):
    def setUp(self):
        import dbus
        from gi.repository import GLib

        self.session = dict(Id=SID, Leader=123, TimestampMonotonic=456, User=(1050, "/user"), Type="x11",
                            State="active", Active=True, Remote=False, Seat=("seat0", watch.SEAT_PATH),
                            Class="user", Desktop="KDE", Display=":0", LockedHint=False)
        self.seat = dict(ActiveSession=ACTIVE, Sessions=[ACTIVE])
        self.manager = Mock()
        self.manager.GetSession.return_value = SESSION_PATH
        self.manager.GetAll.return_value = dict(PreparingForSleep=False, PreparingForShutdown=False,
                                                InhibitDelayMaxUSec=5000000)
        self.manager.Inhibit.return_value.take.return_value = 37
        self.saver = Mock()
        self.saver.Introspect.return_value = '<signal name="ActiveChanged"/>'
        self.saver.GetActive.return_value = False
        self.login = Bus(watch.LOGIN, {ROOT: self.manager, SESSION_PATH: Mock(), watch.SEAT_PATH: Mock()})
        self.login.objects[SESSION_PATH].GetAll.return_value = self.session
        self.login.objects[watch.SEAT_PATH].GetAll.return_value = self.seat
        self.desktop = Bus(watch.SAVER, {"/ScreenSaver": self.saver})
        self.out = self.enterContext(redirect_stdout(io.StringIO()))
        self.err = self.enterContext(redirect_stderr(io.StringIO()))
        self.enterContext(patch.dict(os.environ, DISPLAY=":0.0"))
        self.enterContext(patch.object(watch.os, "getuid", return_value=1050))
        self.enterContext(patch.object(watch.os, "geteuid", return_value=1050))
        self.enterContext(patch.object(watch.pwd, "getpwnam", return_value=Mock(pw_uid=1050)))
        self.enterContext(patch.object(dbus, "Interface", side_effect=lambda obj, iface: obj))
        self.enterContext(patch.object(dbus, "SystemBus", return_value=self.login))
        self.desktop_bus = self.enterContext(patch.object(dbus, "SessionBus", return_value=self.desktop))
        self.enterContext(patch("dbus.mainloop.glib.DBusGMainLoop"))
        self.loop = self.enterContext(patch.object(GLib, "MainLoop")).return_value
        self.enterContext(patch.object(GLib, "io_add_watch"))
        self.enterContext(patch.object(GLib, "idle_add", side_effect=lambda callback: callback()))
        self.tick = self.enterContext(patch.object(GLib, "timeout_add_seconds"))
        self.close = self.enterContext(patch.object(watch.os, "close"))
        self.poll = self.enterContext(patch("select.poll")).return_value

    def greeter(self):
        self.session.update(Class="greeter", Service="sddm-greeter", Desktop="", Display="", Name="sddm")
        self.desktop_bus.side_effect = AssertionError("greeter should never access the desktop bus")

    def screen(self, active):
        self.desktop.send("/ScreenSaver", watch.SAVER, "ActiveChanged", active)

    def update(self, **values):
        self.login.send(SESSION_PATH, PROPS, "PropertiesChanged", watch.SESSION, values, [])

    def test_initial_lock_requires_both_sources_and_expected_state(self):
        for logind, kde, expected in ((True, False, "locked"), (False, True, "locked"),
                                      (True, True, "unlocked"), (False, False, "locked")):
            self.session["LockedHint"] = logind
            self.saver.GetActive.return_value = kde
            with self.subTest(logind=logind, kde=kde, expected=expected), self.assertRaises(RuntimeError):
                watch.main("check-daily", *IDENTITY, expected)
        self.manager.Inhibit.assert_not_called()
        self.assertFalse(self.out.getvalue())

    def test_session_identity_and_active_seat_are_required(self):
        for mismatch in (dict(Leader=299), dict(User=(300, "/user")), dict(TimestampMonotonic=1),
                         dict(Id="other"), dict(Active=False), dict(Desktop="other"), dict(Type="wayland"),
                         dict(State="closing"), dict(Seat=("seat1", "/seat1")), dict(Remote=True),
                         dict(Class="greeter"), dict(Display=":1")):
            with self.subTest(mismatch=mismatch), patch.dict(self.session, mismatch), self.assertRaises(RuntimeError):
                watch.main("check-daily", *IDENTITY)
        self.seat["ActiveSession"] = OTHER
        with self.assertRaisesRegex(RuntimeError, "seat0"):
            watch.main("check-daily", *IDENTITY)

    def test_locked_arrow_only_after_matching_kde_and_logind_lock(self):
        pointer = self.enterContext(patch.object(watch, "theme_pointer", return_value={"theme": "Breeze"}))
        for hint, kde in ((False, False), (False, True), (True, False)):
            self.session["LockedHint"] = hint
            self.saver.GetActive.return_value = kde
            with self.assertRaises(RuntimeError):
                watch.main("lock-pointer-daily", *IDENTITY)
        pointer.assert_not_called()
        self.session["LockedHint"] = True
        self.saver.GetActive.return_value = True
        watch.main("lock-pointer-daily", *IDENTITY)
        pointer.assert_called_once()
        self.assertIn("Breeze", self.out.getvalue())
        self.manager.Inhibit.assert_not_called()

    def test_starting_locked_needs_no_fake_transition_and_unlocks_normally(self):
        self.session["LockedHint"] = True
        self.saver.GetActive.return_value = True

        def events():
            self.tick.call_args.args[1]()
            self.screen(False)
            for _ in range(4):
                self.desktop.send("/ScreenSaver", "org.kde.screensaver", "AboutToLock")
                self.update(LockedHint=True)
                self.screen(True)
                self.screen(False)
            self.login.send(ROOT, watch.MANAGER, "SessionRemoved", *ACTIVE)

        self.loop.run.side_effect = events
        watch.main("watch-daily", *IDENTITY, "locked")
        expected = ["ready", "alive", "unlocked"] + 4 * ["locking", "locked", "unlocked"] + ["logout"]
        self.assertEqual(self.out.getvalue().splitlines(), expected)
        self.close.assert_called_once_with(37)
        self.poll.poll.assert_not_called()

    def test_inactive_session_immediately_ends_capture(self):
        self.loop.run.side_effect = lambda: self.update(Active=False, LockedHint=True)
        watch.main("watch-daily", *IDENTITY)
        self.assertEqual(self.out.getvalue().splitlines(), ["ready", "inactive"])

    def test_service_loss_ends_capture(self):
        self.loop.run.side_effect = lambda: self.desktop.disconnect(self.desktop)
        watch.main("watch-daily", *IDENTITY)
        self.assertEqual(self.out.getvalue().splitlines(), ["ready", "service-lost"])

    def test_shutdown_ends_capture(self):
        self.loop.run.side_effect = lambda: self.login.send(ROOT, watch.MANAGER, "PrepareForShutdown", True)
        watch.main("watch-daily", *IDENTITY)
        self.assertEqual(self.out.getvalue().splitlines(), ["ready", "shutdown"])

    def test_greeter_checks_sddm_identity_and_no_kde_dependency(self):
        self.greeter()
        watch.main("check-greeter", *IDENTITY)
        self.manager.Inhibit.assert_not_called()
        for mismatch in (dict(Name="root"), dict(Class="user"), dict(Service="other"),
                         dict(User=(1000, "/user")), dict(LockedHint=True), dict(Display=":1")):
            with self.subTest(mismatch=mismatch), patch.dict(self.session, mismatch), self.assertRaises(RuntimeError):
                watch.main("check-greeter", *IDENTITY)
        self.desktop_bus.assert_not_called()

    def test_new_session_on_same_seat_stops_greeter_before_x11_handover(self):
        self.greeter()
        session = self.login.objects[OTHER[1]] = Mock()
        session.Get.return_value = self.session["Seat"]
        self.loop.run.side_effect = lambda: self.login.send(ROOT, watch.MANAGER, "SessionNew", *OTHER)
        watch.main("watch-greeter", *IDENTITY)
        session.Get.assert_called_once_with(watch.SESSION, "Seat", timeout=1)
        self.assertEqual(self.out.getvalue().splitlines(), ["ready", "inactive"])
        self.desktop_bus.assert_not_called()

    def test_greeter_ignores_unseated_logins_and_other_seats(self):
        self.greeter()
        session = self.login.objects[OTHER[1]] = Mock()
        session.Get.side_effect = [("", "/"), ("seat1", ROOT + "/seat/seat1")]

        def events():
            self.login.send(ROOT, watch.MANAGER, "SessionNew", *ACTIVE)
            for _ in range(2):
                self.login.send(ROOT, watch.MANAGER, "SessionNew", *OTHER)
            self.loop.quit.assert_not_called()
            self.login.send(ROOT, watch.MANAGER, "SessionRemoved", *ACTIVE)

        self.loop.run.side_effect = events
        watch.main("watch-greeter", *IDENTITY)
        self.assertEqual(session.Get.call_count, 2)
        self.assertEqual(self.out.getvalue().splitlines(), ["ready", "logout"])

    def test_greeter_stops_if_new_session_cannot_be_checked(self):
        import dbus
        self.greeter()
        self.login.objects[OTHER[1]] = Mock()
        self.login.objects[OTHER[1]].Get.side_effect = dbus.DBusException("session vanished")
        self.loop.run.side_effect = lambda: self.login.send(ROOT, watch.MANAGER, "SessionNew", *OTHER)
        watch.main("watch-greeter", *IDENTITY)
        self.assertEqual(self.out.getvalue().splitlines(), ["ready", "service-lost"])

    def test_greeter_checks_for_a_login_that_predates_the_subscription(self):
        self.greeter()
        self.seat["Sessions"].append(OTHER)
        session = self.login.objects[OTHER[1]] = Mock()
        session.Get.return_value = self.session["TimestampMonotonic"] + 1
        with self.assertRaisesRegex(RuntimeError, "new seat0 login"):
            watch.main("watch-greeter", *IDENTITY)
        session.Get.assert_called_once_with(watch.SESSION, "TimestampMonotonic", timeout=1)
        self.assertFalse(self.out.getvalue())
        self.manager.Inhibit.assert_not_called()

    def test_login_during_greeter_startup_prevents_readiness(self):
        self.greeter()
        self.login.objects[OTHER[1]] = Mock()
        self.login.objects[OTHER[1]].Get.return_value = self.session["Seat"]

        def after_seat_snapshot(*args, **kwargs):
            self.login.send(ROOT, watch.MANAGER, "SessionNew", *OTHER)
            return self.manager.GetAll.return_value

        self.manager.GetAll.side_effect = after_seat_snapshot
        watch.main("watch-greeter", *IDENTITY)
        self.loop.run.assert_not_called()
        self.assertEqual(self.out.getvalue().splitlines(), ["inactive"])
        self.close.assert_called_once_with(37)

    def test_greeter_allows_an_older_seat_session(self):
        self.greeter()
        self.seat["Sessions"].append(OTHER)
        self.login.objects[OTHER[1]] = Mock()
        self.login.objects[OTHER[1]].Get.return_value = self.session["TimestampMonotonic"] - 1
        watch.main("check-greeter", *IDENTITY)
        self.desktop_bus.assert_not_called()

    def test_new_logins_do_not_interrupt_the_kde_watcher(self):
        def events():
            self.login.send(ROOT, watch.MANAGER, "SessionNew", *OTHER)
            self.loop.quit.assert_not_called()
            self.login.send(ROOT, watch.MANAGER, "SessionRemoved", *ACTIVE)

        self.loop.run.side_effect = events
        watch.main("watch-daily", *IDENTITY, "unlocked")
        self.assertEqual(self.out.getvalue().splitlines(), ["ready", "logout"])

    def test_greeter_stops_on_explicit_seat_session_list_change(self):
        self.greeter()
        self.loop.run.side_effect = lambda: self.login.send(
            watch.SEAT_PATH, PROPS, "PropertiesChanged", watch.SEAT, dict(Sessions=[ACTIVE, OTHER]), [])
        watch.main("watch-greeter", *IDENTITY)
        self.assertEqual(self.out.getvalue().splitlines(), ["ready", "inactive"])
        self.desktop_bus.assert_not_called()

    def test_greeter_stops_if_seat_switches_or_is_invalidated(self):
        for values, invalidated in ((dict(ActiveSession=OTHER), []), ({}, ["ActiveSession"]), ({}, ["Sessions"])):
            stop = Mock()
            watch.seat_changed(watch.SEAT, values, invalidated, ACTIVE, stop, {ACTIVE})
            stop.assert_called_once_with("inactive")

    def test_delay_held_until_input_closed_or_timeout_after_suspend_notice(self):
        self.greeter()
        self.loop.run.side_effect = lambda: self.login.send(ROOT, watch.MANAGER, "PrepareForSleep", True)

        def wait(timeout):
            self.assertEqual(timeout, 3000)
            self.assertEqual(self.out.getvalue().splitlines(), ["ready", "suspend"])
            self.close.assert_not_called()
            return []

        self.poll.poll.side_effect = wait
        watch.main("watch-greeter", *IDENTITY)
        self.manager.Inhibit.assert_called_once()
        self.poll.poll.assert_called_once()
        self.close.assert_called_once_with(37)

    def test_delay_denied_still_ends_capture_on_suspend(self):
        import dbus
        self.manager.Inhibit.side_effect = dbus.DBusException("denied", name="org.freedesktop.DBus.Error.AccessDenied")
        self.loop.run.side_effect = lambda: self.login.send(ROOT, watch.MANAGER, "PrepareForSleep", True)
        watch.main("watch-daily", *IDENTITY, "unlocked")
        self.assertEqual(self.out.getvalue().splitlines(), ["ready", "suspend"])
        self.assertIn("AccessDenied", self.err.getvalue())
        self.poll.poll.assert_not_called()
        self.close.assert_not_called()


if __name__ == "__main__":
    unittest.main()
