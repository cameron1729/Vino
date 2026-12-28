# SPDX-License-Identifier: GPL-2.0-or-later
"""Daily desktop telemetry and reports with synthetic proc, sysfs and worker logs."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("daily_metrics", Path(__file__).with_name("daily_metrics.py"))
metrics = importlib.util.module_from_spec(spec)
spec.loader.exec_module(metrics)


class DailyMetricsTests(unittest.TestCase):
    def setUp(self):
        tree = tempfile.TemporaryDirectory()
        self.addCleanup(tree.cleanup)
        self.root = Path(tree.name)
        self.proc = self.root / "proc/123"
        self.fds = self.proc / "fdinfo"
        self.fds.mkdir(parents=True)
        self.sys = self.root / "sys"
        self.hwmon = self.sys / "class/hwmon"
        self.hwmon.mkdir(parents=True)
        self.profile = self.sys / "firmware/acpi/platform_profile"
        self.profile.parent.mkdir(parents=True)
        self.profile.write_text("low-power\n")
        self.write_stat()
        self.monitor = metrics.Metrics(123, proc=self.root / "proc", sys=self.sys)
        self.events = self.root / "events.jsonl"
        self.summary = self.root / "metrics.json"

    def write_stat(self, pages=30, identity=11):
        fields = [0] * 22
        fields[11], fields[12], fields[17], fields[19], fields[21] = 10, 15, 5, identity, pages
        self.proc.joinpath("stat").write_text("123 (worker) name) " + " ".join(map(str, fields)))

    def collect(self, seconds):
        self.monitor._collect(self.monitor.started + seconds)
        return self.monitor.summary()

    def test_non_blocking_and_never_queue_multiple_samples(self):
        unblock = threading.Event()
        with patch.object(metrics, "_sensors", side_effect=lambda sys: unblock.wait(timeout=2) and {}), \
                patch.object(metrics.time, "monotonic", return_value=self.monitor.started) as clock:
            self.assertTrue(self.monitor.sample())
            try:
                clock.return_value += 11
                self.assertFalse(self.monitor.sample())
                self.assertEqual(self.monitor.summary()["samples"], 0)
            finally:
                unblock.set()
                self.monitor.task.join(1)
            self.assertEqual(self.monitor.summary()["samples"], 1)
            self.assertTrue(self.monitor.sample())
            self.monitor.task.join(1)
            clock.return_value += 9
            self.assertFalse(self.monitor.sample())
            self.assertEqual(self.monitor.summary()["samples"], 2)

    def test_unreadable_sensors_zero_fan_and_duplicate_drm_clients(self):
        for name, values in {
            "thinkpad": {"fan1_input": "0", "fan2_input": "unknown"},
            "k10temp": {"temp1_label": "Tctl", "temp1_input": "63375"},
        }.items():
            path = self.hwmon / ("hwmon_" + name)
            path.mkdir()
            for key, value in dict(values, name=name).items():
                path.joinpath(key).write_text(value)
        for fd, client in enumerate([21, 22, 21]):
            self.fds.joinpath(str(fd)).write_text(
                f"drm-driver:\tamdgpu\ndrm-client-id:\t{client}\ndrm-memory-gtt:\t128 KiB\n"
                "drm-memory-vram:\t2 MiB\n")
        counters = self.collect(0)["counters"]
        self.assertEqual(counters["fan1_rpm"]["first"], 0)
        self.assertNotIn("fan2_rpm", counters)
        self.assertEqual(counters["tctl_c"]["first"], 63.375)
        self.assertEqual(counters["open_fds"]["last"], 3)
        self.assertEqual(counters["drm_gtt_bytes"]["last"], 2 * 128 * 1024)
        self.assertEqual(counters["drm_vram_bytes"]["last"], 4 * 1024**2)
        self.assertEqual(counters["worker_cpu_s"]["last"], 25 / metrics.TICKS)
        self.assertEqual(counters["threads"]["last"], 5)

    def test_descriptor_bound_and_pid_reuse(self):
        self.fds.rmdir()
        first = self.collect(0)
        self.assertNotIn("open_fds", first["counters"])
        self.write_stat(2000, identity=12)
        self.assertEqual(self.collect(10)["missed"], 1)
        self.proc.joinpath("stat").unlink()
        self.assertEqual(self.collect(20)["missed"], 2)
        self.assertEqual(first["missed"], 0)
        self.assertEqual(self.monitor.summary()["samples"], 1)

    def test_warmup_growth_missing_counters_and_profile_change(self):
        first = self.collect(0)
        self.write_stat(888)
        self.collect(11)
        self.write_stat(333)
        self.collect(61)
        self.profile.write_text("performance")
        self.write_stat(345)
        summary = self.collect(82)
        self.summary.write_text(json.dumps(summary))
        report = metrics.analyse(self.root)
        usage = report["metrics"]["counters"]["rss_bytes"]
        self.assertEqual(usage, dict(samples=4, first=30 * metrics.PAGE_SIZE, peak=888 * metrics.PAGE_SIZE,
                                     last=345 * metrics.PAGE_SIZE, warm=333 * metrics.PAGE_SIZE))
        self.assertEqual(first["counters"]["rss_bytes"]["peak"], 30 * metrics.PAGE_SIZE)
        self.assertIn("profile_changed", report["flags"])
        self.assertIn("rss_bytes_above_warmup", report["flags"])
        self.assertIn("drm_vram_bytes_unavailable", report["flags"])
        self.assertNotIn("threads_above_warmup", report["flags"])

    def test_cpu_deltas_use_shared_window_and_skip_initialisation(self):
        self.summary.write_text(json.dumps(dict(first_sample_s=3, elapsed_s=13, counters={
            "worker_cpu_s": {"first": 2, "last": 3},
            "supervisor_cpu_s": {"first": 0.15, "last": 0.35}})))
        report = metrics.analyse(self.root)
        self.assertEqual(report["metrics"]["cpu_percent_one_core"], {"worker": 10, "supervisor": 2, "combined": 12})

    def test_worker_and_supervisor_clocks_exclude_children_over_multiple_days(self):
        fields = (self.proc / "stat").read_text().rsplit(")", 1)[1].split()
        fields[13:15] = ["123456", "654321"]
        self.proc.joinpath("stat").write_text("123 (worker) " + " ".join(fields))
        for elapsed in (0, 10, 100 * metrics.DAY):
            with patch.object(metrics.time, "process_time", return_value=5 + elapsed / 100):
                summary = self.collect(elapsed)
        self.summary.write_text(json.dumps(summary))
        report = metrics.analyse(self.root)
        self.assertIn("resource_sample_gap", report["flags"])
        self.assertIn("worker_log_stale", report["flags"])
        self.assertFalse(report["eight_hours_reached"])
        self.assertEqual(report["metrics"]["cpu_percent_one_core"], {"worker": 0, "supervisor": 1, "combined": 1})
        self.assertEqual(summary["counters"]["worker_cpu_s"]["last"], 25 / metrics.TICKS)
        self.assertLess(len(json.dumps(summary)), 4096)

    @staticmethod
    def observations(seconds):
        outputs = [dict(head=i, captures=24, frames_submitted=22, shared_capture_copies=24,
                        shared_capture_imports=1, pool_exhaustions=0, repair_bytes=0,
                        long_frame_ages=2, max_frame_age_ms=53.5) for i in (0, 1)]
        yield dict(event="start", elapsed_s=0, capture_storage="shared", daily=True, uid=123,
                   no_new_privs=True, effective_capabilities=0)
        yield dict(event="dual_ready", elapsed_s=4)
        for elapsed in range(4, seconds + 5, 10):
            yield dict(event="health", elapsed_s=elapsed, outputs=outputs,
                       gpu_sensor=dict(reported_watts=17, gpu_busy_percent=30),
                       thread_cpu=[dict(name="secret-data", tid=123)])
        yield dict(event="phase", phase="stopping", elapsed_s=seconds + 4)
        for head in (0, 1):
            yield dict(event="gpu_totals", elapsed_s=seconds + 5, head=head, validation_errors=0,
                       stages=dict(compare_dispatches=23, direct_dispatches=22, pixel_upload_bytes=0))
        yield dict(event="exit", elapsed_s=seconds + 6, outputs=outputs, ok=True)

    def write(self, items):
        with self.events.open("w") as f:
            for item in items:
                f.write(json.dumps(item) + "\n")

    def test_capture_wait_exceeds_refresh_even_with_fast_gpu_and_short_frame_age(self):
        events = list(self.observations(10))
        first, second = events[-1]["outputs"]
        first.update(shared_capture_copies=100, grab_ms=2600, shared_capture_ms=85, max_frame_age_ms=2)
        second.update(shared_capture_copies=100, grab_ms=110, shared_capture_ms=80)
        self.write(events)
        report = metrics.analyse(self.root)
        self.assertEqual(report["heads"][0]["mean_grab_ms"], 26)
        self.assertEqual(report["heads"][0]["mean_gpu_copy_ms"], .85)
        self.assertEqual(report["heads"][1]["mean_grab_ms"], 1.1)
        self.assertIn("mean_grab_over_refresh", report["flags"])
        first.update(shared_capture_copies=0)
        self.write(events)
        report = metrics.analyse(self.root)
        self.assertNotIn("mean_grab_ms", report["heads"][0])
        self.assertNotIn("mean_grab_over_refresh", report["flags"])

    def test_full_day_accounts_for_ready_time_and_excludes_shutdown(self):
        self.write(self.observations(metrics.DAY))
        report = metrics.analyse(self.root)
        self.assertEqual(report["duration_s"], metrics.DAY)
        self.assertTrue(report["eight_hours_reached"])
        self.assertEqual(report["heads"][1]["shared_capture_copies"], 24)
        self.assertEqual(report["heads"][0]["compare_dispatches"], 23)
        self.assertEqual(report["heads"][0]["long_frame_ages"], 2)
        self.assertEqual(report["amd_device"]["reported_watts"]["peak"], 17)
        self.assertEqual(report["validation_errors"], 0)
        self.assertIsNone(report["validation_enabled"])
        self.assertIsNone(report["gpu_timestamps"])
        self.assertTrue(report["exit_ok"])
        self.assertTrue(report["worker_reports_unprivileged"])
        self.assertEqual(report["flags"], ["metrics_unavailable"])
        self.assertNotIn("secret-data", json.dumps(report))
        self.assertLess(len(json.dumps(report)), 4096)
        short = list(self.observations(0))
        for event in short[-4:]:
            event["elapsed_s"] += metrics.DAY - 1
        self.write(short)
        report = metrics.analyse(self.root)
        self.assertFalse(report["eight_hours_reached"])
        self.assertIn("health_gap", report["flags"])

    def test_running_or_incomplete_never_implies_success(self):
        self.write(list(self.observations(30))[:-4])
        with self.events.open("a") as f:
            f.write('{"event":"exit"')
        report = metrics.analyse(self.root)
        self.assertIsNone(report["exit_ok"])
        self.assertIsNone(report["validation_errors"])
        self.assertEqual(report["duration_s"], 30)
        self.assertIn("incomplete_event_log", report["flags"])
        self.assertIn("no_exit_yet", report["flags"])

    def test_live_rotated_journal_retains_duration_cpu_and_validation_without_false_gap(self):
        events = list(self.observations(20))[:-4]
        events[0]["duration_s"] = 0
        for i, health in enumerate(events[2:]):
            health.update(captures=100 + 1000 * i, thread_cpu=[
                dict(name=f"vino-capture-{tid}", tid=tid, user_seconds=i * .12, system_seconds=.01)
                for tid in (11, 12)])
            for head in health["outputs"]:
                head.update(validation_errors=head["head"], superseded_captures=50)
            if i > 0:
                health["elapsed_s"] += 100 * metrics.DAY
        events[3].update(history_trimmed=True, health_gap=False)
        self.write(events)
        report = metrics.analyse(self.root)
        self.assertTrue(report["history_trimmed"])
        self.assertTrue(report["continuous"])
        self.assertIsNone(report["requested_duration_s"])
        self.assertTrue(report["eight_hours_reached"])
        self.assertEqual(report["duration_s"], 100 * metrics.DAY + 20)
        self.assertEqual(report["capture_thread_cpu_ms_per_capture"], .24)
        self.assertEqual(report["validation_errors"], 1)
        self.assertEqual(report["validation_source"], "last_health")
        self.assertEqual(report["heads"][0]["superseded_captures"], 50)
        self.assertIn("validation_errors", report["flags"])
        self.assertNotIn("health_gap", report["flags"])
        events[3]["health_gap"] = True
        self.write(events)
        self.assertIn("health_gap", metrics.analyse(self.root)["flags"])
        events[3]["health_gap"] = False
        events[4]["elapsed_s"] += 90
        self.write(events)
        self.assertIn("health_gap", metrics.analyse(self.root)["flags"])

    def test_continuous_capture_reports_disabled_validation_during_and_after_the_run(self):
        events = list(self.observations(10))
        events[0].update(duration_s=0, validation_enabled=False)
        events.insert(1, dict(event="gpu", elapsed_s=1, gpu_timestamps=False))
        for head in events[-1]["outputs"]:
            head["validation_errors"] = None
            head.update(shared_capture_duplicates=12, unchanged_captures=14)
        for totals in events[-3:-1]:
            totals["validation_errors"] = None
        for records in (events[:-4], events):
            self.write(records)
            report = metrics.analyse(self.root)
            self.assertTrue(report["continuous"])
            self.assertIs(report["validation_enabled"], False)
            self.assertIs(report["gpu_timestamps"], False)
            self.assertIsNone(report["validation_errors"])
            self.assertEqual(report["validation_source"], "disabled")
            self.assertEqual([h["validation_errors"] for h in report["heads"]], [None, None])
            self.assertEqual(report["heads"][0]["shared_capture_duplicates"], 12)
            self.assertEqual(report["heads"][0]["unchanged_captures"], 14)
            self.assertNotIn("validation_errors", report["flags"])
            self.assertNotIn("missing_gpu_totals", report["flags"])
        self.assertEqual(report["heads"][0]["compare_dispatches"], 23)
        self.write(events[:-2] + [events[-1]])
        self.assertIn("missing_gpu_totals", metrics.analyse(self.root)["flags"])

    def test_final_validation_takes_precedence_and_output_change_notices_are_bounded(self):
        events = list(self.observations(10))
        events[0].update(duration_s=10, validation_enabled=True)
        events.insert(3, dict(event="output", elapsed_s=6, state="identity-timeout"))
        events.insert(4, dict(event="output", elapsed_s=7, state="removed"))
        for head in events[2]["outputs"]:
            head["validation_errors"] = 0
        events.insert(1, dict(event="gpu", elapsed_s=1, gpu_timestamps=True))
        events[-2]["validation_errors"] = 4
        self.write(events)
        report = metrics.analyse(self.root)
        self.assertIs(report["validation_enabled"], True)
        self.assertIs(report["gpu_timestamps"], True)
        self.assertEqual(report["validation_source"], "gpu_totals")
        self.assertEqual(report["validation_errors"], 4)
        self.assertIn("output_changed", report["flags"])
        self.assertIn("output_identity_timeout", report["flags"])
        self.write(events[:-2] + [events[-1]])
        report = metrics.analyse(self.root)
        self.assertIn("missing_gpu_totals", report["flags"])
        self.assertEqual(report["validation_source"], "last_health")

    def test_continuous_worker_can_end_for_an_expected_session_transition(self):
        events = list(self.observations(10))
        events[0]["duration_s"] = 0
        events.insert(-4, dict(event="session_end", elapsed_s=14, reason="lock"))
        self.write(events)
        report = metrics.analyse(self.root)
        self.assertTrue(report["continuous"])
        self.assertTrue(report["exit_ok"])
        self.assertEqual(report["session_end"], "lock")
        events[-5]["reason"] = "private text"
        self.write(events)
        self.assertEqual(metrics.analyse(self.root)["session_end"], "unknown")

    def test_capture_threads_are_matched_before_reporting_cpu(self):
        events = list(self.observations(10))
        for i, event in enumerate(events[2:4]):
            event.update(captures=20 + i * 1000, thread_cpu=[
                dict(tid=tid, name=f"vino-capture-{tid}", user_seconds=.2, system_seconds=.1 + i * .12)
                for tid in (12, 13)])
        self.write(events)
        self.assertEqual(metrics.analyse(self.root)["capture_thread_cpu_ms_per_capture"], .24)
        events[3]["thread_cpu"][1]["tid"] = 14
        self.write(events)
        self.assertIsNone(metrics.analyse(self.root)["capture_thread_cpu_ms_per_capture"])

    def test_failed_worker_and_validation_errors_are_reported(self):
        events = list(self.observations(10))
        events[0]["uid"] = 0
        events[-3]["validation_errors"] = 3
        events[-1].update(ok=False, error="do not include internal text")
        events[-1]["outputs"][0].update(pool_exhaustions=1, repair_bytes=1024)
        self.write(events)
        report = metrics.analyse(self.root)
        self.assertFalse(report["exit_ok"])
        self.assertFalse(report["worker_reports_unprivileged"])
        self.assertEqual(report["validation_errors"], 3)
        self.assertTrue({"worker_failed", "validation_errors", "pool_exhaustions", "host_pixel_work"}
                        <= set(report["flags"]))
        self.assertNotIn("internal text", json.dumps(report))

    def test_never_echo_arbitrary_worker_or_metrics_fields(self):
        self.summary.write_text(json.dumps(dict(profiles=["test-secret"], counters={
            "secret": {"first": 123}, "threads": {"first": "test-secret", "peak": float("inf")}})))
        events = list(self.observations(10))
        events[-1]["outputs"][0]["repair_bytes"] = {"key": "test-secret"}
        self.write(events)
        self.assertNotIn("secret", json.dumps(metrics.analyse(self.root), allow_nan=False))

    def test_bound_file_size_and_skip_symlinks_and_special_files(self):
        self.events.symlink_to("other")
        os.mkfifo(self.summary)
        report = metrics.analyse(self.root)
        self.assertIn("metrics_unavailable", report["flags"])
        self.assertIn("incomplete_event_log", report["flags"])
        self.events.unlink()
        self.events.write_text(" " * metrics.MAX_LINE + "{}\n")
        self.assertIn("incomplete_event_log", metrics.analyse(self.root)["flags"])
        with self.events.open("wb") as f:
            f.truncate(metrics.MAX_EVENTS + 1)
        self.assertIn("incomplete_event_log", metrics.analyse(self.root)["flags"])


if __name__ == "__main__":
    unittest.main()
