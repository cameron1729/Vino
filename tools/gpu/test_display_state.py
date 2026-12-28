# SPDX-License-Identifier: GPL-2.0-or-later
"""Fake sysfs and time-controlled handover tests. No system services or real displays."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location("trial", Path(__file__).with_name("live-trial.py"))
trial = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trial)
display = trial.display


def edid(code):
    data = bytearray(128)
    data[0:8] = b"\0" + b"\xff" * 6 + b"\0"
    data[8:10] = code.to_bytes(2, "big")
    data[127] = -sum(data) % 256
    return data.hex()


def output(name, code, x, y=0, primary=False):
    return dict(name=name, connected=True, edid=edid(code), x=x, y=y, primary=primary,
                mode="1920x1200" if name == "eDP" else "1920x1080", rate="60.00")


PANEL = output("eDP", 1, 960, 1080, True)
DELL = output("DVI-right", 0x10ac, 1920)
BENQ = output("DVI-left", 2, 0)
HDMI = output("HDMI", 3, 3840)
ORIGINAL = [PANEL, DELL, BENQ]
SESSION = dict(Id="2", Leader="10", TimestampMonotonic="22", Active="yes", LockedHint="no")
IDENTITY = dict(product="4307", instance=5, serial="abcd")
AUDIO = {"2": "snd-usb-audio", "5": "cdc_ncm"}
OFFICIAL = {**AUDIO, "0": "usbfs", "1": "usbfs"}


def config():
    return dict(panel=PANEL, outputs=ORIGINAL, monitors=[BENQ, DELL], managed=ORIGINAL, session=SESSION,
                selected=dict(card=2, connector="card2-DVI-I-1", inode=123),
                identity=IDENTITY, dock="3-1.4", bindings=AUDIO, evdi_version="stock", uid=os.getuid(),
                gid=os.getgid(), mask_added=False, takeover=True, compositor_restore_pending=False,
                evdi_copy_restore_pending=False, compositor_was_active=True, suspend_compositor=False)


class Cases(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = config()
        self.enterContext(patch.object(trial, "MASK", self.path / "service"))
        self.enterContext(patch.object(trial, "EVDI_VERSION_PATH", self.path / "version"))
        trial.EVDI_VERSION_PATH.write_text("stock")
        self.command = self.enterContext(patch.object(trial, "command", side_effect=AssertionError("real command")))
        self.enterContext(patch.object(trial.os, "chown"))
        self.enterContext(patch.object(display, "DRM", self.path / "drm"))
        self.enterContext(patch.object(display, "USB", self.path / "usb"))
        self.clock = 0.0
        self.enterContext(patch.object(trial.time, "monotonic", side_effect=lambda: self.clock))
        self.enterContext(patch.object(trial.time, "sleep", side_effect=self.advance))

    def advance(self, seconds):
        self.clock += seconds

    def mock(self, name, result=None, module=trial, **kwargs):
        return self.enterContext(patch.object(module, name, return_value=result, **kwargs))


class DiscoveryTests(Cases):
    def card(self, number, driver, screen=None):
        card = display.DRM / f"card{number}"
        (card / "device").mkdir(parents=True)
        target = self.path / driver
        target.mkdir(exist_ok=True)
        (card / "device/driver").symlink_to(target)
        connector = display.DRM / f"card{number}-DVI-I-1"
        connector.mkdir()
        (connector / "status").write_text("connected" if screen else "disconnected")
        if screen:
            (connector / "edid").write_bytes(bytes.fromhex(screen["edid"]))

    def dock(self, port, product="4307"):
        dock = display.USB / port
        dock.mkdir(parents=True)
        for name, data in (("idVendor", "17e9"), ("idProduct", product), ("devnum", "5"), ("serial", "value")):
            (dock / name).write_text(data)
        for interface in range(7):
            folder = display.USB / f"{port}:1.{interface}"
            folder.mkdir()
            (folder / "bInterfaceNumber").write_text(f"{interface:02x}")
            name = "usbfs" if interface < 2 else "snd-usb-audio" if interface < 5 else "cdc_ncm"
            driver = self.path / name
            driver.mkdir(exist_ok=True)
            (folder / "driver").symlink_to(driver)

    def test_empty_usb_serial_cannot_identify_the_dock(self):
        self.dock("5-3.2")
        (display.USB / "5-3.2/serial").write_text("\n")
        self.assertIsNone(display.docks()["5-3.2"]["serial"])

    def test_changed_port_and_indices_with_spare_and_override(self):
        self.dock("5-3.2")
        self.card(1, "amdgpu", PANEL)
        self.card(2, "evdi", BENQ)
        self.card(6, "evdi", DELL)
        self.card(3, "evdi")
        self.mock("login_session", SESSION)
        self.mock("require_official", {})
        self.mock("outputs", ORIGINAL)
        self.mock("compositor_active", True)
        state = trial.discover(self.state)
        self.assertEqual(state["dock"], "5-3.2")
        self.assertEqual(state["selected"]["card"], 2)
        self.assertEqual(state["spare_cards"], [3])
        self.assertEqual(state["bindings"]["5"], "cdc_ncm")
        self.assertEqual(trial.discover(self.state, comparison=True)["selected"]["card"], 6)
        self.assertEqual(trial.discover(self.state, card=6)["selected"]["card"], 6)
        for invalid in (dict(card=3), dict(card=1), dict(card=2, comparison=True), dict(dock="1-9")):
            with self.assertRaises(RuntimeError):
                trial.discover(self.state, **invalid)
        self.command.assert_not_called()

    def test_no_dock_multiple_docks_or_wrong_product(self):
        with self.assertRaisesRegex(RuntimeError, "no DisplayLink"):
            display.select_dock(display.docks(), None)
        self.dock("1-2", "1234")
        with self.assertRaisesRegex(RuntimeError, "expected Ella"):
            display.select_dock(display.docks(), None)
        self.dock("4-1")
        with self.assertRaisesRegex(RuntimeError, "multiple"):
            display.select_dock(display.docks(), "4-1")

    def test_ambiguous_and_corrupt_edids_and_unknown_rates(self):
        for change in (dict(edid=""), dict(edid=BENQ["edid"]), dict(edid=edid(2)[:-2] + "00"),
                       dict(edid=edid(3) + edid(3)), dict(rate=None)):
            with self.subTest(change=change), self.assertRaisesRegex(RuntimeError, "EDID|uniquely|refresh"):
                display.select_displays([PANEL, dict(DELL, **change), BENQ], [])
        with self.assertRaises(RuntimeError):
            display.match_output(DELL, [DELL, dict(DELL, name="duplicate")])

    def test_transformed_outputs_are_rejected(self):
        raw = ("eDP connected primary 1920x1200+0+0 (0x5e) normal (normal left inverted right x axis y axis)\n"
               " Transform: 1 0 0\n 0 1 0\n 0 0 1\n 1920x1200 (0x5e) *current\n v: height 1200 clock 59.94Hz\n")
        self.assertEqual(display.parse_outputs(raw)[0]["rate"], "59.94")
        with self.assertRaises(RuntimeError):
            display.parse_outputs(raw.replace("1 0 0", "2 0 0"))

    def test_dock_replacement_and_busy_or_replaced_card(self):
        devices = self.mock("docks", {"3-1.4": IDENTITY}, display)
        interfaces = self.mock("interface_bindings", dict(AUDIO, **{"0": None, "1": None}), display)
        card = dict(self.state["selected"], driver="evdi", status="disconnected", edid="")
        cards = self.mock("cards", [card], display)
        trial.verify_hardware(self.state, released=True)
        for replacement in (dict(card, inode=545), dict(card, status="connected"), dict(card, driver="amdgpu")):
            cards.return_value = [replacement]
            with self.assertRaises(RuntimeError):
                trial.verify_hardware(self.state, released=True)
        cards.return_value = [card]
        interfaces.return_value["0"] = "usbfs"
        with self.assertRaisesRegex(RuntimeError, "busy"):
            trial.verify_hardware(self.state, released=True)
        devices.return_value["3-1.4"] = dict(IDENTITY, instance=9)
        with self.assertRaisesRegex(RuntimeError, "dock changed"):
            trial.verify_hardware(self.state)
        self.assertEqual(trial.current_dock(self.state), "3-1.4")
        devices.return_value["3-1.4"] = dict(IDENTITY, serial="other")
        self.assertIsNone(trial.current_dock(self.state))

    def test_changed_topology_refuses_before_mutation(self):
        self.state.update(takeover=False)
        trial.save_snapshot(self.path, self.state)
        self.mock("discover", dict(outputs=[PANEL, BENQ]))
        with self.assertRaisesRegex(RuntimeError, "changed after preflight"):
            trial.prepare(self.path)
        self.command.assert_not_called()
        self.assertFalse(trial.MASK.is_symlink())

    def test_staged_gpu_identity_and_legacy_safeguards(self):
        self.command.side_effect = None
        report = dict(preflight="ok", selection_abi=1, gpu=dict(index=2, device_uuid="radeon"))
        self.command.return_value = Mock(stdout=json.dumps(report))
        args = ["worker", "--encoder", "gpu", "--source", "desktop"]
        self.assertEqual(trial.check_worker(self.state, args), 2)
        with self.assertRaisesRegex(RuntimeError, "different GPU index"):
            trial.check_worker(self.state, args + ["--device", 0])
        with self.assertRaisesRegex(RuntimeError, "changed after preflight"):
            trial.check_worker(dict(self.state, gpu_uuid="other"), args)
        del report["selection_abi"]
        self.command.return_value = Mock(stdout=json.dumps(report))
        with self.assertRaisesRegex(RuntimeError, "older workers"):
            trial.check_worker(self.state, args)
        self.assertEqual(trial.check_worker(self.state, args + ["--device", "2"]), 2)

    def dual_setup(self):
        self.state.update(dual=True, takeover=False)
        self.dock(self.state["dock"])
        self.card(1, "amdgpu", PANEL)
        self.card(2, "evdi", BENQ)
        self.card(6, "evdi", DELL)
        self.card(4, "evdi")
        self.mock("login_session", SESSION)
        self.mock("require_official", {})
        self.mock("compositor_active", True)
        self.mock("EVDI_BATCH_PARAMETER").exists.return_value = False
        self.mock("EVDI_SHARED_ABI").exists.return_value = False
        self.x11 = self.mock("outputs", ORIGINAL)
        self.desktop = self.mock("desktop_command")
        self.events = [dict(event="monitor", head=0, card=6, edid=DELL["edid"]),
                       dict(event="monitor", head=1, card=2, edid=BENQ["edid"])]
        self.state.update(trial.discover(self.state))

    def test_dual_stage_orders_edids_by_card_with_or_without_an_override(self):
        self.dual_setup()
        for override, expected in ((None, [2, 6]), (6, [6, 2])):
            self.state.update(trial.discover(self.state, card=override))
            trial.stage_selection(self.path, self.state)
            saved = json.loads((self.path / "selection.json").read_text())
            self.assertEqual([saved["card"], saved["second"]["card"]], expected)
            self.assertEqual(saved["monitors"], [next(e["edid"] for e in self.events if e["card"] == c)
                                                 for c in expected])
            trial.verify_original(self.state)
        self.command.assert_not_called()

    def test_fault_selection_requires_an_explicitly_capable_dual_worker(self):
        self.dual_setup()
        trial.stage_selection(self.path, self.state)
        self.assertNotIn("gpu_fault", json.loads((self.path / "selection.json").read_text()))
        self.state["gpu_fault"] = "compare-error"
        trial.stage_selection(self.path, self.state)
        self.assertEqual(json.loads((self.path / "selection.json").read_text())["gpu_fault"], "compare-error")
        self.command.side_effect = None
        self.command.return_value.stdout = json.dumps(dict(preflight="ok", cards=[2, 6], encoders=2,
                                                         selection_abi=1, dual_session_watch=True))
        with self.assertRaisesRegex(RuntimeError, "GPU fault support"):
            trial.check_worker(self.state, ["worker", "--gpu-fault", "compare-error"])

    def test_dual_requires_two_active_full_hd_monitors_and_stock_evdi(self):
        self.dual_setup()
        for wrong in (dict(mode=None), dict(rate="59.94"), dict(mode="1280x720")):
            self.x11.return_value = [PANEL, BENQ, dict(DELL, **wrong)]
            with self.assertRaisesRegex(RuntimeError, "two active"):
                trial.discover(self.state)
        self.x11.return_value = ORIGINAL
        for option in (trial.EVDI_BATCH_PARAMETER, trial.EVDI_SHARED_ABI):
            option.exists.return_value = True
            with self.assertRaisesRegex(RuntimeError, "stock"):
                trial.discover(self.state)
            option.exists.return_value = False
        (display.DRM / "card6-DVI-I-1/status").write_text("disconnected")
        with self.assertRaisesRegex(RuntimeError, "two active"):
            trial.discover(self.state)
        self.command.assert_not_called()

    def test_dual_batching_needs_an_explicit_verified_copy_only_candidate(self):
        self.dual_setup()
        self.state["dual_copy_rows"] = 128
        with self.assertRaisesRegex(RuntimeError, "prepared copy-only"):
            trial.discover(self.state)
        trial.EVDI_BATCH_PARAMETER.exists.return_value = True
        choice = dict(srcversion="stock", rows=128, previous=0)
        check = self.mock("evdi_copy_configuration", choice)
        self.state.update(trial.discover(self.state))
        check.assert_called_once_with(128)
        self.assertEqual(self.state["evdi_copy"], choice)
        trial.verify_original(self.state)
        check.return_value = dict(choice, srcversion="replaced")
        with self.assertRaisesRegex(RuntimeError, "evdi_copy changed"):
            trial.verify_original(self.state)
        trial.EVDI_SHARED_ABI.exists.return_value = True
        with self.assertRaisesRegex(RuntimeError, "stock"):
            trial.discover(self.state)
        self.command.assert_not_called()

    def test_shared_capture_rechecks_candidate_on_both_sides_of_handover(self):
        self.dual_setup()
        trial.EVDI_SHARED_ABI.exists.return_value = True
        trial.EVDI_BATCH_PARAMETER.exists.return_value = True
        trial.EVDI_SHARED_ABI.read_text.return_value = "2\n"
        candidate = dict(rows=0, previous=0, srcversion="stock")
        check = self.mock("evdi_copy_configuration", candidate)
        for dual in (False, True):
            state = dict(dual=dual, shared_capture=True)
            state.update(trial.discover(state))
            self.assertNotIn("evdi_copy", state)
            self.assertEqual(state["evdi_shared"], candidate)
            self.assertEqual("dual_cards" in state, dual)
            trial.verify_original(state)
            trial.verify_evdi(state, released=False)
            check.assert_called_with(0)
            check.return_value = dict(candidate, srcversion="changed")
            with self.assertRaisesRegex(RuntimeError, "evdi_shared changed"):
                trial.verify_original(state)
            with self.assertRaisesRegex(RuntimeError, "module changed"):
                trial.verify_evdi(state, released=True)
            check.return_value = candidate
            trial.EVDI_SHARED_ABI.read_text.return_value = "1\n"
            with self.assertRaisesRegex(RuntimeError, "ABI 2"):
                trial.verify_original(state)
            trial.EVDI_SHARED_ABI.read_text.return_value = "2\n"
        self.command.assert_not_called()
        self.desktop.assert_not_called()

    def test_only_verified_shared_capture_is_staged_for_the_worker(self):
        self.dual_setup()
        self.command.side_effect = None
        trial.stage_selection(self.path, self.state)
        self.assertNotIn("shared_capture_abi", json.loads((self.path / "selection.json").read_text()))
        for dual in (False, True):
            state = dict(self.state, dual=dual, shared_capture=True)
            args = ["worker", "--encoder", "gpu", "--comparison", "gpu", "--capture", "shared", "--validation"]
            report = dict(preflight="ok", selection_abi=1, gpu=dict(index=0, device_uuid="radeon"),
                          capture="shared", comparison="gpu", shared_capture_abi=2, implicit_sync_verified=True)
            if dual:
                report.update(cards=[2, 6], encoders=2, dual_session_watch=True, dual_lock_handover=True)
                args.extend(["--second-card", "6"])
            for change in (dict(selection_abi=None), dict(shared_capture_abi=1), dict(implicit_sync_verified=False),
                           dict(implicit_sync_verified=None), dict(comparison="cpu"), dict(capture="direct")):
                self.command.return_value = Mock(stdout=json.dumps(report | change))
                with self.subTest(dual=dual, change=change), self.assertRaises(RuntimeError):
                    trial.check_worker(state, args)
            self.command.return_value = Mock(stdout=json.dumps(report))
            with self.assertRaisesRegex(RuntimeError, "selected EVDI configuration"):
                trial.check_worker(dict(self.state, dual=dual), args)
            self.assertEqual(trial.check_worker(state, args), 0)
            trial.stage_selection(self.path, state)
            saved = json.loads((self.path / "selection.json").read_text())
            self.assertEqual(saved["shared_capture_abi"], 2)
            self.assertEqual("second" in saved, dual)

    def test_dual_second_busy_or_replaced_card_prevents_start(self):
        self.dual_setup()
        (display.DRM / "card2-DVI-I-1/status").write_text("disconnected")
        with self.assertRaisesRegex(trial.DevicesBusy, "card 6"):
            trial.verify_hardware(self.state, released=True)
        self.state["dual_cards"][1]["inode"] += 1
        with self.assertRaisesRegex(RuntimeError, "card 6 was replaced"):
            trial.verify_hardware(self.state, released=True)
        self.desktop.assert_not_called()

    def test_dual_refuses_missing_duplicated_or_replaced_physical_output(self):
        self.dual_setup()
        a, b = self.events
        for events in ([a], [a, a], [a, dict(b, edid=HDMI["edid"])], [dict(a, card=2), dict(b, card=6)]):
            with self.assertRaisesRegex(RuntimeError, "physical connectors"):
                trial.configure_dual_layout(self.state, events)
        self.desktop.assert_not_called()

    def test_dual_late_monitor_uses_original_layout_in_one_operation(self):
        self.dual_setup()
        trial.save_snapshot(self.path, self.state)
        (self.path / "events.jsonl").write_text("\n".join(json.dumps(e) for e in self.events))
        laptop = dict(PANEL, x=0, y=0)
        left = dict(BENQ, name="DVI-new-2", mode=None)
        right = dict(DELL, name="DVI-new-6", mode=None)
        self.x11.side_effect = [[laptop], [laptop, right], [laptop, left, right], ORIGINAL, ORIGINAL]
        trial.configure_layout(self.path)
        self.assertEqual(self.x11.call_count, 4)  # Discovery, then three observations before enabling.
        trial.verify_dual_layout(self.path)
        self.assertEqual(self.x11.call_count, 6)
        self.desktop.assert_called_once()
        args = self.desktop.call_args.args[1]
        self.assertEqual(args.count("--output"), 3)
        self.assertIn("960x1080", args)
        self.assertIn("DVI-new-6", args)
        self.assertIn("DVI-new-2", args)
        self.assertNotIn("--off", args)

    def test_dual_readiness_rejects_late_layout_changes_without_writing_again(self):
        self.dual_setup()
        trial.save_snapshot(self.path, self.state)
        self.x11.return_value = [PANEL, BENQ, dict(DELL, x=0)]
        with self.assertRaisesRegex(RuntimeError, "saved layout"):
            trial.verify_dual_layout(self.path)
        self.desktop.assert_not_called()

    def test_dual_layout_deadline_never_activates_one_output_alone(self):
        self.dual_setup()
        self.x11.return_value = [PANEL, DELL]
        with self.assertRaisesRegex(RuntimeError, "both dock screens"):
            trial.configure_dual_layout(self.state, self.events)
        self.desktop.assert_not_called()
        self.assertLess(self.clock, 13)

    def test_dual_worker_must_check_both_selected_cards_before_takeover(self):
        self.dual_setup()
        self.command.side_effect = None
        for checked in ([2], [2, 4], [6, 2], [2, 6]):
            report = dict(preflight="ok", selection_abi=1, gpu=dict(index=3, device_uuid="radeon"),
                          cards=checked, encoders=2, capture="direct", comparison="cpu")
            self.command.return_value = Mock(stdout=json.dumps(report))
            args = ["worker", "--encoder", "gpu", "--card", "2", "--second-card", "6"]
            if checked == [2, 6]:
                with self.assertRaisesRegex(RuntimeError, "session monitoring"):
                    trial.check_worker(self.state, args)
                report["dual_session_watch"] = True
                self.command.return_value = Mock(stdout=json.dumps(report))
                with self.assertRaisesRegex(RuntimeError, "lock handover"):
                    trial.check_worker(self.state, args)
                report["dual_lock_handover"] = True
                self.command.return_value = Mock(stdout=json.dumps(report))
                self.assertEqual(trial.check_worker(self.state, args), 3)
                with self.assertRaisesRegex(RuntimeError, "comparison modes"):
                    trial.check_worker(self.state, args + ["--comparison", "gpu"])
                report["comparison"] = "gpu"
                self.command.return_value = Mock(stdout=json.dumps(report))
                self.assertEqual(trial.check_worker(self.state, args + ["--comparison", "gpu"]), 3)
                self.state["sleep_wake"] = True
                with self.assertRaisesRegex(RuntimeError, "sleep and wake"):
                    trial.check_worker(self.state, args + ["--comparison", "gpu"])
                report["dual_sleep_wake"] = True
                self.command.return_value = Mock(stdout=json.dumps(report))
                self.assertEqual(trial.check_worker(self.state, args + ["--comparison", "gpu"]), 3)
                self.state.pop("sleep_wake")
                self.state["lock_check"] = True
                with self.assertRaisesRegex(RuntimeError, "lock reporting"):
                    trial.check_worker(self.state, args + ["--comparison", "gpu"])
                report["dual_lock_check"] = True
                self.command.return_value = Mock(stdout=json.dumps(report))
                self.assertEqual(trial.check_worker(self.state, args + ["--comparison", "gpu"]), 3)
                self.state.pop("lock_check")
                self.state["lock_cycle"] = True
                with self.assertRaisesRegex(RuntimeError, "continuous lock"):
                    trial.check_worker(self.state, args + ["--comparison", "gpu"])
                report["dual_lock_cycle"] = True
                self.command.return_value = Mock(stdout=json.dumps(report))
                self.assertEqual(trial.check_worker(self.state, args + ["--comparison", "gpu"]), 3)
                trial.stage_selection(self.path, self.state)
                self.assertTrue(json.loads((self.path / "selection.json").read_text())["lock_cycle"])
                self.state["lock_pointer"] = dict(source="theme")
                with self.assertRaisesRegex(RuntimeError, "themed lock pointer"):
                    trial.check_worker(self.state, args + ["--comparison", "gpu"])
                report["dual_lock_pointer"] = True
                self.command.return_value = Mock(stdout=json.dumps(report))
                self.assertEqual(trial.check_worker(self.state, args + ["--comparison", "gpu"]), 3)
                self.state.pop("lock_pointer")
                self.state["lock_glyph"] = True
                with self.assertRaisesRegex(RuntimeError, "lock glyph"):
                    trial.check_worker(self.state, args + ["--comparison", "gpu"])
                report["dual_lock_glyph"] = True
                self.command.return_value = Mock(stdout=json.dumps(report))
                self.assertEqual(trial.check_worker(self.state, args + ["--comparison", "gpu"]), 3)
                trial.stage_selection(self.path, self.state)
                self.assertTrue(json.loads((self.path / "selection.json").read_text())["lock_glyph"])
                self.state.pop("lock_cycle")
                self.state.pop("lock_glyph")
                self.state.update(suspend_resume=True, suspend_count=0)
                with self.assertRaisesRegex(RuntimeError, "laptop suspend"):
                    trial.check_worker(self.state, args + ["--comparison", "gpu"])
                report["dual_suspend_resume"] = True
                self.command.return_value = Mock(stdout=json.dumps(report))
                self.assertEqual(trial.check_worker(self.state, args + ["--comparison", "gpu"]), 3)
                trial.stage_selection(self.path, self.state)
                self.assertEqual(json.loads((self.path / "selection.json").read_text())["suspend_count"], 0)
            else:
                with self.assertRaisesRegex(RuntimeError, "two selected cards"):
                    trial.check_worker(self.state, args)

    def test_dual_progress_waits_for_complete_lines_and_names_the_correct_monitor(self):
        self.dual_setup()
        monitor = self.events[0]
        event = dict(event="output", head=monitor["head"], state="removed")
        log = self.path / "events.jsonl"
        progress = trial.TrialProgress(self.path, self.state)
        with patch("builtins.print") as output:
            progress.poll()
            log.write_text(json.dumps(monitor) + '\n{"event":"dual_ready"}\n' + json.dumps(event))
            progress.poll()
            output.assert_called_once_with("Both screens ready. Trial timer started.", flush=True)
            with log.open("a") as stream:
                stream.write("\n")
            progress.poll()
            progress.poll()
            self.assertEqual(output.call_count, 2)
            output.assert_called_with(f"{display.monitor_name(monitor['edid'])} disconnected", flush=True)

    def test_repeat_lock_reminds_once_after_the_initial_screen_switch(self):
        self.dual_setup()
        self.state.update(lock_cycle=True, repeat_lock="idle", idle_timeout_s=60)
        progress = trial.TrialProgress(self.path, self.state)
        (self.path / "events.jsonl").write_text('{"event":"dual_ready"}\n')
        with patch("builtins.print") as output:
            progress.poll()
            self.advance(7)
            progress.poll()
            output.assert_called_once()
            self.advance(1)
            progress.poll()
            self.advance(15)
            progress.poll()
        self.assertEqual(output.call_count, 2)
        self.assertIn("first manual KDE lock", output.call_args.args[0])

    def test_no_manual_reminder_during_an_idle_wait_or_recovery(self):
        self.dual_setup()
        self.state.update(lock_cycle=True, repeat_lock="idle", idle_timeout_s=60)
        log = self.path / "events.jsonl"
        for event in (dict(event="phase", phase="lock_hidden"), dict(event="session_end"),
                      dict(event="outputs_blanked"), dict(event="exit")):
            progress = trial.TrialProgress(self.path, self.state)
            log.write_text('{"event":"dual_ready"}\n')
            with self.subTest(event=event), patch("builtins.print") as output:
                progress.poll()
                self.advance(9)
                with log.open("a") as stream:
                    stream.write(json.dumps(event) + "\n")
                progress.poll()
                self.assertEqual(sum("Both screens ready" in c.args[0] for c in output.call_args_list), 1)

    def test_lock_progress_explains_the_handover_without_promising_recovery(self):
        self.dual_setup()
        self.state["lock_check"] = True
        progress = trial.TrialProgress(self.path, self.state)
        ready = progress.message(dict(event="dual_ready"))
        self.assertIn("Vino will stop", ready)
        self.assertIn("go dark", ready)
        stopping = progress.message(dict(event="session_end", reason="lock"))
        self.assertIn("handing both monitors back to DisplayLink", stopping)
        self.assertNotIn("passed", stopping)
        self.assertNotIn("Lock detected", progress.message(dict(event="session_end", reason="suspend")))

    def test_takeover_and_recovery_from_a_failed_worker_with_fake_devices(self):
        self.exercise_failed_takeover(dual=False)

    def test_suspend_preparation_reports_missing_delay_before_any_display_change(self):
        self.dual_setup()
        self.state.update(suspend_resume=True, suspend_count=6)
        trial.save_snapshot(self.path, self.state)
        guard = self.mock("session_command", side_effect=RuntimeError("logind sleep delay unavailable"))
        with patch.object(trial.sys, "argv", ["helper.py", "prepare", str(self.path)]), \
                self.assertRaisesRegex(RuntimeError, "delay unavailable"):
            trial.main()
        guard.assert_called_once_with(self.state, trial.session_guard(self.state, "check-delay"), timeout=5)
        self.assertEqual(trial.trial_error(self.path), "logind sleep delay unavailable")
        self.assertFalse((self.path / "events.jsonl").exists())
        self.assertFalse(trial.MASK.is_symlink())
        self.assertFalse(json.loads((self.path / "state.json").read_text())["takeover"])
        self.command.assert_not_called()
        self.desktop.assert_not_called()

    def test_only_private_selection_contains_the_themed_lock_pixels(self):
        self.dual_setup()
        self.state.update(lock_cycle=True, lock_pointer=dict(source="theme", width=2, height=1))
        pointer = dict(width=2, height=1, pixels=[0, 0xff4d4d4d])
        trial.save_snapshot(self.path, self.state, lock_pointer=pointer)
        selection = self.path / "selection.json"
        self.assertEqual(selection.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(selection.read_text())["lock_pointer"], pointer)
        for name in ("state.json", "original.json"):
            self.assertEqual(json.loads((self.path / name).read_text())["lock_pointer"], self.state["lock_pointer"])

    def test_idle_policy_rechecked_before_masking_displaylink(self):
        self.dual_setup()
        self.state.update(lock_cycle=True, repeat_lock="idle", idle_timeout_s=900)
        trial.save_snapshot(self.path, self.state)
        selection = json.loads((self.path / "selection.json").read_text())
        self.assertTrue(selection["repeat_lock"])
        self.assertTrue(selection["lock_cycle"])
        self.mock("session_command", Mock(stdout=json.dumps(dict(autolock=True, timeout_s=60))))
        with self.assertRaisesRegex(RuntimeError, "changed after preflight"):
            trial.prepare(self.path)
        self.assertFalse(trial.MASK.is_symlink())
        self.command.assert_not_called()
        self.desktop.assert_not_called()

    def short_idle_setup(self, original="inherited", seconds=900):
        self.dual_setup()
        saved = dict(autolock=True, timeout_s=seconds, original=original)
        self.state.update(lock_cycle=True, repeat_lock="idle", idle_timeout_s=60, original_idle_policy=saved)
        trial.save_snapshot(self.path, self.state)
        return saved

    def test_failed_idle_setting_reload_restores_even_before_display_takeover(self):
        saved = self.short_idle_setup()
        def helper(state, args, timeout):
            action = args[3]
            if action == "check":
                return
            self.assertEqual(args[2], self.path / "trial-session.py")
            if action == "idle-shorten":
                self.assertTrue(json.loads((self.path / "state.json").read_text())["idle_restore_pending"])
                raise RuntimeError("interrupted after write")
            if action == "idle-restore":
                self.assertEqual(args[-1], "inherited")
            return Mock(stdout=json.dumps(saved))

        guard = self.mock("session_command", side_effect=helper)
        with self.assertRaisesRegex(RuntimeError, "interrupted after write"):
            trial.prepare(self.path)
        self.assertFalse(trial.MASK.is_symlink())
        self.assertFalse(json.loads((self.path / "state.json").read_text())["takeover"])
        self.mock("recover_devices")
        trial.recover(self.path)
        self.assertEqual([c.args[1][3] for c in guard.call_args_list],
                         ["check", "idle-snapshot", "idle-shorten", "idle-restore"])
        self.assertFalse(json.loads((self.path / "state.json").read_text())["idle_restore_pending"])
        self.assertEqual(json.loads((self.path / "recovery.json").read_text())["idle_timeout_restored_s"], 900)

    def test_worker_failure_recovers_explicit_value_from_protected_snapshot(self):
        saved = self.short_idle_setup("15")
        self.mock("idle_policy", side_effect=[saved, dict(saved, timeout_s=60, original="1"), saved])
        trial.shorten_idle_timeout(self.path, self.state)
        self.state.update(takeover=True, original_idle_policy=dict(saved, original="5", timeout_s=300))
        trial.save(self.path / "state.json", self.state)
        self.mock("recover_devices", side_effect=RuntimeError("unavailable dock"))
        with self.assertRaisesRegex(RuntimeError, "unavailable dock"):
            trial.recover(self.path)
        self.assertEqual(trial.idle_policy.call_args.args[2:], ("idle-restore", "15"))
        recovery = json.loads((self.path / "recovery.json").read_text())
        self.assertFalse(recovery["restored"])
        self.assertEqual(recovery["idle_timeout_restored_s"], 900)

    def test_timeout_recovery_error_never_claims_successful_recovery(self):
        saved = self.short_idle_setup()
        self.mock("idle_policy", side_effect=[saved, dict(saved, timeout_s=60, original="1"),
                                              RuntimeError("unavailable bus")])
        trial.shorten_idle_timeout(self.path, self.state)
        devices = self.mock("recover_devices")
        with self.assertRaisesRegex(RuntimeError, "timeout restoration failed"):
            trial.recover(self.path)
        devices.assert_called_once()
        self.assertTrue(json.loads((self.path / "state.json").read_text())["idle_restore_pending"])
        self.assertFalse(json.loads((self.path / "recovery.json").read_text())["restored"])

    def test_minute_already_configured_or_policy_changed_does_not_write(self):
        saved = self.short_idle_setup(seconds=60)
        policy = self.mock("idle_policy", side_effect=[saved, dict(saved, original="1")])
        trial.shorten_idle_timeout(self.path, self.state)
        with self.assertRaisesRegex(RuntimeError, "changed after preflight"):
            trial.shorten_idle_timeout(self.path, self.state)
        self.assertFalse(self.state.get("idle_restore_pending"))
        self.assertEqual([c.args[2] for c in policy.call_args_list], ["idle-snapshot"] * 2)

    def test_repeat_requires_an_updated_worker_before_takeover(self):
        self.dual_setup()
        self.state.update(lock_cycle=True, repeat_lock="manual")
        self.command.side_effect = None
        report = dict(preflight="ok", selection_abi=1, gpu=dict(index=0, device_uuid="radeon"),
                      cards=[2, 6], encoders=2, dual_session_watch=True, dual_lock_handover=True,
                      dual_lock_cycle=True, comparison="gpu", capture="direct")
        args = ["worker", "--encoder", "gpu", "--comparison", "gpu"]
        self.command.return_value = Mock(stdout=json.dumps(report))
        with self.assertRaisesRegex(RuntimeError, "repeated lock"):
            trial.check_worker(self.state, args)
        self.command.return_value = Mock(stdout=json.dumps(dict(report, dual_repeat_lock=True)))
        self.assertEqual(trial.check_worker(self.state, args), 0)

    def test_takeover_and_recovery_from_a_failed_dual_worker_with_fake_devices(self):
        self.mock("EVDI_BATCH_PARAMETER").exists.return_value = False
        self.mock("EVDI_SHARED_ABI").exists.return_value = False
        self.exercise_failed_takeover(dual=True)

    def test_failed_dual_worker_restores_batching_before_displaylink(self):
        self.mock("EVDI_BATCH_PARAMETER").exists.return_value = True
        self.mock("EVDI_SHARED_ABI").exists.return_value = False
        self.state["dual_copy_rows"] = 128
        self.mock("evdi_copy_configuration", dict(srcversion="stock", rows=128, previous=0))
        self.batch = self.mock("set_evdi_copy_rows")
        self.exercise_failed_takeover(dual=True)
        self.assertEqual([call.args[1] for call in self.batch.call_args_list], [128, 0])

    def exercise_failed_takeover(self, dual):
        self.state["dual"] = dual
        def check_guard(state, arguments, timeout):
            self.assertFalse(trial.MASK.is_symlink())
            self.assertFalse(state["takeover"])
            self.assertEqual(arguments, trial.session_guard(self.state, "check"))
            self.assertEqual(timeout, 5)

        guard = self.mock("session_command", side_effect=check_guard)
        port = self.state["dock"]
        self.dock(port)
        self.card(1, "amdgpu", PANEL)
        self.card(2, "evdi", DELL)
        self.card(3, "evdi", BENQ)
        self.mock("login_session", SESSION)
        self.mock("compositor_active", True)
        compositor = self.mock("set_compositor_active")
        x11 = self.mock("outputs", ORIGINAL)
        desktop = self.mock("desktop_command")
        active = True

        def service():
            return dict(ActiveState="active" if active else "inactive", MainPID="7" if active else "0",
                        LoadState="masked" if trial.MASK.is_symlink() else "loaded")

        def handle(args, **kwargs):
            nonlocal active
            result = subprocess.CompletedProcess(args, 0, "", "")
            if args[:2] in (["systemctl", "stop"], ["systemctl", "start"]):
                active = args[1] == "start"
                if self.state.get("dual_copy_rows"):
                    if active:
                        self.assertEqual(self.batch.call_args.args[1], 0)
                    else:
                        self.batch.assert_not_called()
                self.assertEqual(trial.MASK.is_symlink(), not active)
                self.assertTrue(json.loads((self.path / "state.json").read_text())["takeover"])
                for i in (0, 1):
                    binding = display.USB / f"{port}:1.{i}/driver"
                    if active:
                        binding.symlink_to(self.path / "usbfs")
                    else:
                        binding.unlink()
                    connector = display.DRM / f"card{i + 2}-DVI-I-1"
                    (connector / "status").write_text("connected" if active else "disconnected")
                x11.return_value = ORIGINAL if active else [PANEL]
            elif args[:2] == ["systemctl", "show"]:
                result.stdout = service()["MainPID"]
            elif args[0] == "pgrep":
                result.returncode = 0 if active else 1
            elif args != ["systemctl", "daemon-reload"]:
                raise AssertionError(f"unexpected command {args}")
            return result

        def enable_panel(state, args):
            self.assertIn("0x0", args)
            x11.return_value = [dict(PANEL, x=0, y=0)]

        self.command.side_effect = handle
        desktop.side_effect = enable_panel
        self.mock("service", side_effect=service)
        self.state.update(trial.discover(self.state), takeover=False)
        trial.save_snapshot(self.path, self.state)
        trial.prepare(self.path)
        if dual:
            guard.assert_called_once()
        else:
            guard.assert_not_called()
        self.assertFalse(active)
        progress = json.loads((self.path / "state.json").read_text())
        self.assertTrue(all(progress[key] for key in ("masked", "released", "panel_ready")))
        self.assertIn("0x0", desktop.call_args.args[1])
        self.assertEqual(json.loads((self.path / "original.json").read_text()), self.state)
        with patch.dict(os.environ, VINO_SERVICE_RESULT="exit-code"):
            trial.recover(self.path)
        recovery = json.loads((self.path / "recovery.json").read_text())
        self.assertTrue(recovery["restored"])
        self.assertEqual(recovery["service_result"], "exit-code")
        self.assertTrue(active)
        self.assertFalse(trial.MASK.is_symlink())
        compositor.assert_not_called()
        desktop.assert_called_once()

    def test_official_comparison_requires_both_saved_screens_even_when_one_is_disabled(self):
        self.dock(self.state["dock"])
        self.card(1, "amdgpu", PANEL)
        self.card(2, "evdi", DELL)
        self.card(3, "evdi", BENQ)
        self.mock("require_official", {})
        current = [PANEL, DELL, dict(BENQ, mode=None)]
        self.mock("outputs", current)
        self.assertEqual(trial.official_outputs(self.state), current)
        (display.DRM / "card3-DVI-I-1/edid").write_bytes(bytes.fromhex(HDMI["edid"]))
        with self.assertRaisesRegex(RuntimeError, "monitors changed"):
            trial.official_outputs(self.state)
        self.command.assert_not_called()

    def test_only_transient_busy_is_retried(self):
        verify = self.mock("verify_hardware", side_effect=[trial.DevicesBusy(), None, RuntimeError("changed")])
        trial.wait_for_release(self.state)
        self.assertEqual(verify.call_count, 2)
        with self.assertRaisesRegex(RuntimeError, "changed"):
            trial.wait_for_release(self.state)
        self.assertEqual(self.clock, .1)

    def test_login_query_racing_logout_or_manager_failure(self):
        self.mock("login_session", side_effect=RuntimeError("session missing"))
        self.command.side_effect = None
        self.command.return_value = Mock(stdout="3 1000 guest\n")
        self.assertFalse(trial.same_session(self.state))
        self.command.return_value = Mock(stdout="2 1000 owner\n")
        with self.assertRaisesRegex(RuntimeError, "session missing"):
            trial.same_session(self.state)

    def test_gpu_change_after_staging_aborts_before_any_mutation(self):
        args = ["worker", "--encoder", "gpu", "--device", "2"]
        self.state.update(takeover=False, gpu_uuid="saved", gpu_check_args=args)
        trial.save_snapshot(self.path, self.state)
        self.command.side_effect = None
        self.command.return_value = Mock(stdout=json.dumps(dict(
            preflight="ok", selection_abi=1, gpu=dict(device_uuid="changed", index=2))))
        with self.assertRaisesRegex(RuntimeError, "GPU changed"):
            trial.prepare(self.path)
        self.command.assert_called_once_with([*args, "--check"], timeout=25)
        self.assertFalse(trial.MASK.is_symlink())

    def test_session_reuse_is_detected_by_start_time(self):
        self.mock("login_session", dict(SESSION, TimestampMonotonic="new"))
        self.assertFalse(trial.same_session(self.state))


class LockCheckTests(Cases):
    def setUp(self):
        super().setUp()
        self.state.update(dual=True, lock_check=True, service=dict(InvocationID="before"))
        self.mock("login_session", SESSION)
        self.official = self.mock("require_official", dict(InvocationID="after"))
        self.outputs = self.mock("official_outputs", [PANEL, BENQ, DELL])
        self.session = self.mock("session_command")
        self.receive = Mock(side_effect=[3_000_000_000, 16_000_000_000])
        self.outcome = dict(service_result="success", restored=True, official="active",
                            official_active_ns=5_000_000_000, official_invocation="after",
                            lock_wait={"status": "locked", "elapsed_ms": 632},
                            recovery_ns=9_000_000_000)
        self.events = [
            dict(event="dual_ready", monotonic_ns=1_000_000_000),
            dict(event="frame", monotonic_ns=2_000_000_000, presentations=1),
            dict(event="session_end", reason="lock", monotonic_ns=2_900_000_000, notice_delay_ms=1.25),
            dict(event="outputs_blanked", monotonic_ns=2_905_000_000, active_before_stop=[True, True]),
            dict(event="phase", phase="stopping", monotonic_ns=2_910_000_000),
            dict(event="exit", monotonic_ns=2_950_000_000, ok=True),
        ]

    def check(self):
        (self.path / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in self.events))
        with patch("builtins.print"):
            trial.check_lock(self.path, self.state, self.outcome, self.receive)
        self.command.assert_not_called()
        return self.report()

    def report(self):
        return json.loads((self.path / "lock-check.json").read_text())

    def test_kde_lock_handback_then_unlock_with_renamed_connectors(self):
        self.outputs.return_value = [PANEL, dict(BENQ, name=DELL["name"]), dict(DELL, name=BENQ["name"])]
        report = self.check()
        self.assertTrue(report["verified"])
        self.assertEqual(report["blank_ms"], 6.25)
        self.assertEqual(report["recovery_after_notice_ms"], 6101.25)
        self.assertTrue(report["unlock_verified"])
        self.assertEqual(report["start_after_lock_ms"], 2000)
        self.assertEqual(self.outputs.call_count, 2)
        self.session.assert_called_once_with(self.state, trial.session_guard(self.state, "check", self.path),
                                             timeout=5)

    def test_outputs_already_blanked_by_dpms_are_accounted_for(self):
        self.events[3]["active_before_stop"][1] = False
        self.events.insert(2, dict(event="output", monotonic_ns=2_100_000_000, head=1, state="blanked"))
        self.assertEqual(self.check()["already_blanked"], [False, True])

    def test_incomplete_or_wrong_worker_shutdown_cannot_pass(self):
        for index in (0, 2, 3, 4, 5):
            with self.subTest(index=index), self.assertRaises(RuntimeError):
                trial.lock_evidence(self.events[:index] + self.events[index + 1:])
        for index, change in ((2, {"reason": "suspend"}), (3, {"active_before_stop": [True, False]}),
                              (5, {"ok": False}), (3, {"monotonic_ns": 2_500_000_000})):
            events = self.events.copy()
            events[index] = dict(events[index], **change)
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                trial.lock_evidence(events)
        self.events.insert(3, dict(event="frame", presentations=1, monotonic_ns=2_901_000_000))
        with self.assertRaisesRegex(RuntimeError, "video sent"):
            self.check()
        self.assertFalse(self.report()["verified"])
        self.receive.assert_not_called()

    def test_early_unlock_or_wrong_cycle_cannot_pass(self):
        for locked, unlocked in [(0, 16), (3, 4), (11, 18)]:
            self.receive.side_effect = [locked * 10**9, unlocked * 10**9]
            with self.subTest(locked=locked), self.assertRaises(RuntimeError):
                self.check()
            self.assertFalse(self.report()["verified"])
        self.outputs.assert_not_called()

    def test_missing_unlock_does_not_hold_recovery_open(self):
        self.receive.side_effect = [3_000_000_000, RuntimeError("unlock timeout")]
        with self.assertRaisesRegex(RuntimeError, "unlock timeout"):
            self.check()
        self.assertFalse(self.report()["verified"])
        self.assertTrue(self.outcome["restored"])
        self.outputs.assert_not_called()

    def test_early_start_still_records_unlock_and_layout_without_relaxing_the_check(self):
        # Reproduce the order and exact gap from the 24 December Dell and BenQ run.
        self.receive.side_effect = [4_978_772_304, 16_000_000_000]
        self.outcome["official_active_ns"] = 4_596_900_918
        with self.assertRaisesRegex(RuntimeError, "381.9 ms before KDE confirmed lock"):
            self.check()
        report = self.report()
        self.assertFalse(report["verified"])
        self.assertEqual(report["unlocked_ns"], 16_000_000_000)
        self.assertTrue(report["unlock_verified"])
        self.assertAlmostEqual(report["start_after_lock_ms"], -381.871386)

    def test_missing_recovery_confirmation_cannot_pass_even_if_start_was_late(self):
        for wait in ({}, {"status": "timeout"}, {"status": "service-lost"}):
            self.outcome["lock_wait"] = wait
            self.receive.side_effect = [3_000_000_000, 16_000_000_000]
            with self.subTest(wait=wait), self.assertRaisesRegex(RuntimeError, "did not confirm"):
                self.check()
            self.assertTrue(self.report()["unlock_verified"])
            self.assertFalse(self.report()["verified"])

    def test_extra_service_restart_cannot_pass(self):
        self.official.return_value = dict(InvocationID="another")
        with self.assertRaisesRegex(RuntimeError, "restarted again"):
            self.check()
        self.assertFalse(self.report()["verified"])

    def test_incomplete_recovery_cannot_wait_for_unlock_or_pass(self):
        self.outcome.update(restored=False)
        with self.assertRaisesRegex(RuntimeError, "recovery"):
            self.check()
        self.receive.assert_not_called()
        self.assertFalse(self.report()["verified"])

    def test_replaced_session_is_never_touched(self):
        self.mock("login_session", dict(SESSION, Leader="new"))
        with self.assertRaisesRegex(RuntimeError, "replaced"):
            self.check()
        self.outputs.assert_not_called()
        self.session.assert_not_called()

    def test_wrong_layout_cannot_pass_and_is_never_rewritten(self):
        self.outputs.return_value = [PANEL, BENQ, dict(DELL, rate="50")]
        with self.assertRaisesRegex(RuntimeError, "layout"):
            self.check()
        self.assertFalse(self.report()["verified"])
        self.command.assert_not_called()
        self.session.assert_not_called()


class ResumeTests(Cases):
    def setUp(self):
        super().setUp()
        self.state.update(dual=True, suspend_resume=True, suspend_count=4, sleep_offset_ns=100)
        self.count = self.path / "success"
        self.count.write_text("5")
        self.enterContext(patch.object(trial, "SUSPEND_COUNT", self.count))
        self.offset = self.mock("sleep_offset_ns", 10_000_000_100)
        self.returned = dict(IDENTITY, instance=8)
        self.devices = self.mock("docks", {self.state["dock"]: self.returned}, display)
        self.bindings = self.mock("interface_bindings", {**AUDIO, "0": None, "1": None}, display)
        self.cards = self.mock("check_dual_cards")
        self.owner = self.mock("service", dict(ActiveState="inactive", LoadState="masked"))
        self.desktop = self.mock("session_command")
        trial.save(self.path / "state.json", self.state)

    def test_new_address_requires_the_original_dock_and_a_locked_session(self):
        self.devices.side_effect = [{}, {self.state["dock"]: self.returned}]
        with patch("builtins.print") as address:
            trial.check_resume(self.path)
        address.assert_called_once_with(8)
        self.assertAlmostEqual(self.clock, .1)
        saved = json.loads((self.path / "state.json").read_text())
        self.assertTrue(saved["resume"]["address_changed"])
        self.assertEqual(saved["resume"]["slept_ms"], 10000)
        self.assertEqual(saved["identity"], self.returned)
        self.cards.assert_called_once()
        self.assertEqual(self.desktop.call_args.args[1][3:], ["check-locked", "2", "10", "22"])
        with self.assertRaisesRegex(RuntimeError, "unexpected"):
            trial.check_resume(self.path)

    def test_cancelled_duplicate_or_unmeasured_sleep_cannot_reopen_usb(self):
        for count, offset in ((4, 10000), (6, 10000), (5, 100)):
            self.count.write_text(str(count))
            self.offset.return_value = offset
            with self.assertRaisesRegex(RuntimeError, "kernel"):
                trial.check_resume(self.path)
        self.devices.assert_not_called()

    def test_ambiguous_missing_and_unrelated_docks_are_rejected(self):
        for devices in ({}, {"1-1": IDENTITY}, {self.state["dock"]: dict(IDENTITY, serial="other")},
                        {"1-1": IDENTITY, self.state["dock"]: IDENTITY}):
            self.devices.return_value = devices
            with self.assertRaises(RuntimeError):
                trial.check_resume(self.path)
        self.assertLess(self.clock, 5.2)
        self.cards.assert_not_called()

    def test_check_failure_never_authorises_a_new_address(self):
        for fail in (self.cards, self.owner, self.desktop):
            fail.side_effect = RuntimeError("resume rejected")
            with self.assertRaisesRegex(RuntimeError, "resume rejected"):
                trial.check_resume(self.path)
            fail.side_effect = None
            self.assertEqual(json.loads((self.path / "state.json").read_text()), self.state)
        self.owner.return_value = dict(ActiveState="active", LoadState="loaded")
        with self.assertRaisesRegex(RuntimeError, "DisplayLink"):
            trial.check_resume(self.path)

    def test_busy_video_or_missing_peripherals_time_out_before_open(self):
        for bindings in (OFFICIAL, {"0": None, "1": None}, AUDIO):
            self.bindings.return_value = bindings
            with self.assertRaisesRegex(RuntimeError, "interfaces"):
                trial.check_resume(self.path)
        self.cards.assert_not_called()


class LockCycleTests(Cases):
    def setUp(self):
        super().setUp()
        self.state.update(lock_cycle=True, dual=True, service={"InvocationID": "original"})
        self.outcome = dict(official_invocation="restored", official_active_ns=50_000_000)
        self.receive = Mock(side_effect=[3_000_000, 16_000_000])
        self.samples = dict(lock_displayed=dict(started_ns=12_000_000, finished_ns=13_000_000),
                            unlock_displayed=dict(started_ns=25_000_000, finished_ns=26_000_000))
        self.verify = self.mock("verify_unlock")
        self.events = [dict(event="dual_ready", monotonic_ns=1_000_000)]
        self.phase("lock_hidden", 2)
        for stage, start in (("lock", 4), ("unlock", 17)):
            self.phase(stage + "_refresh", start)
            for i in range(6):
                self.events.append(dict(event="frame", head=i % 2, captured=i < 2,
                                        changed_strips=2040 if i < 2 else 0, presentations=1,
                                        monotonic_ns=(start + i + 1) * 10**6))
            self.phase(stage + "_displayed", start + 7)
        self.events.append(dict(event="outputs_blanked", active_before_stop=[True, True], monotonic_ns=30_000_000))
        self.phase("stopping", 31)
        self.events.append(dict(event="exit", monotonic_ns=32_000_000, ok=True))

    def phase(self, phase, when):
        self.events.append(dict(event="phase", phase=phase, monotonic_ns=when * 10**6))

    def check(self):
        (self.path / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in self.events))
        with patch("builtins.print"):
            trial.check_lock_cycle(self.path, self.state, self.outcome, self.receive, self.samples)

    def test_worker_must_confirm_the_selected_theme_before_the_lock(self):
        theme = dict(source="theme", width=32, height=32)
        self.state["lock_pointer"] = dict(theme, theme="breeze_cursors", size=24, xhot=4, yhot=4)
        ready = dict(event="lock_pointer", monotonic_ns=1, **theme)
        for prefix in ([], [dict(ready, source="builtin")], [dict(ready, width=12)], [ready, ready]):
            with self.subTest(prefix=prefix), self.assertRaisesRegex(RuntimeError, "lock pointer"):
                trial.lock_sequence_evidence(prefix + self.events, 1, pointer=self.state["lock_pointer"])
        self.events.insert(0, ready)
        self.check()
        report = json.loads((self.path / "lock-cycle.json").read_text())
        self.assertEqual(report["lock_pointer"], self.state["lock_pointer"])

    def laptop_cycle(self):
        self.state.update(suspend_resume=True, lock_cycle=False, suspend_count=0)
        self.enterContext(patch.object(trial, "SUSPEND_COUNT", self.path / "success"))
        trial.SUSPEND_COUNT.write_text("1")
        # Recovery already rewrote the progress file by the time the launcher
        # sees recovery.json. The original desktop snapshot has no wake data.
        trial.save(self.path / "state.json", self.state)
        self.outcome["resume"] = dict(checked_ns=3_500_000, suspend_count=1)
        self.events[2:2] = [dict(event="phase", phase=name, monotonic_ns=when) for name, when in
                            (("suspending", 2_100_000), ("suspend_ready", 2_200_000), ("resuming", 3_000_000))]
        for name, when in (("resume-verified", 3_600_000), ("resume-enabled", 4_100_000)):
            self.events.extend(dict(event="output", state=name, head=i, monotonic_ns=when) for i in range(2))
        self.events.sort(key=lambda event: event["monotonic_ns"])

    def test_laptop_wake_needs_fresh_lock_and_unlock_pictures_before_handback(self):
        self.laptop_cycle()
        self.check()
        report = json.loads((self.path / "suspend-resume.json").read_text())
        self.assertTrue(report["verified"])
        self.assertEqual(report["resume_ms"], 8)
        self.assertEqual(report["park_ms"], .1)
        self.assertEqual(report["presentations"]["lock_refresh"], [3, 3])
        self.verify.assert_called_once()

    def test_missing_wake_record_preserves_frame_and_kde_evidence_without_passing(self):
        self.laptop_cycle()
        self.outcome.pop("resume")
        with self.assertRaisesRegex(RuntimeError, "missing verified laptop suspend"):
            self.check()
        report = json.loads((self.path / "suspend-resume.json").read_text())
        self.assertFalse(report["verified"])
        self.assertEqual(report["locked_ns"], 3_000_000)
        self.assertEqual(report["unlocked_ns"], 16_000_000)
        self.assertEqual(report["presentations"]["lock_refresh"], [3, 3])

    def test_second_sleep_during_trial_cannot_pass_as_one_resume(self):
        self.laptop_cycle()
        trial.SUSPEND_COUNT.write_text("2")
        with self.assertRaisesRegex(RuntimeError, "suspended again"):
            self.check()
        self.assertFalse(json.loads((self.path / "suspend-resume.json").read_text())["verified"])

    def test_rejects_missing_suspend_or_delivery_with_a_parked_or_unverified_dock(self):
        self.laptop_cycle()
        for missing in ("suspending", "suspend_ready", "resuming", "resume-verified", "resume-enabled"):
            filtered = [e for e in self.events if e.get("phase", e.get("state")) != missing]
            with self.subTest(missing=missing), self.assertRaises(RuntimeError):
                trial.lock_cycle_evidence(filtered, 3_000_000, 16_000_000, suspend=True)
        self.events.insert(4, dict(event="frame", monotonic_ns=2_500_000, head=0, presentations=1))
        with self.assertRaisesRegex(RuntimeError, "video sent"):
            trial.lock_cycle_evidence(self.events, 3_000_000, 16_000_000, suspend=True)

    def test_only_hands_back_once_both_screens_have_repainted_after_unlock(self):
        self.check()
        report = json.loads((self.path / "lock-cycle.json").read_text())
        self.assertTrue(report["verified"])
        self.assertEqual(report["hidden_ms"], 9)
        self.assertEqual(report["unlocked_before_stop_ms"], 6)
        self.assertEqual(report["presentations"], {"lock_refresh": [3, 3], "unlock_refresh": [3, 3]})
        self.verify.assert_called_once_with(self.path, self.state, "restored")

    def test_glyph_requires_both_rings_and_cannot_relax_the_desktop_guard(self):
        slots = [dict(event="output", head=i % 2, state="lock-glyph", monotonic_ns=2_100_000 + i)
                 for i in range(6)]
        reveal = dict(event="phase", phase="lock_glyph", monotonic_ns=2_900_000)

        def run(extra, enabled=True):
            events = self.events[:2] + extra + self.events[2:]
            return trial.lock_cycle_evidence(events, 3_000_000, 16_000_000, glyph=enabled)

        complete = run(slots + [reveal])
        self.assertEqual(complete["glyph_presentations"], [3, 3])
        self.assertEqual(complete["glyph_shown_ns"], reveal["monotonic_ns"])
        # KDE can pre-empt a partial glyph. The screens must stay covered.
        self.assertIsNone(run(slots[:4])["glyph_shown_ns"])
        with self.assertRaisesRegex(RuntimeError, "rings"):
            run(slots[:5] + [reveal])
        with self.assertRaisesRegex(RuntimeError, "unexpected lock glyph"):
            run(slots, enabled=False)
        with self.assertRaisesRegex(RuntimeError, "video sent"):
            run(slots + [reveal, dict(self.events[3], monotonic_ns=2_950_000)])

    def test_stale_partial_or_disconnected_output_cannot_pass(self):
        for index, change in [(3, dict(captured=False)), (4, dict(changed_strips=2039)),
                              (6, dict(presentations=0)), (11, dict(captured=False)),
                              (15, dict(presentations=0)), (5, dict(event="session_end")),
                              (6, dict(event="output", state="removed")), (8, dict(event="output", state="blanked")),
                              (-3, dict(active_before_stop=[True, False])), (-1, dict(ok=False))]:
            events = self.events.copy()
            events[index] = dict(events[index], **change)
            with self.subTest(index=index), self.assertRaises(RuntimeError):
                trial.lock_cycle_evidence(events, 3_000_000, 16_000_000)
        for locked, unlocked in ((0, 16), (3, 7), (3, 33)):
            with self.assertRaises(RuntimeError):
                trial.lock_cycle_evidence(self.events, locked * 10**6, unlocked * 10**6)
        self.events.insert(2, dict(self.events[3], monotonic_ns=2_500_000))
        with self.assertRaisesRegex(RuntimeError, "video sent"):
            self.check()
        self.assertFalse(json.loads((self.path / "lock-cycle.json").read_text())["verified"])
        self.verify.assert_not_called()

    def test_early_official_restart_cannot_pass(self):
        self.outcome["official_active_ns"] = 15_000_000
        with self.assertRaisesRegex(RuntimeError, "handover"):
            self.check()
        self.verify.assert_not_called()

    def test_late_layout_check_cannot_claim_the_screens_were_connected_while_locked(self):
        self.samples["lock_displayed"]["finished_ns"] = 16_000_001
        with self.assertRaisesRegex(RuntimeError, "during lock_displayed"):
            self.check()
        self.verify.assert_not_called()

    def test_live_checks_use_the_same_cards_and_layout_and_never_reconfigure_x11(self):
        self.state["dual_cards"] = []
        self.mock("same_session", True)
        self.mock("check_dual_cards")
        self.mock("service", dict(ActiveState="inactive", LoadState="masked"))
        x11 = self.mock("outputs", ORIGINAL)
        progress = trial.TrialProgress(self.path, self.state)
        progress.sample_layout("lock_displayed")
        self.assertNotIn("error", progress.layout_checks["lock_displayed"])
        x11.return_value = [PANEL, DELL, dict(BENQ, x=200)]
        progress.sample_layout("unlock_displayed")
        self.assertIn("layout changed", progress.layout_checks["unlock_displayed"]["error"])
        self.command.assert_not_called()

    def repeated(self, *, gap_s=900, mode="idle", active_ms=12_000):
        self.state.update(repeat_lock=mode, dual_cards=[])
        if mode == "idle":
            self.state["idle_timeout_s"] = 900
        shift = int(gap_s * 1e9) + 13_000_000
        hold = (active_ms - 13) * 1_000_000
        self.outcome.update(restored=True, service_result="success", official_active_ns=shift+hold+6_000_000_000)
        self.mock("kde_idle_timeout", 900)
        self.samples = [self.samples, {phase: {k: ts + shift + (hold if phase == "unlock_displayed" else 0)
                                             for k, ts in sample.items()}
                                      for phase, sample in self.samples.items()}]
        self.signals = [(3_000_000, 0), 16_000_000, (3_000_000 + shift, 900_050), 16_000_000 + shift + hold, None]
        self.events = (self.events[:-3]
                       + [dict(e, monotonic_ns=e["monotonic_ns"] + shift
                               + (hold if e["monotonic_ns"] >= 17_000_000 else 0)) for e in self.events[1:-3]]
                       + [dict(e, monotonic_ns=e["monotonic_ns"] + shift + hold + 5_000_000_000)
                          for e in self.events[-3:]])
        self.events[-1:-1] = [dict(event="gpu_totals", head=i, validation_errors=0,
                                   monotonic_ns=self.events[-1]["monotonic_ns"]) for i in (0, 1)]
        self.report_path = self.path / "repeat-lock.json"

    def check_repeated(self):
        (self.path / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in self.events))
        receive = Mock(side_effect=self.signals)
        with patch("builtins.print"):
            trial.check_repeat_lock(self.path, self.state, self.outcome, receive, self.samples)
        self.assertEqual([c.args[0] for c in receive.call_args_list], ["locked", "unlocked"] * 2 + ["finished"])
        return json.loads(self.report_path.read_text())

    def test_second_lock_follows_the_real_idle_timeout(self):
        self.repeated()
        report = self.check_repeated()
        self.assertTrue(report["verified"])
        self.assertEqual(report["between_ms"], 900_000)
        self.assertEqual(report["cycles"][1]["active_ms"], 12_000)
        self.assertIsNone(report["authentication_verified"])
        self.assertEqual(report["observations"][1]["idle_ms"], 900_050)
        for cycle in report["cycles"]:
            self.assertEqual(cycle["presentations"], dict(lock_refresh=[3, 3], unlock_refresh=[3, 3]))
            self.assertEqual(cycle["lock_ms"], 8)
            self.assertEqual(cycle["hidden_ms"], 9)
        self.verify.assert_called_once()

    def test_two_manual_locks_never_claim_idle(self):
        self.repeated(gap_s=10, mode="manual")
        self.signals[2] = (self.signals[2][0], 200)
        report = self.check_repeated()
        self.assertTrue(report["verified"])
        self.assertEqual(report["second"], "manual")
        self.assertIsNone(report["idle_timeout_s"])
        trial.kde_idle_timeout.assert_not_called()

    def test_brief_automatic_lock_does_not_pass_even_with_fresh_images(self):
        self.repeated(active_ms=4790)
        with self.assertRaisesRegex(RuntimeError, "automatic lock screen lasted 4.79s"):
            self.check_repeated()
        report = json.loads(self.report_path.read_text())
        self.assertFalse(report["verified"])
        self.assertEqual(report["cycles"][1]["active_ms"], 4790)
        self.assertIsNone(report["authentication_verified"])
        self.verify.assert_called_once()

    def test_idle_lock_for_the_first_step_cannot_replace_the_manual_lock(self):
        self.repeated()
        self.signals[0] = (self.signals[0][0], 900_050)
        with self.assertRaisesRegex(RuntimeError, "manual step is unconfirmed"):
            self.check_repeated()

    def test_cancel_before_lock_reports_missing_steps_instead_of_a_repaint_error(self):
        self.repeated()
        self.signals = [RuntimeError("no lock observed")]
        self.events = [self.events[0], *self.events[-5:]]
        with self.assertRaisesRegex(RuntimeError, "Observed 0 of 2"):
            self.check_repeated()
        self.assertFalse(json.loads(self.report_path.read_text())["verified"])

    def test_short_idle_run_needs_a_minute_of_idle_and_full_setting_restoration(self):
        self.repeated(gap_s=60)
        saved = dict(autolock=True, timeout_s=900, original="inherited")
        self.state.update(idle_timeout_s=60, original_idle_policy=saved)
        self.signals[2] = (self.signals[2][0], 60_050)
        policy = self.mock("idle_policy", saved)
        with self.assertRaisesRegex(RuntimeError, "missing confirmation"):
            self.check_repeated()
        self.outcome["idle_timeout_restored_s"] = 900
        report = self.check_repeated()
        self.assertTrue(report["verified"])
        self.assertEqual(report["idle_timeout_s"], 60)
        self.assertEqual(report["idle_timeout_restored_s"], 900)
        policy.return_value = dict(saved, original="15")
        with self.assertRaisesRegex(RuntimeError, "differ after recovery"):
            self.check_repeated()
        trial.kde_idle_timeout.assert_not_called()

    def test_manual_or_inhibited_second_lock_cannot_pass_as_idle(self):
        self.repeated()
        for duration in (15, 897_000, 915_000):
            self.signals[2] = (self.signals[2][0], duration)
            with self.subTest(duration=duration), self.assertRaisesRegex(RuntimeError, "idle timeout"):
                self.check_repeated()
            self.assertFalse(json.loads(self.report_path.read_text())["verified"])
        self.signals[2] = (self.signals[2][0], 900_000)
        trial.kde_idle_timeout.return_value = 60
        with self.assertRaisesRegex(RuntimeError, "policy changed"):
            self.check_repeated()

    def test_stale_idle_duration_after_quick_relock_is_rejected(self):
        self.repeated(gap_s=3)
        with self.assertRaisesRegex(RuntimeError, "idle timeout"):
            self.check_repeated()

    def test_repeated_lock_matches_activation_to_its_own_refresh(self):
        self.repeated(gap_s=930)
        self.signals[2] = (self.signals[2][0] - 30_000_000_000, 900_000)
        with self.assertRaisesRegex(RuntimeError, "stale KDE signal"):
            self.check_repeated()

    def test_missing_second_idle_lock_does_not_lose_the_first_observations(self):
        self.repeated()
        self.signals = self.signals[:2] + [RuntimeError("missing idle lock")]
        self.outcome["service_result"] = "exit-code"
        self.events[-1].update(ok=False, error="time limit reached")
        with self.assertRaisesRegex(RuntimeError, "time limit reached"):
            self.check_repeated()
        report = json.loads(self.report_path.read_text())
        self.assertFalse(report["verified"])
        self.assertEqual(report["observer_error"], "missing idle lock")
        self.assertEqual(report["observations"], [dict(locked_ns=3_000_000, idle_ms=0, unlocked_ns=16_000_000)])

    def test_early_exit_cannot_certify_second_unlock(self):
        self.repeated()
        for event in self.events[-5:]:
            event["monotonic_ns"] -= 4_000_000_000
        with self.assertRaisesRegex(RuntimeError, "five-second"):
            self.check_repeated()

    def test_glyph_is_filled_independently_for_each_lock(self):
        self.repeated()
        self.state["lock_glyph"] = True
        for index in reversed([i for i, e in enumerate(self.events) if e.get("phase") == "lock_hidden"]):
            when = self.events[index]["monotonic_ns"]
            self.events[index+1:index+1] = [
                *(dict(event="output", head=i % 2, state="lock-glyph", monotonic_ns=when+i+1) for i in range(6)),
                dict(event="phase", phase="lock_glyph", monotonic_ns=when+7)]
        report = self.check_repeated()
        self.assertEqual([c["glyph_presentations"] for c in report["cycles"]], [[3, 3], [3, 3]])
        self.events.pop(max(i for i, e in enumerate(self.events) if e.get("state") == "lock-glyph"))
        with self.assertRaisesRegex(RuntimeError, "rings"):
            self.check_repeated()

    def test_bad_second_cycle_cannot_reuse_first_cycle_evidence(self):
        self.repeated()
        displays = [i for i, e in enumerate(self.events) if e.get("phase") == "lock_refresh"]
        for index, change in ((displays[1]+1, dict(changed_strips=0)), (displays[1]+4, dict(presentations=0)),
                              (displays[1]+4, dict(event="session_end")), (displays[1]+9, dict(captured=False)),
                              (-3, dict(validation_errors=1))):
            original = self.events[index]
            self.events[index] = dict(original, **change)
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                self.check_repeated()
            self.events[index] = original
        self.samples[1]["lock_displayed"] = self.samples[0]["lock_displayed"]
        with self.assertRaisesRegex(RuntimeError, "during lock_displayed"):
            self.check_repeated()
        self.verify.assert_not_called()

    def test_idle_checks_reject_extra_or_missing_locks_and_early_handback(self):
        self.repeated()
        self.outcome["official_active_ns"] = 1
        with self.assertRaisesRegex(RuntimeError, "handover"):
            self.check_repeated()
        self.assertFalse(json.loads(self.report_path.read_text())["verified"])
        self.events.insert(-5, dict(event="phase", phase="lock_hidden",
                                    monotonic_ns=self.events[-5]["monotonic_ns"]))
        with self.assertRaisesRegex(RuntimeError, "unexpected lock_hidden"):
            self.check_repeated()
        self.events = self.events[:18] + self.events[-5:]
        with self.assertRaisesRegex(RuntimeError, "unexpected outputs_blanked"):
            self.check_repeated()

    def test_progress_collects_four_independent_desktop_checks_and_prompts(self):
        self.repeated()
        self.mock("same_session", True)
        guard = self.mock("session_command")
        self.mock("check_dual_cards")
        self.mock("service", dict(ActiveState="inactive", LoadState="masked"))
        self.mock("outputs", ORIGINAL)
        progress = trial.TrialProgress(self.path, self.state)
        (self.path / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in self.events))
        with patch("builtins.print") as output:
            progress.poll()
            progress.poll()
        self.assertEqual([c.args[1][3] for c in guard.call_args_list], ["check-locked", "check"] * 2)
        self.assertEqual(len(progress.layout_checks), 2)
        for checks in progress.layout_checks:
            self.assertEqual(set(checks), {"lock_displayed", "unlock_displayed"})
            self.assertTrue(all("error" not in c for c in checks.values()))
        messages = [c.args[0] for c in output.call_args_list]
        self.assertEqual(sum("STEP 1 of 2" in m and "10 seconds" in m for m in messages), 1)
        self.assertEqual(sum("STEP 2 of 2" in m and "10 seconds" in m for m in messages), 1)
        self.assertEqual(sum("15 minutes" in m for m in messages), 1)
        self.assertEqual(sum("second unlock" in m for m in messages), 1)
        self.command.assert_not_called()


class SleepWakeTests(Cases):
    def setUp(self):
        super().setUp()
        self.state.update(dual=True, sleep_wake=True, dual_cards=[
            dict(self.state["selected"], edid=DELL["edid"]), dict(card=3, edid=BENQ["edid"],
                                                                inode=234, connector="card3-DVI-I-1")])
        trial.save_snapshot(self.path, self.state)
        trial.stage_helper(self.path)
        self.enterContext(patch.object(trial, "HERE", self.path))
        self.enterContext(patch.dict(os.environ, VINO_TRIAL_DIR=str(self.path), VINO_SUPERVISED="1"))
        self.layout = self.mock("verify_dual_layout")
        self.login = self.mock("login_session", SESSION)
        self.mock("monotonic_ns", module=trial.time, side_effect=lambda: int(self.clock * 1e9))
        self.power = "On"
        self.actions = []
        self.marker = self.path / ".wake-pending"
        self.report = self.path / "sleep-wake.json"
        self.session = self.mock("session_command", side_effect=self.xset)
        self.frames = self.records()
        self.write_events()

    def xset(self, state, args, timeout):
        if args == ["/usr/bin/env", "LC_ALL=C", "/usr/bin/xset", "q"]:
            return Mock(stdout=f"DPMS is Enabled\n  Monitor is {self.power}\n")
        self.assertIn(args[-1], ("on", "off"))
        self.assertEqual(args[:-1], ["/usr/bin/xset", "dpms", "force"])
        self.assertTrue(self.marker.is_file())
        self.actions.append((self.clock, args[-1]))
        self.power = args[-1].title()

    @staticmethod
    def records():
        def status(i, t, name):
            return dict(event="output", monotonic_ns=int(t * 1e9), state=name, head=i)

        frames = [status(0, 1, "enabled"), status(1, 2, "enabled"),
                  status(1, 6.01, "blanked"), status(0, 6.02, "blanked"),
                  status(0, 14.1, "enabled"), status(1, 14.2, "enabled")]
        for n in range(3):
            for i in range(2):
                frames.append(dict(event="frame", head=i, monotonic_ns=int((14.3 + n * .03 + i * .01) * 1e9),
                                   changed_strips=2040 if not n else 0, captured=not n, presentations=1))
        frames.extend([status(0, 14.4, "wake-repainted"), status(1, 14.5, "wake-repainted"),
                       status(0, 14.6, "identity-confirmed"), status(1, 14.7, "identity-timeout"),
                       status(1, 15.0, "identity-confirmed")])
        return frames

    def write_events(self):
        (self.path / "events.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in self.frames) + '{"event":"partial')

    def test_timed_check_waits_for_both_repaints_and_rechecks_layout(self):
        # Exercise the CLI entry point and copied files used by the live worker.
        helper = self.path / "helper.py"
        spec = importlib.util.spec_from_file_location("staged", helper)
        staged = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(staged)
        with patch.object(staged.sys, "argv", [str(helper), "sleep-wake", str(self.path)]), \
                patch.object(staged, "command", self.command), \
                patch.object(staged, "login_session", self.login), \
                patch.object(staged, "session_command", self.session), \
                patch.object(staged, "verify_dual_layout", self.layout):
            staged.main()
        data = json.loads(self.report.read_text())
        self.assertEqual(self.actions, [(6, "off"), (14, "on")])
        self.assertFalse(self.marker.exists())
        self.assertEqual([h["repaint_ms"] for h in data["heads"]], [400, 500])
        self.assertEqual([h["identity_ms"] for h in data["heads"]], [600, 1000])
        self.assertTrue(data["verified"])
        self.assertEqual(self.layout.call_count, 2)
        self.command.assert_not_called()

    def test_sleep_is_explicit_and_restricted_to_the_staged_supervised_dual_worker(self):
        self.assertTrue(json.loads((self.path / "selection.json").read_text())["sleep_wake"])
        for key in ("sleep_wake", "dual", "takeover"):
            trial.save(self.path / "state.json", dict(self.state, **{key: False}))
            with self.assertRaisesRegex(RuntimeError, "opted-in"):
                trial.sleep_wake(self.path)
        trial.save(self.path / "state.json", self.state)
        with patch.dict(os.environ, VINO_SUPERVISED="0"), self.assertRaisesRegex(RuntimeError, "supervised"):
            trial.sleep_wake(self.path)
        self.session.assert_not_called()

    def test_missing_dpms_inactive_session_and_existing_sleep_do_not_force_changes(self):
        self.session.side_effect = None
        for bad in ("DPMS is Disabled\nMonitor is On", "Server does not have the DPMS Extension",
                    "DPMS is Enabled\nMonitor is Off"):
            self.session.return_value = Mock(stdout=bad)
            with self.assertRaisesRegex(RuntimeError, "expected"):
                trial.sleep_wake(self.path)
            self.assertFalse(self.marker.exists())
        self.session.side_effect = self.xset
        self.login.return_value = dict(SESSION, Active="no")
        with self.assertRaisesRegex(RuntimeError, "desktop changed"):
            trial.sleep_wake(self.path)
        self.assertFalse(self.actions)

    def test_force_off_timeout_still_wakes_without_waiting_eight_seconds(self):
        def timeout(*args, **kwargs):
            result = self.xset(*args, **kwargs)
            if args[1][-1] == "off":
                raise RuntimeError("injected X11 timeout")
            return result
        self.session.side_effect = timeout
        with self.assertRaisesRegex(RuntimeError, "injected"):
            trial.sleep_wake(self.path)
        self.assertEqual(self.actions, [(6, "off"), (6, "on")])
        self.assertFalse(self.marker.exists())
        self.assertFalse(json.loads(self.report.read_text())["verified"])

    def test_new_locked_or_inactive_session_is_never_forced_awake(self):
        for changed in (dict(Leader="200"), dict(LockedHint="yes"), dict(Active="no")):
            self.login.side_effect = [SESSION, dict(SESSION, **changed)]
            self.power = "On"
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                trial.sleep_wake(self.path)
            self.assertTrue(self.marker.exists())
        self.assertEqual([action for _, action in self.actions], ["off"] * 3)

    def test_manual_wake_does_not_send_another_power_command_or_pass_as_automatic(self):
        def wake_early(seconds):
            self.advance(seconds)
            if seconds == 8:
                self.power = "On"
        with patch.object(trial.time, "sleep", side_effect=wake_early), self.assertRaisesRegex(RuntimeError, "before"):
            trial.sleep_wake(self.path)
        self.assertEqual(self.actions, [(6, "off")])
        self.assertFalse(self.marker.exists())
        self.assertFalse(json.loads(self.report.read_text())["verified"])

    def test_restoration_or_a_repaint_on_one_screen_alone_cannot_pass(self):
        self.frames = [e for e in self.frames if e["head"] != 1 or e.get("state") != "wake-repainted"]
        self.write_events()
        with self.assertRaisesRegex(RuntimeError, "head 1 repaint"):
            trial.sleep_wake(self.path)
        self.assertLess(self.clock, 21)
        self.assertFalse(json.loads(self.report.read_text())["verified"])

    def test_identity_reply_before_enable_cannot_confirm_a_waking_monitor(self):
        self.frames.pop()
        self.frames.insert(4, dict(event="output", head=1, monotonic_ns=10_000_000_000,
                                   state="identity-confirmed"))
        self.write_events()
        with self.assertRaisesRegex(RuntimeError, "head 1 identity"):
            trial.sleep_wake(self.path)
        self.assertFalse(json.loads(self.report.read_text())["verified"])

    def test_stale_partial_early_or_interrupted_wake_cannot_pass(self):
        for i, change in [(6, dict(captured=False)), (6, dict(changed_strips=2039)),
                          (3, dict(state="removed")), (5, dict(monotonic_ns=12_000_000_000)),
                          (7, dict(event="session_end")), (11, dict(presentations=0))]:
            with self.subTest(change=change):
                events = self.records()
                events[i].update(change)
                with self.assertRaises(RuntimeError):
                    trial.wake_evidence(events, 6_000_000_000, 14_000_000_000)


class GpuFaultTests(Cases):
    def setUp(self):
        super().setUp()
        self.state.update(service={"InvocationID": "original"}, dual=True, gpu_fault="encode-error")
        self.events = [dict(event="frame", head=i, bytes=32, presentations=1, monotonic_ns=100 + i)
                       for i in (0, 1)]
        self.events += [dict(event="dual_ready", monotonic_ns=200),
                        dict(event="outputs_blanked", active_before_stop=[True, True], monotonic_ns=4_000_000_001),
                        dict(event="gpu_totals", head=0, validation_errors=0),
                        dict(event="gpu_totals", head=1, validation_errors=0),
                        dict(event="exit", ok=False, error="head 1: video frame: injected GPU failure at encode",
                             monotonic_ns=4_000_000_002)]
        self.marker = dict(fault="encode-error", stage="encode", head=1, monotonic_ns=4_000_000_000)
        self.outcome = dict(service_result="exit-code", exit_code="exited", exit_status="1",
                            post_stop_ns="4200000000", recovery_started_ns=4_300_000_000, release_verified=True,
                            official_invocation="second", official_active_ns=4_400_000_000, restored=True,
                            recovery_ns=5_000_000_000)
        self.mock("monotonic_ns", module=trial.time, side_effect=lambda: 5_000_000_000 + int(1e9 * self.clock))
        self.mock("login_session", SESSION)
        self.mock("official_outputs", ORIGINAL)
        self.mock("session_command")
        self.driver = self.mock("require_official", {"InvocationID": "second"})
        self.restarts = self.mock("properties", {"NRestarts": "0"})
        self.report = self.path / "gpu-fault.json"

    def verify(self, *, marker=True, tail=b"", **kwargs):
        if marker:
            trial.save(self.path / "gpu-fault-marker.json", self.marker)
        (self.path / "events.jsonl").write_bytes(b"".join(
            json.dumps(e).encode() + b"\n" for e in self.events) + tail)
        with patch("builtins.print"):
            return trial.check_gpu_fault(self.path, self.state, self.outcome, **kwargs)

    def test_gpu_fault_proves_both_frames_error_then_stable_handback(self):
        result = self.verify()
        self.assertEqual(result, json.loads(self.report.read_text()))
        self.assertTrue(result["verified"])
        self.assertEqual(result["time_to_stop_s"], .2)
        self.assertEqual(result["time_to_restoration_s"], 1.0)
        self.assertGreaterEqual(self.clock, 4.9)
        self.driver.assert_called_once()

    def test_gpu_fault_never_counts_a_missed_trigger_or_interruption(self):
        with self.assertRaisesRegex(RuntimeError, "never injected"):
            self.verify(marker=False)
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.verify(interrupted=True)
        self.outcome["lock_wait"] = {"status": "locked"}
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.verify()
        self.assertFalse(json.loads(self.report.read_text())["verified"])
        self.driver.assert_not_called()

    def test_gpu_fault_requires_the_requested_termination_and_ordered_recovery(self):
        for change in (dict(service_result="success"), dict(exit_status="2"), dict(exit_code="killed"),
                       dict(post_stop_ns="1"), dict(release_verified=False), dict(official_active_ns=1),
                       dict(recovery_ns=55_000_000_000), dict(official_invocation="original")):
            with self.subTest(change=change), patch.dict(self.outcome, change), self.assertRaises(RuntimeError):
                self.verify()
        for change in (dict(monotonic_ns=1), dict(head=2), dict(stage="compare"), dict(fault="crash")):
            with self.subTest(change=change), patch.dict(self.marker, change), self.assertRaises(RuntimeError):
                self.verify()
        self.assertFalse(json.loads(self.report.read_text())["verified"])

    def test_gpu_fault_rejects_missing_frames_late_submissions_and_unrelated_failures(self):
        for i, change in ((0, dict(presentations=0)), (1, dict(head=0)), (2, dict(event="session_end")),
                          (3, dict(active_before_stop=[True, False])), (4, dict(validation_errors=1)),
                          (5, dict(head=0)), (6, dict(error="USB failure")), (6, dict(ok=True))):
            with self.subTest(change=change), patch.dict(self.events[i], change), self.assertRaises(RuntimeError):
                self.verify()
        self.events.append(dict(self.events[1], monotonic_ns=4_000_000_001))
        with self.assertRaisesRegex(RuntimeError, "frame submitted"):
            self.verify()

    def test_gpu_fault_watchdog_and_crash_cannot_pass_for_one_another(self):
        self.events = self.events[:3]
        self.outcome.update(service_result="watchdog", exit_code="killed", exit_status="KILL")
        self.state["gpu_fault"] = self.marker["fault"] = "encode-hang"
        self.assertTrue(self.verify(tail=b'{"event":')['verified'])
        self.state["gpu_fault"] = self.marker["fault"] = "crash"
        with self.assertRaisesRegex(RuntimeError, "termination"):
            self.verify()
        self.outcome["service_result"] = "signal"
        self.assertTrue(self.verify()["verified"])

    def test_gpu_fault_rejects_another_restart_or_wrong_session(self):
        self.restarts.return_value = {"NRestarts": "1"}
        with self.assertRaisesRegex(RuntimeError, "restarted"):
            self.verify()
        self.restarts.return_value = {"NRestarts": "0"}
        self.driver.return_value = {"InvocationID": "third"}
        with self.assertRaisesRegex(RuntimeError, "restarted"):
            self.verify()
        with patch.object(trial, "same_session", return_value=False), self.assertRaisesRegex(RuntimeError, "session"):
            self.verify()
        self.assertFalse(json.loads(self.report.read_text())["verified"])


class RestoreTests(Cases):
    def setUp(self):
        super().setUp()
        self.mock("docks", {"3-1.4": IDENTITY}, display)
        self.mock("cards", [], display)
        self.interfaces = self.mock("interface_bindings", module=display,
                                     side_effect=lambda _: OFFICIAL if self.official else AUDIO)
        self.desktop = self.mock("desktop_command")
        self.x11 = self.mock("outputs", ORIGINAL)
        self.login = self.mock("login_session", SESSION)
        self.compositor = self.mock("compositor_active", True)
        self.official = False
        self.command.side_effect = self.run_command
        self.mock("service", side_effect=self.service)

    def service(self):
        return dict(ActiveState="active" if self.official else "inactive",
                    LoadState="masked" if trial.MASK.is_symlink() else "loaded",
                    ActiveEnterTimestampMonotonic="50000", InvocationID="replacement",
                    MainPID="25" if self.official else "0", UnitFileState="static")

    def run_command(self, args, **kwargs):
        if args[:2] == ["systemctl", "start"]:
            self.assertFalse(trial.MASK.is_symlink())
            self.official = True
        elif args != ["systemctl", "daemon-reload"]:
            raise AssertionError(f"unexpected command {args}")
        return subprocess.CompletedProcess(args, 0, "", "")

    def restore(self, *, failure=None):
        if not (self.path / "original.json").exists():
            trial.save_snapshot(self.path, self.state)
        if failure:
            with self.assertRaisesRegex(RuntimeError, failure):
                trial.recover(self.path)
        else:
            trial.recover(self.path)
        result = json.loads((self.path / "recovery.json").read_text())
        self.assertEqual(result["restored"], result["recovery"] == "complete")
        return result

    def stage_sleep_pipes(self):
        for key in ("PM_IN", "PM_OUT", "SLEEP_HOOK"):
            self.enterContext(patch.object(trial, key, self.path / key))
        self.enterContext(patch.object(trial, "SLEEP_OWNER", os.geteuid()))
        trial.SLEEP_HOOK.touch()
        trial.PM_IN.write_bytes(b"R\n")
        trial.PM_IN.chmod(0o644)

    def test_sleep_hook_file_is_saved_before_unmasking_and_both_pipes_verified(self):
        self.stage_sleep_pipes()
        self.state.update(sleep_pipes=True, suspend_resume=True, suspend_count=4)
        trial.save_snapshot(self.path, self.state)
        trial.mask_service(self.path, self.state)
        resume = dict(suspend_count=5, checked_ns=3_500_000, slept_ms=8000, address_changed=False)
        trial.save(self.path / "state.json", dict(self.state, released=True, resume=resume))

        def command(args, **kwargs):
            if args == ["systemctl", "daemon-reload"]:
                self.assertFalse(trial.PM_IN.exists())
                self.assertEqual((self.path / "sleep-hook-message").read_bytes(), b"R\n")
            if args[:2] == ["systemctl", "start"]:
                os.mkfifo(trial.PM_IN)
                os.mkfifo(trial.PM_OUT)
            return self.run_command(args, **kwargs)

        self.command.side_effect = command
        result = self.restore()
        self.assertTrue(result["sleep_message_saved"])
        self.assertEqual(result["sleep_pipes"], "restored")
        self.assertEqual(result["resume"], resume)
        trial.require_sleep_pipes()
        self.assertTrue(result["restored"])

    def test_unrecognised_sleep_path_stays_in_place_and_driver_still_starts(self):
        self.stage_sleep_pipes()
        self.state.update(sleep_pipes=True)
        trial.save_snapshot(self.path, self.state)
        trial.mask_service(self.path, self.state)
        trial.save(self.path / "state.json", dict(self.state, released=True))
        trial.PM_IN.write_bytes(b"X\n")
        result = self.restore(failure="unrecognised DisplayLink sleep message")
        self.assertFalse(result["restored"])
        self.assertTrue(self.official)
        self.assertFalse(trial.MASK.is_symlink())
        self.assertEqual(trial.PM_IN.read_bytes(), b"X\n")
        self.assertFalse((self.path / "sleep-hook-message").exists())

    def test_repair_never_moves_a_pipe_symlink_hardlink_or_changed_message(self):
        self.stage_sleep_pipes()
        trial.mask_service(self.path, self.state)
        self.state["repair_message"] = trial.sleep_message()
        other = self.path / "other"
        trial.PM_IN.rename(other)
        trial.PM_IN.symlink_to(other)
        with self.assertRaisesRegex(RuntimeError, "unexpected DisplayLink"):
            trial.preserve_sleep_message(self.path, self.state)
        trial.PM_IN.unlink()
        os.link(other, trial.PM_IN)
        with self.assertRaisesRegex(RuntimeError, "unexpected DisplayLink"):
            trial.preserve_sleep_message(self.path, self.state)
        trial.PM_IN.unlink()
        os.mkfifo(trial.PM_IN)
        with self.assertRaisesRegex(RuntimeError, "unexpected DisplayLink"):
            trial.preserve_sleep_message(self.path, self.state)
        trial.PM_IN.unlink()
        trial.PM_IN.write_bytes(b"S\n")
        trial.PM_IN.chmod(0o600)
        with self.assertRaisesRegex(RuntimeError, "changed during repair"):
            trial.preserve_sleep_message(self.path, self.state)
        self.assertEqual(other.read_bytes(), b"R\n")
        self.assertEqual(trial.PM_IN.read_bytes(), b"S\n")

    def test_sleep_repair_uses_supervised_official_restart_without_running_vino(self):
        self.stage_sleep_pipes()
        os.mkfifo(trial.PM_OUT)
        self.official = True
        self.state.update(dual=True, takeover=False, dual_cards=[
            dict(self.state["selected"], edid=DELL["edid"]),
            dict(card=3, inode=124, connector="card3-DVI-I-1", edid=BENQ["edid"])])
        directory = self.path / "repair"
        directory.mkdir()
        self.mock("mkdtemp", str(directory), trial.tempfile)
        self.mock("verify_original")
        self.mock("session_command")
        self.mock("wait_for_release")

        def command(args, **kwargs):
            if args[0] == "systemd-run":
                self.assertIn(f"ExecStopPost=/usr/bin/python3 {directory}/helper.py recover-start {directory}", args)
                self.assertEqual(args[-2:], ["prepare", directory])
                self.assertFalse((directory / "worker").exists())
                trial.prepare(directory)
                self.assertTrue(trial.MASK.is_symlink())
                with patch.dict(os.environ, VINO_SERVICE_RESULT="success"):
                    trial.recover(directory)
            elif args[:2] == ["systemctl", "stop"]:
                self.assertTrue(trial.MASK.is_symlink())
                trial.PM_OUT.unlink()
                self.official = False
            elif args[:2] == ["systemctl", "show"]:
                return subprocess.CompletedProcess(args, 0, "0", "")
            elif args[0] == "pgrep":
                return subprocess.CompletedProcess(args, 1, "", "")
            else:
                if args[:2] == ["systemctl", "start"]:
                    os.mkfifo(trial.PM_IN)
                    os.mkfifo(trial.PM_OUT)
                return self.run_command(args, **kwargs)
            return subprocess.CompletedProcess(args, 0, "", "")

        self.command.side_effect = command
        with patch("builtins.print"):
            trial.repair_sleep_pipes(self.state)
            self.assertTrue(self.official)
            self.assertEqual((directory / "sleep-hook-message").read_bytes(), b"R\n")
            self.assertTrue((directory / "complete").exists())
            self.desktop.assert_not_called()
            self.command.reset_mock()
            trial.repair_sleep_pipes(self.state)
            self.command.assert_not_called()

    def test_recovery_wakes_only_an_interrupted_power_test_and_still_restores_driver(self):
        self.state["sleep_wake"] = True
        marker = self.path / ".wake-pending"
        marker.touch()
        self.mock("display_power", side_effect=["Off", "On"])
        session = self.mock("session_command")
        restored = self.restore()
        self.assertTrue(restored["restored"])
        self.assertTrue(self.official)
        self.assertFalse(marker.exists())
        self.assertEqual(restored["display_wake"], "on")
        self.assertEqual(session.call_args.args[1], ["/usr/bin/xset", "dpms", "force", "on"])

    def test_lock_restores_official_driver_while_session_remains_locked(self):
        self.state.update(lock_check=True, dual=True, dual_cards=[
            dict(self.state["selected"], edid=DELL["edid"]),
            dict(card=3, inode=124, connector="card3-DVI-I-1", edid=BENQ["edid"])])
        self.login.return_value = dict(SESSION, LockedHint="yes")
        self.mock("monotonic_ns", module=trial.time, side_effect=lambda: int(self.clock * 1e9))
        session = self.mock("session_command")
        result = self.restore()
        self.assertEqual(result["official"], "active")
        self.assertTrue(result["restored"])
        self.assertEqual(result["official_active_ns"], 50_000_000)
        self.assertEqual(result["official_invocation"], "replacement")
        self.assertEqual(result["recovery_ns"], int(self.clock * 1e9))
        self.assertLess(self.clock, 2)
        self.desktop.assert_not_called()
        session.assert_not_called()

    def stage_lock_exit(self, *, check=True):
        self.state.update(lock_check=check, dual=True, dual_cards=[
            dict(self.state["selected"], edid=DELL["edid"]),
            dict(card=3, inode=124, connector="card3-DVI-I-1", edid=BENQ["edid"])])
        trial.save_snapshot(self.path, self.state)
        trial.mask_service(self.path, self.state)
        (self.path / ".lock-pending").touch()

    def test_official_service_stays_masked_until_kde_confirms_activation(self):
        self.stage_lock_exit()

        def delayed_lock(state, args, timeout):
            self.assertEqual(args, trial.session_guard(state, "wait-lock", self.path))
            self.assertLessEqual(timeout, 5)
            self.assertTrue(trial.MASK.is_symlink())
            self.assertFalse(self.official)
            self.advance(2.078772304)
            self.login.return_value = dict(SESSION, LockedHint="yes")
            return Mock(stdout="locked\n")

        wait = self.mock("session_command", side_effect=delayed_lock)
        result = self.restore()
        wait.assert_called_once()
        self.assertTrue(result["restored"])
        self.assertEqual(result["lock_wait"]["status"], "locked")
        self.assertAlmostEqual(result["lock_wait"]["elapsed_ms"], 2078.772304)
        self.assertEqual(result["official"], "active")
        self.assertFalse(trial.MASK.is_symlink())

    def test_regular_dual_trial_also_waits_for_the_locker_on_lock_exit(self):
        self.stage_lock_exit(check=False)
        wait = self.mock("session_command", Mock(stdout="locked"))
        result = self.restore()
        wait.assert_called_once()
        self.assertTrue(result["restored"])
        self.assertEqual(result["lock_wait"]["status"], "locked")

    def test_stalled_locker_cannot_strand_service_mask_or_hold_recovery_open(self):
        self.stage_lock_exit()
        self.mock("session_command", side_effect=subprocess.TimeoutExpired("wait-lock", 5))
        result = self.restore()
        self.assertTrue(self.official)
        self.assertTrue(result["restored"])
        self.assertFalse(trial.MASK.is_symlink())
        self.assertEqual(result["lock_wait"]["status"], "timeout")

    def test_failed_session_check_does_not_block_independent_recovery(self):
        self.stage_lock_exit()
        self.mock("session_command", side_effect=RuntimeError("session changed"))
        result = self.restore()
        self.assertTrue(result["restored"])
        self.assertTrue(self.official)
        self.assertEqual(result["lock_wait"]["status"], "unavailable")

    def test_failed_wake_is_reported_without_blocking_official_driver_restoration(self):
        self.state["sleep_wake"] = True
        (self.path / ".wake-pending").touch()
        self.mock("display_power", side_effect=RuntimeError("X11 unavailable"))
        outcome = self.restore(failure="display wake")
        self.assertTrue(self.official)
        self.assertIn("display wake: X11 unavailable", outcome["errors"])

    def test_late_benq_reconciles_twice_and_leaves_unrelated_hdmi_alone(self):
        laptop = dict(PANEL, x=0, y=0)
        right = dict(DELL, name="renumbered", x=0)
        first = [laptop, right, HDMI]
        waiting = [PANEL, dict(right, x=1920), HDMI]
        final = [*waiting, dict(BENQ, name="DP-late")]
        self.x11.side_effect = [first, waiting, [*waiting, dict(BENQ, name="DP-late", mode=None)], final, final]
        result = self.restore()
        self.assertTrue(result["restored"])
        self.assertEqual(self.desktop.call_count, 2)
        first, second = [call.args[1] for call in self.desktop.call_args_list]
        self.assertIn("renumbered", first)
        self.assertIn("DP-late", second)
        self.assertNotIn("HDMI", first + second)
        self.assertEqual(self.command.call_count, 1)

    def test_permanent_absence_uses_remaining_panel_and_right_display(self):
        # With the left panel gone, the laptop is the new leftmost screen.
        partial = [dict(PANEL, x=0), dict(DELL, x=960)]
        self.x11.side_effect = lambda _: [dict(PANEL, x=0, y=0), dict(DELL, mode=None)] if not self.clock else partial
        result = self.restore()
        self.assertEqual(result["missing"], ["DVI-left"])
        self.assertEqual(result["recovery"], "partial")
        self.desktop.assert_called_once()
        self.assertIn("DVI-right", self.desktop.call_args.args[1])
        self.assertLess(self.clock, 45)
        self.assertGreater(self.clock, 18)
        self.x11.side_effect = None
        self.assertTrue(self.restore()["restored"])
        self.assertEqual(self.command.call_count, 1)

    def test_undock_keeps_panel_primary_and_enables_official_hotplug(self):
        display.docks.return_value = {}
        self.x11.return_value = [dict(PANEL, x=0, y=0)]
        result = self.restore()
        self.assertEqual(result["recovery"], "partial")
        self.assertIn("dock", result["missing"])
        self.assertEqual(result["official"], "hotplug enabled")
        self.command.assert_not_called()
        self.desktop.assert_not_called()

    def test_usb_enumeration_race_cannot_prevent_displaylink_recovery(self):
        display.docks.side_effect = [display.InventoryChanged(), *[{self.state["dock"]: IDENTITY}] * 5]
        result = self.restore()
        self.assertTrue(result["restored"])
        self.assertEqual(result["official"], "active")
        self.assertEqual(sum(call.args[0][:2] == ["systemctl", "start"]
                             for call in self.command.call_args_list), 1)

    def test_dock_cycle_can_end_while_unplugged_without_another_long_wait(self):
        self.state["dock_cycle"] = True
        trial.save_snapshot(self.path, self.state)
        trial.mask_service(self.path, self.state)
        display.docks.return_value = {}
        self.x11.return_value = [dict(PANEL, x=0, y=0)]
        result = self.restore()
        self.assertEqual(result["official"], "hotplug enabled")
        self.assertEqual(result["recovery"], "partial")
        self.assertFalse(self.official)
        self.assertFalse(trial.MASK.is_symlink())
        self.assertLess(self.clock, 3)
        with self.assertRaisesRegex(RuntimeError, "hotplug is enabled"):
            trial.check_dock_cycle(self.path, self.state, result)

    def test_dock_result_survives_recovery_without_replacing_original_identity(self):
        self.state.update(dock_cycle=True, service=dict(InvocationID="before"))
        trial.save_snapshot(self.path, self.state)
        trial.mask_service(self.path, self.state)
        returned = dict(IDENTITY, instance=9)
        display.docks.return_value = {self.state["dock"]: returned}
        evidence = dict(exit_ns=45_000_000, restart_ms=1200)
        trial.save(self.path / "state.json", dict(self.state, identity=returned, dock_result=evidence))
        result = self.restore()
        self.assertEqual(result["dock_cycle"], evidence)
        self.assertEqual(json.loads((self.path / "state.json").read_text())["identity"], IDENTITY)
        self.assertEqual(result["official_invocation"], "replacement")
        result["service_result"] = "success"
        verify = self.mock("verify_unlock")
        with patch("builtins.print"):
            trial.check_dock_cycle(self.path, self.state, result)
        verify.assert_called_once_with(self.path, self.state, "replacement")
        path = self.path / "dock-cycle.json"
        self.assertTrue(json.loads(path.read_text())["verified"])
        for change in (dict(official_active_ns=10), dict(official_invocation="before"),
                       dict(service_result="exit-code"), dict(dock_cycle={})):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                trial.check_dock_cycle(self.path, self.state, dict(result, **change))
            self.assertFalse(json.loads(path.read_text())["verified"])

    def test_missing_primary_uses_panel_until_it_returns(self):
        panel, dell = dict(PANEL, primary=False), dict(DELL, primary=True)
        self.state.update(panel=panel, managed=[panel, dell, BENQ])
        args, missing, _, _ = display.recovery_layout(self.state, [panel, BENQ])
        self.assertEqual(missing, [DELL["name"]])
        self.assertIn("--primary", args)
        args, missing, _, _ = display.recovery_layout(self.state, ORIGINAL)
        self.assertEqual(missing, [])
        self.assertIn("--primary", args)
        self.assertIn(DELL["name"], args)

    def test_disabled_monitor_is_disabled_again_by_identity(self):
        self.state["managed"] = [PANEL, DELL, dict(BENQ, mode=None)]
        args, *_ = display.recovery_layout(self.state, [PANEL, DELL, dict(BENQ, name="changed"), HDMI])
        self.assertEqual(args, ["--output", "changed", "--off"])

    def test_duplicate_identity_cannot_be_restored_by_reusing_old_name(self):
        self.x11.return_value = [*ORIGINAL, dict(DELL, name="another")]
        self.assertEqual(self.restore(failure="ambiguous")["recovery"], "failed")
        self.desktop.assert_not_called()

    def test_changed_session_only_restores_official_service(self):
        self.login.return_value = dict(SESSION, Leader="replacement")
        self.state["compositor_restore_pending"] = True
        self.assertEqual(self.restore()["missing"], ["original X11 session"])
        self.assertTrue(self.official)
        self.compositor.assert_not_called()
        self.x11.assert_not_called()
        self.desktop.assert_not_called()

    def test_wrong_refresh_cannot_pass_and_cleanup_is_bounded(self):
        self.x11.return_value = [PANEL, BENQ, dict(DELL, rate="59.94")]
        result = self.restore(failure="refresh")
        self.assertFalse(result["restored"])
        self.desktop.assert_called_once()
        self.assertIn("60.00", self.desktop.call_args.args[1])
        self.assertLess(self.clock, 45)

    def test_recovery_keeps_original_protected_and_runs_only_once(self):
        trial.save_snapshot(self.path, self.state)
        saved = self.path / "original.json"
        original = saved.read_bytes()
        with self.assertRaises(FileExistsError):
            trial.save_snapshot(self.path, self.state)
        trial.save(self.path / "state.json", dict(self.state, managed=[]))
        self.assertTrue(self.restore()["restored"])
        self.assertEqual(self.restore()["displays"], [o["name"] for o in ORIGINAL])
        self.assertEqual(saved.read_bytes(), original)
        self.assertEqual(saved.stat().st_mode & 0o777, 0o400)
        self.command.assert_called_once()
        self.desktop.assert_not_called()
        self.assertFalse(any(call.args[0] == saved for call in trial.os.chown.call_args_list))

    def test_unmask_preserves_resume_evidence_without_reusing_mutable_desktop_settings(self):
        self.state.update(suspend_resume=True, suspend_count=4)
        trial.save_snapshot(self.path, self.state)
        trial.mask_service(self.path, self.state)
        resume = dict(suspend_count=5, checked_ns=1_500_000, address_changed=True, slept_ms=10000)
        trial.save(self.path / "state.json", dict(self.state, resume=resume, managed=[],
                                                identity=dict(IDENTITY, instance=8)))
        outcome = self.restore()
        self.assertTrue(outcome["restored"])
        self.assertEqual(outcome["resume"], resume)
        self.assertEqual(outcome["displays"], [o["name"] for o in ORIGINAL])
        self.assertFalse(trial.MASK.is_symlink())
        self.assertNotIn("resume", json.loads((self.path / "original.json").read_text()))
        self.assertEqual(json.loads((self.path / "state.json").read_text())["identity"], IDENTITY)

    def test_release_check_retries_transient_busy_usb(self):
        self.interfaces.side_effect = [dict(AUDIO, **{"0": "usbfs"}), AUDIO, OFFICIAL, OFFICIAL]
        self.assertTrue(self.restore()["restored"])
        self.assertGreaterEqual(self.clock, .6)

    def test_watchdog_recovery_releases_both_cards_before_one_automatic_start(self):
        self.state["selected"]["edid"] = DELL["edid"]
        other = dict(card=3, inode=321, edid=BENQ["edid"], connector="card3-DVI-I-1")
        self.state.update(dual=True, gpu_fault="compare-hang", dual_cards=[self.state["selected"], other])
        display.cards.side_effect = [[dict(other, status="connected")], []]
        with patch.dict(os.environ, VINO_SERVICE_RESULT="watchdog", VINO_EXIT_CODE="killed",
                        VINO_EXIT_STATUS="KILL", VINO_POST_STOP_NS="21"):
            result = self.restore()
        self.assertTrue(result["release_verified"])
        self.assertTrue(result["restored"])
        self.assertEqual(result["official_invocation"], "replacement")
        self.assertEqual(result["service_result"], "watchdog")
        self.assertEqual(result["exit_status"], "KILL")
        self.assertEqual(int(result["post_stop_ns"]), 21)
        self.assertEqual(self.restore(), result)
        self.command.assert_called_once_with(["systemctl", "start", trial.SERVICE], timeout=12)

    def test_dual_recovery_waits_for_both_capture_handles_to_close(self):
        second = dict(card=3, inode=321)
        self.state.update(dual=True, dual_cards=[self.state["selected"], second])
        # The snapshot on disk needs full card identities.
        self.state["selected"]["edid"] = DELL["edid"]
        second.update(edid=BENQ["edid"], connector="card3-DVI-I-1")
        display.cards.side_effect = [[dict(second, status="connected")], []]
        self.assertTrue(self.restore()["restored"])
        self.assertEqual(display.cards.call_count, 2)
        self.assertGreaterEqual(self.clock, .6)
        self.command.assert_called_once()

    def test_busy_after_worker_exit_cannot_create_second_owner(self):
        trial.save_snapshot(self.path, self.state)
        trial.mask_service(self.path, self.state)
        self.interfaces.side_effect = None
        self.interfaces.return_value = dict(AUDIO, **{"0": "usbfs"})
        result = self.restore(failure="still busy")
        self.assertFalse(result["restored"])
        self.assertFalse(self.official)
        self.assertFalse(trial.MASK.is_symlink())

    def test_foreign_override_preserved_even_if_it_also_points_to_dev_null(self):
        trial.save_snapshot(self.path, self.state)
        trial.mask_service(self.path, self.state)
        trial.MASK.unlink()
        trial.MASK.symlink_to("/dev/null")
        result = self.restore(failure="another service override")
        self.assertTrue(trial.MASK.is_symlink())
        self.assertFalse(result["restored"])
        self.assertFalse(self.official)

    def test_recovery_after_crash_before_or_after_mask_creation(self):
        for step in ("intent", "anchor", "link", "reload", "stop"):
            with self.subTest(step=step):
                self.path = self.path / step
                self.path.mkdir()
                self.official = step != "stop"
                self.state.update(takeover=step == "stop", mask_added=True)
                if step != "intent":
                    anchor = trial.mask_anchor(self.path)
                    anchor.symlink_to("/dev/null")
                    if step != "anchor":
                        os.link(anchor, trial.MASK, follow_symlinks=False)
                self.assertTrue(self.restore()["restored"])
                self.assertFalse(trial.MASK.is_symlink())
                self.assertFalse(trial.mask_anchor(self.path).is_symlink())
                self.assertTrue(self.official)

    def test_missing_usb_owner_or_replaced_evdi_cannot_pass(self):
        self.interfaces.side_effect = lambda _: AUDIO
        trial.EVDI_VERSION_PATH.write_text("replacement")
        result = self.restore(failure="EVDI module changed")
        self.assertTrue(any("display interfaces" in error for error in result["errors"]))
        self.assertTrue(self.official)

    def test_exports_measurements_without_exposing_staged_state(self):
        block = self.path / "block-00"
        block.mkdir()
        trial.save(block / "scroll-power.json", [])
        trial.save(block / "state.json", self.state)
        trial.stage_selection(block, self.state)
        trial.stage_helper(block)
        (self.path / "comparison-monitor.py").touch()
        (self.path / "redirect.json").symlink_to(block / "state.json")
        self.assertTrue(self.restore()["restored"])
        exported = {call.args[0] for call in trial.os.chown.call_args_list}
        self.assertEqual(exported, {block / "scroll-power.json", self.path / "recovery.json"})

    def test_worker_outcome_does_not_override_recovery_outcome(self):
        with patch.dict(os.environ, VINO_SERVICE_RESULT="watchdog"):
            result = self.restore()
        self.assertEqual(result["service_result"], "watchdog")
        self.assertTrue(result["restored"])


class CommandBudgetTests(unittest.TestCase):
    def test_nested_subprocess_cannot_outlive_recovery_deadline(self):
        with patch.object(trial.time, "monotonic", side_effect=[4.5, 6]), \
                patch.object(trial.subprocess, "run", return_value=Mock(returncode=0)) as run, trial.until(5):
            trial.command(["mock"], timeout=15)
            self.assertEqual(run.call_args.kwargs["timeout"], .5)
            with self.assertRaisesRegex(RuntimeError, "deadline"):
                trial.command(["mock"])
            run.assert_called_once()
