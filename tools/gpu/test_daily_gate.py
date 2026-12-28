# SPDX-License-Identifier: GPL-2.0-or-later
"""Exercise the vendor service condition with isolated state and fake hardware."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location("daily_gate", Path(__file__).with_name("daily_gate.py"))
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


class Gate(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        data, run = root / "data", root / "run"
        self.enterContext(patch.multiple(gate, DATA=data, RUNTIME=run, OWNER=os.geteuid()))
        data.mkdir(mode=0o711)
        run.mkdir(mode=0o711)
        self.enabled = data / "enabled.json"
        self.current = run / "current.json"
        self.fallback = run / "fallback"
        self.serial = "123456abcdef"
        self.config = dict(uid=1234, profile={"panel": "eDP-1"}, serial=self.serial)
        self.dock = dict(serial=self.serial, product="4307", instance=45)
        self.display = gate._helper("display_state")
        self.display.docks = Mock(return_value={"8-1.2": self.dock})
        self.module = SimpleNamespace(
            TRIAL=run / "temporary", CANDIDATE="installed",
            temporary_configuration=Mock(return_value=dict(srcversion="installed")),
            installed_configuration=Mock(return_value=dict(srcversion="installed")))
        helpers = dict(display_state=self.display, daily_module=self.module)
        self.helper = self.enterContext(patch.object(gate, "_helper", side_effect=helpers.__getitem__))

    def save(self):
        self.enabled.write_text(json.dumps(self.config))
        self.enabled.chmod(0o600)

    def test_disabled_never_probes_hardware(self):
        self.assertEqual(gate.main(), 0)
        self.helper.assert_not_called()

    def test_pending_blocks_restart_even_during_disable_and_without_helpers(self):
        self.current.write_text("{}")
        self.current.chmod(0o600)
        self.assertEqual(gate.main(), 1)
        self.save()
        self.assertEqual(gate.main(), 1)
        self.fallback.write_text('{"reason":"released"}')
        self.fallback.chmod(0o600)
        self.assertEqual(gate.main(), 0)
        self.current.unlink()
        self.assertEqual(gate.main(), 0)
        self.helper.assert_not_called()

    def test_cold_boot_and_temporary_module_skip_vendor_without_a_session(self):
        self.save()
        self.assertEqual(gate.main(), 1)
        self.module.installed_configuration.assert_called_once_with()
        self.module.TRIAL.touch()
        self.assertEqual(gate.main(), 1)
        self.module.temporary_configuration.assert_called_once_with()
        self.assertTrue(gate.ready(self.config, {"9-1": self.dock}))
        self.assertEqual(self.display.docks.call_count, 2)

    def test_another_dock_or_uncertain_inventory_allows_vendor(self):
        self.save()
        for inventory in ({}, {"8-1": dict(self.dock, serial="000000000000")},
                          {"8-1": dict(self.dock, product="0000")},
                          {"8-1": self.dock, "8-4": self.dock}):
            self.display.docks.return_value = inventory
            self.assertEqual(gate.main(), 0)
        self.display.docks.side_effect = self.display.InventoryChanged()
        self.assertEqual(gate.main(), 0)
        self.module.installed_configuration.assert_not_called()

    def test_missing_or_incompatible_kernel_and_helpers_allow_vendor(self):
        self.save()
        self.module.installed_configuration.side_effect = [
            FileNotFoundError(), RuntimeError(), dict(srcversion="stock")]
        for _ in range(3):
            self.assertEqual(gate.main(), 0)
        self.module.TRIAL.touch()
        self.module.temporary_configuration.side_effect = ValueError()
        self.assertEqual(gate.main(), 0)
        self.helper.side_effect = ImportError()
        self.assertEqual(gate.main(), 0)

    def test_bad_preference_does_not_suppress_vendor(self):
        self.enabled.touch(mode=0o600)
        for text in ("{", "null", "true", "[]", " " * (512 * 1024) + json.dumps(self.config)):
            self.enabled.write_text(text)
            self.assertEqual(gate.main(), 0)
        for values in (dict(uid=True), dict(uid=0), dict(serial=None), dict(serial="invalid"),
                       dict(profile=None), dict(profile={}), dict(profile=[1])):
            self.enabled.write_text(json.dumps(self.config | values))
            self.assertEqual(gate.main(), 0)
        self.helper.assert_not_called()

    def test_untrusted_state_never_grants_a_reservation_or_overrides_one(self):
        self.save()
        self.enabled.chmod(0o666)
        self.assertEqual(gate.main(), 0)
        self.current.symlink_to(self.enabled)
        self.assertEqual(gate.main(), 0)
        self.current.unlink()
        self.current.touch(mode=0o600)
        self.fallback.symlink_to(self.enabled)
        self.assertEqual(gate.main(), 1)
        self.current.parent.chmod(0o777)
        self.assertEqual(gate.main(), 0)
        self.current.parent.chmod(0o711)
        with patch.object(gate, "OWNER", os.geteuid() + 1):
            self.assertEqual(gate.main(), 0)

    def test_last_handover_wins_if_state_changes_during_probe(self):
        self.save()

        def transition():
            self.current.touch(mode=0o600)
            raise FileNotFoundError()

        self.module.installed_configuration.side_effect = transition
        self.assertEqual(gate.main(), 1)
        self.current.unlink()

        def released():
            self.fallback.touch(mode=0o600)
            return dict(srcversion="installed")

        self.module.installed_configuration.side_effect = released
        self.assertEqual(gate.main(), 0)


if __name__ == "__main__":
    unittest.main()
