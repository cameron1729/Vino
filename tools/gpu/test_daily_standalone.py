# SPDX-License-Identifier: GPL-2.0-or-later
"""Exercise Vino startup, session changes and fallback on simulated devices."""
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_daily_layout as layouts
import test_display_state as fixtures


spec = importlib.util.spec_from_file_location("standalone", Path(__file__).with_name("daily_standalone.py"))
standalone = importlib.util.module_from_spec(spec)
spec.loader.exec_module(standalone)
trial = fixtures.trial
display = fixtures.display
IDLE = dict(ActiveState="inactive", LoadState="loaded", MainPID="0")
INTERFACES = {"0": None, "1": None, **fixtures.AUDIO, "3": "snd-usb-audio",
              "4": "snd-usb-audio", "6": "cdc_ncm"}


class StandaloneTests(fixtures.Cases):
    def setUp(self):
        super().setUp()
        self.runtime = self.path / "run"
        self.runtime.mkdir()
        self.data = self.path / "data"
        self.data.mkdir()
        self.marker = self.runtime / "fallback"
        self.enterContext(patch.multiple(trial, PM_IN=self.path / "sleep-in", PM_OUT=self.path / "sleep-out",
                                         SLEEP_OWNER=os.getuid(), SLEEP_HOOK=self.path / "sleep-hook"))
        self.service = self.mock("service", IDLE.copy())
        self.seat = dict(session=fixtures.SESSION.copy(), uid=1001, greeter=False, initially_locked=False)
        self.session = self.mock("login_session", fixtures.SESSION.copy())
        self.session_command = self.mock("session_command")
        self.compositor = self.mock("compositor_active", True)
        self.power = self.mock("display_power", "On")
        self.dock = self.state["dock"]
        self.inventory = self.mock("docks", {self.dock: fixtures.IDENTITY.copy()}, display)
        self.bindings = self.mock("interface_bindings", INTERFACES.copy(), display)
        self.auto = Mock()
        self.auto._idle.return_value = True
        self.login = Mock()
        self.login.discover.return_value = self.seat
        self.config = dict(uid=1001, serial=fixtures.IDENTITY["serial"])
        self.mock("outputs", [dict(fixtures.PANEL, x=0, y=0)])
        self.cards = self.mock("cards", [layouts.card(1, fixtures.PANEL), layouts.card(0), layouts.card(2)], display)
        trial.EVDI_VERSION_PATH.write_text("private")
        self.shared = self.mock("evdi_shared_configuration", dict(srcversion="private"))
        self.profile = layouts.layout.profile(dict(self.state, gpu_uuid=layouts.UUID, dual_cards=[
            dict(card=0, edid=fixtures.DELL["edid"]), dict(card=2, edid=fixtures.BENQ["edid"])]))

    def candidate(self):
        return standalone.candidate(trial, self.auto, self.login, self.config)

    def snapshot(self):
        return standalone.snapshot(trial, layouts.layout, self.candidate(), self.profile, "private")

    def test_greeter_cold_start_checks_free_cards_without_kwin_or_vendor(self):
        self.seat.update(greeter=True, uid=126)
        state = self.snapshot()
        self.login.discover.assert_called_once_with(trial, self.auto, 1001)
        self.assertEqual(state["uid"], 126)
        self.assertFalse(state["lock_cycle"] or state["compositor_was_active"])
        self.assertTrue(state["dual"] and state["daily"] and state["shared_capture"])
        self.assertEqual(state["duration"], 0)
        self.assertEqual([c["edid"] for c in state["dual_cards"]], [fixtures.DELL["edid"], fixtures.BENQ["edid"]])
        self.assertEqual(state["bindings"], {k: v for k, v in INTERFACES.items() if int(k) >= 2})
        self.assertFalse(state["takeover"])
        standalone.prepare(trial, self.path, state)
        saved = json.loads((self.path / "state.json").read_text())
        self.assertTrue(saved["takeover"] and saved["released"])
        self.assertEqual(self.session_command.call_count, 2)
        for invocation in self.session_command.call_args_list:
            self.assertEqual(invocation.args[1][3:], ["check-greeter", "2", "10", "22"])
        self.compositor.assert_not_called()
        self.power.assert_not_called()
        self.command.assert_not_called()

    def test_kde_requires_matching_lock_state_on_every_check(self):
        self.assertEqual(standalone.guard({}), "check")
        for locked in (False, True):
            self.seat["initially_locked"] = locked
            self.seat["session"] = dict(fixtures.SESSION, LockedHint="yes" if locked else "no")
            self.session.return_value = self.seat["session"]
            state = self.snapshot()
            self.assertTrue(state["lock_cycle"])
            self.assertEqual(self.session_command.call_args.args[1][3:],
                             ["check-daily", "2", "10", "22", "locked" if locked else "unlocked"])
            self.session.return_value = dict(fixtures.SESSION, LockedHint="no" if locked else "yes")
            with self.assertRaises(RuntimeError):
                standalone.prepare(trial, self.path, state)
            self.assertFalse(state["takeover"])
        self.command.assert_not_called()

    def test_busy_hardware_or_other_dock_never_opens_a_session(self):
        self.auto._idle.return_value = False
        self.assertIsNone(self.candidate())
        self.auto._idle.return_value = True
        for changes in (dict(ActiveState="active"), dict(ActiveState="deactivating"),
                        dict(MainPID="1234"), dict(LoadState="masked")):
            self.service.return_value = IDLE | changes
            self.assertIsNone(self.candidate())
        self.service.return_value = IDLE
        trial.MASK.symlink_to(self.path / "foreign")
        self.assertIsNone(self.candidate())
        trial.MASK.unlink()
        for inventory in ({}, {self.dock: fixtures.IDENTITY, "4-1": fixtures.IDENTITY},
                          {self.dock: dict(fixtures.IDENTITY, serial="another")}):
            self.inventory.return_value = inventory
            self.assertIsNone(self.candidate())
        self.login.discover.assert_not_called()

    def test_wait_for_login_compositor_and_screen_power(self):
        self.login.discover.return_value = None
        self.assertIsNone(self.candidate())
        self.login.discover.return_value = self.seat
        self.compositor.return_value = False
        self.assertIsNone(self.candidate())
        self.compositor.return_value = True
        self.power.return_value = "Off"
        self.assertIsNone(self.candidate())
        self.cards.assert_not_called()
        self.command.assert_not_called()

    def test_invalid_usb_interfaces_or_wrong_module_never_select_cards(self):
        for index in range(7):
            self.bindings.return_value = INTERFACES.copy()
            del self.bindings.return_value[str(index)]
            with self.assertRaises(RuntimeError):
                self.snapshot()
        for index in ("0", "1"):
            self.bindings.return_value = INTERFACES | {index: "usbfs"}
            with self.assertRaises(RuntimeError):
                self.snapshot()
        self.bindings.return_value = INTERFACES
        self.shared.return_value = dict(srcversion="stale")
        with self.assertRaises(RuntimeError):
            self.snapshot()
        self.cards.assert_not_called()

    def test_hardware_and_login_rechecked_under_reservation(self):
        state = self.snapshot()
        for mock, changed in (
                (self.session, dict(fixtures.SESSION, Leader="99")),
                (self.service, dict(IDLE, MainPID="42")),
                (self.inventory, {self.dock: dict(fixtures.IDENTITY, instance=8)}),
                (self.bindings, INTERFACES | {"5": "different"}),
                (self.bindings, INTERFACES | {"0": "usbfs"}),
                (self.shared, dict(srcversion="other")),
                (self.cards, [dict(c, inode=999) for c in self.cards.return_value])):
            with self.subTest(changed=changed):
                previous = mock.return_value
                mock.return_value = changed
                with self.assertRaises(RuntimeError):
                    standalone.prepare(trial, self.path, state)
                mock.return_value = previous
                self.assertFalse(state["takeover"])
        self.assertFalse((self.path / "state.json").exists())
        self.command.assert_not_called()

    def test_unsafe_sleep_endpoints_block_takeover_and_fallback(self):
        state = self.snapshot()
        trial.PM_IN.write_bytes(b"R\n")
        trial.PM_OUT.symlink_to(self.path / "foreign")
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                standalone.prepare(trial, self.path, state)
            with self.assertRaises(RuntimeError):
                self.restore()
            self.assertTrue(trial.PM_IN.exists())
            self.assertFalse(self.marker.exists() or state["takeover"])
            trial.PM_OUT.unlink(missing_ok=True)
            trial.PM_IN.write_bytes(b"?\n")
        self.command.assert_not_called()

    def test_detect_seat_and_device_transitions_without_reading_worker_logs(self):
        for current in (None, dict(Active="no"), dict(Id="3"), dict(Leader="999"), dict(TimestampMonotonic="99")):
            self.session.return_value = None if current is None else fixtures.SESSION | current
            self.assertTrue(standalone.transitioning(trial, self.state))
        self.session.return_value = fixtures.SESSION
        for inventory in ({}, {self.dock: dict(fixtures.IDENTITY, instance=88)}):
            self.inventory.return_value = inventory
            self.assertTrue(standalone.transitioning(trial, self.state))
        self.command.assert_not_called()

    def test_sleep_and_shutdown_are_transitions_but_an_unconfirmed_error_is_not(self):
        self.command.side_effect = None
        for flags, expected in (("b true\nb false\n", True), ("b false\nb true\n", True),
                                ("b false\nb false\n", False), ("", False)):
            self.command.return_value = SimpleNamespace(stdout=flags)
            self.assertEqual(standalone.transitioning(trial, self.state), expected)
            self.assertEqual(self.command.call_args.args[0][0], "/usr/bin/busctl")
        self.command.side_effect = subprocess.TimeoutExpired("busctl", 2)
        self.assertFalse(standalone.transitioning(trial, self.state))

    def test_park_after_logout_releases_devices_without_starting_another_driver(self):
        state = self.snapshot()
        standalone.prepare(trial, self.path, state)
        standalone.park(trial, self.path, state, "success")
        result = json.loads((self.path / "recovery.json").read_text())
        self.assertTrue(result["parked"])
        self.assertFalse(result["restored"])
        self.assertEqual(result["official"], "standby")
        self.assertTrue((self.path / "complete").exists())
        self.assertFalse(self.marker.exists())
        self.command.assert_not_called()

    def test_park_requires_release_before_removing_an_owned_mask(self):
        trial.save(self.path / "state.json", dict(takeover=True, mask_added=True))
        self.bindings.return_value = fixtures.OFFICIAL
        unmask = self.mock("unmask_service")
        with self.assertRaises(RuntimeError):
            standalone.park(trial, self.path, self.state, "success")
        unmask.assert_not_called()
        self.assertFalse((self.path / "complete").exists())
        self.inventory.return_value = {}
        standalone.park(trial, self.path, self.state, "success")
        unmask.assert_called_once()
        self.command.assert_not_called()

    def restore(self):
        standalone.restore_idle(trial, self.runtime, self.data, reason="test failure")

    def test_idle_recovery_leaves_pending_active_absent_and_foreign_services_alone(self):
        pending = self.runtime / "current.json"
        pending.touch()
        with self.assertRaises(RuntimeError):
            self.restore()
        pending.unlink()
        self.service.return_value = dict(IDLE, ActiveState="active")
        self.restore()
        self.service.return_value = IDLE
        trial.MASK.touch()
        with self.assertRaises(RuntimeError):
            self.restore()
        self.inventory.return_value = {}
        self.restore()
        self.assertFalse(self.marker.exists())
        self.command.assert_not_called()

    def test_idle_recovery_releases_vendor_gate_before_exactly_one_start(self):
        trial.PM_IN.write_bytes(b"R\n")
        trial.PM_IN.chmod(0o600)

        def start(arguments, **kwargs):
            self.assertEqual(arguments, ["/usr/bin/systemctl", "start", trial.SERVICE])
            self.assertFalse(trial.PM_IN.exists())
            self.assertEqual(json.loads(self.marker.read_text())["reason"], "test failure")
            self.assertEqual(stat.S_IMODE(self.marker.stat().st_mode), 0o600)
            self.service.return_value = dict(IDLE, ActiveState="active", MainPID="42")

        self.command.side_effect = start
        self.restore()
        self.restore()
        self.command.assert_called_once()

    def test_cold_failure_before_prepare_still_checks_release_and_starts_fallback(self):
        state = self.snapshot()
        self.assertFalse(state["takeover"])
        self.service.return_value = IDLE | dict(ActiveState="failed")
        state["sleep_pipes"] = True
        trial.PM_IN.write_bytes(b"S\n")
        trial.PM_IN.chmod(0o600)
        outcome = {"errors": [], "missing": []}
        order = []
        release = self.mock("check_release", True)
        release.side_effect = lambda _: order.append("release") or True
        restore = self.mock("restore_screens")
        restore.side_effect = lambda s, *a, **kw: order.append((s["takeover"], kw["may_start"]))
        self.mock("require_official", {})
        self.mock("official_interfaces", fixtures.OFFICIAL)
        self.mock("require_sleep_pipes")
        trial.recover_devices(self.path, state, outcome, release_reservation=lambda: order.append("fallback"))
        self.assertEqual(order, ["release", "fallback", (True, True)])
        self.assertTrue(outcome["sleep_message_saved"])
        self.assertFalse(trial.PM_IN.exists())

    def test_powered_off_monitors_do_not_start_the_login_failure_timer(self):
        self.power.return_value = "Off"
        self.compositor.return_value = False
        self.assertIsNone(standalone.candidate(trial, self.auto, self.login, self.config, report_failure=True))
        self.power.return_value = "On"
        with self.assertRaises(standalone.SeatUnavailable):
            standalone.candidate(trial, self.auto, self.login, self.config, report_failure=True)

    def test_failed_idle_recovery_leaves_fallback_available(self):
        self.command.side_effect = RuntimeError("start failed")
        with self.assertRaisesRegex(RuntimeError, "start failed"):
            self.restore()
        self.assertTrue(self.marker.is_file())
