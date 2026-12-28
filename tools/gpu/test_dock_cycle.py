# SPDX-License-Identifier: GPL-2.0-or-later
"""Exercise both Vino lifetimes without opening USB, X11 or the system bus."""
import importlib.util
import json
from pathlib import Path
import subprocess
from unittest.mock import Mock, patch

import test_display_state as fixtures

spec = importlib.util.spec_from_file_location("cycle", Path(__file__).with_name("dock-cycle.py"))
cycle = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cycle)
trial = fixtures.trial
display = trial.display
RETURNED = dict(fixtures.IDENTITY, instance=15)
FREE = {"0": None, "1": None, **fixtures.AUDIO}


def events(start=1, end=30, error=None):
    return [*(dict(event="frame", head=i, captured=True, changed_strips=2040, presentations=1)
              for i in (0, 1) * 3),
            dict(event="dual_ready", monotonic_ns=start),
            dict(event="outputs_blanked", active_before_stop=[True, True]),
            *(dict(event="gpu_totals", head=i, validation_errors=0) for i in (0, 1)),
            dict(event="exit", monotonic_ns=end, ok=not error, error=error)]


class DockCycleTests(fixtures.Cases):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(cycle, "trial", trial))
        self.enterContext(patch.object(cycle, "display", display))
        self.state.update(dual=True, dock_cycle=True, gpu_check_args=["staged", "--validation"])
        cards = [dict(card=i, connector=f"card{i}-DVI-I-1", inode=100+i, driver="evdi",
                      edid=o["edid"], status="connected") for i, o in enumerate(self.state["monitors"], 2)]
        self.state.update(selected=cards[0], dual_cards=cards)
        trial.save_snapshot(self.path, self.state)
        self.mock("cards", [dict(c, status="disconnected", edid="") for c in cards], display)
        self.port = self.state["dock"]
        self.devices = self.mock("docks", {self.port: RETURNED}, display)
        self.bindings = self.mock("interface_bindings", FREE, display)
        self.mock("login_session", fixtures.SESSION)
        self.mock("compositor_active", True)
        self.mock("outputs", [dict(fixtures.PANEL, x=0, y=0)])
        self.mock("session_command")
        self.mock("service", dict(ActiveState="inactive", LoadState="masked", MainPID="0"))
        self.mock("owns_mask", True)
        self.notify = self.mock("notify")
        self.mock("monotonic_ns", module=trial.time, side_effect=lambda: int(self.clock * 1e9))
        self.clock = 1
        self.watch = Mock()
        self.controller = cycle.DockCycle(self.path, self.state, self.watch)
        self.log = self.controller.log

    def write(self, lines):
        self.log.write_text("".join(json.dumps(line) + "\n" for line in lines))

    def test_undock_restarts_only_after_release_and_stable_return(self):
        progress = trial.TrialProgress(self.path, self.state)
        self.devices.side_effect = [display.InventoryChanged(), {}, {self.port: RETURNED}, {}] + [
            {self.port: RETURNED}] * 4
        self.controller.port.mkdir(parents=True)
        self.mock("verify_dual_layout")
        ready = b"READY=1\nWATCHDOG=1"
        process = Mock(returncode=None)
        process.poll.side_effect = lambda: process.returncode
        channel = Mock()
        channel.__enter__ = Mock(return_value=channel)
        channel.__exit__ = Mock()
        self.mock("socket", channel, cycle.socket)
        channel.bind.side_effect = lambda path: Path(path).touch()
        started = []
        ready_times = []

        def start(args, **opts):
            self.assertEqual(args, self.state["gpu_check_args"])
            selection = json.loads((self.path / "selection.json").read_text())
            self.assertEqual(selection["instance"], 15 if started else 5)
            self.assertEqual(selection["monitors"], [c["edid"] for c in self.state["dual_cards"]])
            self.assertFalse(self.log.exists())
            started.append(opts["env"]["NOTIFY_SOCKET"])
            ready_times.append(int((self.clock + 1) * 1e9))
            process.returncode = None
            channel.recv.side_effect = [ready] + [b"WATCHDOG=1"] * 24
            return process

        def poll(*_):
            self.advance(1)
            if len(started) == 1 and self.clock >= 3:
                self.controller.port.rmdir()
            return [channel], [], []

        def stopped():
            process.returncode = 1 if len(started) == 1 else 0
            error = "receive control reply: device disconnected (NoDevice)" if process.returncode else None
            self.write(events(ready_times[-1], int(self.clock * 1e9), error))

        def sleep(seconds):
            self.advance(seconds)
            if self.devices.call_count == 4:
                self.controller.port.mkdir(exist_ok=True)

        process.terminate.side_effect = stopped
        self.mock("Popen", module=cycle.subprocess, side_effect=start)
        self.mock("select", module=cycle.select, side_effect=poll)
        trial.time.sleep.side_effect = sleep
        self.controller.run()
        self.assertEqual(len(set(started)), 2)
        self.assertEqual(process.terminate.call_count, 2)
        self.assertTrue((self.path / "before-undock.jsonl").exists())
        self.assertEqual(json.loads((self.path / "original.json").read_text())["identity"], fixtures.IDENTITY)
        self.assertEqual(json.loads((self.path / "state.json").read_text())["identity"], RETURNED)
        self.assertGreater(self.controller.report["restart_ms"], 0)
        self.assertGreater(self.watch.call_count, 20)
        self.assertEqual(sum("READY=1" in c.args[0] for c in self.notify.call_args_list), 1)
        with patch("builtins.print") as printer:
            progress.poll()
            progress.poll()
        self.assertEqual(printer.call_count, 5)
        self.assertIn("Unplug", printer.call_args_list[0].args[0])
        self.assertIn("Reconnect", printer.call_args_list[1].args[0])
        self.assertIn("Vino is back", printer.call_args_list[3].args[0])

    def test_wrong_dock_port_multiple_devices_and_stale_address_do_not_rearm(self):
        for devices in ({self.port: fixtures.IDENTITY}, {self.port: dict(RETURNED, serial="other")},
                        {"other": RETURNED}, {self.port: RETURNED, "other": fixtures.IDENTITY},
                        {self.port: dict(RETURNED, product="1234")}):
            self.devices.return_value = devices
            with self.subTest(devices=devices), self.assertRaises(RuntimeError):
                self.controller.reattach()
            self.assertEqual(json.loads((self.path / "selection.json").read_text())["instance"], 5)
        trial.session_command.assert_not_called()

    def test_timeout_if_absent_unidentified_busy_or_missing_peripheral(self):
        for devices, bindings in (({}, FREE), ({self.port: dict(RETURNED, serial=None)}, FREE),
                                  ({self.port: RETURNED}, fixtures.OFFICIAL), ({self.port: RETURNED}, {"0": None})):
            self.devices.return_value, self.bindings.return_value = devices, bindings
            start = self.clock
            with self.subTest(devices=devices, bindings=bindings), self.assertRaisesRegex(RuntimeError, "30 seconds"):
                self.controller.reattach()
            self.assertLess(self.clock - start, 31)
        trial.session_command.assert_not_called()

    def test_replaced_card_changed_session_or_lost_mask_cannot_rearm(self):
        for target, key, value in ((display, "cards", []), (trial, "login_session", None),
                                   (trial, "owns_mask", False), (trial, "compositor_active", False),
                                   (trial, "service", dict(ActiveState="active", LoadState="loaded"))):
            with self.subTest(key=key), patch.object(target, key, return_value=value), self.assertRaises(RuntimeError):
                self.state["identity"] = fixtures.IDENTITY
                self.controller.reattach()
            self.assertEqual(json.loads((self.path / "selection.json").read_text())["instance"], 5)

    def test_missing_panel_or_phantom_outputs_do_not_get_a_reconnect_prompt(self):
        for outputs in ([], [dict(fixtures.PANEL, x=0, y=0), fixtures.DELL]):
            trial.outputs.return_value = outputs
            with self.subTest(outputs=outputs), self.assertRaises(RuntimeError):
                self.controller.panel_only()
        self.assertNotIn("panel_ns", self.controller.report)

    def test_old_geometry_settles_and_both_evdi_cards_release_before_reconnect(self):
        released = display.cards.return_value
        display.cards.side_effect = [self.state["dual_cards"], released, released, released]
        panel = trial.outputs.return_value
        trial.outputs.side_effect = [fixtures.ORIGINAL, panel, panel, panel]
        self.controller.panel_only()
        self.assertIn("panel_ns", self.controller.report)
        self.assertEqual(display.cards.call_count, 4)
        self.assertEqual(trial.outputs.call_count, 4)
        self.command.assert_not_called()

    def test_replug_before_panel_check_is_rejected(self):
        self.controller.port.mkdir(parents=True)
        with self.assertRaisesRegex(RuntimeError, "returned before"):
            self.controller.panel_only()
        self.assertNotIn("panel_ns", self.controller.report)

    def test_worker_exit_does_not_count_as_undock_without_physical_loss(self):
        process = Mock()
        process.poll.side_effect = [None, 1, 1, 1, 1, 1]
        self.controller.port.mkdir(parents=True)
        channel = Mock()
        channel.recv.return_value = b"READY=1\nWATCHDOG=1"
        self.write(events(error="device disconnected (NoDevice)"))

        def poll(*_):
            self.advance(1)
            return [channel], [], []

        self.mock("select", module=cycle.select, side_effect=poll)
        with self.assertRaisesRegex(RuntimeError, "NoDevice"):
            self.controller.monitor(process, channel, False)
        self.assertNotIn("absent_ns", self.controller.report)

    def test_no_unplug_second_unplug_and_stalled_worker_have_bounded_failure(self):
        process = Mock()
        process.poll.return_value = None
        channel = Mock()
        self.controller.port.mkdir(parents=True)
        ready = b"READY=1\nWATCHDOG=1"

        def poll(*_):
            self.advance(1)
            return [channel], [], []

        self.mock("select", module=cycle.select, side_effect=poll)
        for packets, message in (([ready] + [b"WATCHDOG=1"] * 31, "no dock removal"),
                                 ([ready] + [b""] * 6, "stalled"), ([b""] * 26, "did not bring up")):
            channel.recv.side_effect = packets
            with self.subTest(message=message), self.assertRaisesRegex(RuntimeError, message):
                self.controller.monitor(process, channel, False)
        self.controller.port.rmdir()
        with self.assertRaisesRegex(RuntimeError, "unexpected dock removal"):
            self.controller.monitor(process, channel, True)

    def test_only_an_observed_unplug_explains_a_transport_error(self):
        self.write(events(error="submit head 1 video: device disconnected (NoDevice)"))
        result = cycle.worker_result(self.log, 1, unplugged=True)
        self.assertEqual(result["initial_presentations"], [3, 3])
        with self.assertRaisesRegex(RuntimeError, "worker failed"):
            cycle.worker_result(self.log, 1, unplugged=False)
        for code, error in ((1, "GPU failed"), (-9, "USB error: interrupted")):
            self.write(events(error=error))
            with self.assertRaisesRegex(RuntimeError, "worker failed"):
                cycle.worker_result(self.log, code, unplugged=True)

    def test_both_workers_need_fresh_buffers_and_clean_validation(self):
        for change in (dict(captured=False), dict(changed_strips=0), dict(presentations=0),
                       dict(event="session_end"), dict(event="output", state="removed")):
            lines = events()
            lines[0].update(change)
            self.write(lines)
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                cycle.worker_result(self.log, 0, unplugged=False)
        for index, change in ((7, {"active_before_stop": [True, False]}), (8, {"validation_errors": 1})):
            lines = events()
            lines[index].update(change)
            self.write(lines)
            with self.assertRaises(RuntimeError):
                cycle.worker_result(self.log, 0, unplugged=False)

    def test_hung_worker_is_killed_without_starting_another(self):
        process = Mock()
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired("worker", 3), -9]
        with self.assertRaisesRegex(RuntimeError, "release"):
            cycle.stop_worker(process)
        process.kill.assert_called_once_with()
