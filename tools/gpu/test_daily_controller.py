# SPDX-License-Identifier: GPL-2.0-or-later
"""Exercise the controller in a private tree without systemd, devices or a desktop."""

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import call, patch


spec = importlib.util.spec_from_file_location("daily", Path(__file__).with_name("daily.py"))
daily = importlib.util.module_from_spec(spec)
spec.loader.exec_module(daily)
trial = daily.trial
auto = daily.daily_auto
UID = 1001
GID = 1002
SERIAL = "cafe01234567"
SESSION = dict(Id="37", Leader="2000", TimestampMonotonic="10000", Display=":0")
IDENTITY = dict(serial=SERIAL, product="4307", instance=9)
DESKTOP = dict(session=SESSION, identity=IDENTITY, uid=UID, dock="8-1.2")
CARDS = [dict(card=i, inode=i + 20, connector=f"card{i}-DVI-I-1", edid=str(i)) for i in (0, 2)]
PROFILE = dict(panel={"edid": "panel"}, monitors=CARDS, gpu_uuid="test")
PREFERENCE = dict(uid=UID, serial=SERIAL, profile=PROFILE)


def snapshot():
    return dict(**DESKTOP, gid=GID, user="desktop", display=":0", runtime_dir="/run/user/1001",
                xauthority="/tmp/xauth_example", daily=True, dual=True, shared_capture=True,
                selected=CARDS[0], dual_cards=CARDS, monitors=CARDS, bindings={}, managed=CARDS,
                evdi_version=daily.daily_module.CANDIDATE, evdi_shared={}, gpu_uuid="test",
                compositor_was_active=True, gpu_check_args=["/opt/vino-daily/vino-gpu-live"],
                mask_added=False, takeover=False, evdi_copy_restore_pending=False,
                compositor_restore_pending=False, duration=daily.DAY)


class Controller(unittest.TestCase):
    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.runtime = temp / "run"
        self.data = temp / "data"
        self.runtime.mkdir(mode=0o700)
        self.data.mkdir()
        self.request = self.runtime / "request.json"
        self.current = self.runtime / "current.json"
        self.enabled = self.data / "enabled.json"
        self.enterContext(patch.multiple(daily, RUNTIME=self.runtime, DATA=self.data))
        self.enterContext(patch.object(auto, "TRIAL_LOCK", temp / "trial.lock"))
        self.enterContext(patch.object(trial, "MASK", temp / "displaylink.service"))
        self.version = temp / "srcversion"
        self.version.write_text(daily.daily_module.CANDIDATE)
        self.enterContext(patch.object(trial, "EVDI_VERSION_PATH", self.version))
        self.suspend_count = temp / "suspend-count"
        self.suspend_count.write_text("5")
        self.enterContext(patch.object(trial, "SUSPEND_COUNT", self.suspend_count))
        self.enterContext(patch.object(auto, "SUSPEND_COUNT", self.suspend_count))
        self.lock = self.replace(daily, "locked", side_effect=lambda *a, **kw: contextlib.nullcontext())
        self.enterContext(patch.dict(os.environ, INVOCATION_ID="one", SERVICE_RESULT="success"))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.control = self.replace(daily, "control")
        self.service = self.replace(daily, "service_state", return_value="inactive")
        self.command = self.replace(trial, "command", side_effect=AssertionError("unexpected command"))
        self.replace(trial, "service", return_value={"ActiveState": "active"})
        self.replace(trial.display, "docks", return_value={DESKTOP["dock"]: IDENTITY})
        self.module = self.replace(daily, "module_ready")
        self.module_status = self.replace(daily.daily_module, "module_status", return_value={"staged": True})
        self.profile = self.replace(daily.daily_layout, "profile", return_value=PROFILE)
        self.candidate = self.replace(auto, "candidate", return_value=DESKTOP)
        self.chown = self.replace(os, "chown")
        self.replace(daily.daily_module, "protected")
        self.replace(trial, "owns_mask", return_value=False)
        self.handback = self.replace(trial, "recover_devices")
        self.replace(trial, "export_logs", side_effect=AssertionError("daily recovery files must stay private"))

    def replace(self, target, name, **kwargs):
        return self.enterContext(patch.object(target, name, **kwargs))

    def staged(self, **fields):
        directory = Path(tempfile.mkdtemp(prefix="run-", dir=self.data))
        record = dict(uid=UID, invocation="one", run=directory.name)
        trial.save(self.current, record)
        daily.stage(directory, snapshot() | fields)
        return directory

    def invoke(self, *args, caller=UID):
        # Internal services and the launcher use different credentials. Never
        # set real IDs or allow the simulated launcher to create system paths.
        root = args[0] != "preflight"
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(sys, "argv", ["vino", *args]))
            stack.enter_context(patch.object(daily, "sys", SimpleNamespace(
                flags=SimpleNamespace(isolated=True, no_site=True))))
            stack.enter_context(patch.object(os, "geteuid", return_value=0 if root else UID))
            stack.enter_context(patch.object(os, "getuid", return_value=0 if root else UID))
            stack.enter_context(patch.dict(os.environ, SUDO_UID=str(caller)))
            stack.enter_context(patch.object(daily, "INSTALLED", True))
            stack.enter_context(patch.object(daily, "PACKAGE", self.data))
            stack.enter_context(patch.object(daily, "root_directory"))
            trial.save(self.data / "manifest.json", dict(installer_uid=UID))
            daily.main()

    def test_cli_continuous_by_default_with_explicit_bounded_sessions(self):
        start = self.replace(daily, "start")
        preflight = self.replace(daily, "state_for")
        self.replace(trial, "discovery_report", return_value={})
        self.assertEqual(daily.UNLIMITED, 0)
        for args, duration in (([], 0), (["--duration", "1"], 1), (["--duration", str(daily.DAY)], daily.DAY)):
            self.invoke("start", *args)
            start.assert_called_with(UID, duration, automatic=False)
            self.invoke("preflight", *args)
            preflight.assert_called_with(UID, duration)
        self.invoke("auto")
        start.assert_called_with(UID, 0, automatic=True)
        with contextlib.redirect_stderr(io.StringIO()):
            for action in ("start", "preflight"):
                for value in (0, -1, daily.DAY + 1):
                    with self.assertRaises(SystemExit) as error:
                        self.invoke(action, "--duration", str(value))
                    self.assertEqual(error.exception.code, 2)
        self.assertEqual(start.call_count, 4)
        self.assertEqual(preflight.call_count, 3)

    def test_older_worker_must_not_acknowledge_continuous_sessions(self):
        self.replace(trial, "session_command", return_value=SimpleNamespace(stdout='{"daily":true}'))
        with self.assertRaisesRegex(RuntimeError, "continuous daily capture"):
            trial.check_worker({"daily": True, "duration": 0}, [])

    def test_standalone_session_requires_login_and_lock_support_in_worker(self):
        self.replace(trial, "session_command",
                     return_value=SimpleNamespace(stdout='{"daily":true,"daily_unlimited":true}'))
        with self.assertRaisesRegex(RuntimeError, "standalone"):
            trial.check_worker(dict(daily=True, duration=0, standalone=True), [])

    def test_sudo_caller_identity_must_match_installer_for_manual_actions(self):
        actions = {name: self.replace(daily, name) for name in ("enable", "disable", "start")}
        for caller in (0, UID + 1, 126):
            for name, action in actions.items():
                with self.subTest(action=name, caller=caller), self.assertRaises(RuntimeError):
                    self.invoke(name, caller=caller)
                action.assert_not_called()
        self.control.assert_not_called()

    def test_status_distinguishes_staged_from_active_without_exposing_login_details(self):
        trial.save(self.enabled, PREFERENCE)
        self.module_status.return_value = {"staged": True, "reboot_required": True}
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.invoke("status")
        staged = json.loads(output.getvalue())
        self.assertTrue(staged["automatic"])
        self.assertFalse(staged["session_open"])
        self.assertIn("reboot", staged["waiting"])
        self.staged()
        self.module_status.return_value = {"staged": True, "active": True}
        trial.save(self.runtime / "latest.json", dict(daily.read(self.current), duration=daily.UNLIMITED))
        self.service.return_value = "active"
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.invoke("status")
        running = json.loads(output.getvalue())
        self.assertTrue(running["session_open"] and running["continuous"])
        self.assertEqual(running["vino"], "active")
        self.assertEqual(running["seat"], "KDE")
        self.assertNotIn("waiting", running)
        for sensitive in ("xauthority", "edid", SERIAL):
            self.assertNotIn(sensitive, output.getvalue())

    def test_desktop_report_does_not_open_a_greeter_log(self):
        directory = self.staged()
        record = dict(daily.read(self.current), uid=126, duration=daily.UNLIMITED, greeter=True, cold=True)
        trial.save(self.current, record)
        trial.save(self.runtime / "latest.json", record)
        self.replace(daily, "INSTALLED", new=True)
        self.service.return_value = "active"
        analyse = self.replace(daily.daily_metrics, "analyse")
        with patch.object(os, "geteuid", return_value=UID), contextlib.redirect_stdout(io.StringIO()) as output:
            daily.status(report=True)
        result = json.loads(output.getvalue())
        self.assertEqual(result["vino"], "active")
        self.assertEqual(result["seat"], "SDDM")
        self.assertTrue(result["cold_start"])
        self.assertNotIn(directory.name, output.getvalue())
        self.assertNotIn("observations", result)
        analyse.assert_not_called()

    def test_next_boot_preflight_cannot_start_worker_or_take_a_duration(self):
        self.version.write_text(daily.daily_module.ORIGINAL)
        worker = self.replace(daily, "state_for")
        enrol = self.replace(daily, "stock_profile")
        self.invoke("preflight", "--next-boot")
        self.candidate.assert_called_once()
        enrol.assert_not_called()
        self.profile.assert_not_called()
        worker.assert_not_called()
        self.control.assert_not_called()
        with contextlib.redirect_stderr(io.StringIO()):
            for args in (("start",), ("auto",), ("preflight", "--duration", "60")):
                with self.assertRaises(SystemExit) as error:
                    self.invoke(*args, "--next-boot")
                self.assertEqual(error.exception.code, 2)

    def test_timer_skips_pending_handback_before_taking_control_lock(self):
        self.staged()
        start = self.replace(daily, "start")
        self.invoke("auto")
        start.assert_not_called()
        self.assertFalse(any(c.args[0].name == "control.lock" for c in self.lock.call_args_list))

    def simulated_monitor(self, duration, *, silent=False):
        # Keep heartbeats within the watchdog window while crossing eight
        # hours of virtual time. Simulate a normal worker exit at that point.
        now = [0]
        self.replace(daily, "time", new=SimpleNamespace(monotonic=lambda: now[0]))
        child = SimpleNamespace(pid=123, returncode=0, poll=lambda: 0 if now[0] > daily.DAY + 10 else None)
        self.replace(daily, "notification", new=lambda *_: daily.READY if now[0] == 5
                     else None if silent else daily.ALIVE)
        self.replace(trial, "notify", new=lambda _: None)
        self.replace(trial, "save", new=lambda *_: None)
        self.replace(daily.daily_metrics, "Metrics",
                     return_value=SimpleNamespace(sample=lambda: None, summary=lambda: {}))

        def advance(_timeout):
            now[0] += 5
            return True

        broker = SimpleNamespace(poll=advance, watch_notifications=lambda _: None)
        return daily.monitor(child, broker, None, self.data, duration)

    def test_continuous_worker_can_outlive_a_workday(self):
        self.assertEqual(self.simulated_monitor(daily.UNLIMITED), 0)

    def test_frame_requests_do_not_trigger_notification_reads_or_process_checks(self):
        ticks = [0]
        self.replace(daily, "time", new=SimpleNamespace(monotonic=lambda: ticks[0] / 360))
        receive = self.replace(daily, "notification", side_effect=[daily.READY, daily.ALIVE])
        self.replace(trial, "notify")
        self.replace(trial, "save")
        metrics = self.replace(daily.daily_metrics, "Metrics").return_value
        checks = []

        def exited():
            checks.append(ticks[0])
            return 0 if ticks[0] >= 720 else None

        def advance(timeout):
            self.assertTrue(0 < timeout <= 1)
            ticks[0] += 1
            return ticks[0] in (1, 361)

        child = SimpleNamespace(pid=123, returncode=0, poll=exited)
        broker = SimpleNamespace(poll=advance, watch_notifications=lambda _: None)
        self.assertEqual(daily.monitor(child, broker, None, self.data, daily.UNLIMITED), 0)
        self.assertEqual(receive.call_count, 2)
        self.assertEqual(metrics.sample.call_count, 2)
        self.assertEqual(checks, [0, 360, 720])

    def test_continuous_worker_still_needs_heartbeats(self):
        with self.assertRaisesRegex(RuntimeError, "deadline"):
            self.simulated_monitor(daily.UNLIMITED, silent=True)

    def test_bounded_worker_still_expires_even_with_heartbeats(self):
        with self.assertRaisesRegex(RuntimeError, "deadline"):
            self.simulated_monitor(daily.DAY)

    def test_only_ready_service_counts_as_a_manual_start(self):
        def start(*args, **kwargs):
            self.assertEqual(args, ("start", daily.SERVICE))
            request = daily.read(self.request)
            self.assertEqual({k: request[k] for k in DESKTOP}, DESKTOP)
            self.assertEqual(request["duration"], daily.DAY)
            self.assertNotIn("xauthority", request)
            self.assertEqual(stat.S_IMODE(self.request.stat().st_mode), 0o600)

        self.control.side_effect = start
        self.service.side_effect = ["inactive", "active", "inactive", "failed"]
        daily.start(UID, daily.DAY)
        self.assertFalse(self.request.exists())
        self.assertFalse(self.enabled.exists())
        with self.assertRaises(RuntimeError):
            daily.start(UID, daily.DAY)
        self.assertFalse(self.request.exists())

    def test_failed_systemctl_start_does_not_leave_a_request(self):
        self.control.side_effect = RuntimeError("unit failed")
        with self.assertRaisesRegex(RuntimeError, "unit failed"):
            daily.start(UID, 30)
        self.assertFalse(self.request.exists())

    def test_timer_requires_opt_in_and_matching_owner(self):
        daily.start(UID, daily.DAY, automatic=True)
        trial.save(self.enabled, dict(uid=UID + 1, serial=SERIAL))
        with self.assertRaises(RuntimeError):
            daily.start(UID, daily.DAY, automatic=True)
        self.module.assert_not_called()
        self.control.assert_not_called()

    def test_timer_skips_unavailable_module_or_session_without_resetting_latch(self):
        trial.save(self.enabled, dict(uid=UID, serial=SERIAL))
        auto.arm(self.runtime, DESKTOP)
        self.module.side_effect = RuntimeError("stock module")
        daily.start(UID, daily.DAY, automatic=True)
        self.candidate.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, "stock module"):
            daily.start(UID, 60)
        self.module.side_effect = None
        self.candidate.return_value = None
        daily.start(UID, daily.DAY, automatic=True)
        self.assertEqual(self.candidate.call_args.args[2], SERIAL)
        self.assertFalse(self.candidate.call_args.kwargs["manual"])
        with self.assertRaises(RuntimeError):
            daily.start(UID, 60)
        self.assertTrue(self.candidate.call_args.kwargs["manual"])
        self.assertTrue(auto.blocked(self.runtime, DESKTOP))
        self.control.assert_not_called()

    def test_no_second_takeover_during_recovery_or_while_running(self):
        trial.save(self.enabled, dict(uid=UID, serial=SERIAL))
        self.staged()
        for state in ("inactive", "active", "deactivating"):
            self.service.return_value = state
            daily.start(UID, daily.DAY, automatic=True)
            with self.assertRaises(RuntimeError):
                daily.start(UID, 60)
        self.candidate.assert_not_called()
        self.control.assert_not_called()

    def test_preflight_failure_records_a_retry_without_a_pending_takeover(self):
        self.command.side_effect = None
        self.command.return_value.stdout = ""
        self.replace(daily, "state_for", side_effect=RuntimeError("invalid worker"))
        prepare = self.replace(trial, "prepare")
        trial.save(self.request, dict(**DESKTOP, time=time.monotonic(), duration=daily.UNLIMITED, manual=True))
        with self.assertRaisesRegex(RuntimeError, "invalid worker"):
            daily.serve(UID)
        self.assertFalse(self.current.exists())
        self.assertFalse(self.request.exists())
        self.assertEqual(daily.read(self.runtime / auto.LATCH)["phase"], "retry")
        prepare.assert_not_called()

    def test_invalid_internal_durations_never_open_the_desktop(self):
        login = self.replace(auto, "_login")
        for bad in (False, True, None, "0", -1, daily.DAY + 1):
            with self.subTest(duration=bad), self.assertRaises(RuntimeError):
                daily.state_for(UID, bad)
        login.assert_not_called()

    def test_stale_identity_stops_before_launching_the_worker(self):
        uid = os.getuid() or UID
        self.replace(auto, "_login", return_value=SESSION)
        self.replace(auto, "_authority", return_value="/tmp/xauth_test")
        self.replace(daily.pwd, "getpwuid")
        self.replace(trial, "snapshot", return_value=dict(snapshot(), uid=uid))
        check = self.replace(trial, "check_worker")
        for change in (dict(dock="8-2"), dict(identity=dict(IDENTITY, instance=11)),
                       dict(session=dict(SESSION, Leader="999"))):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                daily.state_for(uid, 60, expected=DESKTOP | change)
        check.assert_not_called()

    def test_warm_takeover_requires_the_same_lock_support_as_cold_start(self):
        self.replace(os, "geteuid", return_value=UID)
        self.replace(auto, "_login", return_value=SESSION)
        self.replace(auto, "_authority", return_value="/tmp/xauth_test")
        self.replace(daily.pwd, "getpwuid")
        self.replace(trial, "require_display_power")

        def discover(args):
            args.dock, args.card, args.second_card = DESKTOP["dock"], 0, 2
            return dict(snapshot(), duration=args.duration)

        self.replace(trial, "snapshot", side_effect=discover)
        check = self.replace(trial, "check_worker", return_value=1)
        state = daily.state_for(UID, daily.UNLIMITED, expected=DESKTOP)
        self.assertTrue(state["standalone"] and state["lock_cycle"])
        self.assertFalse(state["greeter"] or state["initially_locked"])
        self.assertEqual(check.call_args.args[0], state)
        self.assertIn("--validation", check.call_args.args[1])
        self.assertIn("--validation", state["gpu_check_args"])
        self.profile.assert_called_once_with(state)

    def test_background_service_does_not_inherit_user_commands_or_root_environment(self):
        account = self.replace(daily.pwd, "getpwuid")
        account.return_value.pw_name = "desktop"
        account.return_value.pw_dir = "/home/desktop"
        with patch.dict(os.environ, PYTHONPATH="/tmp/untrusted", LD_PRELOAD="untrusted",
                        NOTIFY_SOCKET="/run/systemd/notify", VINO_USB_FD="99"):
            env = daily.worker_env(snapshot(), self.data)
        self.assertEqual(env["NOTIFY_SOCKET"], str(self.data / "notify"))
        self.assertEqual(env["USER"], "desktop")
        self.assertEqual(env["VINO_DAILY"], "1")
        self.assertFalse({"PYTHONPATH", "LD_PRELOAD", "SUDO_UID", "VINO_USB_FD"}.intersection(env))
        with self.assertRaises(RuntimeError):
            daily.run_worker(dict(snapshot(), uid=0), self.data)
        with self.assertRaises(RuntimeError):
            daily.run_worker(dict(snapshot(), gid=0), self.data)

    def test_enable_only_after_successful_takeover_on_same_desktop_and_dock(self):
        self.staged()
        enrol = self.replace(daily, "stock_profile")
        same = self.replace(trial, "same_session", return_value=False)
        dock = self.replace(trial, "current_dock", return_value="8-1.5")
        with self.assertRaises(RuntimeError):
            daily.enable(UID)
        self.service.return_value = "active"
        with self.assertRaises(RuntimeError):
            daily.enable(UID + 1)
        with self.assertRaises(RuntimeError):
            daily.enable(UID)
        same.return_value = True
        with self.assertRaises(RuntimeError):
            daily.enable(UID)
        self.control.assert_not_called()
        self.assertFalse(self.enabled.exists())
        dock.return_value = DESKTOP["dock"]
        daily.enable(UID)
        self.control.assert_called_once_with("enable", "--now", daily.TIMER)
        self.assertEqual(daily.read(self.enabled), PREFERENCE)
        self.profile.assert_called_once_with(snapshot())
        enrol.assert_not_called()

    def test_enable_starts_continuous_session_and_registers_matching_dock(self):
        def launch(uid, duration):
            self.assertEqual((uid, duration), (UID, daily.UNLIMITED))
            self.assertFalse(self.enabled.exists())
            self.staged()
            self.service.return_value = "active"

        start = self.replace(daily, "start", side_effect=launch)
        self.replace(trial, "same_session", return_value=True)
        self.replace(trial, "current_dock", return_value=DESKTOP["dock"])
        daily.enable(UID)
        start.assert_called_once()
        self.assertEqual(daily.read(self.enabled), PREFERENCE)
        self.control.assert_called_once_with("enable", "--now", daily.TIMER)

    def test_timer_failure_stops_only_a_newly_launched_session(self):
        def launch(uid, duration):
            self.staged()
            self.service.return_value = "active"

        self.replace(daily, "start", side_effect=launch)
        self.replace(trial, "same_session", return_value=True)
        self.replace(trial, "current_dock", return_value=DESKTOP["dock"])
        self.control.side_effect = [RuntimeError("timer failure"), "", ""]
        with self.assertRaisesRegex(RuntimeError, "timer failure"):
            daily.enable(UID)
        self.assertFalse(self.enabled.exists())
        self.assertEqual(self.control.call_args_list, [
            call("enable", "--now", daily.TIMER), call("disable", "--now", daily.TIMER),
            call("stop", daily.SERVICE)])

    def test_prior_timer_choice_survives_failed_reconfiguration(self):
        self.replace(daily, "stock_profile", return_value=snapshot())
        previous = dict(uid=UID, serial="babe01234567")
        trial.save(self.enabled, previous)
        self.version.write_text(daily.daily_module.ORIGINAL)
        self.control.side_effect = RuntimeError("timer failure")
        with self.assertRaisesRegex(RuntimeError, "timer failure"):
            daily.enable(UID, next_boot=True)
        self.assertEqual(daily.read(self.enabled), previous)
        self.control.assert_called_once_with("enable", "--now", daily.TIMER)

    def test_enrol_next_boot_requires_stock_module_and_staged_build(self):
        start = self.replace(daily, "start")
        enrol = self.replace(daily, "stock_profile", return_value=snapshot())
        with self.assertRaises(RuntimeError):
            daily.enable(UID, next_boot=True)
        self.version.write_text(daily.daily_module.ORIGINAL)
        self.module_status.return_value = {"staged": False}
        with self.assertRaises(RuntimeError):
            daily.enable(UID, next_boot=True)
        self.module_status.return_value = {"staged": True}
        self.candidate.return_value = None
        with self.assertRaises(RuntimeError):
            daily.enable(UID, next_boot=True)
        self.assertFalse(self.enabled.exists())
        self.control.assert_not_called()
        self.candidate.return_value = DESKTOP
        daily.enable(UID, next_boot=True)
        self.assertEqual(daily.read(self.enabled), PREFERENCE)
        enrol.assert_called_once_with(UID, DESKTOP)
        self.profile.assert_called_once_with(snapshot())
        self.control.assert_called_once_with("enable", "--now", daily.TIMER)
        start.assert_not_called()

    def test_no_next_boot_preference_after_profile_failure(self):
        self.version.write_text(daily.daily_module.ORIGINAL)
        self.replace(daily, "stock_profile", return_value=snapshot())
        self.profile.side_effect = RuntimeError("incomplete layout")
        with self.assertRaisesRegex(RuntimeError, "incomplete layout"):
            daily.enable(UID, next_boot=True)
        self.assertFalse(self.enabled.exists())
        self.control.assert_not_called()

    def test_stock_enrolment_checks_gpu_from_desktop_without_starting_capture(self):
        target = dict(DESKTOP, display=":0", xauthority="/tmp/xauth_example")
        report = dict(preflight="ok", cards=[0, 2], encoders=2, selection_abi=1,
                      gpu=dict(index=1, device_uuid="a" * 32), capture="direct", comparison="gpu",
                      dual_session_watch=True, dual_lock_handover=True)
        session = self.replace(trial, "session_command", return_value=SimpleNamespace(stdout=json.dumps(report)))

        def stock(args):
            self.assertEqual((args.capture, args.daily), ("direct", False))
            args.dock, args.card, args.second_card = DESKTOP["dock"], 0, 2
            return dict(target, dual=True, dual_cards=CARDS, evdi_version=daily.daily_module.ORIGINAL,
                        compositor_was_active=True)

        self.replace(trial, "snapshot", side_effect=stock)
        with self.assertRaisesRegex(RuntimeError, "changed"):
            daily.stock_profile(UID, dict(target, session=dict(SESSION, Leader="999")))
        session.assert_not_called()
        result = daily.stock_profile(UID, target)
        self.assertEqual(result["gpu_uuid"], report["gpu"]["device_uuid"])
        self.assertEqual(session.call_args.args[1][-1], "--check")
        self.control.assert_not_called()
        self.assertFalse(self.current.exists())

    def test_timer_failure_revokes_opt_in(self):
        self.staged()
        self.service.return_value = "active"
        self.replace(trial, "same_session", return_value=True)
        self.replace(trial, "current_dock", return_value=DESKTOP["dock"])
        self.control.side_effect = RuntimeError("timer failed")
        with self.assertRaisesRegex(RuntimeError, "timer failed"):
            daily.enable(UID)
        self.assertFalse(self.enabled.exists())
        self.assertNotIn(call("stop", daily.SERVICE), self.control.call_args_list)

    def test_disable_removes_consent_before_stopping_even_if_timer_fails(self):
        trial.save(self.enabled, dict(uid=UID, serial=SERIAL))
        trial.save(self.request, DESKTOP)

        def fail_timer(action, *args, **kwargs):
            self.assertFalse(self.request.exists())
            self.assertFalse(self.enabled.exists())
            if action == "disable":
                raise RuntimeError("timer failed")

        self.control.side_effect = fail_timer
        with self.assertRaisesRegex(RuntimeError, "timer failed"):
            daily.disable()
        self.assertEqual(self.control.call_args_list,
                         [call("disable", "--now", daily.TIMER), call("stop", daily.SERVICE)])

    def test_staging_separates_worker_and_recovery_inputs(self):
        directory = self.staged()
        worker = directory / "desktop"
        restricted = daily.read(worker / "state.json")
        self.assertEqual(restricted["dual_cards"], CARDS)
        for key in ("mask_added", "takeover", "gpu_check_args"):
            self.assertNotIn(key, restricted)
        selected = daily.read(worker / "selection.json")
        self.assertIs(selected["daily"], True)
        self.assertEqual(selected["shared_capture_abi"], 2)
        self.assertEqual(selected["second"]["card"], 2)
        self.assertEqual(stat.S_IMODE((directory / "original.json").stat().st_mode), 0o400)
        for name in ("selection.json", "state.json", "helper.py", "trial-session.py",
                     "daily_module.py", "display_state.py"):
            self.assertEqual(stat.S_IMODE((worker / name).stat().st_mode), 0o640)
        self.assertEqual((worker / "events.jsonl").read_bytes(), b"")
        writable = {Path(c.args[0]) for c in self.chown.call_args_list if c.args[1] == UID}
        self.assertEqual(writable, {worker / "events.jsonl", worker / "runtime"})
        with self.assertRaises(FileExistsError):
            daily.stage(directory, snapshot())
        self.assertEqual(daily.read(directory / "original.json"), snapshot())

    def test_reject_stale_request_before_touching_hardware(self):
        for uid, offset in ((UID + 1, 0), (UID, -31), (UID, 60)):
            trial.save(self.request, dict(**DESKTOP, time=time.monotonic() + offset, duration=60))
            with self.assertRaises(RuntimeError):
                daily.serve(uid)
            self.assertFalse(self.request.exists())
        self.command.assert_not_called()

    def standalone_request(self, *, greeter):
        worker_uid = 126 if greeter else UID
        trial.service.return_value = dict(ActiveState="inactive", MainPID="0", LoadState="loaded")
        session = dict(SESSION, User=str(worker_uid), LockedHint="no" if greeter else "yes")
        request = dict(DESKTOP, cold=True, owner=UID, uid=worker_uid, session=session,
                       greeter=greeter, initially_locked=not greeter, manual=False,
                       time=time.monotonic(), duration=daily.UNLIMITED)
        state = dict(snapshot(), session=session, uid=worker_uid, duration=daily.UNLIMITED,
                     standalone=True, greeter=greeter, initially_locked=not greeter, lock_cycle=not greeter)
        if greeter:
            state.update(user="sddm", gid=126, runtime_dir="/run/user/126")
        trial.save(self.enabled, PREFERENCE)
        trial.save(self.request, request)
        return request, state

    def assert_standalone_start(self, *, greeter):
        request, state = self.standalone_request(greeter=greeter)
        self.command.side_effect = None
        self.command.return_value.stdout = ""
        warm = self.replace(daily, "state_for")
        cold = self.replace(daily, "cold_state", return_value=state)
        takeover = self.replace(trial, "prepare")
        self.replace(daily.pwd, "getpwuid", return_value=SimpleNamespace(pw_gid=GID))
        pointer = dict(width=1, height=1, pixels=[0xffffffff])
        image = dict(pointer, theme="test", size=1, xhot=0, yhot=0)
        session = self.replace(trial, "session_command", return_value=SimpleNamespace(stdout=json.dumps(image)))
        prepare = self.replace(daily.standalone, "prepare")
        run = self.replace(daily, "run_worker")
        daily.serve(UID)
        record = daily.read(self.current)
        directory = daily.run_dir(record)
        worker = directory / "desktop"
        self.assertFalse(self.request.exists())
        self.assertEqual(record["uid"], state["uid"])
        self.assertTrue(record["standalone"] and record["cold"])
        self.assertEqual(record["greeter"], greeter)
        self.chown.assert_any_call(self.runtime / "latest.json", 0, GID)
        self.assertEqual(daily.read(self.runtime / auto.LATCH)["key"]["uid"], state["uid"])
        warm.assert_not_called()
        cold.assert_called_once_with(UID, request)
        takeover.assert_not_called()
        prepare.assert_called_once_with(trial, directory, state)
        run.assert_called_once_with(state, worker)
        restricted = daily.read(worker / "state.json")
        for key in ("standalone", "greeter", "initially_locked", "uid", "gid", "user", "session", "lock_cycle"):
            self.assertEqual(restricted[key], state[key])
        selection = daily.read(worker / "selection.json")
        self.assertEqual(selection.get("initially_locked", False), not greeter)
        if greeter:
            session.assert_not_called()
            self.assertNotIn("lock_pointer", selection)
        else:
            self.assertEqual(selection["lock_pointer"], pointer)
            self.assertEqual(session.call_args.args[1][3], "lock-pointer-daily")
            self.assertNotIn("pixels", daily.read(directory / "original.json")["lock_pointer"])

    def test_cold_start_uses_greeter_credentials_under_installer_opt_in(self):
        self.assert_standalone_start(greeter=True)

    def test_automatic_cold_request_keeps_the_greeter_separate_from_its_owner(self):
        request, state = self.standalone_request(greeter=True)
        self.request.unlink()
        self.service.side_effect = ["inactive", "active"]
        select = self.replace(daily.standalone, "candidate", return_value=state)

        def inspect(*_args, **_kwargs):
            payload = daily.read(self.request)
            self.assertGreaterEqual(payload.pop("time"), request.pop("time"))
            self.assertEqual(payload, request)

        self.control.side_effect = inspect
        daily.start(UID, daily.UNLIMITED, automatic=True)
        self.control.assert_called_once()
        select.assert_called_once()
        self.candidate.assert_not_called()
        self.assertFalse(self.request.exists())

    def test_cold_start_failure_only_restores_an_idle_dock_on_the_same_seat(self):
        _, state = self.standalone_request(greeter=True)
        self.request.unlink()
        self.replace(daily.standalone, "candidate", return_value=state)
        transition = self.replace(daily.standalone, "transitioning")
        restore = self.replace(daily.standalone, "restore_idle")

        for condition in ("pending", "new owner", "new seat", "idle"):
            with self.subTest(condition=condition):
                def fail_start(*_args, **_kwargs):
                    if condition == "pending":
                        trial.save(self.current, {"uid": UID})
                    if condition == "new owner":
                        trial.save(self.enabled, dict(PREFERENCE, uid=UID + 1))
                    raise RuntimeError("failed boot")

                trial.save(self.enabled, PREFERENCE)
                transition.return_value = condition == "new seat"
                self.control.side_effect = fail_start
                self.lock.reset_mock()
                with self.assertRaisesRegex(RuntimeError, "failed boot"):
                    daily.start(UID, daily.UNLIMITED, automatic=True)
                self.assertFalse(self.request.exists())
                self.assertEqual(self.current.exists(), condition == "pending")
                self.current.unlink(missing_ok=True)
                if condition != "idle":
                    restore.assert_not_called()
                else:
                    transition.assert_called_with(trial, state, starting=True)
                    restore.assert_called_once_with(trial, self.runtime, self.data, reason="startup failed")
                    self.lock.assert_called_with(auto.TRIAL_LOCK, mode=0o644, wait=True)

    def test_only_persistent_login_failure_releases_the_reservation(self):
        self.standalone_request(greeter=True)
        self.request.unlink()
        self.replace(daily.daily_login, "discover", return_value=None)
        seat = self.replace(daily.daily_login, "graphical_seat", return_value=SESSION)
        restore = self.replace(daily.standalone, "restore_idle")
        self.replace(daily.standalone, "time", new=SimpleNamespace(monotonic=lambda: now))
        for now in (1, 30, 32, 50, 63):
            if now == 32:
                seat.return_value = dict(SESSION, Id="38")
            if now == 63:
                # Login changed as the controller acquired the device lock.
                seat.side_effect = [seat.return_value, None]
            daily.start(UID, daily.UNLIMITED, automatic=True)
            restore.assert_not_called()
        seat.side_effect = None
        for now in (65, 95):
            daily.start(UID, daily.UNLIMITED, automatic=True)
        restore.assert_called_once_with(trial, self.runtime, self.data, reason="display session unavailable")
        self.control.assert_not_called()
        self.assertFalse(self.request.exists())

    def test_no_dock_skips_expensive_module_and_login_checks(self):
        self.standalone_request(greeter=True)
        trial.display.docks.return_value = {}
        daily.start(UID, daily.UNLIMITED, automatic=True)
        self.module.assert_not_called()
        self.control.assert_not_called()

    def test_completed_recovery_during_login_is_not_treated_as_a_preflight_failure(self):
        _, state = self.standalone_request(greeter=True)
        self.request.unlink()
        self.replace(daily.standalone, "candidate", return_value=state)
        restore = self.replace(daily.standalone, "restore_idle")

        def login_during_start(*args, **kwargs):
            request = daily.read(self.request)
            trial.save(self.runtime / "latest.json", dict(request_time=request["time"]))
            raise RuntimeError("login changed during startup")

        self.control.side_effect = login_during_start
        with self.assertRaisesRegex(RuntimeError, "login changed"):
            daily.start(UID, daily.UNLIMITED, automatic=True)
        restore.assert_not_called()

    def test_cold_start_preserves_locked_desktop_state_without_vendor_takeover(self):
        self.assert_standalone_start(greeter=False)

    def test_greeter_cannot_authorise_itself_as_owner(self):
        request, _ = self.standalone_request(greeter=True)
        trial.save(self.request, dict(request, owner=request["uid"]))
        cold = self.replace(daily, "cold_state")
        with self.assertRaises(RuntimeError):
            daily.serve(UID)
        cold.assert_not_called()
        self.assertFalse(self.current.exists())
        self.command.assert_not_called()

    def test_cold_preflight_requires_the_original_owner_dock_and_login(self):
        request, state = self.standalone_request(greeter=True)
        self.replace(daily.daily_login, "discover", return_value=state)
        select = self.replace(daily.standalone, "snapshot", return_value=state)
        check = self.replace(trial, "check_worker", return_value=3)
        for change in (dict(uid=UID), dict(session=SESSION), dict(greeter=False), dict(initially_locked=True),
                       dict(identity=dict(IDENTITY, instance=10)), dict(duration=60)):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                daily.cold_state(UID, request | change)
        with self.assertRaises(RuntimeError):
            daily.cold_state(UID + 1, request)
        select.assert_not_called()
        check.assert_not_called()
        result = daily.cold_state(UID, request)
        self.assertEqual(select.call_args.args[-2:], (PROFILE, daily.daily_module.CANDIDATE))
        check.assert_called_once()
        args = result["gpu_check_args"]
        self.assertIn("--validation", check.call_args.args[1])
        self.assertIn("--validation", args)
        for option, value in (("--card", "0"), ("--second-card", "2"), ("--capture", "shared"),
                              ("--device", "3"), ("--duration", "0")):
            self.assertEqual(args[args.index(option) + 1], value)

    def test_worker_rechecks_the_initial_session_just_before_launch(self):
        self.replace(trial, "verify_hardware")
        check = self.replace(trial, "session_command", side_effect=RuntimeError("session changed"))
        launch = self.replace(subprocess, "Popen")
        for fields, action in (({}, "check"), (dict(standalone=True, greeter=True), "check-greeter"),
                               (dict(standalone=True, initially_locked=True), "check-daily"),
                               (dict(standalone=True, initially_locked=False), "check-daily")):
            state = dict(snapshot(), **fields)
            with self.subTest(fields=fields), self.assertRaisesRegex(RuntimeError, "session changed"):
                daily.run_worker(state, self.data)
            check.assert_called_with(state, trial.session_guard(state, action), timeout=5)
        launch.assert_not_called()

    def test_takeover_interruption_can_recover_from_protected_snapshot(self):
        self.replace(daily, "state_for", return_value=snapshot())
        self.command.side_effect = None
        self.command.return_value.stdout = ""
        trial.save(self.request, dict(**DESKTOP, time=time.monotonic(), duration=daily.DAY))

        def crash(directory):
            self.assertEqual(daily.run_dir(daily.read(self.current)), directory)
            self.assertTrue(auto.blocked(self.runtime, DESKTOP))
            state = daily.read(directory / "state.json")
            trial.save(directory / "state.json", dict(state, mask_added=True, takeover=True))
            trial.save(directory / "desktop/state.json", dict(state, dock="wrong dock"))
            raise RuntimeError("lost supervisor")

        self.replace(trial, "prepare", side_effect=crash)
        worker = self.replace(daily, "run_worker")
        with self.assertRaisesRegex(RuntimeError, "lost supervisor"):
            daily.serve(UID)
        worker.assert_not_called()
        os.environ["SERVICE_RESULT"] = "signal"
        daily.recover()
        daily.recover()
        self.handback.assert_called_once()
        directory, state, _ = self.handback.call_args.args
        self.assertEqual(state["dock"], DESKTOP["dock"])
        self.assertTrue(state["takeover"] and state["mask_added"])
        self.assertTrue(auto.blocked(self.runtime, DESKTOP))
        self.assertFalse(self.current.exists())
        self.assertEqual(daily.read(directory / "recovery.json")["service_result"], "signal")
        self.lock.assert_called_with(auto.TRIAL_LOCK, mode=0o644, wait=True)

    def test_missing_recovery_snapshot_never_uses_worker_state(self):
        directory = self.staged()
        (directory / "original.json").unlink()
        with self.assertRaises((OSError, RuntimeError)):
            daily.recover()
        self.assertTrue(self.current.exists())
        self.handback.assert_not_called()

    def test_session_transition_parks_the_dock_for_the_next_login(self):
        trial.save(self.enabled, PREFERENCE)
        self.replace(daily.standalone, "transitioning", return_value=True)
        check = self.replace(trial, "check_release")
        for result in ("success", "signal"):
            with self.subTest(result=result):
                os.environ["SERVICE_RESULT"] = result
                directory = self.staged(standalone=True, duration=daily.UNLIMITED, takeover=True)
                auto.arm(self.runtime, DESKTOP)
                daily.recover()
                self.assertFalse(self.current.exists())
                self.assertFalse(auto.blocked(self.runtime, DESKTOP))
                self.assertTrue(daily.read(directory / "recovery.json")["parked"])
                self.assertFalse((self.runtime / "fallback").exists())
        self.assertEqual(check.call_count, 2)
        self.handback.assert_not_called()

    def test_worker_crash_releases_reservation_and_prevents_a_takeover_loop(self):
        trial.save(self.enabled, PREFERENCE)
        self.replace(daily.standalone, "transitioning", return_value=False)
        os.environ["SERVICE_RESULT"] = "watchdog"
        self.staged(standalone=True, duration=daily.UNLIMITED, takeover=True)
        marker = self.runtime / "fallback"

        def release(path, state, outcome, *, release_reservation):
            self.assertTrue(self.current.exists())
            self.assertFalse(marker.exists())
            release_reservation()
            self.assertTrue(marker.exists())
            outcome["official"] = "active"

        self.handback.side_effect = release
        daily.recover()
        self.assertFalse(self.current.exists())
        self.assertEqual(daily.read(marker)["reason"], "worker failure")
        daily.start(UID, daily.UNLIMITED, automatic=True)
        self.control.assert_not_called()
        self.candidate.assert_not_called()
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.invoke("status")
        self.assertTrue(json.loads(output.getvalue())["fallback"])
        daily.disable()
        self.assertFalse(marker.exists())

    def test_disabling_while_parked_restores_an_idle_dock(self):
        trial.save(self.enabled, PREFERENCE)
        trial.service.return_value = {"ActiveState": "inactive"}
        restore = self.replace(daily.standalone, "restore_idle")
        daily.disable()
        restore.assert_called_once_with(trial, self.runtime, self.data, reason="operator request")
        self.assertFalse(self.enabled.exists())

    def test_unrelated_invocation_or_invalid_directory_cannot_recover(self):
        self.staged()
        os.environ["INVOCATION_ID"] = "two"
        with self.assertRaises(RuntimeError):
            daily.recover()
        for name in ("../elsewhere", "/tmp/other", "run-.", "run-a/bcdefg"):
            trial.save(self.current, dict(run=name, uid=UID, invocation="two"))
            with self.assertRaises(RuntimeError):
                daily.recover()
        self.handback.assert_not_called()

    def test_failed_recovery_stays_pending_for_explicit_disable(self):
        directory = self.staged()
        self.handback.side_effect = RuntimeError("USB still busy")
        with self.assertRaisesRegex(RuntimeError, "USB still busy"):
            daily.recover()
        self.assertTrue(self.current.exists())
        self.assertFalse((directory / "complete").exists())
        self.handback.side_effect = None
        os.environ.pop("INVOCATION_ID")
        daily.disable()
        self.assertFalse(self.current.exists())
        self.assertTrue((directory / "complete").exists())
        self.assertEqual(self.handback.call_count, 2)

    def test_only_confirmed_lock_and_complete_handback_rearm_automatic_start(self):
        for lock, result, missing in (("timeout", "success", []), ("locked", "signal", []),
                                      ("locked", "success", ["dock"]), ("locked", "success", [])):
            with self.subTest(lock=lock, result=result, missing=missing):
                directory = self.staged()
                auto.arm(self.runtime, DESKTOP)
                os.environ["SERVICE_RESULT"] = result
                (directory / "desktop/runtime/.lock-pending").touch()

                def handback(path, state, outcome):
                    self.assertTrue((path / ".lock-pending").is_file())
                    outcome.update(lock_wait=dict(status=lock), missing=missing)

                self.handback.side_effect = handback
                daily.recover()
                self.assertEqual(auto.blocked(self.runtime, DESKTOP),
                                 lock != "locked" or result != "success" or bool(missing))
                self.assertFalse(self.current.exists())

    def test_recovery_reports_only_observed_disconnects_with_an_official_fallback(self):
        for official, missing, phase in (("hotplug enabled", "dock", "reconnect"),
                                         ("active", "DVI-I-1-1", "reconnect"),
                                         ("active", "original X11 session", "retry"),
                                         ("inactive", "dock", "retry")):
            with self.subTest(official=official, missing=missing):
                self.staged(monitors=[dict(card, name=f"DVI-I-{i}-1") for i, card in enumerate(CARDS, 1)])
                auto.arm(self.runtime, DESKTOP, manual=True)

                def handback(path, state, outcome):
                    outcome.update(official=official, missing=[missing])

                self.handback.side_effect = handback
                daily.recover()
                self.assertEqual(daily.read(self.runtime / auto.LATCH)["phase"], phase)
                self.assertFalse(self.current.exists())

    def test_handback_distinguishes_elapsed_timer_from_sleep_and_early_exit(self):
        finish = self.replace(auto, "finish")
        for duration, elapsed, suspend, result, clean in (
                (60, 62, 5, "success", True), (60, 30, 5, "success", False),
                (0, 10, 6, "success", True), (0, daily.DAY + 60, 5, "success", False),
                (0, 10, 6, "watchdog", False)):
            with self.subTest(duration=duration, elapsed=elapsed, suspend=suspend, result=result):
                self.staged(duration=duration)
                record = daily.read(self.current)
                trial.save(self.current, dict(record, start=time.monotonic() - elapsed, suspend_count=5))
                self.suspend_count.write_text(str(suspend))
                os.environ["SERVICE_RESULT"] = result
                daily.recover()
                self.assertEqual(finish.call_args.kwargs["clean_stop"], clean)
                self.assertFalse(self.current.exists())

    def mock_worker(self):
        self.replace(trial, "verify_hardware")
        self.replace(trial, "session_command")
        self.replace(daily, "worker_env", return_value=dict(NOTIFY_SOCKET="/fake"))
        self.replace(daily.socket, "socket")
        self.replace(os, "chmod")
        self.replace(daily.signal, "signal")
        broker = self.replace(daily.daily_broker, "Broker").return_value
        devices = broker.__enter__.return_value
        devices.environment.return_value = dict(VINO_USB_FD="5")
        devices.pass_fds.return_value = (5, 6, 7, 8, 9)
        popen = self.replace(subprocess, "Popen")
        return broker, devices, popen

    def test_only_continuous_launch_omits_validation_and_preserves_the_probe(self):
        _, _, popen = self.mock_worker()
        self.replace(daily, "monitor", return_value=0)
        for duration in (daily.UNLIMITED, 1, daily.DAY):
            with self.subTest(duration=duration):
                args = daily.arguments(duration)
                args.dock, args.card, args.second_card, args.device = DESKTOP["dock"], 0, 2, 3
                probe = trial.worker_arguments(args)
                self.assertIn("--validation", probe)
                state = dict(snapshot(), duration=duration, gpu_check_args=probe.copy())
                self.assertEqual(daily.run_worker(state, self.data), 0)
                self.assertEqual(state["gpu_check_args"], probe)
                live = popen.call_args.args[0][2:-2]
                self.assertEqual(live, [arg for arg in probe if arg != "--validation" or duration])

    def test_broker_failure_stops_worker_and_closes_parent_handles(self):
        state = snapshot()
        broker, devices, popen = self.mock_worker()
        proc = popen.return_value
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired("fake", 2), -9]
        self.replace(daily, "monitor", side_effect=RuntimeError("lost channel"))
        with self.assertRaisesRegex(RuntimeError, "lost channel"):
            daily.run_worker(state, self.data)
        args, kwargs = popen.call_args
        self.assertIn("--no-new-privs", args[0])
        self.assertEqual((kwargs["user"], kwargs["group"], kwargs["extra_groups"]), (UID, GID, []))
        self.assertEqual(kwargs["pass_fds"], devices.pass_fds.return_value)
        devices.parent_started.assert_called_once()
        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()
        broker.__exit__.assert_called_once()


if __name__ == "__main__":
    unittest.main()
