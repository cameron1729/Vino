"""Layout/recovery policy tests. These never call xrandr or systemctl."""
import importlib.util
import json
from contextlib import ExitStack
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

SPEC = importlib.util.spec_from_file_location("live_trial", Path(__file__).with_name("live-trial.py"))
trial = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(trial)

XRANDR = """Screen 0: current 3840 x 2280
eDP connected primary 1920x1200+960+1080 (normal left inverted right x axis y axis)
    EDID:
        00ffffffffffff0030ae3d4000000000
    1920x1200 60.00*+
DVI-I-1-1 connected 1920x1080+0+0 (normal left inverted right x axis y axis)
    EDID:
        00ffffffffffff000001020304050607
    1920x1080 60.00*+ 50.00 59.94
DVI-I-2-2 connected 1920x1080+1920+0 (normal left inverted right x axis y axis)
    EDID:
        00ffffffffffff000708090a0b0c0d0e
    1920x1080 60.00*+
HDMI-A-0 disconnected (normal left inverted right x axis y axis)
"""


class LayoutTests(unittest.TestCase):
    def test_snapshot_preserves_positions_refresh_and_primary(self):
        outputs = trial.parse_outputs(XRANDR)
        self.assertEqual((outputs[0]["x"], outputs[0]["y"], outputs[0]["rate"]), (960, 1080, "60.00"))
        self.assertTrue(outputs[0]["primary"])
        self.assertFalse(outputs[1]["primary"])
        self.assertFalse(outputs[3]["connected"])
        self.assertEqual(outputs[1]["edid"], "00ffffffffffff000001020304050607")

    def test_restores_by_edid_when_xrandr_renumbers_outputs(self):
        saved = trial.parse_outputs(XRANDR)
        current = trial.parse_outputs(XRANDR.replace("DVI-I-1-1", "DVI-I-7-5").replace("DVI-I-2-2", "DVI-I-9-6"))
        args = trial.layout_arguments(saved, current)
        self.assertIn("DVI-I-7-5", args)
        self.assertIn("DVI-I-9-6", args)
        self.assertNotIn("DVI-I-1-1", args)
        self.assertIn("960x1080", args)
        self.assertNotIn("HDMI-A-0", args)

    def test_restoring_other_outputs_does_not_clear_the_primary(self):
        saved = trial.parse_outputs(XRANDR)
        args = trial.layout_arguments(saved, saved)
        self.assertEqual(args.count("--primary"), 1)
        self.assertNotIn("--noprimary", args)
        self.assertLess(args.index("--primary"), args.index("DVI-I-1-1"))

    def test_layout_without_a_primary_clears_it_once_for_the_whole_screen(self):
        saved = trial.parse_outputs(XRANDR.replace(" connected primary ", " connected "))
        args = trial.layout_arguments(saved, trial.parse_outputs(XRANDR))
        self.assertEqual(args[0], "--noprimary")
        self.assertEqual(args.count("--noprimary"), 1)
        self.assertNotIn("--primary", args)

    def test_missing_monitor_does_not_restore_to_wrong_output(self):
        saved = trial.parse_outputs(XRANDR)
        with self.assertRaises(RuntimeError):
            trial.layout_arguments(saved, saved[:2])

    def test_ambiguous_edid_with_renamed_outputs_is_rejected(self):
        saved = trial.parse_outputs(XRANDR)[1]
        duplicates = [{**saved, "name": "a"}, {**saved, "name": "b"}]
        with self.assertRaises(RuntimeError):
            trial.match_output(saved, duplicates)

    def test_rotated_layout_is_rejected_before_takeover(self):
        with self.assertRaises(RuntimeError):
            trial.parse_outputs(XRANDR.replace("1920x1080+0+0 (", "1920x1080+0+0 left ("))


class CaptureSelectionTests(unittest.TestCase):
    def options(self, **overrides):
        return SimpleNamespace(**(dict(binary=Path("/worker"), dock="8-1.2", head=0, card=0,
                                       device=0, encoder="gpu", source="desktop", cursor="client",
                                       capture="direct", duration=120, fps=60, validation=True) | overrides))

    def test_dual_defaults_to_one_minute_with_two_gpu_capture_pools(self):
        def discover(args):
            args.card, args.second_card, args.dock = 2, 6, "5-2"
            return {}

        with patch.object(trial.sys, "argv", ["live-trial.py", "preflight", "--dual"]), \
             patch.object(trial, "snapshot", side_effect=discover), patch.object(trial, "check_worker") as worker, \
             patch.object(trial, "discovery_report", return_value={}), patch("builtins.print"):
            trial.main()
        arguments = worker.call_args.args[1]
        for key, expected in (("--card", "2"), ("--second-card", "6"), ("--duration", "60"),
                              ("--cursor", "client"), ("--capture", "direct"), ("--fps", "60"), ("--comparison", "gpu")):
            self.assertEqual(arguments[arguments.index(key) + 1], expected)

    def test_explicit_dual_cpu_and_historical_single_defaults(self):
        for flags in (["--dual", "--comparison", "cpu"], [], ["--capture", "direct", "--cursor", "client"]):
            with self.subTest(flags=flags), patch.object(trial, "launch") as launch, \
                    patch.object(trial.sys, "argv", ["live-trial.py", "run", *flags]):
                trial.main()
                self.assertEqual(launch.call_args.args[0].comparison, "cpu")

    def test_dual_flags_are_checked_before_any_takeover(self):
        for change in (dict(head=1), dict(cursor="evdi"), dict(encoder="cpu"), dict(source="pattern"),
                       dict(capture="shared"), dict(no_compositor=True)):
            args = self.options(dual=True, **(dict(comparison="cpu", evdi_copy_rows=None, no_compositor=False) | change))
            with self.assertRaises(ValueError):
                trial.validate_capture(args)

    def test_fault_flags_are_opt_in_and_only_allow_a_separate_validated_dual_trial(self):
        base = dict(action="run", dual=True, gpu_fault="encode-error", comparison="gpu", duration=30,
                    second_card=2, no_compositor=False, evdi_copy_rows=None)
        for change in (dict(action="self-test"), dict(dual=False), dict(validation=False), dict(duration=120),
                       dict(comparison="cpu"), dict(sleep_wake=True), dict(lock_cycle=True), dict(lock_check=True),
                       dict(dock_cycle=True), dict(suspend_resume=True), dict(evdi_copy_rows=0), dict(profile_cpu=True),
                       dict(trace_motion=True)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                trial.validate_capture(self.options(**(base | change)))
        args = self.options(**base)
        trial.validate_capture(args)
        self.assertNotIn("--gpu-fault", trial.worker_arguments(self.options()))
        for directory in (None, Path("/staged")):
            flags = trial.worker_arguments(args, directory)
            self.assertEqual(flags[flags.index("--gpu-fault") + 1], args.gpu_fault)

    def test_fault_trial_defaults_to_thirty_seconds_and_prompts_only_on_readiness(self):
        argv = ["live-trial.py", "run", "--dual", "--comparison", "gpu", "--validation", "--gpu-fault", "crash"]
        with patch.object(trial.sys, "argv", argv), patch.object(trial, "launch") as launch:
            trial.main()
        args = launch.call_args.args[0]
        self.assertEqual((args.capture, args.cursor, args.duration), ("direct", "client", 30))
        progress = trial.TrialProgress(Path("/staged"), dict(gpu_fault="crash", dual_cards=[]))
        self.assertIsNone(progress.message(dict(event="start")))
        self.assertIn("Both screens ready. Move a window", progress.message(dict(event="dual_ready")))
        with patch.object(trial.os, "geteuid", return_value=0), patch.object(trial.sys.stdout, "isatty", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "needs a terminal"):
                trial.launch(args)

    def test_private_fault_tests_never_run_as_root_or_start_a_display_trial(self):
        with patch.object(trial, "launch") as launch, patch.object(trial, "snapshot") as snapshot, \
                patch.object(trial.os, "geteuid", return_value=0), \
                patch.object(trial.sys, "argv", ["live-trial.py", "gpu-self-test"]):
            with self.assertRaisesRegex(RuntimeError, "without sudo"):
                trial.main()
            snapshot.assert_not_called()
            launch.assert_not_called()

    def test_display_power_check_is_explicit_bounded_and_dual_only(self):
        def discover(args):
            args.card, args.second_card, args.dock = 2, 6, "5-2"
            return {}
        argv = ["live-trial.py", "preflight", "--dual", "--sleep-wake"]
        with patch.object(trial.sys, "argv", argv), patch.object(trial, "snapshot", side_effect=discover) as inspect, \
             patch.object(trial, "check_worker"), patch.object(trial, "discovery_report", return_value={}), \
             patch("builtins.print"):
            trial.main()
        self.assertEqual(inspect.call_args.args[0].duration, 40)
        for overrides in [dict(dual=False), dict(action="self-test"), dict(duration=15)]:
            args = self.options(**(dict(action="run", dual=True, sleep_wake=True) | overrides))
            with self.assertRaisesRegex(ValueError, "sleep-wake"):
                trial.validate_capture(args)

    def test_lock_observation_is_opt_in_and_separate_from_sleep(self):
        with patch.object(trial.sys, "argv", ["live-trial.py", "run", "--dual", "--lock-check"]), \
                patch.object(trial, "launch") as launch:
            trial.main()
        options = launch.call_args.args[0]
        self.assertTrue(options.lock_check)
        self.assertEqual(options.duration, 60)
        self.assertNotIn("--lock-check", trial.worker_arguments(self.options()))
        for change in (dict(dual=False), dict(action="self-test"), dict(sleep_wake=True), dict(trace_motion=True)):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "lock-check"):
                trial.validate_capture(SimpleNamespace(**(vars(options) | change)))
        with patch.object(trial.subprocess, "Popen") as start, trial.observe_lock({}) as receive:
            self.assertIsNone(receive)
            start.assert_not_called()

    def test_lock_cycle_is_separate_from_lock_handover_and_power_trials(self):
        with patch.object(trial.sys, "argv", ["live-trial.py", "run", "--dual", "--lock-cycle"]), \
                patch.object(trial, "launch") as launch:
            trial.main()
        options = launch.call_args.args[0]
        self.assertTrue(options.lock_cycle)
        self.assertFalse(options.lock_glyph)
        self.assertFalse(options.lock_check)
        self.assertEqual(options.duration, 60)
        for change in (dict(dual=False), dict(action="self-test"), dict(sleep_wake=True),
                       dict(trace_motion=True), dict(lock_check=True), dict(duration=10)):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "lock-cycle"):
                trial.validate_capture(SimpleNamespace(**(vars(options) | change)))

    def test_repeat_lock_modes_select_continuous_lock_with_a_bounded_timer(self):
        for mode, limit in (("manual", 120), ("idle", 1200)):
            argv = ["live-trial.py", "run", "--dual", "--repeat-lock", mode]
            with patch.object(trial.sys, "argv", argv), patch.object(trial, "launch") as launch:
                trial.main()
            options = launch.call_args.args[0]
            self.assertEqual(options.repeat_lock, mode)
            self.assertTrue(options.lock_cycle)
            self.assertEqual(options.duration, limit)
            for change in (dict(dual=False), dict(action="self-test"), dict(duration=45), dict(sleep_wake=True),
                           dict(dock_cycle=True), dict(trace_motion=True), dict(profile_cpu=True),
                           dict(suspend_resume=True), dict(lock_check=True)):
                with self.subTest(change=change), self.assertRaisesRegex(ValueError, "repeat-lock"):
                    trial.validate_capture(SimpleNamespace(**(vars(options) | change)))

    def test_silent_lock_stops_before_the_lock_file_or_any_display_change(self):
        args = self.options(dual=True, action="run", repeat_lock="idle", lock_cycle=True,
                            one_minute_lock=True, no_compositor=False)
        with patch.object(trial.os, "geteuid", return_value=0), patch.object(trial.sys, "stdout") as output, \
                patch("builtins.open") as opened, patch.object(trial, "snapshot") as snapshot:
            output.isatty.return_value = False
            with self.assertRaisesRegex(RuntimeError, "needs a terminal"):
                trial.launch(args)
            args.repeat_lock, args.one_minute_lock = None, False
            with self.assertRaisesRegex(RuntimeError, "needs a terminal"):
                trial.launch(args)
            opened.assert_not_called()
            snapshot.assert_not_called()

    def test_only_idle_trial_can_exceed_existing_limit(self):
        for args, seconds in (([], 901), (["--lock-cycle"], 901), (["--repeat-lock", "manual"], 901),
                              (["--repeat-lock", "idle"], 1201)):
            argv = ["live-trial.py", "run", "--dual", *args, "--duration", str(seconds)]
            with patch.object(trial.sys, "argv", argv), patch.object(trial.sys, "stderr"), \
                    patch.object(trial, "launch") as launch, self.assertRaises(SystemExit):
                trial.main()
            launch.assert_not_called()

    def test_one_minute_lock_only_shortens_an_explicit_idle_trial(self):
        argv = ["live-trial.py", "run", "--dual", "--repeat-lock", "idle", "--one-minute-lock"]
        with patch.object(trial.sys, "argv", argv), patch.object(trial, "launch") as launch:
            trial.main()
        options = launch.call_args.args[0]
        self.assertTrue(options.lock_cycle)
        self.assertEqual(options.duration, 150)
        for change in (dict(repeat_lock="manual"), dict(repeat_lock=None), dict(duration=119), dict(duration=151)):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "one-minute-lock"):
                trial.validate_capture(SimpleNamespace(**(vars(options) | change)))

    def test_idle_timeout_checked_before_takeover(self):
        options = self.options(dual=True, lock_cycle=True, repeat_lock="idle", no_compositor=False,
                               trace_motion=False, duration=900)
        devices = dict(dock="1-2", selected=dict(card=2), dual_cards=[dict(card=2), dict(card=3)],
                       session=dict(Id="1", Leader="2", TimestampMonotonic="3"))
        with patch.dict(trial.os.environ, SUDO_UID='1000', DISPLAY=':0', XAUTHORITY=__file__), \
                patch.object(trial.pwd, "getpwuid", return_value=Mock(pw_name="test", pw_gid=1000)), \
                patch.object(trial, "discover", return_value=devices), patch.object(trial, "require_sleep_pipes"), \
                patch.object(trial, "session_command") as session:
            session.return_value.stdout = json.dumps(dict(autolock=True, timeout_s=900))
            with self.assertRaisesRegex(RuntimeError, "60 seconds beyond"):
                trial.snapshot(options)
            options.duration = 1200
            state = trial.snapshot(options)
            self.assertEqual(state["idle_timeout_s"], 900)
            self.assertEqual(state["repeat_lock"], "idle")
            for value in (0, -1, 1200, True, "900"):
                session.return_value.stdout = json.dumps(dict(autolock=True, timeout_s=value))
                with self.subTest(value=value), self.assertRaisesRegex(RuntimeError, "timeout"):
                    trial.snapshot(options)
            options.one_minute_lock = True
            options.duration = 150
            session.reset_mock()
            saved = dict(autolock=True, timeout_s=1800, original="inherited")
            session.return_value.stdout = json.dumps(saved)
            state = trial.snapshot(options)
            self.assertEqual(state["idle_timeout_s"], 60)
            self.assertEqual(state["original_idle_policy"], saved)
            self.assertEqual([c.args[1][3] for c in session.call_args_list], ["check", "idle-snapshot"])
            for policy in (dict(saved, autolock=False), dict(saved, original="1"), dict(saved, original=None)):
                session.return_value.stdout = json.dumps(policy)
                with self.subTest(policy=policy), self.assertRaisesRegex(RuntimeError, "KDE"):
                    trial.snapshot(options)

    def test_laptop_suspend_has_its_own_manual_dual_trial(self):
        with patch.object(trial.sys, "argv", ["live-trial.py", "run", "--dual", "--suspend-resume"]), \
                patch.object(trial, "launch") as launch:
            trial.main()
        options = launch.call_args.args[0]
        self.assertTrue(options.suspend_resume)
        self.assertFalse(options.sleep_wake)
        self.assertEqual(options.duration, 90)
        for change in (dict(dual=False), dict(action="self-test"), dict(sleep_wake=True),
                       dict(trace_motion=True), dict(lock_check=True), dict(lock_cycle=True), dict(duration=10)):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "suspend-resume"):
                trial.validate_capture(SimpleNamespace(**(vars(options) | change)))

    def test_dock_cycle_accepts_only_a_separate_stock_dual_trial(self):
        with patch.object(trial.sys, "argv", ["live-trial.py", "run", "--dual", "--dock-cycle"]), \
                patch.object(trial, "launch") as launch:
            trial.main()
        options = launch.call_args.args[0]
        self.assertTrue(options.dock_cycle)
        self.assertEqual(options.duration, 120)
        for change in (dict(dual=False), dict(action="self-test"), dict(sleep_wake=True),
                       dict(trace_motion=True), dict(profile_cpu=True), dict(evdi_copy_rows=0),
                       dict(lock_check=True), dict(lock_cycle=True), dict(duration=30), dict(suspend_resume=True)):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "dock-cycle"):
                trial.validate_capture(SimpleNamespace(**(vars(options) | change)))

    def test_dock_cycle_requires_a_serial_before_any_device_change(self):
        options = self.options(dual=True, dock_cycle=True)
        devices = dict(dock="1-2", identity=dict(serial=None), selected=dict(card=2),
                       dual_cards=[dict(card=2), dict(card=3)])
        with patch.dict(trial.os.environ, SUDO_UID='1000', DISPLAY=':0', XAUTHORITY=__file__), \
                patch.object(trial.pwd, "getpwuid", return_value=Mock(pw_name="test", pw_gid=1000)), \
                patch.object(trial, "discover", return_value=devices), patch.object(trial, "session_command") as session:
            with self.assertRaisesRegex(RuntimeError, "USB serial"):
                trial.snapshot(options)
            session.assert_not_called()

    def test_lock_pointer_is_only_loaded_for_connected_locks_and_resume(self):
        session = dict(Id="id", Leader="123", TimestampMonotonic="456")
        arrow = dict(width=2, height=1, pixels=[0, 0xff123456])
        details = dict(theme="breeze_cursors", size=24, xhot=1, yhot=0)
        with patch.object(trial, "session_command", return_value=Mock(stdout=json.dumps(arrow | details))) as load:
            self.assertIsNone(trial.prepare_lock_pointer(dict(dual=True, lock_check=True)))
            load.assert_not_called()
            for mode in (dict(lock_cycle=True), dict(lock_cycle=True, repeat_lock="idle"),
                         dict(suspend_resume=True)):
                state = dict(session=session, **mode)
                self.assertEqual(trial.prepare_lock_pointer(state), arrow)
                load.assert_called_with(state, trial.session_guard(state, "lock-pointer"), timeout=5)
                self.assertEqual(state["lock_pointer"], dict(source="theme", width=2, height=1, **details))

    def test_unavailable_or_invalid_lock_pointer_uses_the_builtin_arrow(self):
        state = dict(lock_cycle=True, session=dict(Id="id", Leader="123", TimestampMonotonic="456"))
        arrow = dict(theme="theme", size=24, width=1, height=1, xhot=0, yhot=0, pixels=[0xffffffff])
        with patch.object(trial, "session_command") as load, patch.object(trial.sys, "stderr"):
            for invalid in (dict(width=0), dict(xhot=1), dict(pixels=[]), dict(pixels=[0]),
                            dict(height=129, pixels=[0xffffffff] * 129), dict(pixels=[-1]),
                            dict(pixels=[2**32]), dict(theme="name\n"), dict(pixels=[True])):
                load.return_value.stdout = json.dumps(arrow | invalid)
                with self.subTest(invalid=invalid):
                    self.assertIsNone(trial.prepare_lock_pointer(state))
                    self.assertEqual(state["lock_pointer"], dict(source="builtin"))
            load.side_effect = RuntimeError("missing library")
            self.assertIsNone(trial.prepare_lock_pointer(state))
            self.assertEqual(state["lock_pointer"], dict(source="builtin"))

    def test_glyph_requires_the_connected_lock_cycle(self):
        with patch.object(trial.sys, "argv", ["live-trial.py", "run", "--dual", "--lock-cycle", "--lock-glyph"]), \
                patch.object(trial, "launch") as launch:
            trial.main()
        options = launch.call_args.args[0]
        self.assertTrue(options.lock_glyph)
        options.lock_cycle = False
        with self.assertRaisesRegex(ValueError, "lock-glyph"):
            trial.validate_capture(options)

    def test_lock_glyph_requires_the_installed_face_and_a_complete_mask(self):
        state = dict(uid=trial.os.getuid())
        with patch.object(trial, "session_command", return_value=Mock(stdout="")) as fonts, \
                patch.object(trial, "session_invocation", return_value=(["user-render"], {})), \
                patch.object(trial.subprocess, "run") as render:
            with self.assertRaisesRegex(RuntimeError, "HYDiShengYingXiongTi"):
                trial.lock_glyph_mask(state)
            render.assert_not_called()
            fonts.return_value.stdout = "/font.ttf\n"
            for invalid in (b"x", bytes(65536), bytes(65537)):
                render.return_value.stdout = invalid
                with self.assertRaisesRegex(RuntimeError, "render"):
                    trial.lock_glyph_mask(state)
            mask = b"x" + bytes(65535)
            render.return_value.stdout = mask
            self.assertEqual(trial.lock_glyph_mask(state), mask)
            self.assertEqual(render.call_args.args[0], ["user-render"])

    def test_dual_gpu_comparison_is_independent_of_batching(self):
        for rows in (None, 0, 128):
            args = self.options(dual=True, second_card=3, comparison="gpu", evdi_copy_rows=rows, no_compositor=False)
            trial.validate_capture(args)
            worker = trial.worker_arguments(args)
            self.assertEqual(worker[worker.index("--comparison") + 1], "gpu")
            self.assertNotIn("--evdi-copy-rows", worker)

    def test_direct_capture_reaches_staged_preflight_and_worker(self):
        options = self.options()
        trial.validate_capture(options)
        for directory in (None, Path("/var/tmp/vino-live-test")):
            arguments = trial.worker_arguments(options, directory)
            self.assertEqual(arguments[arguments.index("--capture") + 1], "direct")
            self.assertEqual(arguments[arguments.index("--cursor") + 1], "client")

    def test_unsupported_direct_combinations_fail_before_launch_side_effects(self):
        for overrides in (dict(encoder="cpu"), dict(source="pattern"), dict(cursor="evdi"), dict(head=1)):
            with self.subTest(overrides=overrides), patch.object(trial.os, "geteuid") as uid:
                with self.assertRaisesRegex(ValueError, "native capture requires"):
                    trial.launch(self.options(**overrides))
                uid.assert_not_called()

    def test_existing_comparison_arguments_keep_copied_capture(self):
        options = self.options(cursor="evdi")
        del options.capture
        trial.validate_capture(options)
        arguments = trial.worker_arguments(options)
        self.assertNotIn("--capture", arguments)

    def test_shared_capture_and_gpu_comparison_reach_worker(self):
        for flags in ([], ["--dual"]):
            argv = ["live-trial.py", "run", "--capture", "shared", "--validation", *flags]
            with self.subTest(flags=flags), patch.object(trial.sys, "argv", argv), patch.object(trial, "launch") as launch:
                trial.main()
                options = launch.call_args.args[0]
                options.second_card = 6
                for directory in (None, Path("/staged")):
                    arguments = trial.worker_arguments(options, directory)
                    for key, expected in (("--capture", "shared"), ("--comparison", "gpu"), ("--duration", "60"),
                                          ("--cursor", "client")):
                        self.assertEqual(arguments[arguments.index(key) + 1], expected)
                    self.assertIn("--validation", arguments)
                    self.assertEqual("--second-card" in arguments, bool(flags))

    def test_shared_capture_and_gpu_comparison_reject_incompatible_modes(self):
        for dual in (True, False):
            base = dict(capture="shared", comparison="gpu", action="run", dual=dual, no_compositor=False)
            for change in (dict(comparison="cpu"), dict(capture="copied"), dict(cursor="evdi"), dict(head=1),
                           dict(encoder="cpu"), dict(source="pattern"), dict(duration=0), dict(duration=121),
                           dict(validation=False), dict(action="self-test"), dict(no_compositor=True),
                           dict(evdi_copy_rows=0), dict(evdi_copy_rows=128), dict(gpu_fault="crash", duration=30),
                           dict(profile_cpu=True), dict(trace_motion=True), dict(lock_check=True), dict(lock_cycle=True),
                           dict(sleep_wake=True), dict(suspend_resume=True), dict(dock_cycle=True)):
                with self.subTest(dual=dual, change=change), patch.object(trial.os, "geteuid") as uid:
                    with self.assertRaises(ValueError):
                        trial.launch(self.options(**(base | change)))
                    uid.assert_not_called()
            for duration in (1, 120):
                trial.validate_capture(self.options(**base, duration=duration))

    def test_default_comparison_remains_compatible_with_older_worker(self):
        self.assertNotIn("--comparison", trial.worker_arguments(self.options(comparison="cpu")))


class SharedCaptureEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.head = dict(captures=3, frames_submitted=2, repair_bytes=0, shared_capture_copies=4,
                         shared_capture_bytes=4 * 1920 * 1080 * 4, shared_capture_imports=1)
        self.gpu = dict(event="gpu_totals", validation_errors=0, dispatches=2,
                        stages=dict(pixel_upload_bytes=0, direct_dispatches=2, compare_dispatches=1))
        self.exit = dict(event="exit", ok=True, outputs=[dict(self.head, head=i) for i in (0, 1)])

    def test_both_heads_require_complete_native_copies_and_clean_gpu_counts(self):
        a, b = (dict(self.gpu, head=i) for i in (0, 1))
        self.assertEqual(trial.shared_capture_evidence([a, b, self.exit], True), [(4, 1), (4, 1)])
        for wrong in ([a], [b], [a, a], [a, b, b], [a, dict(b, validation_errors=1)], [dict(a, dispatches=3), b]):
            with self.subTest(wrong=wrong), self.assertRaises(RuntimeError):
                trial.shared_capture_evidence(wrong + [self.exit], True)
        for change in (dict(captures=0), dict(captures=5), dict(repair_bytes=1), dict(shared_capture_bytes=1),
                       dict(shared_capture_copies=0), dict(shared_capture_imports=0), dict(frames_submitted=0)):
            wrong = dict(self.exit, outputs=[self.exit["outputs"][0], dict(self.head, head=1, **change)])
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                trial.shared_capture_evidence([a, b, wrong], True)
        for change in (dict(pixel_upload_bytes=1), dict(direct_dispatches=0), dict(compare_dispatches=-1)):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                trial.shared_capture_evidence([dict(a, stages=a["stages"] | change), b, self.exit], True)
        for wrong in ([], [self.exit, self.exit], [dict(self.exit, ok=False)], [dict(self.exit, outputs=[self.head])]):
            with self.subTest(wrong=wrong), self.assertRaises(RuntimeError):
                trial.shared_capture_evidence([a, b] + wrong, True)

    def test_single_head_verifies_final_counts_even_without_a_second_image(self):
        final = dict(self.head, captures=1, event="exit", ok=True)
        self.gpu["stages"]["compare_dispatches"] = 0
        self.assertEqual(trial.shared_capture_evidence([self.gpu, final], False), [(4, 0)])
        with self.assertRaises(RuntimeError):
            trial.shared_capture_evidence([self.gpu, dict(final, repair_bytes=16)], False)
        with self.assertRaises(RuntimeError):
            trial.shared_capture_evidence([self.gpu, dict(final, unchanged_captures=1)], False)

    def test_changed_frames_need_gpu_comparisons_but_cursor_updates_and_power_resets_do_not(self):
        self.gpu["stages"]["compare_dispatches"] = 0
        frame = dict(event="frame", head=0, captured=True)
        final = dict(self.head, event="exit", ok=True)
        with self.assertRaisesRegex(RuntimeError, "encoding and comparison"):
            trial.shared_capture_evidence([frame, frame, self.gpu, final], False)
        events = [frame, dict(frame, captured=False), dict(event="output", head=0, state="blanked"),
                  frame, self.gpu, final]
        self.assertEqual(trial.shared_capture_evidence(events, False), [(4, 0)])


class MotionTraceTests(unittest.TestCase):
    def test_layout_does_not_wait_for_an_x11_diagnostic_after_enabling_evdi(self):
        current = trial.parse_outputs(XRANDR)
        state = dict(panel=current[0], trace_motion=True, managed=current[:3], outputs=current, monitors=current[1:3])
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            trial.save(directory / "state.json", state)
            (directory / "events.jsonl").write_text(json.dumps(dict(event="monitor", edid=current[1]["edid"])) + "\n")
            with patch.object(trial, "outputs", return_value=current), patch.object(trial, "same_session", return_value=True), \
                 patch.object(trial, "desktop_command") as layout, \
                 patch.object(trial, "start_motion_trace", side_effect=AssertionError("would block capture")):
                trial.configure_layout(directory)
                layout.assert_called_once()

    def test_diagnostics_start_only_when_requested(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            for enabled in (False, True):
                state = dict(trace_motion=enabled)
                trial.save(directory / "state.json", state)
                with patch.object(trial, "start_motion_trace") as trace:
                    trial.start_diagnostics(directory)
                    if enabled:
                        trace.assert_called_once_with(directory, state)
                    else:
                        trace.assert_not_called()

    def test_initialization_output_does_not_count_as_trace_readiness(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            process = Mock()
            process.poll.return_value = None

            def launch(*args, **kwargs):
                kwargs["stdout"].write('{"event":"initializing","step":"open_display"}\n')
                kwargs["stdout"].flush()
                return process

            with patch.object(trial, "session_invocation", return_value=(["trace"], None)), \
                 patch.object(trial.subprocess, "Popen", side_effect=launch), \
                 patch.object(trial.time, "monotonic", side_effect=[0, 0, 4]), \
                 patch.object(trial.time, "sleep"):
                with self.assertRaisesRegex(RuntimeError, "last step: open_display"):
                    trial.start_motion_trace(directory, dict(duration=60))

    def test_trace_start_after_initialization_is_accepted(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            process = Mock()
            process.poll.return_value = None

            def launch(*args, **kwargs):
                kwargs["stdout"].write('{"event":"initializing","step":"subscribe"}\n{"event":"start"}\n')
                kwargs["stdout"].flush()
                return process

            with patch.object(trial, "session_invocation", return_value=(["trace"], None)), \
                 patch.object(trial.subprocess, "Popen", side_effect=launch), \
                 patch.object(trial.time, "monotonic", side_effect=[0, 0]):
                trial.start_motion_trace(directory, dict(duration=60))

    def test_worker_failure_detail_survives_a_partial_last_log_line(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            self.assertIsNone(trial.trial_error(directory))
            (directory / "events.jsonl").write_text(
                '{"event":"exit","error":"X11 trial trace-start failed: open_display timed out"}\n{"event":')
            self.assertEqual(trial.trial_error(directory), "X11 trial trace-start failed: open_display timed out")


class ThermalTests(unittest.TestCase):
    def test_tachometers_stay_separate_and_missing_data_is_not_zero(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for i, (name, fields) in enumerate([
                ("thinkpad", dict(fan1_input="0", fan2_input="1930")),
                ("acpi_fan", dict(fan1_input="6000")),
                ("k10temp", dict(temp1_label="Tctl", temp1_input="51000")),
            ]):
                hw = root / f"hwmon{i}"
                hw.mkdir()
                for field, value in dict(name=name, **fields).items():
                    (hw / field).write_text(value)
            profile = root / "profile"
            profile.write_text("low-power")
            thermals = trial.TrialThermals(root, profile)
            thermals.sample()
            thermals.sample()
            (root / "hwmon0/fan1_input").write_text("1500")
            (root / "hwmon0/fan2_input").unlink()
            (root / "hwmon2/temp1_input").write_text("unavailable")
            profile.unlink()
            thermals.sample(force=True)
            data = thermals.result()
            self.assertEqual([s["platform_profile"] for s in data["samples"]], ["low-power", None])
            self.assertEqual(data["ranges"]["fan1_input"]["min"], 0)
            self.assertEqual(data["ranges"]["fan1_input"]["max"], 1500)
            self.assertIsNone(data["ranges"]["fan2_input"]["end"])
            self.assertEqual(data["ranges"]["Tctl"]["start"], 51)
            self.assertIsNone(data["ranges"]["Tctl"]["end"])

    def test_duplicate_fan_labels_and_invalid_readings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hw = root / "hwmon0"
            hw.mkdir()
            (hw / "name").write_text("thinkpad")
            for fan in ("fan1", "fan2"):
                (hw / f"{fan}_label").write_text("Fan")
                (hw / f"{fan}_input").write_text("1950")
            thermals = trial.TrialThermals(root, root / "absent")
            thermals.sample()
            (hw / "fan2_input").write_text("nan")
            thermals.sample(force=True)
            data = thermals.result()
            self.assertEqual(data["ranges"]["Fan (hwmon0/fan1_input)"]["end"], 1950)
            self.assertIsNone(data["ranges"]["Fan (hwmon0/fan2_input)"]["end"])

    def test_no_thermal_sensors_never_blocks_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            thermals = trial.TrialThermals(root, root / "absent")
            thermals.sample()
            trial.save(root / "recovery.json", {"restored": True})
            self.assertTrue(trial.wait_for_recovery(root, 2, thermals)["restored"])
            self.assertEqual(thermals.result()["ranges"], {})


class CpuProfileTests(unittest.TestCase):
    def test_profiler_follows_worker_threads_with_kernel_and_user_cpu_samples(self):
        args = trial.cpu_profile_command(["worker", "--duration", "90"], Path("/tmp/profile.data"))
        self.assertEqual(args[args.index("--") + 1:], ["worker", "--duration", "90"])
        self.assertEqual(args[args.index("--event") + 1], "cpu-clock")
        self.assertEqual(args[args.index("--clockid") + 1], "mono")
        self.assertEqual(args[args.index("--call-graph") + 1], "dwarf,8192")
        self.assertIn("--no-buildid-cache", args)
        self.assertNotIn("--no-inherit", args)
        self.assertNotIn("--all-cpus", args)

    def test_wrapped_worker_keeps_readiness_watchdog_and_independent_recovery(self):
        directory = Path("/var/tmp/vino-profile-test")
        worker = trial.cpu_profile_command([str(directory / "worker")], directory / "profile.data")
        args = trial.unit_command(directory, worker, 92, stop_timeout=5)
        self.assertIn("NotifyAccess=all", args)
        self.assertIn("KillMode=control-group", args)
        self.assertIn("WatchdogSec=5s", args)
        self.assertIn("TimeoutStopSec=5s", args)
        self.assertTrue(any("ExecStopPost=" in arg and "recover-start" in arg for arg in args))
        self.assertEqual(args[args.index("--") + 1:], worker)

    def test_missing_kernel_symbols_fail_before_recording(self):
        with tempfile.TemporaryDirectory() as name:
            with patch.object(Path, "read_text", return_value="0000000000000000 T copy_user\n"), \
                 patch.object(trial, "command") as command:
                with self.assertRaisesRegex(RuntimeError, "kernel symbol addresses"):
                    trial.prepare_cpu_profile(Path(name))
                command.assert_not_called()

    def test_profiler_permission_error_does_not_produce_a_success_manifest(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            with patch.object(Path, "read_text", return_value="ffffffff81000000 T copy_user\n"), \
                 patch.object(trial, "command", side_effect=RuntimeError("perf denied")):
                with self.assertRaisesRegex(RuntimeError, "perf denied"):
                    trial.prepare_cpu_profile(directory)
            self.assertFalse((directory / "profile.json").exists())
            self.assertEqual(stat.S_IMODE((directory / "profile-kallsyms").stat().st_mode), 0o600)

    def test_empty_recording_is_not_accepted(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            with patch.object(Path, "read_text", return_value="ffffffff81000000 T copy_user\n"), \
                 patch.object(trial, "command", return_value=subprocess.CompletedProcess([], 0, "", "")):
                with self.assertRaisesRegex(RuntimeError, "no preflight samples"):
                    trial.prepare_cpu_profile(directory)
            self.assertFalse((directory / "profile.json").exists())

    def test_profile_symbols_become_readable_only_after_worker_recovery(self):
        state = dict(mock=False, takeover=False, mask_added=False, dock="8-1.2", profile_cpu=True,
                     bindings={}, uid=1, gid=1)
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            trial.save(directory / "state.json", state)
            staged_recovery(self, directory, state)
            (directory / "worker").write_bytes(b"binary")
            (directory / "worker").chmod(0o700)
            (directory / "profile.data").write_bytes(b"samples")
            with patch.object(trial, "interface_bindings", return_value={}), patch.object(trial.os, "chown"):
                trial.recover(directory)
            self.assertTrue(json.loads((directory / "recovery.json").read_text())["restored"])
            self.assertEqual(stat.S_IMODE((directory / "worker").stat().st_mode), 0o744)
            self.assertEqual(stat.S_IMODE((directory / "profile.data").stat().st_mode), 0o600)


def staged_recovery(test, directory, state):
    screens = state.get("outputs") or trial.parse_outputs(XRANDR)
    state.update(outputs=screens, panel=screens[0], monitors=screens[1:3], managed=screens[:3],
                 selected={"card": 2, "inode": 8, "connector": "card2-test"}, identity={"instance": 2})
    for key in ("evdi_copy_restore_pending", "compositor_restore_pending", "compositor_was_active"):
        state.setdefault(key, False)
    stack = test.enterContext(ExitStack())
    if state.get("evdi_copy"):
        state["evdi_version"] = state["evdi_copy"]["srcversion"]
    else:
        version = directory / "version"
        version.write_text("installed")
        state["evdi_version"] = "installed"
        stack.enter_context(patch.object(trial, "EVDI_VERSION_PATH", version))
    trial.save_snapshot(directory, state)
    stack.enter_context(patch.object(trial, "official_interfaces"))
    for key, value in (("check_release", None), ("same_session", True), ("service", {"ActiveState": "inactive"}),
                       ("current_dock", state["dock"]), ("require_official", {}), ("compositor_active", False),
                       ("outputs", screens)):
        stack.enter_context(patch.object(trial, key, return_value=value))
    stack.enter_context(patch.object(trial, "MASK", directory / "service.mask"))
    stack.enter_context(patch.object(trial.time, "sleep"))


class RecoveryTests(unittest.TestCase):
    def test_compositor_restore_is_armed_before_suspend_can_fail(self):
        state = dict(mock=False, suspend_compositor=True, compositor_was_active=True, compositor_restore_pending=False,
                     takeover=False, mask_added=False)
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            trial.save(directory / "state.json", state)
            def suspend(saved, active):
                self.assertFalse(active)
                self.assertTrue(json.loads((directory / "state.json").read_text())["compositor_restore_pending"])
                raise RuntimeError("suspend interrupted")
            with patch.object(trial, "verify_original"), patch.object(trial, "set_compositor_active", side_effect=suspend), \
                 patch.object(trial, "command") as command:
                with self.assertRaisesRegex(RuntimeError, "suspend interrupted"):
                    trial.prepare(directory)
                command.assert_not_called()

    def test_compositor_restoration_failure_does_not_prevent_display_recovery(self):
        state = dict(mock=False, takeover=True, mask_added=False, dock="8-1.2",
                     outputs=trial.parse_outputs(XRANDR), bindings={}, uid=1, gid=1,
                     compositor_restore_pending=True)
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            staged_recovery(self, directory, state)
            with patch.object(trial, "notify"), patch.object(trial, "command") as command, \
                 patch.object(trial, "outputs", side_effect=[[dict(state["panel"], x=0), *state["outputs"][1:]], state["outputs"], state["outputs"]]), \
                 patch.object(trial, "desktop_command") as restore, \
                 patch.object(trial, "set_compositor_active", side_effect=RuntimeError("resume failed")) as compositor, \
                 patch.object(trial, "interface_bindings", return_value={}), \
                 patch.object(trial.os, "chown"):
                with self.assertRaisesRegex(RuntimeError, "compositor restoration: resume failed"):
                    trial.recover(directory)
                compositor.assert_called_once_with(state, True)
                command.assert_called_once_with(["systemctl", "start", trial.SERVICE], timeout=12)
                restore.assert_called_once()

    def test_compositor_restores_after_failure_before_display_takeover(self):
        state = dict(mock=False, takeover=False, mask_added=False, dock="8-1.2",
                     bindings={}, uid=1, gid=1, compositor_restore_pending=True)
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            staged_recovery(self, directory, state)
            with patch.object(trial, "notify"), patch.object(trial, "command") as command, \
                 patch.object(trial, "set_compositor_active") as compositor, \
                 patch.object(trial, "interface_bindings", return_value={}), \
                 patch.object(trial.os, "chown"):
                trial.recover(directory)
                compositor.assert_called_once_with(dict(state, compositor_restore_pending=False), True)
                command.assert_not_called()
            self.assertTrue(json.loads((directory / "recovery.json").read_text())["restored"])

    def test_compositor_left_disabled_when_it_was_disabled_before_trial(self):
        state = dict(mock=False, takeover=False, mask_added=False, dock="8-1.2",
                     bindings={}, uid=1, gid=1, compositor_restore_pending=False,
                     compositor_was_active=False)
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            staged_recovery(self, directory, state)
            with patch.object(trial, "notify"), patch.object(trial, "set_compositor_active") as compositor, \
                 patch.object(trial, "interface_bindings", return_value={}), \
                 patch.object(trial.os, "chown"):
                trial.recover(directory)
                compositor.assert_not_called()

    def test_cleanup_survives_service_restart_failure_and_reports_it(self):
        state = dict(mock=False, takeover=True, mask_added=False, dock="8-1.2",
                     outputs=trial.parse_outputs(XRANDR), bindings={"2": "snd-usb-audio"}, uid=1, gid=1)
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            staged_recovery(self, directory, state)
            with patch.object(trial, "notify"), patch.object(trial, "command", side_effect=RuntimeError("start failed")), \
                 patch.object(trial, "outputs", side_effect=[[dict(state["panel"], x=0), *state["outputs"][1:]], state["outputs"], state["outputs"]]), \
                 patch.object(trial, "desktop_command") as restore, \
                 patch.object(trial, "interface_bindings", return_value=state["bindings"]), \
                 patch.object(trial.os, "chown"):
                with self.assertRaisesRegex(RuntimeError, "start failed"):
                    trial.recover(directory)
                restore.assert_called_once()
            result = json.loads((directory / "recovery.json").read_text())
            self.assertFalse(result["restored"])
            self.assertEqual(result["errors"], ["service start failed: start failed"])

    def test_audio_or_network_change_is_a_failed_recovery(self):
        state = dict(mock=False, takeover=False, mask_added=False, dock="8-1.2",
                     bindings={"2": "snd-usb-audio", "5": "cdc_ncm"}, uid=1, gid=1)
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            staged_recovery(self, directory, state)
            with patch.object(trial, "notify"), patch.object(trial, "interface_bindings", return_value={}), \
                 patch.object(trial.os, "chown"):
                with self.assertRaisesRegex(RuntimeError, "bindings changed"):
                    trial.recover(directory)


class EvdiBatchTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.parameter = self.directory / 'batch'
        self.version = self.directory / 'version'
        self.active = self.directory / 'active.json'
        self.parameter.write_text('0\n')
        self.version.write_text('candidate\n')
        trial.save(self.active, dict(directory=str(self.directory)))
        trial.save(self.directory / 'state.json', dict(kernel=trial.os.uname().release,
                   goal='candidate', phase='complete', versions=dict(candidate='candidate')))
        for attribute, path in [('EVDI_BATCH_PARAMETER', self.parameter),
                                ('EVDI_VERSION_PATH', self.version), ('EVDI_MODULE_STATE', self.active)]:
            item = patch.object(trial, attribute, path)
            item.start()
            self.addCleanup(item.stop)

    def test_configuration_accepts_only_the_prepared_loaded_candidate(self):
        self.assertEqual(trial.evdi_copy_configuration(128),
                         dict(rows=128, previous=0, srcversion='candidate'))
        self.version.write_text('original\n')
        with self.assertRaisesRegex(RuntimeError, 'candidate is not loaded'):
            trial.evdi_copy_configuration(128)
        self.assertEqual(self.parameter.read_text(), '0\n')

    def test_shared_capture_requires_abi_two_and_completed_unbatched_candidate(self):
        with patch.object(trial, "EVDI_SHARED_ABI", self.directory / "abi") as abi:
            for version in (None, "1", "3"):
                if version:
                    abi.write_text(version)
                with self.subTest(version=version), self.assertRaisesRegex(RuntimeError, "ABI 2"):
                    trial.evdi_shared_configuration()
            abi.write_text("2\n")
            self.assertEqual(trial.evdi_shared_configuration(), dict(rows=0, previous=0, srcversion="candidate"))
            self.parameter.write_text("32\n")
            with self.assertRaisesRegex(RuntimeError, "batching disabled"):
                trial.evdi_shared_configuration()
            self.parameter.write_text("0\n")
            self.version.write_text("old")
            with self.assertRaisesRegex(RuntimeError, "candidate is not loaded"):
                trial.evdi_shared_configuration()
            self.assertEqual(self.parameter.read_text(), "0\n")

    def test_configuration_rejects_nonzero_starting_value(self):
        self.parameter.write_text('32\n')
        with self.assertRaisesRegex(RuntimeError, 'batching disabled'):
            trial.evdi_copy_configuration(128)

    def test_configuration_rejects_unfinished_switch(self):
        state = json.loads((self.directory / 'state.json').read_text())
        state['phase'] = 'prepared'
        trial.save(self.directory / 'state.json', state)
        with self.assertRaisesRegex(RuntimeError, 'not completed'):
            trial.evdi_copy_configuration(128)

    def test_module_change_prevents_parameter_write(self):
        trial.set_evdi_copy_rows(dict(srcversion='candidate'), 128)
        self.version.write_text('replacement\n')
        with self.assertRaisesRegex(RuntimeError, 'module changed'):
            trial.set_evdi_copy_rows(dict(srcversion='candidate'), 0)
        self.assertEqual(self.parameter.read_text(), '128\n')

    def test_prepare_arms_reset_before_enabling_batching_and_after_official_stop(self):
        state = dict(mock=False, mask_added=False, takeover=False,
                     evdi_copy=dict(rows=128, previous=0, srcversion='candidate'),
                     evdi_copy_restore_pending=False)
        trial.save(self.directory / 'state.json', state)
        calls = []

        def command(args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 1 if args[0] == 'pgrep' else 0, '0', '')

        def enable(config, value):
            saved = json.loads((self.directory / 'state.json').read_text())
            self.assertTrue(saved['evdi_copy_restore_pending'])
            self.assertIn(['systemctl', 'stop', trial.SERVICE], calls)
            raise RuntimeError('interrupted write')

        state["suspend_compositor"] = False
        trial.save(self.directory / 'state.json', state)
        with patch.object(trial, 'command', side_effect=command), patch.object(trial, 'verify_original'), \
                patch.object(trial, 'mask_service'), patch.object(trial, 'verify_hardware'), \
                patch.object(trial, 'set_evdi_copy_rows', side_effect=enable):
            with self.assertRaisesRegex(RuntimeError, 'interrupted write'):
                trial.prepare(self.directory)

    def recover_case(self, fail=False):
        state = dict(mock=False, takeover=True, mask_added=False, dock='mock', bindings={},
                     uid=1, gid=1, outputs=[], evdi_copy_restore_pending=True,
                     evdi_copy=dict(rows=128, previous=0, srcversion='candidate'))
        trial.save(self.directory / 'state.json', state)
        staged_recovery(self, self.directory, state)
        self.parameter.write_text('128\n')

        def command(args, **kwargs):
            if args[:2] == ['systemctl', 'start']:
                self.assertEqual(self.parameter.read_text().strip(), '128' if fail else '0')
            return subprocess.CompletedProcess(args, 0, '', '')

        with patch.object(trial, 'command', side_effect=command) as run, \
                patch.object(trial, 'desktop_command'), \
                patch.object(trial, 'interface_bindings', return_value={}), patch.object(trial.os, 'chown'):
            if fail:
                with patch.object(trial, 'set_evdi_copy_rows', side_effect=RuntimeError('reset failed')):
                    with self.assertRaisesRegex(RuntimeError, 'batch restoration'):
                        trial.recover(self.directory)
            else:
                trial.recover(self.directory)
            run.assert_any_call(['systemctl', 'start', trial.SERVICE], timeout=12)
        return json.loads((self.directory / 'recovery.json').read_text())

    def test_recovery_resets_batching_before_restarting_official_driver(self):
        result = self.recover_case()
        self.assertTrue(result['restored'])
        self.assertEqual(result['evdi_copy_rows_restored'], 0)

    def test_reset_failure_is_reported_without_skipping_display_restoration(self):
        result = self.recover_case(fail=True)
        self.assertFalse(result['restored'])
        self.assertIn('EVDI batch restoration: reset failed', result['errors'])


if __name__ == "__main__":
    unittest.main()
