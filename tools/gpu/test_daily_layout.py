# SPDX-License-Identifier: GPL-2.0-or-later
"""Cold display selection and staged physical monitor checks, without X11 or USB."""
import copy
import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

import test_display_state as fixtures


spec = importlib.util.spec_from_file_location("daily_layout", Path(__file__).with_name("daily_layout.py"))
layout = importlib.util.module_from_spec(spec)
spec.loader.exec_module(layout)
trial = fixtures.trial
display = fixtures.display
UUID = "1234abcd" * 4


def card(index, panel=None):
    kind = "eDP" if panel else "DVI-I"
    return dict(driver="amdgpu" if panel else "evdi", card=index, inode=index + 100,
                connector=f"card{index}-{kind}-1", status="connected" if panel else "disconnected",
                edid=panel["edid"] if panel else "")


class StandaloneLayoutTests(fixtures.Cases):
    def setUp(self):
        super().setUp()
        self.state.update(dual=True, daily=True, gpu_uuid=UUID, xauthority="/tmp/private",
                          dual_cards=[dict(card(n), edid=m["edid"], status="connected")
                                      for n, m in zip((0, 2), (fixtures.DELL, fixtures.BENQ))])
        self.profile = json.loads(json.dumps(layout.profile(self.state)))
        self.panel = dict(fixtures.PANEL, x=0, y=0)
        self.outputs = self.mock("outputs", [self.panel])
        self.cards = self.mock("cards", [card(0), card(1, self.panel), card(2), card(3)], display)

    def select(self):
        return layout.select(trial, self.state, self.profile)

    def test_minimal_snapshot_has_no_session_device_handles_or_credentials(self):
        self.assertEqual(set(self.profile), {"panel", "gpu_uuid", "monitors"})
        fields = {"edid", "mode", "primary", "rate", "x", "y"}
        self.assertEqual(set(self.profile["panel"]), fields)
        for saved, device in zip(self.profile["monitors"], self.state["dual_cards"]):
            self.assertEqual(set(saved), fields | {"card"})
            self.assertEqual((saved["card"], saved["edid"]), (device["card"], device["edid"]))
        self.assertEqual(self.profile["gpu_uuid"], UUID)

    def test_renumbered_cards_preserve_surviving_affinity_and_use_live_inodes(self):
        self.cards.return_value = [card(1, self.panel), card(2), card(4), card(5)]
        expected = copy.deepcopy(self.cards.return_value)
        state = self.select()
        self.assertEqual([c["card"] for c in state["dual_cards"]], [4, 2])
        self.assertEqual([c["inode"] for c in state["dual_cards"]], [104, 102])
        self.assertEqual([c["edid"] for c in state["dual_cards"]],
                         [fixtures.DELL["edid"], fixtures.BENQ["edid"]])
        self.assertEqual(state["spare_cards"], [5])
        self.assertEqual(state["devices"], expected)
        self.assertEqual(state["gpu_uuid"], UUID)
        self.assertEqual(state["selected"], state["dual_cards"][0])
        self.assertEqual(state["outputs"], [self.panel])
        self.assertEqual(layout.profile(state)["monitors"][0]["card"], 4)
        self.command.assert_not_called()

    def test_current_panel_name_and_native_mode_fresh_layout_then_kde(self):
        self.panel.update(name="eDP-1", mode="2880x1800", rate="90.00", x=400, y=120, primary=False)
        before = copy.deepcopy(self.profile)
        state = self.select()
        self.assertEqual(state["panel"], dict(self.panel, x=480, y=1080, primary=True))
        self.assertEqual(self.profile, before)
        self.assertEqual(self.panel["x"], 400)
        self.panel.update(mode="1920x1200", rate="60.00")
        self.assertEqual(self.select()["panel"], dict(fixtures.PANEL, name="eDP-1"))

    def test_wider_or_left_panel_cannot_grow_over_either_monitor(self):
        self.panel["mode"] = "4096x2304"
        self.assertEqual([o["x"] for o in self.select()["managed"]], [0, 2048, 128])
        self.profile["panel"].update(x=0, y=0)
        for monitor in self.profile["monitors"]:
            monitor["x"] += 1920
        self.assertEqual([o["x"] for o in self.select()["managed"]], [0, 6016, 4096])

    def test_reject_bad_profile_before_querying_x11(self):
        for item, key, value in ((None, "gpu_uuid", None), ("panel", "edid", "ff" * 128),
                                 ("panel", "rate", "--off"), ("panel", "x", True),
                                 (0, "edid", fixtures.PANEL["edid"]), (0, "card", 2),
                                 (0, "primary", True), (1, "mode", "1280x720"), (1, "rate", "59.94")):
            with self.subTest(item=item, key=key), self.assertRaises(RuntimeError):
                profile = copy.deepcopy(self.profile)
                row = profile if item is None else profile["panel"] if item == "panel" else profile["monitors"][item]
                row[key] = value
                layout.select(trial, self.state, profile)
        self.outputs.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            layout.profile(dict(self.state, monitors=[fixtures.BENQ]))

    def test_no_takeover_of_another_display_or_panel(self):
        for invalid in ([], [self.panel, fixtures.HDMI], [dict(self.panel, connected=False)],
                        [dict(self.panel, edid=fixtures.HDMI["edid"])], [dict(self.panel, name="DP-1")]):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(RuntimeError, "panel"):
                self.outputs.return_value = invalid
                self.select()
        self.cards.assert_not_called()

    def test_reject_mismatched_amd_panel_busy_missing_or_ambiguous_cards(self):
        panel = card(1, self.panel)
        for devices in ([card(1, fixtures.HDMI), card(2), card(3)], [panel, card(0)],
                        [panel, card(0), card(2), dict(card(3), status="connected")],
                        [panel, card(0), dict(card(2), edid=fixtures.DELL["edid"])],
                        [panel, card(0), card(64)], [panel, card(0), card(0), card(2)],
                        [panel, card(0), dict(card(2), inode=100)]):
            with self.subTest(devices=devices), self.assertRaises(RuntimeError):
                self.cards.return_value = devices
                self.select()

    def test_real_worker_selection_and_layout_reject_wrong_edids_before_x11_writes(self):
        state = self.state | self.select()
        trial.save_snapshot(self.path, state)
        staged = json.loads((self.path / "selection.json").read_text())
        self.assertEqual((staged["card"], staged["second"]["card"]), (0, 2))
        self.assertEqual(staged["monitors"], [fixtures.DELL["edid"], fixtures.BENQ["edid"]])
        events = [dict(event="monitor", card=0, head=1, edid=fixtures.DELL["edid"]),
                  dict(event="monitor", card=2, head=0, edid=fixtures.BENQ["edid"])]
        write = self.mock("desktop_command")
        with self.assertRaisesRegex(RuntimeError, "physical"):
            trial.configure_dual_layout(state, [events[0], dict(events[1], edid=fixtures.HDMI["edid"])])
        write.assert_not_called()
        self.mock("same_session", True)
        self.mock("verify_hardware")
        self.cards.return_value = [dict(c, status="connected") for c in state["dual_cards"]]
        current = [self.panel, dict(fixtures.DELL, name="DVI-I-3", x=0),
                   dict(fixtures.BENQ, name="DVI-I-4", x=1920)]
        self.outputs.return_value = current
        trial.configure_dual_layout(state, events)
        write.assert_called_once_with(state, display.layout_arguments(fixtures.ORIGINAL, current, changes_only=True))
        self.outputs.return_value = fixtures.ORIGINAL
        trial.verify_dual_layout(self.path)
