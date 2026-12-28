# SPDX-License-Identifier: GPL-2.0-or-later
"""Bounded observations for one supervised Vino desktop session."""
import json
import os
from pathlib import Path
import stat
import threading
import time


PERIOD = 10
WARMUP = 60
# An observation milestone only. Sampling continues for the life of the worker.
DAY = 8 * 3600
MAX_EVENTS = 32 * 1024 * 1024
MAX_LINE = 64 * 1024
MAX_RECORDS = 65536
TICKS = os.sysconf("SC_CLK_TCK")
PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")
PROFILES = {"low-power", "cool", "quiet", "balanced", "balanced-performance", "performance", "custom"}
RESOURCES = ("rss_bytes", "open_fds", "threads", "drm_vram_bytes", "drm_gtt_bytes")
COUNTERS = (*RESOURCES, "worker_cpu_s", "supervisor_cpu_s", "tctl_c", "fan1_rpm", "fan2_rpm")


def _read(path):
    try:
        with path.open("rb") as f:
            return f.read(8192).decode("ascii").strip()
    except (OSError, UnicodeError):
        return ""


def _sensors(sys):
    values = {}
    for hw in (sys / "class/hwmon").glob("hwmon*"):
        name = _read(hw / "name")
        if name == "thinkpad":
            for fan in ("fan1", "fan2"):
                value = _read(hw / f"{fan}_input")
                if value.isdigit():
                    values[f"{fan}_rpm"] = int(value)
        if name == "k10temp" and _read(hw / "temp1_label") == "Tctl":
            value = _read(hw / "temp1_input")
            if value.isdigit():
                values["tctl_c"] = int(value) / 1000
    return values


def _descriptors(proc):
    # Never follow a worker-controlled descriptor or collect its path. Duplicate
    # descriptors can refer to the same DRM client. Objects shared by separate
    # clients can still appear more than once in these allocation counters.
    try:
        with os.scandir(proc / "fdinfo") as entries:
            names = []
            for entry in entries:
                if len(names) >= 4096:
                    return {"fd_limit": True}
                names.append(entry.name)
    except OSError:
        return {}
    result = {"open_fds": len(names)}
    if len(names) > 512:
        return result
    clients = set()
    for fd in names:
        data = dict(line.split(":", 1) for line in _read(proc / "fdinfo" / fd).splitlines()
                    if line.startswith("drm-") and ":" in line)
        client = data.get("drm-client-id", "").strip()
        if data.get("drm-driver", "").strip() != "amdgpu" or not client.isdigit() or client in clients:
            continue
        clients.add(client)
        for domain in ("vram", "gtt"):
            fields = data.get(f"drm-memory-{domain}", "").split()
            units = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3}
            if len(fields) == 2 and fields[0].isdigit() and fields[1] in units:
                key = f"drm_{domain}_bytes"
                result[key] = result.get(key, 0) + int(fields[0]) * units[fields[1]]
    return result


class Metrics:
    """Only the supervisor calls sample(). Never wait on sensors in the capture loop."""

    def __init__(self, pid, *, proc=Path("/proc"), sys=Path("/sys")):
        self.proc = proc / str(pid)
        self.sys = sys
        self.identity = None
        self.started = self.due = time.monotonic()
        self.task = None
        self.latest = {"samples": 0, "missed": 0, "profiles": [], "counters": {}}

    def summary(self):
        """Return the last published snapshot. The sampler never mutates it."""
        return self.latest

    def sample(self):
        now = time.monotonic()
        if now < self.due or (self.task is not None and self.task.is_alive()):
            return False
        self.due = now + PERIOD
        self.task = threading.Thread(target=self._collect, args=(now,), daemon=True)
        try:
            self.task.start()
        except (OSError, RuntimeError):
            self._missed()
            return False
        return True

    def _missed(self):
        self.latest = dict(self.latest, missed=self.latest["missed"] + 1)

    def _collect(self, now):
        try:
            # Fields 14, 15, 20, 22 and 24 begin after the parenthesised comm.
            fields = _read(self.proc / "stat").rsplit(")", 1)[1].split()
            if self.identity is None:
                self.identity = fields[19]
            if self.identity != fields[19]:
                self._missed()
                return
            # utime + stime exclude waited-for children. process_time measures
            # the supervisor and its sampler threads, excluding the worker.
            values = dict(worker_cpu_s=(int(fields[11]) + int(fields[12])) / TICKS,
                          supervisor_cpu_s=round(time.process_time(), 6),
                          threads=int(fields[17]), rss_bytes=int(fields[21]) * PAGE_SIZE)
            values.update(_descriptors(self.proc))
            values.update(_sensors(self.sys))
            profile = _read(self.sys / "firmware/acpi/platform_profile")
            old = self.latest
            age = now - self.started
            previous = old.get("elapsed_s", age)
            counters = old["counters"].copy()
            for key in COUNTERS:
                if key in values:
                    value = values[key]
                    row = counters.get(key, {"first": value, "peak": value, "samples": 0})
                    row = dict(row, last=value, peak=max(value, row["peak"]), samples=row["samples"] + 1)
                    if age >= WARMUP and key in RESOURCES:
                        row.setdefault("warm", value)
                    counters[key] = row
            self.latest = dict(samples=old["samples"] + 1, missed=old["missed"],
                               first_sample_s=old.get("first_sample_s", round(age, 3)),
                               elapsed_s=round(age, 3), counters=counters,
                               max_interval_s=round(max(age - previous, old.get("max_interval_s", 0)), 3),
                               fd_limit=old.get("fd_limit", False) or values.get("fd_limit", False),
                               profiles=sorted(set(old["profiles"]) | ({profile} & PROFILES)))
        except (OSError, ValueError, IndexError):
            self._missed()


def _number(value):
    if type(value) in (int, float) and 0 <= value <= 2**64:
        return value
    return None


def _regular(path, limit):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        raise ValueError("invalid telemetry file")
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not os.path.samestat(info, os.fstat(fd)):
        os.close(fd)
        raise ValueError("telemetry file changed")
    return os.fdopen(fd, "rb")


def _objects(path, limit):
    # The worker owns its event file. Bound both the total input and the size
    # of each decoded record, even if the file grows while being read.
    with _regular(path, limit) as f:
        remaining = min(os.fstat(f.fileno()).st_size, limit)
        records = 0
        while remaining:
            line = f.readline(min(MAX_LINE, remaining))
            records += 1
            if not line or records > MAX_RECORDS or (len(line) < remaining and not line.endswith(b"\n")):
                raise ValueError("incomplete record")
            remaining -= len(line)
            row = json.loads(line)
            if type(row) is not dict:
                raise ValueError("invalid record")
            yield row


def _metrics(directory, flags):
    try:
        result = _read_summary(directory / "metrics.json")
    except (OSError, ValueError, RecursionError, TypeError, AttributeError):
        flags.add("metrics_unavailable")
        return {}
    if result["missed"]:
        flags.add("missed_samples")
    if (result["max_interval_s"] or 0) > 3 * PERIOD:
        flags.add("resource_sample_gap")
    if result["fd_limit"]:
        flags.add("descriptor_scan_limit")
    if len(result["profiles"]) > 1:
        flags.add("profile_changed")
    for key in RESOURCES:
        series = result["counters"].get(key, {})
        if series.get("last") is None:
            flags.add(f"{key}_unavailable")
        elif series.get("warm") is not None and series["last"] > series["warm"]:
            flags.add(f"{key}_above_warmup")
    # Both process counters are read during the same samples. Exclude service
    # setup before the first one and report any missing data as unavailable.
    first, last = result["first_sample_s"], result["elapsed_s"]
    if first is not None and last is not None and last - first >= 1:
        cpu = {}
        for role in ("worker", "supervisor"):
            row = result["counters"].get(f"{role}_cpu_s", {})
            start, end = row.get("first"), row.get("last")
            if start is not None and end is not None and end >= start:
                cpu[role] = round(100 * (end - start) / (last - first), 2)
        if len(cpu) == 2:
            cpu["combined"] = round(sum(cpu.values()), 2)
        result["cpu_percent_one_core"] = cpu
    return result


def _read_summary(path):
    with _regular(path, MAX_LINE) as f:
        raw = f.read(MAX_LINE + 1)
    if len(raw) > MAX_LINE:
        raise ValueError("oversized metrics")
    data = json.loads(raw)
    counters = {}
    for key in COUNTERS:
        row = data.get("counters", {}).get(key)
        if isinstance(row, dict):
            counters[key] = {k: _number(row[k]) for k in ("first", "last", "peak", "warm", "samples") if k in row}
    return dict(samples=_number(data.get("samples")), missed=_number(data.get("missed")),
                first_sample_s=_number(data.get("first_sample_s")),
                max_interval_s=_number(data.get("max_interval_s")),
                elapsed_s=_number(data.get("elapsed_s")), fd_limit=data.get("fd_limit") is True,
                profiles=sorted(PROFILES.intersection(data.get("profiles", []))), counters=counters)


def _capture_sample(event):
    """Only aggregate CPU observations leave this module. Drop IDs after matching."""
    threads = {}
    for row in event.get("thread_cpu") or ():
        if not isinstance(row, dict) or not str(row.get("name", "")).startswith("vino-capture-"):
            continue
        tid, user, kernel = (_number(row.get(k)) for k in ("tid", "user_seconds", "system_seconds"))
        if type(tid) is not int or user is None or kernel is None:
            return None
        threads[tid] = user + kernel
    captures = _number(event.get("captures"))
    if len(threads) == 2 and type(captures) is int:
        return captures, threads
    return None


def _capture_ms(first, last):
    if first is None or last is None:
        return None
    captures = last[0] - first[0]
    if captures <= 0 or first[1].keys() != last[1].keys():
        return None
    seconds = [value - first[1][tid] for tid, value in last[1].items()]
    if min(seconds) >= 0:
        return round(1000 * sum(seconds) / captures, 4)
    return None


def analyse(directory):
    """Read a bounded report. Event counters are worker observations, never authority."""
    flags = set()
    metrics = _metrics(directory, flags)
    ready = stopped = last_health = exit_ok = None
    gpu = {}
    sensors = {}
    first_capture = last_capture = None
    heads = []
    start = False
    unprivileged = None
    trimmed = False
    daily = False
    requested = None
    validation_enabled = gpu_timestamps = None
    latest_validation = None
    session_end = None
    previous = 0
    try:
        for event in _objects(directory / "events.jsonl", MAX_EVENTS):
            kind = event.get("event")
            elapsed = _number(event.get("elapsed_s"))
            if elapsed is None or elapsed < previous or exit_ok is not None:
                raise ValueError("invalid timeline")
            previous = elapsed
            if kind == "start":
                if start:
                    raise ValueError("duplicate start")
                start = True
                requested = _number(event.get("duration_s"))
                if type(event.get("validation_enabled")) is bool:
                    validation_enabled = event["validation_enabled"]
                daily = event.get("daily") is True and event.get("capture_storage") == "shared"
                if not daily:
                    flags.add("unexpected_worker_mode")
                else:
                    uid = event.get("uid")
                    unprivileged = (type(uid) is int and uid > 0 and event.get("no_new_privs") is True
                                    and _number(event.get("effective_capabilities")) == 0)
                    if not unprivileged:
                        flags.add("worker_credentials_unconfirmed")
            elif kind == "gpu":
                if type(event.get("gpu_timestamps")) is bool:
                    gpu_timestamps = event["gpu_timestamps"]
            elif kind == "dual_ready":
                if ready is not None or not start or stopped is not None:
                    raise ValueError("invalid ready")
                ready = elapsed
            elif kind == "session_end":
                reason = event.get("reason")
                session_end = reason if reason in ("lock", "suspend", "shutdown", "inactive", "logout") else "unknown"
            elif kind == "phase" and event.get("phase") == "stopping":
                if stopped is not None:
                    raise ValueError("duplicate stop")
                stopped = elapsed
            elif kind == "output":
                if event.get("state") in ("removed", "identity-changed"):
                    flags.add("output_changed")
                elif event.get("state") == "identity-timeout":
                    flags.add("output_identity_timeout")
            if kind == "health" or (kind == "phase" and event.get("phase") == "stopping"):
                # The worker retains the first health and its latest cumulative
                # counters when it compacts the journal. The jump between them
                # is intentional. Carry forward actual gaps across compactions.
                boundary = kind == "health" and event.get("history_trimmed") is True
                trimmed |= boundary
                if event.get("health_gap") is True or (
                        not boundary and ready is not None and elapsed - (last_health or ready) > 3 * PERIOD):
                    flags.add("health_gap")
                if kind == "health":
                    last_health = elapsed
                    last_capture = _capture_sample(event)
                    if first_capture is None:
                        first_capture = last_capture
                    samples = event.get("gpu_sensor")
                    if isinstance(samples, dict):
                        for name in ("gpu_busy_percent", "reported_watts", "temperature_c"):
                            value = _number(samples.get(name))
                            if value is not None:
                                row = sensors.setdefault(name, dict(samples=0, first=value, peak=value))
                                row.update(samples=row["samples"] + 1, last=value, peak=max(value, row["peak"]))
            if kind == "gpu_totals":
                head = event.get("head")
                if type(head) is not int or head not in (0, 1) or head in gpu:
                    raise ValueError("invalid GPU totals")
                stages = event.get("stages", {})
                errors = None if validation_enabled is False else _number(event.get("validation_errors"))
                gpu[head] = dict(validation_errors=errors,
                                 compare_dispatches=_number(stages.get("compare_dispatches")),
                                 direct_dispatches=_number(stages.get("direct_dispatches")),
                                 pixel_upload_bytes=_number(stages.get("pixel_upload_bytes")))
            if kind in ("health", "exit"):
                if kind == "exit":
                    exit_ok = event.get("ok") is True
                outputs = event.get("outputs")
                if (not isinstance(outputs, list) or len(outputs) != 2
                        or [o.get("head") for o in outputs] != [0, 1]):
                    raise ValueError("missing output counters")
                keys = ("head", "captures", "shared_capture_copies", "shared_capture_imports", "superseded_captures",
                        "shared_capture_duplicates", "unchanged_captures",
                        "frames_submitted", "long_frame_ages", "max_frame_age_ms",
                        "pool_exhaustions", "repair_bytes", "grab_ms", "shared_capture_ms")
                heads = [{key: _number(o.get(key)) for key in keys} for o in outputs]
                if kind == "health" and validation_enabled is not False:
                    latest_validation = [_number(o.get("validation_errors")) for o in outputs]
                    if any(latest_validation):
                        flags.add("validation_errors")
    except (OSError, ValueError, TypeError, RecursionError, AttributeError):
        flags.add("incomplete_event_log")
    if ready is None:
        flags.add("no_dual_ready")
    if exit_ok is None:
        flags.add("no_exit_yet")
    elif not exit_ok:
        flags.add("worker_failed")
    for i, output in enumerate(heads):
        output["validation_errors"] = latest_validation[i] if latest_validation is not None else None
        output.update(gpu.get(i, {}))
        # Encoder frame age starts after capture. A slow DRM handover can
        # miss a whole refresh even when that age and CPU usage look fine.
        copies = output["shared_capture_copies"]
        grab = output.pop("grab_ms")
        copy = output.pop("shared_capture_ms")
        if type(copies) is int and copies > 0 and grab is not None and copy is not None and grab >= copy:
            output["mean_grab_ms"] = round(grab / copies, 4)
            output["mean_gpu_copy_ms"] = round(copy / copies, 4)
            if copies >= 60 and grab > copies * (1000 / 60):
                flags.add("mean_grab_over_refresh")
        if output["pool_exhaustions"]:
            flags.add("pool_exhaustions")
        if output["repair_bytes"] or output.get("pixel_upload_bytes"):
            flags.add("host_pixel_work")
        if not output["shared_capture_copies"] or not output["frames_submitted"]:
            flags.add("missing_output_progress")
    validation = validation_source = None
    if validation_enabled is False:
        validation_source = "disabled"
    elif len(gpu) == 2 and all(g["validation_errors"] is not None for g in gpu.values()):
        validation = sum(g["validation_errors"] for g in gpu.values())
        validation_source = "gpu_totals"
    elif latest_validation is not None and None not in latest_validation:
        validation = sum(latest_validation)
        validation_source = "last_health"
    if validation or any(g["validation_errors"] for g in gpu.values()):
        flags.add("validation_errors")
    if exit_ok is not None and (len(gpu) != 2 or validation_source not in ("gpu_totals", "disabled")):
        flags.add("missing_gpu_totals")
    end = stopped if stopped is not None else last_health
    duration = max(0, end - ready) if end is not None and ready is not None else 0
    # A failed write may silence optional worker telemetry while the supervisor
    # keeps sampling. Never turn its process uptime into display evidence.
    first, last = metrics.get("first_sample_s"), metrics.get("elapsed_s")
    if first is not None and last is not None:
        if last - first > duration + 3 * PERIOD:
            flags.add("worker_log_stale")
        if duration > last - first + 6 * PERIOD:
            flags.add("resource_samples_stale")
    return dict(duration_s=round(duration, 3), continuous=daily and requested == 0,
                requested_duration_s=requested or None,
                eight_hours_reached=duration >= DAY, history_trimmed=trimmed,
                worker_reports_unprivileged=unprivileged,
                capture_thread_cpu_ms_per_capture=_capture_ms(first_capture, last_capture),
                exit_ok=exit_ok, session_end=session_end, heads=heads,
                validation_enabled=validation_enabled, gpu_timestamps=gpu_timestamps,
                validation_errors=validation, validation_source=validation_source,
                metrics=metrics, amd_device=sensors,
                flags=sorted(flags), scope="Observed time from both screens ready to stopping or latest health. "
                "It does not prove continuous output, smooth motion or recovery. "
                "Capture CPU excludes the supervisor. AMD samples cover the device during retained records. "
                "Resource growth since 60 seconds may include caches.")


# Keep this list in step with daily.stage and live-trial.recover. Leave
# unfamiliar layouts for inspection, including anything in the writable
# runtime directory other than the worker's empty lock marker.
_RUN_FILES = {"original.json", "state.json", "selection.json", "trial-session.py",
              "sleep-hook-message", ".lock-pending", "recovery.lock", "recovery.json", "complete"}
_DESKTOP_FILES = {"state.json", "selection.json", "helper.py", "trial-session.py", "daily_module.py",
                  "display_state.py", "metrics.json", "metrics.tmp", "events.jsonl", "notify"}


def _mount(fd):
    # A bind mount can have the same st_dev as the directory containing it.
    for line in _read(Path("/proc/self/fdinfo") / str(fd)).splitlines():
        if line.startswith("mnt_id:"):
            return os.fstat(fd).st_dev, int(line.partition(":")[2])
    raise ValueError("unknown log mount")


def _daily_run(parent, mount, name, *, remove=None):
    """Inspect a fixed-depth tree. Only unlink known names through their open parents."""
    from contextlib import ExitStack

    with ExitStack() as stack:
        def directory(fd, child, uid):
            handle = os.open(child, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            stack.callback(os.close, handle)
            info = os.fstat(handle)
            if info.st_uid != uid or info.st_mode & 0o022 or _mount(handle) != mount:
                raise ValueError("untrusted log directory")
            return handle

        def entries(fd, allowed, *, subdir=None, user=None):
            found = {}
            with os.scandir(fd) as children:
                for entry in children:
                    key = entry.name
                    if key == subdir:
                        continue
                    if key not in allowed:
                        raise ValueError("unknown log entry")
                    uid = user if key in ("events.jsonl", "notify", ".lock-pending") and user else 0
                    kind = stat.S_ISSOCK if key == "notify" else stat.S_ISREG
                    handle = os.open(key, os.O_PATH | os.O_NOFOLLOW, dir_fd=fd)
                    try:
                        info = os.fstat(handle)
                        if (not kind(info.st_mode) or info.st_nlink != 1 or info.st_uid != uid
                                or info.st_mode & 0o022 or _mount(handle) != mount
                                or (key in ("complete", ".lock-pending") and info.st_size)):
                            raise ValueError("unexpected log file")
                        found[key] = info
                    finally:
                        os.close(handle)
            return found

        def record(key):
            fd = os.open(key, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=run)
            with os.fdopen(fd, "rb") as stream:
                if not os.path.samestat(files[key], os.fstat(fd)) or files[key].st_size > 1024 * 1024:
                    raise ValueError("invalid log metadata")
                obj = json.loads(stream.read(1024 * 1024 + 1))
                if type(obj) is not dict:
                    raise ValueError("invalid log metadata")
                return obj

        run = directory(parent, name, 0)
        files = entries(run, _RUN_FILES, subdir="desktop")
        if "original.json" not in files or not ({"complete", "recovery.json"} & files.keys()):
            return None
        original = record("original.json")
        uid = original.get("uid")
        if original.get("daily") is not True or type(uid) is not int or uid <= 0:
            return None
        if "recovery.json" in files:
            outcome = record("recovery.json")
            if outcome.get("errors") != [] or outcome.get("recovery") not in ("complete", "partial"):
                return None
        desktop = directory(run, "desktop", 0)
        logs = entries(desktop, _DESKTOP_FILES, subdir="runtime", user=uid)
        runtime = directory(desktop, "runtime", uid)
        markers = entries(runtime, {".lock-pending"}, user=uid)
        stamp = files.get("complete") or files["recovery.json"]
        identity = (stamp.st_mtime_ns, stamp.st_ino, os.fstat(run).st_ino)
        if remove == identity:
            for key in markers:
                os.unlink(key, dir_fd=runtime)
            os.rmdir("runtime", dir_fd=desktop)
            for key in logs:
                os.unlink(key, dir_fd=desktop)
            os.rmdir("desktop", dir_fd=run)
            for key in files:
                os.unlink(key, dir_fd=run)
            os.rmdir(name, dir_fd=parent)
        return identity


def prune(data: Path, *, keep=8) -> int:
    """Keep the newest handed-back sessions. Call under the exclusive hardware lock."""
    import re

    removed = 0
    if os.geteuid() != 0 or type(keep) is not int or keep < 1:
        return removed
    try:
        parent = os.open(data, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(parent)
            if info.st_uid != 0 or info.st_mode & 0o022:
                return removed
            mount = _mount(parent)
            completed = []
            for name in os.listdir(parent):
                if not re.fullmatch(r"run-[a-z0-9_]{8}", name):
                    continue
                try:
                    identity = _daily_run(parent, mount, name)
                    if identity is not None:
                        completed.append((identity, name))
                except (OSError, ValueError, RecursionError):
                    continue
            for identity, name in sorted(completed)[:-keep]:
                try:
                    if _daily_run(parent, mount, name, remove=identity) == identity:
                        removed += 1
                except (OSError, ValueError, RecursionError):
                    continue
        finally:
            os.close(parent)
    except (OSError, ValueError):
        pass  # Optional housekeeping must never prevent a display start.
    return removed
