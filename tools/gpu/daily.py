#!/usr/bin/python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Supervise one unprivileged Vino worker for the active KDE or SDDM session."""
import argparse
from contextlib import contextmanager
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
PACKAGE = Path("/opt/vino-daily")
RUNTIME = Path("/run/vino-daily")
DATA = Path("/var/lib/vino-daily")
INSTALLED = HERE == PACKAGE
WORKER = HERE / "vino-gpu-live" if INSTALLED else HERE.parents[1] / "revdi/target/release/vino-gpu-live"
SERVICE = "vino-daily.service"
TIMER = "vino-auto.timer"
DAY = 8 * 3600
UNLIMITED = 0
READY = b"READY=1\nWATCHDOG=1"
ALIVE = b"WATCHDOG=1"
CREDENTIALS = struct.Struct("=iII")
PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
sys.dont_write_bytecode = True


def local(name):
    spec = importlib.util.spec_from_file_location(name, HERE / (name + ".py"))
    obj = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(obj)
    return obj


trial = local("live-trial")
daily_broker = local("daily_broker")
daily_metrics = local("daily_metrics")
daily_auto = local("daily_auto")
daily_module = local("daily_module")
daily_login = local("daily_login")
daily_layout = local("daily_layout")
standalone = local("daily_standalone")


def notification(channel, pid):
    """Only relay exact liveness messages from the worker to PID 1."""
    try:
        data, control, flags, _ = channel.recvmsg(64, socket.CMSG_SPACE(CREDENTIALS.size),
                                                  socket.MSG_CMSG_CLOEXEC)
    except BlockingIOError:
        return None
    sender = None
    for level, kind, payload in control:
        if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
            for (fd,) in struct.iter_unpack("i", payload):
                os.close(fd)
        elif level == socket.SOL_SOCKET and kind == socket.SCM_CREDENTIALS:
            sender = CREDENTIALS.unpack(payload)[0]
    if (sender != pid or len(control) != 1 or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)
            or data not in (READY, ALIVE)):
        raise RuntimeError("unexpected worker notification")
    return data


def monitor(proc, broker, channel, directory, duration, *, on_ready=None):
    """Service the two private capture channels until exit or timeout."""
    metrics = daily_metrics.Metrics(proc.pid)
    ready = False
    deadline = time.monotonic() + 45
    last = time.monotonic()
    save_at = last + 12
    check_at = last
    broker.watch_notifications(channel)
    notified = False

    def save_metrics():
        try:
            trial.save(directory / "metrics.json", metrics.summary())
            if os.geteuid() == 0:
                allow_read(directory / "metrics.json", directory.stat().st_gid)
        except (OSError, ValueError):
            pass  # Telemetry is optional while the screens are in use.

    try:
        while True:
            now = time.monotonic()
            if now > deadline or (ready and now - last > 6):
                raise RuntimeError("Vino worker exceeded its deadline")
            # The capture sockets already signal worker exit. Keep waitpid,
            # telemetry and empty recvmsg calls off the per-frame path.
            if now >= check_at:
                check_at = now + 1
                if proc.poll() is not None:
                    break
                if ready:
                    metrics.sample()
                    if now >= save_at:
                        save_at = now + 30
                        save_metrics()
            message = notification(channel, proc.pid) if notified else None
            if message is not None:
                if (message == READY) == ready:
                    raise RuntimeError("out-of-order worker notification")
                if message == READY:
                    deadline = float("inf") if duration == UNLIMITED else now + duration + 6
                    ready = True
                    metrics.sample()
                    if on_ready:
                        on_ready()
                last = now
                trial.notify(message.decode("ascii"))
            try:
                wake = min(check_at, deadline, last + 6 if ready else deadline)
                notified = broker.poll(max(0, min(1, wake - now)))
            except EOFError:
                # Capture threads close before the final counters are flushed.
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired as error:
                    raise RuntimeError("capture channel closed while worker still running") from error
                break
        if not ready or proc.returncode != 0:
            raise RuntimeError(f"worker exited with status {proc.returncode}, ready={ready}")
        return 0
    finally:
        save_metrics()


def graceful():
    """Give the supervisor time to blank, then let systemd reap the whole group."""
    pid = int(os.environ.get("MAINPID") or 0)
    if pid <= 1:
        return
    import select
    try:
        fd = os.pidfd_open(pid)
        try:
            signal.pidfd_send_signal(fd, signal.SIGTERM)
            select.select([fd], [], [], 3)
        finally:
            os.close(fd)
    except ProcessLookupError:
        pass


class Busy(RuntimeError):
    pass


@contextmanager
def locked(path, *, shared=False, wait=False, mode=0o600):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, mode)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1 or info.st_mode & 0o022:
            raise RuntimeError(f"unsafe lock file {path}")
        deadline = time.monotonic() + (3 if wait else 0)
        while True:
            try:
                fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Busy(f"another Vino operation owns {path.name}") from None
                time.sleep(.05)
        yield
    finally:
        os.close(fd)


def root_directory(path):
    path.mkdir(mode=0o711, exist_ok=True)
    daily_module.protected(path, directory=True)
    path.chmod(0o711)


def read(path):
    return json.loads(path.read_text())


def run_dir(record):
    name = record["run"]
    if not isinstance(name, str) or not re.fullmatch(r"run-[a-z0-9_]{8}", name):
        raise RuntimeError("invalid daily run name")
    return DATA / name


def arguments(duration):
    return SimpleNamespace(action="run", binary=WORKER, daily=True, dock=None, card=None, dual=True,
                           source="desktop", head=0, encoder="gpu", fps=60, cursor="client",
                           capture="shared", comparison="gpu", validation=True, duration=duration,
                           no_compositor=False, trace_motion=False, device=None)


def stock_profile(uid, target):
    """Learn the layout and Radeon UUID while the original module is loaded."""
    os.environ.update(SUDO_UID=str(uid), DISPLAY=target["display"], XAUTHORITY=target["xauthority"])
    args = arguments(60)
    args.daily, args.capture = False, "direct"
    state = trial.snapshot(args)
    if (state["evdi_version"] != daily_module.ORIGINAL or not state["compositor_was_active"]
            or any(state[k] != target[k] for k in ("uid", "session", "dock", "identity"))):
        raise RuntimeError("desktop changed during enrolment")
    state["enrolment"] = True
    trial.check_worker(state, trial.worker_arguments(args))
    return state


def cold_state(owner, request):
    config = read(DATA / "enabled.json")
    if config["uid"] != owner or request["duration"] != UNLIMITED or (RUNTIME / "fallback").exists():
        raise RuntimeError("unexpected standalone request")
    base = daily_login.discover(trial, daily_auto, owner)
    dock, identity = trial.display.select_dock(trial.display.docks(), request["dock"])
    if (not base or identity != request["identity"] or identity["serial"] != config["serial"]
            or any(base[k] != request[k] for k in ("uid", "session", "greeter", "initially_locked"))):
        raise RuntimeError("seat or dock changed during startup")
    state = standalone.snapshot(trial, daily_layout, dict(base, dock=dock, identity=identity),
                                config["profile"], daily_module.CANDIDATE)
    args = arguments(UNLIMITED)
    args.dock = dock
    args.card, args.second_card = (c["card"] for c in state["dual_cards"])
    args.device = trial.check_worker(state, trial.worker_arguments(args))
    state["gpu_check_args"] = trial.worker_arguments(args)
    return state


def state_for(uid, duration, *, expected=None):
    if type(duration) is not int or not UNLIMITED <= duration <= DAY or uid <= 0:
        raise RuntimeError("invalid daily request")
    if os.geteuid() not in (uid, 0):
        raise RuntimeError("unexpected desktop account")
    session = daily_auto._login(trial, uid)
    if not session:
        raise RuntimeError("expected the active, unlocked KDE X11 desktop on seat0")
    authority = daily_auto._authority(pwd.getpwuid(uid), session)
    # Only pass values from the selected login. The service never executes
    # user-supplied commands or reads the caller's shell environment.
    os.environ.update(SUDO_UID=str(uid), DISPLAY=session["Display"], XAUTHORITY=authority)
    args = arguments(duration)
    state = trial.snapshot(args)
    state.update(standalone=True, greeter=False, initially_locked=False, lock_cycle=True)
    serial = state["identity"]["serial"]
    if (state["session"] != session or not serial or
            state["evdi_version"] != daily_module.CANDIDATE or not state["compositor_was_active"]):
        raise RuntimeError("display session, EVDI build or dock changed")
    if expected and any(state[k] != expected[k] for k in ("session", "dock", "identity")):
        raise RuntimeError("desktop or dock changed since the start request")
    trial.require_display_power(state, "On")
    args.device = trial.check_worker(state, trial.worker_arguments(args))
    daily_layout.profile(state)
    state["gpu_check_args"] = trial.worker_arguments(args)
    return state


def allow_read(path, gid):
    os.chown(path, 0, gid)
    path.chmod(0o640)


def stage(directory, state):
    """Separate the worker's files from the immutable recovery snapshot."""
    pointer = trial.prepare_lock_pointer(state)
    trial.save_snapshot(directory, state, lock_pointer=pointer)
    worker = directory / "desktop"
    worker.mkdir(mode=0o750)
    worker.chmod(0o750)
    uid, gid = state["uid"], state["gid"]
    os.chown(worker, 0, gid)
    for source, target in (("live-trial.py", "helper.py"), ("trial-session.py", "trial-session.py"),
                           ("daily_module.py", "daily_module.py"), ("display_state.py", "display_state.py")):
        shutil.copyfile(HERE / source, worker / target)
        allow_read(worker / target, gid)
    # The lock wait in ExecStopPost runs in the original desktop account.
    shutil.copyfile(HERE / "trial-session.py", directory / "trial-session.py")
    allow_read(directory / "trial-session.py", gid)
    keys = ("user", "uid", "gid", "display", "runtime_dir", "xauthority", "session", "dual",
            "dock", "identity", "bindings", "dual_cards", "selected", "evdi_version", "evdi_shared",
            "shared_capture", "daily", "managed")
    flags = ("standalone", "greeter", "initially_locked", "lock_cycle")
    trial.save(worker / "state.json", {key: state[key] for key in keys}
               | {key: state[key] for key in flags if key in state})
    allow_read(worker / "state.json", gid)
    shutil.copyfile(directory / "selection.json", worker / "selection.json")
    allow_read(worker / "selection.json", gid)
    (worker / "events.jsonl").touch(mode=0o600, exist_ok=False)
    os.chown(worker / "events.jsonl", uid, gid)
    (worker / "runtime").mkdir(mode=0o700)
    os.chown(worker / "runtime", uid, gid)
    return worker


def worker_env(state, worker):
    uid = state["uid"]
    account = pwd.getpwuid(uid)
    return dict(PATH="/usr/bin:/bin", HOME=account.pw_dir, USER=account.pw_name,
                LOGNAME=account.pw_name, LANG="C.UTF-8", DISPLAY=state["display"],
                XAUTHORITY=state["xauthority"], XDG_RUNTIME_DIR=state["runtime_dir"],
                DBUS_SESSION_BUS_ADDRESS=f"unix:path={state['runtime_dir']}/bus",
                VINO_DAILY="1", VINO_SUPERVISED="1", VINO_TRIAL_DIR=str(worker),
                NOTIFY_SOCKET=str(worker / "notify"))


def run_worker(state, worker):
    if not state["uid"] or not state["gid"]:
        raise RuntimeError("refusing to run the daily worker as root")
    trial.verify_hardware(state, released=True)
    trial.session_command(state, trial.session_guard(state, standalone.guard(state)), timeout=5)
    env = worker_env(state, worker)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel, daily_broker.Broker(state) as broker:
        channel.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        channel.bind(env["NOTIFY_SOCKET"])
        channel.setblocking(False)
        os.chown(env["NOTIFY_SOCKET"], state["uid"], state["gid"])
        os.chmod(env["NOTIFY_SOCKET"], 0o600)
        # Keep every preflight validated, including the last check before takeover.
        worker_args = state["gpu_check_args"].copy()
        if state["duration"] == UNLIMITED:
            worker_args.remove("--validation")
        args = ["/usr/bin/setpriv", "--no-new-privs", *worker_args,
                "--log", str(worker / "events.jsonl")]
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, cwd="/", env=env | broker.environment(),
                                pass_fds=broker.pass_fds(), user=state["uid"], group=state["gid"],
                                extra_groups=[], umask=0o077)

        def stop(_sig, _frame):
            proc.terminate()

        def ready():
            # Only a credential-checked datagram can make a subsequent
            # failure count as a runtime failure instead of a login race.
            pending = RUNTIME / "current.json"
            record = read(pending)
            if record["invocation"] != os.environ["INVOCATION_ID"] or run_dir(record) != worker.parent:
                raise RuntimeError("lost Vino supervision during startup")
            trial.save(pending, dict(record, ready=True))

        previous = signal.signal(signal.SIGTERM, stop)
        try:
            broker.parent_started()
            return monitor(proc, broker, channel, worker, state["duration"], on_ready=ready)
        finally:
            signal.signal(signal.SIGTERM, previous)
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1)


def module_ready():
    if trial.evdi_shared_configuration(daily=True)["srcversion"] != daily_module.CANDIDATE:
        raise RuntimeError("the verified shared EVDI module is not active")


def suspend_count():
    try:
        return int(trial.SUSPEND_COUNT.read_text())
    except (OSError, ValueError):
        return None


def serve(uid):
    request = read(RUNTIME / "request.json")
    (RUNTIME / "request.json").unlink()
    cold = request.get("cold") is True
    if ((request.get("owner") if cold else request["uid"]) != uid
            or not 0 <= time.monotonic() - request["time"] < 30):
        raise RuntimeError("stale or mismatched Vino request")
    if (RUNTIME / "current.json").exists():
        raise RuntimeError("previous handback still pending, run sudo /usr/bin/vino disable")
    with locked(daily_auto.TRIAL_LOCK, mode=0o644):
        if trial.command(["systemctl", "list-units", "--all", "--no-legend",
                          "vino-trial-*", "vino-recover-*", "vino-module-*"]).stdout.strip():
            raise RuntimeError("a trial or recovery is still running")
        daily_auto.arm(RUNTIME, request, manual=request.get("manual", False))
        try:
            state = cold_state(uid, request) if cold else state_for(uid, request["duration"], expected=request)
            try:
                daily_metrics.prune(DATA)
            except OSError as error:
                print(f"Skipping log cleanup. {error}", file=sys.stderr)
            directory = Path(tempfile.mkdtemp(prefix="run-", dir=DATA))
            directory.chmod(0o711)
            worker = stage(directory, state)
            # PID 1 owns ExecStopPost before this entry point. Publish the original
            # snapshot before the first possible mask, service or layout change.
            record = dict(run=directory.name, invocation=os.environ["INVOCATION_ID"], uid=state["uid"],
                          greeter=state.get("greeter", False), cold=cold, standalone=state.get("standalone", False),
                          duration=state["duration"], start=time.monotonic(), request_time=request["time"],
                          suspend_count=suspend_count())
            trial.save(RUNTIME / "current.json", record)
        except Exception:
            daily_auto.finish(RUNTIME, request)
            raise
        trial.save(RUNTIME / "latest.json", record)
        allow_read(RUNTIME / "latest.json", pwd.getpwuid(uid).pw_gid if state.get("greeter") else state["gid"])
        print(f"Vino session {directory.name}", flush=True)
        if cold:
            standalone.prepare(trial, directory, state)
        else:
            trial.prepare(directory)
        return run_worker(state, worker)


def recover(*, retry=False):
    """Run after systemd stops the entire worker group, even on supervisor death."""
    pending = RUNTIME / "current.json"
    if not pending.exists():
        return
    record = read(pending)
    if not retry and record["invocation"] != os.environ.get("INVOCATION_ID"):
        raise RuntimeError("outstanding handback belongs to an earlier invocation")
    directory = run_dir(record)
    daily_module.protected(directory, directory=True)
    state = read(directory / "original.json")
    if state.get("daily") is not True or state["uid"] != record["uid"]:
        raise RuntimeError("unexpected handback state")
    if os.path.lexists(directory / "desktop/runtime/.lock-pending"):
        (directory / ".lock-pending").touch(mode=0o600)
    with locked(daily_auto.TRIAL_LOCK, mode=0o644, wait=True):
        if state.get("standalone"):
            # ExecStopPost runs after the whole cgroup has released its files.
            # A successful indefinite exit means suspend, unplug or seat change.
            # A greeter can also disappear while the first frame is in flight.
            result = os.environ.get("SERVICE_RESULT", "unknown")
            enabled = not retry and (DATA / "enabled.json").is_file()
            before, after = record.get("suspend_count"), suspend_count()
            resumed = before is not None and after is not None and after > before
            if enabled and (result == "success" or resumed or standalone.transitioning(
                    trial, state, starting=not record.get("ready"))):
                standalone.park(trial, directory, state, result)
                daily_auto.reset(RUNTIME)
                allow_read(directory / "recovery.json", state["gid"])
                pending.unlink()
                print("Vino released the dock and will check the next active session.", flush=True)
                return
            # Suppress vendor hotplug until completion of the lock check and
            # release of the actual devices, even during an explicit disable.
            reason = "worker failure" if enabled else "operator request"
            trial.recover(directory, release_reservation=lambda: standalone.fallback(trial, RUNTIME, reason))
        else:
            trial.recover(directory)
    outcome = read(directory / "recovery.json")
    if outcome["errors"] or trial.owns_mask(directory):
        raise RuntimeError("handback incomplete, run sudo /usr/bin/vino disable")
    # Decide whether to retry using protected system observations. The worker's
    # desktop log can be edited by the user and is only for telemetry.
    clean = not retry and outcome["restored"] and outcome["service_result"] == "success"
    clean_lock = clean and outcome.get("lock_wait", {}).get("status") == "locked"
    missing = set(outcome["missing"])
    disconnected = (outcome.get("official") in ("active", "hotplug enabled")
                    and ("dock" in missing or any(m.get("name") in missing for m in state["monitors"])))
    before, after = record.get("suspend_count"), suspend_count()
    resumed = before is not None and after is not None and after > before
    elapsed = time.monotonic() - record.get("start", time.monotonic())
    expired = state["duration"] > 0 and elapsed >= state["duration"]
    daily_auto.finish(RUNTIME, state, clean_lock=clean_lock, disconnected=disconnected,
                      clean_stop=clean and (resumed or expired))
    allow_read(directory / "recovery.json", state["gid"])
    pending.unlink()
    print(f"DisplayLink handback {outcome['recovery']}", flush=True)


def control(*args, timeout=75):
    return trial.command(["/usr/bin/systemctl", "--no-pager", *args], timeout=timeout).stdout.strip()


def service_state():
    return control("show", SERVICE, "--property=ActiveState", "--value", timeout=4)


def start(uid, duration, *, automatic=False):
    enabled = DATA / "enabled.json"
    if automatic and not enabled.is_file():
        return
    if service_state() not in ("inactive", "failed") or (RUNTIME / "current.json").exists():
        if automatic:
            return
        raise RuntimeError("Vino already active or recovering. Check vino status")
    config = read(enabled) if enabled.is_file() else None
    waiting = RUNTIME / "seat-wait.json"
    fallback = RUNTIME / "fallback"
    if automatic:
        if config["uid"] != uid:
            raise RuntimeError("auto-start owner has changed")
        serial = config["serial"]
        if fallback.exists():
            return
        if config.get("profile"):
            inventory = trial.display.docks()
            if len(inventory) != 1 or next(iter(inventory.values()))["serial"] != serial:
                waiting.unlink(missing_ok=True)
                return
    else:
        _, identity = trial.display.select_dock(trial.display.docks(), None)
        serial = identity["serial"]
    try:
        module_ready()
    except (OSError, RuntimeError):
        if automatic:
            return
        raise
    cold = bool(config and config.get("profile") and standalone.idle(trial))
    if cold:
        if config["uid"] != uid or duration != UNLIMITED:
            raise RuntimeError("standalone startup requires the registered desktop and continuous mode")
        try:
            candidate = standalone.candidate(trial, daily_auto, daily_login, config, report_failure=automatic)
        except standalone.SeatUnavailable as error:
            if standalone.overdue(trial, daily_login, RUNTIME, config):
                with locked(daily_auto.TRIAL_LOCK, mode=0o644):
                    if (enabled.is_file() and read(enabled) == config and not fallback.exists()
                            and not (RUNTIME / "current.json").exists() and standalone.idle(trial)
                            and standalone.overdue(trial, daily_login, RUNTIME, config)):
                        print(f"Vino could not start after 30 seconds. {error}. Starting DisplayLink.", flush=True)
                        standalone.restore_idle(trial, RUNTIME, DATA, reason="display session unavailable")
            return
    else:
        candidate = daily_auto.candidate(trial, uid, serial, directory=RUNTIME, manual=not automatic)
    waiting.unlink(missing_ok=True)
    if not candidate:
        if automatic:
            return
        if cold:
            raise RuntimeError("Vino needs the configured dock and an active SDDM or KDE X11 session")
        raise RuntimeError("Vino needs the unlocked KDE desktop, both displays and DisplayLink active. "
                           "Run vino preflight for details")
    request = {k: candidate[k] for k in ("uid", "session", "dock", "identity")}
    if cold:
        request.update(cold=True, owner=uid, greeter=candidate["greeter"],
                       initially_locked=candidate["initially_locked"])
    request.update(time=time.monotonic(), duration=duration, manual=not automatic)
    if not automatic:
        fallback.unlink(missing_ok=True)
    trial.save(RUNTIME / "request.json", request)
    print("Starting Vino. Both monitors may briefly go dark.", flush=True)
    try:
        control("start", SERVICE, timeout=125)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        # A failed preflight has no published session, so ExecStopPost cannot
        # return a previously idle dock. Check it again under the same lock.
        if (cold and not (RUNTIME / "current.json").exists() and not fallback.exists()
                and service_state() in ("inactive", "failed")):
            with locked(daily_auto.TRIAL_LOCK, mode=0o644, wait=True):
                # A seat transition can finish recovery before systemctl
                # reports a failed start. Respect the completed decision.
                latest = RUNTIME / "latest.json"
                handled = latest.exists() and read(latest).get("request_time") == request["time"]
                if (not handled and enabled.exists() and read(enabled) == config
                        and not standalone.transitioning(trial, candidate, starting=True)):
                    standalone.restore_idle(trial, RUNTIME, DATA, reason="startup failed")
        raise
    finally:
        (RUNTIME / "request.json").unlink(missing_ok=True)
    if service_state() != "active":
        raise RuntimeError("Vino stopped before confirming startup. Check vino status")
    period = "without a time limit" if duration == UNLIMITED else f"for up to {duration} seconds"
    print(f"Both screens ready. Vino is running {period}. "
          "Use sudo /usr/bin/vino disable to return to DisplayLink.", flush=True)


def boot_target(uid):
    """Check the desktop and dock without attempting shared capture on stock EVDI."""
    if trial.EVDI_VERSION_PATH.read_text().strip() != daily_module.ORIGINAL:
        raise RuntimeError("next-boot setup requires the verified stock EVDI module")
    _, identity = trial.display.select_dock(trial.display.docks(), None)
    target = daily_auto.candidate(trial, uid, identity["serial"], directory=RUNTIME, manual=True)
    if not target:
        raise RuntimeError("expected the active, unlocked KDE X11 desktop on seat0 with both dock displays")
    return target


def enable(uid, *, next_boot=False):
    """Prefer Vino on this desktop and dock, including after a restart."""
    pending = RUNTIME / "current.json"
    enabled = DATA / "enabled.json"
    previous = read(enabled) if enabled.exists() else None
    if previous and previous["uid"] != uid:
        raise RuntimeError("unexpected automatic startup owner")
    active = service_state()
    idle = active in ("inactive", "failed") and not pending.exists()
    launched = False
    saved = False
    try:
        if next_boot:
            if not idle or not daily_module.module_status()["staged"]:
                raise RuntimeError("next-boot setup needs an idle service and a verified boot module")
            state = stock_profile(uid, boot_target(uid))
        else:
            if idle:
                start(uid, UNLIMITED)
                launched = True
            if service_state() != "active" or not pending.exists():
                raise RuntimeError("Vino is starting or recovering. Check vino status")
            record = read(pending)
            if record["uid"] != uid:
                raise RuntimeError("unexpected desktop owner")
            state = read(run_dir(record) / "original.json")
            if (not trial.same_session(state) or trial.current_dock(state) != state["dock"]
                    or not state["identity"]["serial"]):
                raise RuntimeError("desktop or dock changed")
        trial.save(enabled, dict(uid=uid, serial=state["identity"]["serial"],
                                 profile=daily_layout.profile(state)))
        saved = True
        control("enable", "--now", TIMER)
    except Exception:
        try:
            if saved:
                if previous:
                    trial.save(enabled, previous)
                else:
                    enabled.unlink(missing_ok=True)
                    control("disable", "--now", TIMER)
        finally:
            if launched:
                control("stop", SERVICE)
        raise
    print("Automatic startup enabled for this account and dock. "
          + ("Vino will start at the login screen after reboot." if next_boot else
             "Vino will handle the login screen, desktop, lock and reconnection."))


def disable():
    # Remove consent first so a pending timer tick cannot start another worker.
    (DATA / "enabled.json").unlink(missing_ok=True)
    (RUNTIME / "request.json").unlink(missing_ok=True)
    try:
        control("disable", "--now", TIMER)
    finally:
        control("stop", SERVICE)
    if (RUNTIME / "current.json").exists():
        if service_state() not in ("inactive", "failed"):
            raise RuntimeError("service still stopping")
        recover(retry=True)
    if trial.service().get("ActiveState") in ("inactive", "failed"):
        with locked(daily_auto.TRIAL_LOCK, mode=0o644, wait=True):
            standalone.restore_idle(trial, RUNTIME, DATA, reason="operator request")
    (RUNTIME / "fallback").unlink(missing_ok=True)
    (RUNTIME / "seat-wait.json").unlink(missing_ok=True)
    daily_auto.reset(RUNTIME)
    print(f"Vino disabled. DisplayLink is {trial.service().get('ActiveState', 'unknown')}.")


def status(*, report=False):
    if not INSTALLED and not (PACKAGE / "manifest.json").exists():
        active = "not installed"
    else:
        active = service_state()
    module = daily_module.module_status()
    result = dict(vino=active, displaylink=trial.service().get("ActiveState"),
                  automatic=(DATA / "enabled.json").exists(), module=module,
                  fallback=(RUNTIME / "fallback").exists(),
                  session_open=(RUNTIME / "current.json").exists())
    if result["automatic"] and active != "active":
        if result["session_open"]:
            result["waiting"] = "Waiting for DisplayLink handback or recovery"
        elif result["fallback"]:
            result["waiting"] = "DisplayLink fallback. Run sudo /usr/bin/vino enable to retry Vino."
        elif (RUNTIME / "seat-wait.json").exists():
            result["waiting"] = "Waiting up to 30 seconds for the login screen or desktop"
        elif module.get("reboot_required"):
            result["waiting"] = "Waiting for the staged EVDI module to load on reboot"
        else:
            result["waiting"] = daily_auto.reason(RUNTIME) or (
                "Waiting for SDDM or KDE, a compatible module and the configured dock")
    latest = RUNTIME / "latest.json"
    if latest.exists():
        record = read(latest)
        directory = run_dir(record)
        result["log"] = str(directory)
        if result["session_open"]:
            result["continuous"] = record.get("duration") == UNLIMITED
            result["seat"] = "SDDM" if record.get("greeter") else "KDE"
            result["cold_start"] = record.get("cold", False)
        if record.get("greeter") and os.geteuid() not in (0, record["uid"]):
            result["log"] = "Private to the login screen"
        elif (directory / "recovery.json").exists():
            outcome = read(directory / "recovery.json")
            result["handback"] = {k: outcome.get(k) for k in ("service_result", "restored", "recovery")}
        if report and (not record.get("greeter") or os.geteuid() in (0, record["uid"])):
            result["observations"] = daily_metrics.analyse(directory / "desktop")
    print(json.dumps(result, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "report", "preflight", "start", "enable", "disable",
                                           "auto", "serve", "graceful", "recover"))
    parser.add_argument("--duration", type=int, help="optional timed check of 1 to 28800 seconds (default continuous)")
    parser.add_argument("--next-boot", action="store_true", help="defer activation until the boot module loads")
    args = parser.parse_args()
    action = args.action
    if args.next_boot and (action not in ("preflight", "enable") or args.duration is not None):
        parser.error("use --next-boot only with enable or an untimed preflight")
    if args.duration is not None and (action not in ("preflight", "start") or not 1 <= args.duration <= DAY):
        parser.error("use --duration 1..28800 with start or preflight")
    if os.geteuid() == 0 and not (INSTALLED and sys.flags.isolated and sys.flags.no_site):
        raise RuntimeError("use the installed /usr/bin/vino launcher")
    if action in ("status", "report"):
        status(report=action == "report")
        return
    if action == "preflight":
        if not os.getuid():
            raise RuntimeError("run vino preflight from the desktop without sudo")
        if args.next_boot:
            boot_target(os.getuid())
            print("Desktop and dock verified. Shared GPU capture will be checked at first start.")
            return
        state = state_for(os.getuid(), args.duration or UNLIMITED)
        print(json.dumps(trial.discovery_report(state), indent=2))
        return
    if not INSTALLED or os.geteuid() != 0:
        raise RuntimeError("use sudo /usr/bin/vino with the installed package")
    system = action in ("serve", "auto", "graceful", "recover")
    if system and not os.environ.get("INVOCATION_ID"):
        raise RuntimeError("internal systemd operation")
    if action == "graceful":
        graceful()
        return
    with locked(Path("/run/vino-daily-install.lock"), shared=True, wait=action == "recover"):
        root_directory(RUNTIME)
        root_directory(DATA)
        if action == "recover":
            recover()
            return
        uid = read(PACKAGE / "manifest.json")["installer_uid"]
        if type(uid) is not int or uid <= 0 or (not system and uid != int(os.environ.get("SUDO_UID", "0"))):
            raise RuntimeError("run from the desktop account that installed Vino")
        if action == "serve":
            serve(uid)
            return
        if action == "auto" and (RUNTIME / "current.json").exists():
            return
        try:
            with locked(RUNTIME / "control.lock"):
                if action == "enable":
                    enable(uid, next_boot=args.next_boot)
                elif action == "disable":
                    disable()
                else:
                    start(uid, args.duration or UNLIMITED, automatic=action == "auto")
        except Busy:
            if action != "auto":
                raise


if __name__ == "__main__":
    os.environ["PATH"] = PATH
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f"vino: {error}")
