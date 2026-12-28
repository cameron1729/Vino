#!/usr/bin/env python3
"""A bounded Ella trial with systemd-owned recovery. Python standard library only."""
import argparse
import fcntl
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import os
from pathlib import Path
import pwd
import importlib.util
import math
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("display_state", HERE / "display_state.py")
display = importlib.util.module_from_spec(spec)
spec.loader.exec_module(display)
# These are also used by the separate EVDI module helper.
parse_outputs = display.parse_outputs
match_output = display.match_output
layout_arguments = display.layout_arguments

SERVICE = "displaylink-driver.service"
MASK = Path("/run/systemd/system") / SERVICE

ROOT = Path(__file__).resolve().parents[2]
PROFILE_HZ = 199
EVDI_BATCH_PARAMETER = Path('/sys/module/evdi/parameters/copy_batch_rows')
EVDI_MODULE_STATE = Path('/run/vino-evdi-module-trial.json')
EVDI_VERSION_PATH = Path('/sys/module/evdi/srcversion')
EVDI_SHARED_ABI = Path('/sys/module/evdi/parameters/shared_capture_abi')
SHARED_CAPTURE_ABI = 2
SUSPEND_COUNT = Path("/sys/power/suspend_stats/success")
SLEEP_HOOK = Path("/usr/lib/systemd/system-sleep/displaylink.sh")
PM_IN = Path("/tmp/PmMessagesPort_in")
PM_OUT = Path("/tmp/PmMessagesPort_out")
SLEEP_OWNER = 0
IDLE_LOCK_WAIT_S = 10
GPU_FAULTS = ("compare-error", "encode-error", "compare-hang", "encode-hang", "crash")


def evdi_copy_configuration(rows):
    if rows is None:
        return None
    active = json.loads(EVDI_MODULE_STATE.read_text())
    state = json.loads((Path(active['directory']) / 'state.json').read_text())
    current = EVDI_VERSION_PATH.read_text().strip()
    if state['kernel'] != os.uname().release or current != state['versions']['candidate']:
        raise RuntimeError('The prepared EVDI candidate is not loaded for this kernel')
    if state['goal'] != 'candidate' or state['phase'] != 'complete':
        raise RuntimeError('The EVDI module switch has not completed successfully')
    before = int(EVDI_BATCH_PARAMETER.read_text())
    if before != 0:
        raise RuntimeError('Start with EVDI copy batching disabled outside the trial')
    return dict(rows=rows, previous=before, srcversion=current)


def evdi_shared_configuration(*, daily=False):
    try:
        abi = EVDI_SHARED_ABI.read_text().strip()
    except OSError:
        abi = None
    if abi != str(SHARED_CAPTURE_ABI):
        raise RuntimeError(f"Shared capture requires the prepared experimental EVDI module (ABI {SHARED_CAPTURE_ABI})")
    # Trials require the supervised temporary build. The installed service can
    # also use its pinned DKMS build, verified against the running image.
    if daily:
        module = importlib.util.spec_from_file_location("daily_module", HERE / "daily_module.py")
        installed = importlib.util.module_from_spec(module)
        module.loader.exec_module(installed)
        if EVDI_MODULE_STATE.exists():
            return installed.temporary_configuration()
        return installed.installed_configuration()
    return evdi_copy_configuration(0)


def set_evdi_copy_rows(configuration, rows):
    if EVDI_VERSION_PATH.read_text().strip() != configuration['srcversion']:
        raise RuntimeError('EVDI module changed during the trial; refusing to write its parameter')
    EVDI_BATCH_PARAMETER.write_text(f'{rows}\n')
    if int(EVDI_BATCH_PARAMETER.read_text()) != rows:
        raise RuntimeError('EVDI copy batch parameter did not retain the requested value')


_deadline = ContextVar("command_deadline", default=None)


@contextmanager
def until(deadline):
    token = _deadline.set(deadline)
    try:
        yield
    finally:
        _deadline.reset(token)


def command(args, *, check=True, timeout=15, env=None):
    end = _deadline.get()
    if end is not None:
        timeout = min(timeout, end - time.monotonic())
        if timeout <= 0:
            raise RuntimeError(f"deadline reached before {args[0]}")
    result = subprocess.run([str(a) for a in args], capture_output=True, text=True,
                            timeout=timeout, env=env)
    if check and result.returncode:
        raise RuntimeError(f"{args[0]} failed: {result.stderr.strip() or result.stdout.strip()}")
    return result


def save(path, value):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(json.dumps(value, indent=2) + "\n")
    temporary.replace(path)


def notify(message):
    address = os.environ.get("NOTIFY_SOCKET")
    if address:
        if address.startswith("@"):
            address = "\0" + address[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
            channel.sendto(message.encode(), address)


def session_invocation(state, arguments):
    env = {"PATH": "/usr/bin:/bin", "DISPLAY": state["display"],
           "XAUTHORITY": state["xauthority"], "XDG_RUNTIME_DIR": state["runtime_dir"],
           "DBUS_SESSION_BUS_ADDRESS": f"unix:path={state['runtime_dir']}/bus"}
    args = list(arguments)
    if os.geteuid() == 0:
        args = ["/usr/sbin/runuser", "-u", state["user"], "--", "/usr/bin/env",
                *(f"{k}={v}" for k, v in env.items()), *args]
        return args, None
    return args, env


def session_command(state, arguments, *, timeout=10):
    args, env = session_invocation(state, arguments)
    return command(args, env=env, timeout=timeout)


def prepare_lock_pointer(state):
    """Keep only metadata in recovery state. Stage the named arrow with the worker."""
    if not (state.get("lock_cycle") or state.get("suspend_resume")):
        return None
    try:
        action = "lock-pointer-daily" if state.get("daily") and state.get("initially_locked") else "lock-pointer"
        result = session_command(state, session_guard(state, action), timeout=5)
        image = json.loads(result.stdout)
        width, height, pixels = image["width"], image["height"], image["pixels"]
        theme, size, xhot, yhot = image["theme"], image["size"], image["xhot"], image["yhot"]
        if not (isinstance(theme, str) and 0 < len(theme) <= 128 and theme.isprintable()
                and all(type(n) is int and 1 <= n <= 128 for n in (size, width, height))
                and type(xhot) is int and 0 <= xhot < width and type(yhot) is int and 0 <= yhot < height
                and isinstance(pixels, list) and len(pixels) == width * height
                and all(type(p) is int and 0 <= p <= 0xffffffff for p in pixels)
                and any(p >> 24 for p in pixels)):
            raise ValueError("invalid theme pointer")
    except (KeyError, OSError, RuntimeError, TypeError, ValueError, subprocess.TimeoutExpired):
        state["lock_pointer"] = dict(source="builtin")
        print("Theme pointer unavailable. Using Vino's built-in lock arrow.", file=sys.stderr, flush=True)
        return None
    state["lock_pointer"] = dict(source="theme", theme=theme, size=size, width=width, height=height,
                                 xhot=xhot, yhot=yhot)
    return dict(width=width, height=height, pixels=pixels)


def lock_glyph_mask(state):
    """Render 密 as the desktop user before any display changes."""
    home = pwd.getpwuid(state["uid"]).pw_dir
    fonts = session_command(state, [
        "/usr/bin/env", f"HOME={home}", "/usr/bin/fc-list",
        ":family=HYDiShengYingXiongTi:charset=5bc6", "-f", "%{file}\\n",
    ]).stdout.splitlines()
    if not fonts:
        raise RuntimeError("--lock-glyph needs the HYDiShengYingXiongTi font with 密")
    args, env = session_invocation(state, [
        "/usr/bin/convert", "-background", "black", "-fill", "white", "-font", fonts[0],
        "-pointsize", "512", "label:密", "-trim", "+repage", "-resize", "224x224",
        "-gravity", "center", "-extent", "256x256", "-depth", "8", "gray:-",
    ])
    mask = subprocess.run(args, env=env, stdout=subprocess.PIPE, timeout=10, check=True).stdout
    if len(mask) != 256 * 256 or not any(mask):
        raise RuntimeError("could not render the lock glyph")
    return mask


def session_guard(state, action, directory=None):
    identity = state["session"]
    args = ["/usr/bin/python3", "-I", (directory or HERE) / "trial-session.py", action,
            identity["Id"], identity["Leader"], identity["TimestampMonotonic"]]
    if action in ("check-daily", "watch-daily"):
        args.append("locked" if state["initially_locked"] else "unlocked")
    return args


def watch_session(directory):
    state = json.loads((directory / "state.json").read_text())
    if not state.get("dual") or HERE != directory:
        raise RuntimeError("expected a staged dual trial")
    action = "watch-cycle" if state.get("lock_cycle") else "watch"
    if state.get("standalone"):
        action = "watch-greeter" if state.get("greeter") else "watch-daily"
    if state.get("suspend_resume"):
        action = "watch-suspend"
    args, env = session_invocation(state, session_guard(state, action))
    os.execvpe(args[0], list(map(str, args)), env or os.environ)


def idle_policy(state, directory, action, *values):
    # The unprivileged helper reads the effective desktop policy, including
    # distribution defaults not present in the launcher's environment.
    args = [*session_guard(state, action, directory), *values]
    result = session_command(state, args, timeout=10)
    policy = json.loads(result.stdout)
    if policy.get("autolock") is not True:
        raise RuntimeError("KDE automatic locking is disabled. Use --repeat-lock manual for two manual locks")
    seconds = policy.get("timeout_s")
    if type(seconds) is not int or seconds <= 0 or seconds % 60:
        raise RuntimeError("invalid KDE idle timeout")
    if action != "idle-policy" and policy.get("original") not in ("inherited", str(seconds // 60)):
        raise RuntimeError("cannot verify the local KDE idle timeout")
    return policy


def kde_idle_timeout(state, directory=None):
    seconds = idle_policy(state, directory, "idle-policy")["timeout_s"]
    if seconds > 1140:
        raise RuntimeError("KDE idle timeout must allow one minute for the two unlocks within the 20-minute trial")
    return seconds


def shorten_idle_timeout(directory, state):
    saved = state["original_idle_policy"]
    if idle_policy(state, directory, "idle-snapshot") != saved:
        raise RuntimeError("KDE idle policy changed after preflight")
    if saved["timeout_s"] == 60:
        return
    # The independent recovery unit must know about the change even if
    # ExecStartPre dies between writing the setting and reloading KDE.
    state["idle_restore_pending"] = True
    save(directory / "state.json", state)
    active = idle_policy(state, directory, "idle-shorten", saved["original"])
    if active["timeout_s"] != 60 or active["original"] != "1":
        raise RuntimeError("KDE did not accept the one-minute timeout")


def restore_idle_timeout(directory, state, outcome):
    saved = state["original_idle_policy"]
    if state.get("idle_restore_pending"):
        current = idle_policy(state, directory, "idle-restore", saved["original"])
        if current != saved:
            raise RuntimeError("the original KDE lock timeout could not be verified")
        state["idle_restore_pending"] = False
        save(directory / "state.json", state)
        outcome["idle_timeout_restored_s"] = current["timeout_s"]


@contextmanager
def observe_lock(state, directory=None):
    """Keep the read-only KDE observer outside the worker's cgroup through recovery."""
    if not (state.get("lock_check") or state.get("lock_cycle") or state.get("suspend_resume")):
        yield None
        return
    action = "observe-suspend" if state.get("suspend_resume") else "observe-lock"
    if state.get("repeat_lock"):
        action = "observe-repeat"
    args, env = session_invocation(state, session_guard(state, action, directory))
    with subprocess.Popen(args, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as observer:
        pending = bytearray()

        def receive(expected, timeout):
            if expected == "finished":
                # The repeated observer remains live through recovery. A queued
                # third lock, an error, or EOF invalidates the observation.
                if pending or observer.poll() is not None or select.select([observer.stdout], [], [], 0)[0]:
                    raise RuntimeError("extra session event or lost observer after the second unlock")
                return
            deadline = time.monotonic() + timeout
            while b"\n" not in pending:
                left = deadline - time.monotonic()
                if left <= 0 or not select.select([observer.stdout], [], [], left)[0]:
                    raise RuntimeError(f"timed out waiting for KDE lock observer event {expected}")
                chunk = observer.stdout.read(128)
                if not chunk or len(pending) + len(chunk) > 256:
                    raise RuntimeError(f"KDE lock observer stopped before {expected}")
                pending.extend(chunk)
            line, _, remaining = pending.partition(b"\n")
            pending[:] = remaining
            fields = line.split()
            if expected == "ready" and fields == [b"ready"]:
                return
            if expected == "locked" and state.get("repeat_lock"):
                if len(fields) != 3 or fields[0] != b"locked" or not all(f.isdigit() for f in fields[1:]):
                    raise RuntimeError("missing KDE lock time or X11 idle evidence")
                return int(fields[1]), int(fields[2])
            if len(fields) != 2 or fields[0] != expected.encode() or not fields[1].isdigit():
                raise RuntimeError(f"desktop session changed while waiting for {expected}")
            return int(fields[1])

        try:
            receive("ready", 5)
            yield receive
        finally:
            observer.stdin.close()
            try:
                observer.wait(timeout=2)
            except subprocess.TimeoutExpired:
                observer.kill()


def desktop_command(state, arguments):
    return session_command(state, ["/usr/bin/xrandr", *arguments])


def compositor_command(state, method):
    return session_command(state, ["/usr/bin/qdbus", "org.kde.KWin", "/Compositor",
                                  "org.kde.kwin.Compositing." + method], timeout=3).stdout.strip()


def compositor_active(state):
    result = compositor_command(state, "active")
    if result not in ("true", "false"):
        raise RuntimeError("KWin did not report its compositor state")
    return result == "true"


def set_compositor_active(state, active):
    compositor_command(state, "resume" if active else "suspend")
    deadline = time.monotonic() + 2
    while compositor_active(state) != active:
        if time.monotonic() >= deadline:
            raise RuntimeError("KWin did not reach the requested compositor state")
        time.sleep(0.1)


def outputs(state):
    return parse_outputs(desktop_command(state, ["--current", "--verbose"]).stdout)


def interface_bindings(dock):
    return {k: v for k, v in display.interface_bindings(dock).items() if int(k) >= 2}


def properties(command_line, fields):
    return dict(line.split("=", 1) for line in command(
        [*command_line, *[f"--property={key}" for key in fields]], timeout=3
    ).stdout.splitlines() if "=" in line)


def login_session(state):
    greeter = state.get("greeter", False)
    # A greeter can be active on the seat without a user-manager Display.
    selector = ["show-seat", "seat0", "-p", "ActiveSession"] if greeter else [
        "show-user", state["uid"], "-p", "Display"]
    sid = command(["loginctl", *selector, "--value"], timeout=2).stdout.strip()
    if not sid:
        return None
    fields = ("Id", "User", "Type", "Display", "TimestampMonotonic", "Leader", "Active", "LockedHint")
    expected = {}
    if greeter:
        if sid != state["session"]["Id"]:
            return None
        expected = dict(Seat="seat0", Class="greeter", Service="sddm-greeter", Name="sddm",
                        Remote="no", State="active")
    session = properties(["loginctl", "show-session", sid], (*fields, *expected))
    if greeter:
        if (any(session.get(k) != v for k, v in expected.items()) or session.get("Id") != sid
                or session.get("Active") != "yes" or session.get("LockedHint") != "no"):
            return None
        # SDDM may omit Display. The supervisor already verified the greeter
        # process and X11 display for this exact login identity.
        session["Display"] = session.get("Display") or state["display"]
        if not all(k in session for k in fields):
            return None
        session = {k: session[k] for k in fields}
    if (session.get("Type") != "x11" or session.get("User") != str(state["uid"])
            or session.get("Display") != state["display"].removesuffix(".0")):
        return None
    return session


def same_session(state):
    try:
        current = login_session(state)
    except RuntimeError:
        # show-user or show-session can lose a race with logout. Distinguish
        # that case from a broken login manager before deciding to skip X11.
        sessions = command(["loginctl", "list-sessions", "--no-legend", "--no-pager"], timeout=2)
        if state["session"]["Id"] in {line.split()[0] for line in sessions.stdout.splitlines() if line.strip()}:
            raise
        return False
    return current is not None and all(current.get(k) == state["session"][k]
                                       for k in ("Id", "Leader", "TimestampMonotonic"))


def service():
    return properties(["systemctl", "show", SERVICE],
                      ("ActiveState", "LoadState", "UnitFileState", "MainPID", "InvocationID", "FragmentPath",
                       "ActiveEnterTimestampMonotonic"))


def require_official():
    info = service()
    if (info.get("ActiveState") != "active" or info.get("LoadState") != "loaded"
            or info.get("UnitFileState", "").startswith("masked") or not int(info.get("MainPID", 0))):
        raise RuntimeError("expected the official DisplayLink service running and unmasked")
    if MASK.exists() or MASK.is_symlink():
        raise RuntimeError("an existing runtime DisplayLink override must be left alone")
    return info


def sleep_pipe(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISFIFO(info.st_mode) and info.st_uid == SLEEP_OWNER and info.st_nlink == 1


def require_sleep_pipes():
    if not sleep_pipe(PM_IN) or not sleep_pipe(PM_OUT):
        raise RuntimeError("DisplayLink sleep pipes are missing or invalid")


def sleep_message():
    """Recognise only the two-byte file the installed hook writes without a reader."""
    info = PM_IN.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != SLEEP_OWNER or info.st_nlink != 1
            or info.st_size != 2 or stat.S_IMODE(info.st_mode) not in (0o600, 0o640, 0o644)):
        raise RuntimeError(f"unexpected DisplayLink sleep input at {PM_IN}")
    fd = os.open(PM_IN, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not os.path.samestat(info, os.fstat(fd)) or os.read(fd, 3) not in (b"S\n", b"R\n"):
            raise RuntimeError(f"unrecognised DisplayLink sleep message at {PM_IN}")
    finally:
        os.close(fd)
    return [info.st_dev, info.st_ino, info.st_mtime_ns]


def preserve_sleep_message(directory, state, *, reserved=False):
    # The installed hook writes S or R even while the driver is stopped.
    # Keep that file in the protected trial directory so the driver can
    # recreate its FIFO. Never touch a live pipe or an unrelated file.
    if not os.path.lexists(PM_IN):
        return False
    info = service()
    stopped = info["ActiveState"] == "inactive" or (
        reserved and info["ActiveState"] == "failed" and info.get("MainPID") == "0")
    if (not reserved and not owns_mask(directory)) or os.path.lexists(PM_OUT) or not stopped:
        raise RuntimeError("DisplayLink sleep endpoints still in use")
    message = sleep_message()
    if state.get("repair_message", message) != message:
        raise RuntimeError("DisplayLink sleep input changed during repair")
    dest = directory / "sleep-hook-message"
    if os.path.lexists(dest):
        raise RuntimeError("sleep hook message already saved")
    PM_IN.rename(dest)
    return True


def official_interfaces(port):
    bindings = display.interface_bindings(port)
    if any(bindings.get(str(i)) != "usbfs" for i in (0, 1)):
        raise RuntimeError("official driver does not own both display interfaces")
    return bindings


def discover(state, dock=None, card=None, comparison=False):
    port, identity = display.select_dock(display.docks(), dock)
    session = login_session(state)
    if not session or session["Active"] != "yes" or session["LockedHint"] != "no":
        raise RuntimeError("expected the active, unlocked X11 desktop session")
    screens = outputs(state)
    selection = display.select_displays(screens, display.cards(), card, comparison)
    # ExecStartPre repeats discovery before taking either display away.
    if state.get("shared_capture"):
        selection["evdi_shared"] = evdi_shared_configuration(daily=state.get("daily", False))
    elif state.get("dual"):
        rows = state.get("dual_copy_rows")
        if EVDI_SHARED_ABI.exists() or (rows is None and EVDI_BATCH_PARAMETER.exists()):
            raise RuntimeError("dual capture requires stock EVDI or the explicit copy-only trial")
        if rows is not None:
            if not EVDI_BATCH_PARAMETER.exists():
                raise RuntimeError("--evdi-copy-rows needs the prepared copy-only EVDI candidate")
            selection["evdi_copy"] = evdi_copy_configuration(rows)
    if state.get("dual"):
        selection["dual_cards"] = display.dual_cards(dict(selection, outputs=screens))
    bindings = official_interfaces(port)
    if any(str(i) not in bindings for i in range(2, 7)):
        raise RuntimeError("incomplete audio or network interface list")
    return dict(**selection, dock=port, identity=identity, session=session, outputs=screens,
                bindings={k: v for k, v in bindings.items() if int(k) >= 2},
                service=require_official(), evdi_version=EVDI_VERSION_PATH.read_text().strip(),
                compositor_was_active=compositor_active(state))


def verify_staged_gpu(state):
    if state.get("gpu_uuid"):
        check_worker(state, state["gpu_check_args"])


def verify_original(state):
    verify_staged_gpu(state)
    current = discover(state, state["dock"], state["selected"]["card"], "target" in state)
    for key, value in current.items():
        if state[key] != value:
            raise RuntimeError(f"{key} changed after preflight, refusing takeover")


class DevicesBusy(RuntimeError):
    """The previous display owner may still be releasing resources."""


def verify_hardware(state, *, released=False):
    if display.select_dock(display.docks(), state["dock"])[1] != state["identity"]:
        raise RuntimeError("dock changed during handover")
    if interface_bindings(state["dock"]) != state["bindings"]:
        raise RuntimeError("dock audio/network bindings changed")
    verify_evdi(state, released=released)
    if released:
        interfaces = display.interface_bindings(state["dock"])
        if any(str(i) not in interfaces or interfaces[str(i)] for i in (0, 1)):
            raise DevicesBusy("dock is still busy")


def verify_evdi(state, *, released):
    if EVDI_VERSION_PATH.read_text().strip() != state["evdi_version"]:
        raise RuntimeError("EVDI module changed during handover")
    if (state.get("shared_capture")
            and state.get("evdi_shared") != evdi_shared_configuration(daily=state.get("daily", False))):
        raise RuntimeError("Shared capture module changed during handover")
    current = display.cards()
    for selected in state.get("dual_cards", [state["selected"]]):
        card = next((c for c in current if c["connector"] == selected["connector"]), None)
        if not card or card["inode"] != selected["inode"] or card["driver"] != "evdi":
            raise RuntimeError(f"selected EVDI card {selected['card']} was replaced")
        if released and (card["status"] != "disconnected" or card["edid"]):
            raise DevicesBusy(f"EVDI card {selected['card']} is still busy")


def wait_for_release(state):
    deadline = time.monotonic() + 3
    while True:
        try:
            verify_hardware(state, released=True)
            return
        except DevicesBusy:
            if time.monotonic() >= deadline:
                raise
            time.sleep(.1)


def stage_helper(directory):
    for source, name in ((Path(__file__), "helper.py"), (HERE / "display_state.py", "display_state.py")):
        shutil.copyfile(source, directory / name)
        (directory / name).chmod(0o700)


def save_snapshot(directory, state, *, lock_pointer=None):
    # Save once, before the first possible mutation. Never transfer ownership to the caller.
    with (directory / "original.json").open("x") as stream:
        os.fchmod(stream.fileno(), 0o400)
        json.dump(state, stream)
    save(directory / "state.json", state)
    stage_selection(directory, state, lock_pointer=lock_pointer)


def stage_selection(directory, state, *, lock_pointer=None):
    selected = state["selected"]
    monitors = [state["target"]] if "target" in state else state["monitors"]
    payload = dict(dock=state["dock"], instance=state["identity"]["instance"], card=selected["card"],
                   inode=selected["inode"], connector=selected["connector"], gpu_uuid=state.get("gpu_uuid"),
                   monitors=[monitor["edid"] for monitor in monitors])
    if state.get("shared_capture"):
        payload["shared_capture_abi"] = SHARED_CAPTURE_ABI
    if state.get("daily"):
        payload["daily"] = True
        if state.get("initially_locked"):
            payload["initially_locked"] = True
    if state.get("dual"):
        cards = state["dual_cards"]
        if state.get("gpu_fault"):
            payload["gpu_fault"] = state["gpu_fault"]
        if lock_pointer is not None:
            payload["lock_pointer"] = lock_pointer
        if state.get("sleep_wake"):
            payload["sleep_wake"] = True
        if state.get("suspend_resume"):
            payload["suspend_count"] = state["suspend_count"]
        if state.get("lock_cycle"):
            payload["lock_cycle"] = True
            if state.get("repeat_lock"):
                payload["repeat_lock"] = True
            if state.get("lock_glyph"):
                payload["lock_glyph"] = True
        payload["second"] = {k: cards[1][k] for k in ("card", "inode", "connector")}
        payload["monitors"] = [c["edid"] for c in cards]
    save(directory / "selection.json", payload)


def check_worker(state, arguments):
    if state.get("daily"):
        probe = ["/usr/bin/env", "VINO_DAILY=1", "/usr/bin/setpriv", "--no-new-privs",
                 *arguments, "--check"]
        report = json.loads(session_command(state, probe, timeout=25).stdout)
        if report.get("daily") is not True:
            raise RuntimeError("worker does not support supervised daily capture")
        if state.get("duration") == 0 and report.get("daily_unlimited") is not True:
            raise RuntimeError("worker does not support continuous daily capture")
        if state.get("standalone") and report.get("daily_standalone") is not True:
            raise RuntimeError("rebuild the worker for standalone login and lock support")
    elif state.get("enrolment"):
        report = json.loads(session_command(state, [*arguments, "--check"], timeout=25).stdout)
    else:
        report = json.loads(command([*arguments, "--check"], timeout=25).stdout)
    if report.get("preflight") != "ok":
        raise RuntimeError("worker preflight failed")
    gpu = report.get("gpu")
    if "--encoder" in arguments and arguments[arguments.index("--encoder") + 1] == "gpu":
        if not gpu or not gpu.get("device_uuid"):
            raise RuntimeError("worker did not report a stable GPU identity")
        if "--device" in arguments and int(arguments[arguments.index("--device") + 1]) != gpu["index"]:
            raise RuntimeError("worker selected a different GPU index")
    if state.get("dual") and (report.get("cards") != [c["card"] for c in state["dual_cards"]]
                              or report.get("encoders") != 2 or report.get("selection_abi") != 1):
        raise RuntimeError("worker did not verify the two selected cards and encoders")
    shared = "--capture" in arguments and arguments[arguments.index("--capture") + 1] == "shared"
    if shared != bool(state.get("shared_capture")):
        raise RuntimeError("shared capture differs from the selected EVDI configuration")
    if shared and (report.get("selection_abi") != 1 or report.get("shared_capture_abi") != SHARED_CAPTURE_ABI
                   or report.get("implicit_sync_verified") is not True
                   or report.get("capture") != "shared" or report.get("comparison") != "gpu"):
        raise RuntimeError("worker did not verify shared GPU capture and implicit synchronisation")
    if state.get("dual"):
        if report.get("dual_session_watch") is not True:
            raise RuntimeError("rebuild vino-gpu-live with dual session monitoring before takeover")
        if state.get("gpu_fault") and report.get("dual_gpu_fault") is not True:
            raise RuntimeError("rebuild vino-gpu-live with GPU fault support before takeover")
        if report.get("dual_lock_handover") is not True:
            raise RuntimeError("rebuild vino-gpu-live with lock handover support before takeover")
        if state.get("sleep_wake") and report.get("dual_sleep_wake") is not True:
            raise RuntimeError("rebuild vino-gpu-live with the sleep and wake check before takeover")
        if state.get("suspend_resume") and report.get("dual_suspend_resume") is not True:
            raise RuntimeError("rebuild vino-gpu-live with laptop suspend support before takeover")
        if state.get("lock_check") and report.get("dual_lock_check") is not True:
            raise RuntimeError("rebuild vino-gpu-live with lock reporting before takeover")
        if state.get("lock_cycle") and report.get("dual_lock_cycle") is not True:
            raise RuntimeError("rebuild vino-gpu-live with continuous lock support before takeover")
        if state.get("repeat_lock") and report.get("dual_repeat_lock") is not True:
            raise RuntimeError("rebuild vino-gpu-live with repeated lock support before takeover")
        if state.get("lock_glyph") and report.get("dual_lock_glyph") is not True:
            raise RuntimeError("rebuild vino-gpu-live with lock glyph support before takeover")
        if state.get("lock_pointer", {}).get("source") == "theme" and report.get("dual_lock_pointer") is not True:
            raise RuntimeError("rebuild vino-gpu-live with themed lock pointer support before takeover")
        expected = arguments[arguments.index("--comparison") + 1] if "--comparison" in arguments else "cpu"
        if report.get("comparison") != expected or report.get("capture") != ("shared" if shared else "direct"):
            raise RuntimeError("worker did not verify the requested dual capture and comparison modes")
    if report.get("selection_abi") != 1:
        if "--device" not in arguments or "pattern" in arguments:
            raise RuntimeError("older workers require an explicit --device and desktop capture")
        report["legacy_worker"] = True
    if "gpu_uuid" in state and state["gpu_uuid"] != (gpu or {}).get("device_uuid"):
        raise RuntimeError("staged GPU changed after preflight")
    state["gpu_uuid"] = (gpu or {}).get("device_uuid")
    state["worker_check"] = report
    return gpu["index"] if gpu else None


def discovery_report(state):
    report = state["worker_check"].copy()
    if report.get("gpu"):
        gpu = report["gpu"].copy()
        gpu["fingerprint"] = display.fingerprint(gpu.pop("device_uuid"))
        report["gpu"] = gpu
    report.update(dock=state["dock"], dock_bindings=state["bindings"], panel=state["panel"]["name"],
                  card=state["selected"]["card"], spare_cards=state["spare_cards"],
                  service=state["service"]["ActiveState"], hardware_changed=False,
                  deferred=["USB release", "EVDI availability", "physical monitor identity"])
    if state.get("evdi_copy"):
        report["evdi_copy_rows"] = state["evdi_copy"]["rows"]
    if state.get("gpu_fault"):
        report["gpu_fault"] = state["gpu_fault"]
        report["deferred"].append("fault injection and DisplayLink recovery")
    if state.get("sleep_wake"):
        report["sleep_wake"] = "X11 DPMS enabled, displays on"
    if state.get("dock_cycle"):
        report["dock_cycle"] = "One dock with a serial, same USB port required on return"
        report["deferred"].extend(["panel alone after unplug", "fresh USB address and dual Vino restart"])
    if state.get("suspend_resume"):
        report["suspend_resume"] = "Manual laptop suspend, KDE lock and kernel suspend counter available"
        report["deferred"].extend(["logind sleep delay", "dock and session checks on resume"])
    if state.get("lock_check"):
        report["lock_check"] = "KDE lock observer ready, original session unlocked"
    if state.get("lock_cycle"):
        report["lock_cycle"] = "KDE lock observer ready, both displays stay with Vino until the trial ends"
    if state.get("repeat_lock"):
        report["repeat_lock"] = dict(second=state["repeat_lock"], idle_timeout_s=state.get("idle_timeout_s"),
                                     trial_limit_s=state["duration"], finish_after_second_unlock_s=5)
        if "original_idle_policy" in state:
            report["repeat_lock"]["original_timeout_s"] = state["original_idle_policy"]["timeout_s"]
            report["repeat_lock"]["temporary_timeout"] = state["original_idle_policy"]["timeout_s"] != 60
        report["deferred"].append("two complete KDE locks and unlocks with both outputs attached")
    if state.get("lock_glyph"):
        report["lock_glyph"] = "Rendered 密 with HYDiShengYingXiongTi"
    if state.get("lock_pointer"):
        report["lock_pointer"] = state["lock_pointer"]
    report["outputs"] = [
        dict(name=o["name"], monitor=display.monitor_name(o["edid"]), fingerprint=display.fingerprint(o["edid"]),
             card=next((d["card"] for d in state["devices"] if d["edid"] == o["edid"]), None),
             mode=o["mode"], rate=o["rate"], x=o["x"], y=o["y"], primary=o["primary"])
        for o in state["outputs"] if o["connected"]]
    return report


def snapshot(args):
    uid = int(os.environ.get("SUDO_UID", os.getuid()))
    if uid == 0:
        raise RuntimeError("run from the desktop account using sudo, not a root login")
    account = pwd.getpwuid(uid)
    state = dict(user=account.pw_name, uid=uid, gid=account.pw_gid,
                 display=os.environ.get("DISPLAY", ""), xauthority=os.environ.get("XAUTHORITY", ""),
                 runtime_dir=f"/run/user/{uid}", dock=args.dock, mask_added=False, takeover=False,
                 dual=getattr(args, "dual", False))
    if not state["display"] or not Path(state["xauthority"]).is_file():
        raise RuntimeError("DISPLAY/XAUTHORITY missing; preserve them when invoking sudo")
    if getattr(args, "daily", False):
        state["daily"] = True
    if getattr(args, "capture", "copied") == "shared":
        state["shared_capture"] = True
    if state["dual"]:
        state["dual_copy_rows"] = getattr(args, "evdi_copy_rows", None)
    state.update(discover(state, args.dock, args.card, hasattr(args, "pairs")))
    args.dock, args.card = state["dock"], state["selected"]["card"]
    if state["dual"]:
        args.second_card = state["dual_cards"][1]["card"]
        if getattr(args, "gpu_fault", None):
            state["gpu_fault"] = args.gpu_fault
        if getattr(args, "dock_cycle", False):
            if not state["identity"]["serial"]:
                raise RuntimeError("whole-dock reconnection requires a non-empty USB serial")
            state["dock_cycle"] = True
        if getattr(args, "suspend_resume", False):
            state.update(suspend_resume=True, suspend_count=int(SUSPEND_COUNT.read_text()),
                         sleep_offset_ns=sleep_offset_ns())
        check_pipes = (state.get("daily") or state.get("suspend_resume") or state.get("dock_cycle") or state.get("gpu_fault")
                       or getattr(args, "repeat_lock", None))
        if check_pipes and SLEEP_HOOK.exists():
            require_sleep_pipes()
            state["sleep_pipes"] = True
        guard = "check-suspend" if state.get("suspend_resume") else "check"
        session_command(state, session_guard(state, guard), timeout=5)
        if getattr(args, "sleep_wake", False):
            state["sleep_wake"] = True
            require_display_power(state, "On")
        if getattr(args, "lock_check", False):
            state["lock_check"] = True
        if getattr(args, "lock_cycle", False):
            state["lock_cycle"] = True
            if getattr(args, "repeat_lock", None):
                state["repeat_lock"] = args.repeat_lock
                if args.repeat_lock == "idle":
                    if getattr(args, "one_minute_lock", False):
                        state["original_idle_policy"] = idle_policy(state, None, "idle-snapshot")
                        state["idle_timeout_s"] = 60
                    else:
                        state["idle_timeout_s"] = kde_idle_timeout(state)
                    if args.duration < state["idle_timeout_s"] + 60:
                        raise RuntimeError("allow at least 60 seconds beyond the KDE idle timeout or omit --duration")
            if getattr(args, "lock_glyph", False):
                state["lock_glyph"] = True
    state["suspend_compositor"] = args.no_compositor
    state["compositor_restore_pending"] = False
    state["trace_motion"] = args.trace_motion
    state["duration"] = args.duration
    if args.trace_motion:
        session_command(state, ["/usr/bin/python3", Path(__file__).with_name("trace-desktop.py"), "--check"])
    if args.no_compositor:
        if compositor_command(state, "platformRequiresCompositing") != "false":
            raise RuntimeError("compositor comparison requires a KWin X11 session")
    if not state["dual"] and not state.get("shared_capture"):
        state['evdi_copy'] = evdi_copy_configuration(getattr(args, 'evdi_copy_rows', None))
    state['evdi_copy_restore_pending'] = False
    return state


def mask_anchor(directory):
    # Two names for the same symlink give recovery an ownership check even
    # after a crash immediately following link(2). Both names live on /run.
    return MASK.parent / f".{directory.name}.mask"


def mask_service(directory, state):
    anchor = mask_anchor(directory)
    state["mask_added"] = True
    state["released"] = state["panel_ready"] = False
    save(directory / "state.json", state)
    anchor.symlink_to("/dev/null")
    os.link(anchor, MASK, follow_symlinks=False)  # Never replace an existing mask.
    command(["systemctl", "daemon-reload"], timeout=5)
    if not service()["LoadState"].startswith("masked"):
        raise RuntimeError("runtime DisplayLink mask did not take effect")
    state["masked"] = True
    save(directory / "state.json", state)


def owns_mask(directory):
    anchor = mask_anchor(directory)
    return (anchor.is_symlink() and os.readlink(anchor) == "/dev/null" and MASK.is_symlink()
            and os.path.samestat(anchor.lstat(), MASK.lstat()))


def unmask_service(directory, state):
    if state["mask_added"]:
        anchor = mask_anchor(directory)
        if MASK.is_symlink() or MASK.exists():
            if not owns_mask(directory):
                raise RuntimeError("refusing to remove another service override")
            MASK.unlink()
        anchor.unlink(missing_ok=True)
        command(["systemctl", "daemon-reload"], timeout=5)
        state["mask_added"] = state["masked"] = False
        save(directory / "state.json", state)
    elif MASK.is_symlink() or MASK.exists():
        raise RuntimeError("unexpected service override")


def verify_block(state):
    verify_hardware(state)
    if login_session(state) != state["session"] or compositor_active(state) != state["compositor_was_active"]:
        raise RuntimeError("desktop session changed during comparison")


def official_outputs(state):
    require_official()
    official_interfaces(state["dock"])
    current = outputs(state)
    for saved in state["managed"]:
        match_output(saved, current)
    attached = [c["edid"] for c in display.cards() if c["driver"] == "evdi" and c["status"] == "connected"]
    if sorted(attached) != sorted(o["edid"] for o in state["monitors"]):
        raise RuntimeError("dock monitors changed during comparison")
    return current


def prepare(directory):
    state = json.loads((directory / "state.json").read_text())
    if state.get("mock"):
        if state.get("gpu_fault"):
            if state["owner"] != "stock" or state["takeover"] or state["handoffs"]:
                raise RuntimeError("unexpected initial mock display ownership")
            state["owner"] = "vino"
        state["takeover"] = True
        save(directory / "state.json", state)
        return
    # The service's ExecStopPost is armed before this command is invoked.
    if state.get("takeover"):
        verify_staged_gpu(state)
        verify_block(state)
        current = official_outputs(state)
        expected = display.trial_layout(state, state["target"])
        if layout_arguments(expected, current, managed=state["managed"], changes_only=True):
            raise RuntimeError("comparison layout changed before takeover")
    else:
        verify_original(state)
    if state.get("dual"):
        # Inside the service, prove the watcher can delay sleep before
        # changing the displays. The desktop already checked CanSuspend.
        guard = "check-delay" if state.get("suspend_resume") else "check"
        session_command(state, session_guard(state, guard), timeout=5)
        if state.get("suspend_resume") and int(SUSPEND_COUNT.read_text()) != state["suspend_count"]:
            raise RuntimeError("laptop slept between preflight and takeover")
        if state.get("sleep_wake"):
            require_display_power(state, "On")
        if "original_idle_policy" in state:
            shorten_idle_timeout(directory, state)
        elif state.get("idle_timeout_s") and kde_idle_timeout(state, directory) != state["idle_timeout_s"]:
            raise RuntimeError("KDE idle timeout changed after preflight")
    if state.get("sleep_pipes"):
        if state.get("repair_message"):
            if not sleep_pipe(PM_OUT) or sleep_message() != state["repair_message"]:
                raise RuntimeError("DisplayLink sleep endpoints changed before repair")
        else:
            require_sleep_pipes()
    if state["suspend_compositor"] and state["compositor_was_active"]:
        # Record restoration before changing desktop state, including an interrupted D-Bus call.
        state["compositor_restore_pending"] = True
        save(directory / "state.json", state)
        set_compositor_active(state, False)
        state["compositor_suspended"] = True
        save(directory / "state.json", state)
    mask_service(directory, state)
    state["takeover"] = True
    save(directory / "state.json", state)
    command(["systemctl", "stop", SERVICE], timeout=12)
    if command(["systemctl", "show", SERVICE, "-p", "MainPID", "--value"]).stdout.strip() != "0":
        raise RuntimeError("DisplayLinkManager did not stop")
    if command(["pgrep", "-x", "DisplayLinkMana"], check=False).returncode != 1:
        raise RuntimeError("cannot confirm DisplayLinkManager exited")
    wait_for_release(state)
    if ((state.get("daily") and state.get("sleep_pipes")) or state.get("suspend_resume")
            or state.get("dock_cycle") or state.get("repeat_lock") or state.get("gpu_fault")):
        # The installed DisplayLink sleep hook opens these pipes synchronously.
        # A pipe left behind without its peer could stall system suspend.
        for path in (PM_IN, PM_OUT):
            if os.path.lexists(path):
                raise RuntimeError(f"DisplayLink left {path} behind after stopping")
    state["released"] = True
    save(directory / "state.json", state)
    if state.get("repair_message"):
        return
    if state.get('evdi_copy'):
        state['evdi_copy_restore_pending'] = True
        save(directory / 'state.json', state)
        set_evdi_copy_rows(state['evdi_copy'], state['evdi_copy']['rows'])
        state["batch_applied"] = True
        save(directory / "state.json", state)
    configure_panel(state)
    state["panel_ready"] = True
    save(directory / "state.json", state)


def configure_panel(state):
    if not same_session(state):
        raise RuntimeError("desktop session ended before panel setup")
    current = outputs(state)
    wanted = display.trial_layout(state, state["monitors"][0])[:1]
    args = layout_arguments(wanted, current, changes_only=True)
    if args:
        desktop_command(state, args)
        current = outputs(state)
    if not display.same_mode(wanted[0], match_output(state["panel"], current)):
        raise RuntimeError("laptop panel did not reach the trial layout")
    return current


def check_dual_cards(state):
    verify_hardware(state)
    connected = {c["card"]: c["edid"] for c in display.cards()
                 if c["driver"] == "evdi" and c["status"] == "connected"}
    if connected != {c["card"]: c["edid"] for c in state["dual_cards"]}:
        raise RuntimeError("EVDI monitors changed during dual configuration")


def sleep_offset_ns():
    """Accumulated sleep since boot, excluding awake time during the trial."""
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME) - time.monotonic_ns()


def check_resume(directory):
    """Authorise one new USB connection while retaining the original EVDI cards."""
    state = json.loads((directory / "state.json").read_text())
    if not state.get("suspend_resume") or not state["takeover"] or "resume" in state:
        raise RuntimeError("unexpected laptop resume")
    count = int(SUSPEND_COUNT.read_text())
    slept_ns = sleep_offset_ns() - state["sleep_offset_ns"]
    if count != state["suspend_count"] + 1 or slept_ns <= 0:
        raise RuntimeError("kernel did not confirm exactly one completed suspend")
    before = state["identity"]
    deadline = time.monotonic() + 5
    with until(deadline):
        # USB enumeration and the other interfaces can lag the logind signal.
        while True:
            inventory = display.docks()
            if inventory:
                port, identity = display.select_dock(inventory, state["dock"])
                if identity != before and (not before["serial"] or identity["serial"] != before["serial"]):
                    raise RuntimeError("cannot identify the original dock after laptop suspend")
                bindings = display.interface_bindings(port)
                if bindings == {"0": None, "1": None, **state["bindings"]}:
                    break
            if time.monotonic() >= deadline:
                raise RuntimeError("original dock interfaces did not return after laptop suspend")
            time.sleep(.1)
        state["identity"] = identity
        check_dual_cards(state)
        owner = service()
        if owner["ActiveState"] != "inactive" or not owner["LoadState"].startswith("masked"):
            raise RuntimeError("DisplayLink service changed during suspend")
        session_command(state, session_guard(state, "check-locked", directory), timeout=3)
    state["resume"] = dict(suspend_count=count, slept_ms=slept_ns / 1e6,
                           address_changed=identity["instance"] != before["instance"],
                           checked_ns=time.monotonic_ns())
    save(directory / "state.json", state)
    print(identity["instance"])


def configure_dual_layout(state, events):
    # Card numbers are independent of physical connectors. The worker reads
    # both EDIDs from the dock before connecting either EVDI device.
    monitors = [event for event in events if event.get("event") == "monitor"]
    expected = {c["card"]: c["edid"] for c in state["dual_cards"]}
    if (len(monitors) != 2 or {m["head"] for m in monitors} != {0, 1}
            or {m["card"]: m["edid"] for m in monitors} != expected):
        raise RuntimeError("physical connectors do not match the two saved screens")
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        if not same_session(state):
            raise RuntimeError("desktop session ended before dual layout")
        current = outputs(state)
        # Do not apply a partial trial layout while waiting for a CONNECT event.
        if all(any(o["connected"] and o["edid"] == saved["edid"] for o in current)
               for saved in state["managed"]):
            check_dual_cards(state)
            args = layout_arguments(state["managed"], current, changes_only=True)
            if args:
                if not same_session(state):
                    raise RuntimeError("desktop session ended during dual layout")
                desktop_command(state, args)
            # X11 can wait on the first page flip. Let the worker send video
            # before opening another X connection to check the result.
            return
        time.sleep(.2)
    raise RuntimeError("both dock screens did not appear in X11 before the layout deadline")


def verify_dual_layout(directory):
    state = json.loads((directory / "state.json").read_text())
    previous = None
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if not same_session(state):
            raise RuntimeError("desktop session ended during dual layout")
        current = outputs(state)
        check_dual_cards(state)
        if previous == current and not layout_arguments(state["managed"], current, changes_only=True):
            return
        previous = current
        time.sleep(.2)
    raise RuntimeError("both dock screens did not reach their saved layout and refresh")


def configure_layout(directory):
    state = json.loads((directory / "state.json").read_text())
    if state.get("dual"):
        events = (json.loads(line) for line in (directory / "events.jsonl").read_text().splitlines())
        return configure_dual_layout(state, events)
    monitor = next(json.loads(line)["edid"] for line in (directory / "events.jsonl").read_text().splitlines()
                   if json.loads(line).get("event") == "monitor")
    if state.get("expected_monitor_edid") and monitor != state["expected_monitor_edid"]:
        raise RuntimeError("worker selected a different monitor than the comparison target")
    if monitor not in {o["edid"] for o in state["monitors"]}:
        raise RuntimeError("worker selected an unexpected dock monitor")
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        if not same_session(state):
            raise RuntimeError("desktop session ended before layout")
        current = outputs(state)
        targets = [o for o in current if o["connected"] and o["edid"] == monitor]
        if len(targets) == 1:
            wanted = display.trial_layout(state, targets[0])
            args = layout_arguments(wanted, current, managed=state["managed"], changes_only=True)
            if args:
                desktop_command(state, args)
            return
        time.sleep(0.2)
    raise RuntimeError("selected monitor did not appear in X11 before the layout deadline")


def display_power(state):
    # Use the existing X11 policy. Never change timeouts or enable DPMS.
    query = session_command(state, ["/usr/bin/env", "LC_ALL=C", "/usr/bin/xset", "q"], timeout=2)
    lines = [line.strip() for line in query.stdout.splitlines()]
    levels = [line.removeprefix("Monitor is ") for line in lines if line.startswith("Monitor is ")]
    if "DPMS is Enabled" not in lines or len(levels) != 1:
        raise RuntimeError("expected enabled X11 display power management")
    return levels[0]


def require_display_power(state, level):
    actual = display_power(state)
    if actual != level:
        raise RuntimeError(f"expected X11 displays {level}, found {actual}")


def wake_displays(directory, state, report=None):
    marker = directory / ".wake-pending"
    if login_session(state) != state["session"]:
        # Never wake a locked, inactive or replacement desktop.
        return "skipped after session change"
    level = display_power(state)
    if level != "On":
        if report is not None:
            report["on_ns"] = time.monotonic_ns()
        session_command(state, ["/usr/bin/xset", "dpms", "force", "on"], timeout=2)
        require_display_power(state, "On")
    marker.unlink(missing_ok=True)
    return "already on" if level == "On" else "on"


def wake_evidence(events, off_ns, on_ns):
    """Require a real blank and new submissions on each connector in the same worker."""
    heads = [{"presentations": 0}, {"presentations": 0}]
    for event in events:
        ts = event["monotonic_ns"]
        if ts < off_ns:
            continue
        kind = event["event"]
        if kind in ("exit", "session_end") or event.get("phase") == "stopping":
            raise RuntimeError("worker stopped during the display power check")
        if kind not in ("output", "frame"):
            continue
        i = event["head"]
        head = heads[i]
        if kind == "frame":
            count = event["presentations"]
            if not count or "blanked" not in head or "repaint_ms" in head:
                continue
            if "enabled" not in head:
                raise RuntimeError(f"head {i} sent video while blanked")
            if not head["presentations"]:
                # The supported 1920x1080 mode has 30 columns and 68 padded rows.
                if not event["captured"] or event["changed_strips"] != 30 * 68:
                    raise RuntimeError(f"head {i} did not start with a full fresh capture")
                head["first_capture_ms"] = (ts - on_ns) / 1e6
            head["presentations"] += count
            continue
        status = event["state"]
        if status in ("identity-changed", "removed", "reconnected"):
            raise RuntimeError(f"head {i} changed during the display power check")
        if status == "blanked":
            if ts >= on_ns or "blanked" in head:
                raise RuntimeError(f"unexpected blank on head {i}")
            head["blanked"] = ts
            head["blank_ms"] = (ts - off_ns) / 1e6
        elif status == "enabled":
            if ts < on_ns or "blanked" not in head or "enabled" in head:
                raise RuntimeError(f"head {i} woke early or never blanked")
            head["enabled"] = ts
        elif status == "identity-confirmed" and "enabled" in head:
            head.setdefault("identity_ms", (ts - on_ns) / 1e6)
        elif status == "wake-repainted":
            if head["presentations"] < 3:
                raise RuntimeError(f"incomplete repaint on head {i}")
            head["repaint_ms"] = (ts - on_ns) / 1e6
    return heads


def check_wake(directory, off_ns, on_ns):
    deadline = time.monotonic() + 6
    # The worker flushes each transition. Read each full record once, and
    # retain only events for the short display power test.
    events = []
    with (directory / "events.jsonl").open("rb") as stream:
        while True:
            while True:
                pos = stream.tell()
                line = stream.readline()
                if not line.endswith(b"\n"):
                    stream.seek(pos)
                    break
                event = json.loads(line)
                if event["monotonic_ns"] >= off_ns:
                    events.append(event)
            heads = wake_evidence(events, off_ns, on_ns)
            if all("repaint_ms" in h and "identity_ms" in h for h in heads):
                return heads
            if time.monotonic() >= deadline:
                missing = [f"head {i} {label}" for i, head in enumerate(heads)
                           for key, label in (("blanked", "blank"), ("enabled", "wake"),
                                              ("repaint_ms", "repaint"), ("identity_ms", "identity"))
                           if key not in head]
                raise RuntimeError(f"missing display sleep or wake evidence for {', '.join(missing)}")
            time.sleep(.2)


def sleep_wake(directory):
    state = json.loads((directory / "state.json").read_text())
    if (not state.get("sleep_wake") or not state.get("dual") or not state.get("takeover")
            or HERE != directory or os.environ.get("VINO_TRIAL_DIR") != str(directory)
            or os.environ.get("VINO_SUPERVISED") != "1"):
        raise RuntimeError("display power test requires an opted-in supervised dual trial")
    report = {"verified": False}
    path = directory / "sleep-wake.json"
    try:
        time.sleep(6)
        # Run independently of the capture and USB threads. The service's
        # recovery hook also looks for this marker if we die before wake.
        with until(time.monotonic() + 4):
            verify_dual_layout(directory)
            require_display_power(state, "On")
            if login_session(state) != state["session"]:
                raise RuntimeError("desktop changed before the display power test")
        save(directory / ".wake-pending", {"pending": True})
        try:
            report["off_ns"] = time.monotonic_ns()
            session_command(state, ["/usr/bin/xset", "dpms", "force", "off"], timeout=2)
            require_display_power(state, "Off")
            time.sleep(8)
            if display_power(state) != "Off":
                raise RuntimeError("display woke before the automatic wake request")
        finally:
            report["wake"] = wake_displays(directory, state, report)
        if report["wake"] != "on":
            raise RuntimeError("automatic wake interrupted by input or session change")
        report["heads"] = check_wake(directory, report["off_ns"], report["on_ns"])
        with until(time.monotonic() + 4):
            verify_dual_layout(directory)
            require_display_power(state, "On")
        report["verified"] = True
    except Exception as error:
        report["error"] = str(error)
        raise
    finally:
        save(path, report)


def start_diagnostics(directory):
    state = json.loads((directory / "state.json").read_text())
    if state.get("trace_motion"):
        start_motion_trace(directory, state)


def start_motion_trace(directory, state):
    # Called by the running worker before it connects EVDI, while X11 can still answer.
    # Waiting for X11 after enabling the output can hold up the capture that releases its
    # pending page flip. Keep this out of the synchronous layout hook and ExecStartPre
    # (systemd kills ExecStartPre children). The trace shares the worker's cgroup instead.
    args, env = session_invocation(state, ["/usr/bin/python3", directory / "trace-desktop.py",
                                          "--duration", str(state["duration"] + 35)])
    with open(directory / "motion.jsonl", "w") as log, open(directory / "motion.stderr", "w") as errors:
        os.chmod(log.name, 0o600)
        os.chmod(errors.name, 0o600)
        process = subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=errors)
    deadline = time.monotonic() + 3
    last_step = "process launch"
    while process.poll() is None and time.monotonic() < deadline:
        for line in (directory / "motion.jsonl").read_text().splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue  # The child's latest line may still be in progress.
            if event.get("event") == "start":
                return
            if event.get("event") == "initializing":
                last_step = event.get("step", last_step)
        time.sleep(0.02)
    raise RuntimeError(f"movement trace did not start (last step: {last_step}); inspect {directory}/motion.stderr")


def trial_error(directory):
    # ExecStartPre can fail before the worker opens events.jsonl.
    try:
        return json.loads((directory / "prepare-error.json").read_text())["error"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        lines = (directory / "events.jsonl").read_text().splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("event") == "exit":
            return event.get("error")
    return None


def lock_evidence(events):
    """Require a lock-driven exit with a successful blank on both live outputs."""
    ready = stopped = blanked = stopping = exited = delay = None
    asleep = [False, False]
    for event in events:
        kind = event["event"]
        when = event["monotonic_ns"]
        if kind == "dual_ready":
            if ready is not None or stopped is not None:
                raise RuntimeError("unexpected worker restart during lock check")
            ready = when
        elif kind == "session_end":
            if event.get("reason") != "lock" or ready is None or stopped is not None:
                raise RuntimeError("expected a screen lock after both displays were ready")
            stopped = when
            delay = event.get("notice_delay_ms")
        elif kind == "frame" and stopped is not None and event["presentations"]:
            raise RuntimeError("video sent after the worker observed the lock")
        elif kind == "output" and ready is not None:
            if event["state"] in ("removed", "reconnected", "identity-changed"):
                raise RuntimeError("monitor changed during lock check")
            if event["state"] in ("blanked", "enabled"):
                if stopped is not None:
                    raise RuntimeError("unexpected mode change after lock")
                asleep[event["head"]] = event["state"] == "blanked"
        elif kind == "outputs_blanked":
            if blanked is not None or event["active_before_stop"] != [not off for off in asleep]:
                raise RuntimeError("missing blank confirmation for a display")
            blanked = when
        elif kind == "phase" and event["phase"] == "stopping":
            stopping = when
        elif kind == "exit" and event.get("ok") is True:
            exited = when
    if stopped is None:
        raise RuntimeError("no lock detected while Vino was running")
    if (None in (blanked, stopping, exited) or delay is None or not math.isfinite(delay) or delay < 0
            or not ready <= stopped <= blanked <= stopping <= exited):
        raise RuntimeError("incomplete lock, display blank or worker exit evidence")
    return dict(ready_ns=ready, session_end_ns=stopped, blanked_ns=blanked, exit_ns=exited,
                notice_delay_ms=delay, already_blanked=asleep,
                blank_ms=delay + (blanked - stopped) / 1e6)


def verify_unlock(directory, state, invocation):
    # The official driver can reuse another EVDI card. Check physical EDIDs,
    # the original session and stable geometry without applying a layout.
    deadline = time.monotonic() + 8
    previous = None
    with until(deadline):
        while time.monotonic() < deadline:
            if not same_session(state):
                raise RuntimeError("desktop session replaced during unlock")
            if login_session(state) == state["session"]:
                current = official_outputs(state)
                if previous == current and not layout_arguments(state["managed"], current, changes_only=True):
                    session_command(state, session_guard(state, "check", directory), timeout=5)
                    if require_official().get("InvocationID") != invocation:
                        raise RuntimeError("official driver restarted again before unlock verification")
                    return
                previous = current
            else:
                previous = None
            time.sleep(.25)
    raise RuntimeError("original unlocked layout did not settle")


def check_lock(directory, state, outcome, receive):
    # Only the launcher waits for the user. Device recovery has already finished.
    report = dict(verified=False)
    try:
        if not outcome["restored"] or outcome.get("official") != "active" or outcome["service_result"] != "success":
            raise RuntimeError("lock check requires a clean worker exit and official driver recovery")
        with (directory / "events.jsonl").open() as stream:
            report.update(lock_evidence(json.loads(line) for line in stream))
        recovered = report["recovery_ns"] = outcome["recovery_ns"]
        report["recovery_after_notice_ms"] = (recovered - report["session_end_ns"]) / 1e6 + report["notice_delay_ms"]
        handback = report["official_active_ns"] = outcome.get("official_active_ns", 0)
        invocation = outcome.get("official_invocation")
        report["lock_wait"] = outcome.get("lock_wait", {})
        locked = report["locked_ns"] = receive("locked", 3)
        # Keep the independent unlock and layout evidence even if the official
        # service started too early. A good layout cannot override a timing fault.
        report["start_after_lock_ms"] = (handback - locked) / 1e6
        if not report["ready_ns"] <= locked <= recovered:
            raise RuntimeError("KDE lock confirmation was outside the trial and recovery interval")
        if not (report["exit_ns"] <= handback <= recovered and invocation
                and invocation != state["service"].get("InvocationID")):
            raise RuntimeError("could not confirm a fresh DisplayLink start during recovery")
        timing_error = None
        if handback < locked:
            timing_error = f"DisplayLink started {(locked - handback) / 1e6:.1f} ms before KDE confirmed lock"
        elif report["lock_wait"].get("status") != "locked":
            timing_error = "recovery did not confirm the KDE lock before releasing the dock"
        if timing_error:
            report["handover_error"] = timing_error
        unlocked = report["unlocked_ns"] = receive("unlocked", 90)
        if unlocked <= recovered:
            raise RuntimeError("KDE unlocked before recovery could be verified while locked")
        verify_unlock(directory, state, invocation)
        report["unlock_verified"] = True
        if timing_error:
            raise RuntimeError(f"{timing_error}. Original desktop verified after unlock")
        report["verified"] = True
    except Exception as error:
        report["error"] = str(error)
        raise
    finally:
        path = directory / "lock-check.json"
        save(path, report)
        os.chown(path, state["uid"], state["gid"])
    print(f"Vino finished sending blank commands {report['blank_ms']:.1f} ms after the lock notice. "
          f"DisplayLink started {report['start_after_lock_ms']:.0f} ms after KDE confirmed the lock. "
          f"Recovery verified {report['recovery_after_notice_ms'] / 1000:.1f} s after the notice.")
    print("Lock handover checks passed. The original session and monitor layout are back. "
          "DisplayLink stays in charge after unlock.")


def lock_sequence_evidence(events, count, *, glyph=False, suspend=False, pointer=None):
    """Stream the log once, with independent repaint counts for each cycle."""
    transition = ("suspending", "suspend_ready", "resuming") if suspend else ("lock_hidden",)
    sequence = (*transition, "lock_refresh", "lock_displayed", "unlock_refresh", "unlock_displayed")
    phases = ("dual_ready", *sequence * count, "outputs_blanked", "stopping", "exit")
    lifetime = {}
    cycles = []
    index = 0
    stage = None
    verified = set()
    enabled = set()
    validations = {}
    pointer_seen = False
    previous = 0
    for event in events:
        kind = event["event"]
        ts = event["monotonic_ns"]
        if ts < previous:
            raise RuntimeError("worker timestamps went backwards")
        previous = ts
        phase = event["phase"] if kind == "phase" else kind
        if kind == "lock_pointer" and pointer is not None:
            if pointer_seen or index or any(event.get(k) != pointer.get(k) for k in ("source", "width", "height")):
                raise RuntimeError("worker lock pointer differs from preflight")
            pointer_seen = True
        if kind == "dual_ready" and pointer is not None and not pointer_seen:
            raise RuntimeError("worker did not confirm the lock pointer")
        if count > 1 and kind == "gpu_totals":
            if event["head"] in validations:
                raise RuntimeError("duplicate Vulkan validation counters")
            validations[event["head"]] = event["validation_errors"]
        if count > 1 and phase in ("suspending", "suspend_ready", "resuming"):
            raise RuntimeError("laptop sleep during repeated locks")
        if suspend:
            # KDE's lock warning or activation can precede logind's request.
            # Only the fresh lock frames after wake count for this check.
            if not cycles and phase in ("lock_hidden", "lock_refresh", "lock_displayed"):
                continue
            if kind == "output" and event["state"] in ("resume-verified", "resume-enabled"):
                checking = event["state"] == "resume-verified"
                expected = "resuming" if checking else "lock_refresh"
                heads = verified if checking else enabled
                if (stage != expected or event["head"] not in (0, 1)
                        or event["head"] in heads):
                    raise RuntimeError("unexpected monitor check or activation on resume")
                heads.add(event["head"])
            if phase == "lock_refresh" and verified != {0, 1}:
                raise RuntimeError("both monitor identities must match before resume")
        if phase == "lock_glyph" or (kind == "output" and event["state"] == "lock-glyph"):
            if not glyph or stage != "lock_hidden" or cycle["glyph_shown_ns"] is not None:
                raise RuntimeError("unexpected lock glyph during the lock cycle")
            glyph_slots = cycle["glyph_presentations"]
            if phase == "lock_glyph":
                if glyph_slots != [3, 3]:
                    raise RuntimeError("lock glyph revealed before both rings were full")
                cycle["glyph_shown_ns"] = ts
            else:
                head = event["head"]
                if head not in (0, 1) or glyph_slots[head] >= 3:
                    raise RuntimeError("unexpected lock glyph delivery")
                glyph_slots[head] += 1
            continue
        if phase in phases:
            if index >= len(phases) or phase != phases[index]:
                raise RuntimeError(f"unexpected {phase} during the lock cycle, check events.jsonl")
            index += 1
            stage = phase
            if phase == transition[0]:
                cycle = dict(times_ns={}, presentations={})
                if not suspend:
                    cycle.update(glyph_presentations=[0, 0], glyph_shown_ns=None)
                cycles.append(cycle)
            if phase in sequence:
                cycle["times_ns"][phase] = ts
            else:
                lifetime[phase] = ts
            if phase == "exit" and event.get("ok") is not True:
                raise RuntimeError("worker exit was not clean")
            if phase == "outputs_blanked" and event.get("active_before_stop") != [True, True]:
                raise RuntimeError("both monitors must still be active when the trial ends")
            if phase in ("lock_refresh", "unlock_refresh"):
                cycle["presentations"][phase] = [0, 0]
            if phase in ("lock_displayed", "unlock_displayed"):
                if min(cycle["presentations"][phase.replace("displayed", "refresh")]) < 3:
                    raise RuntimeError(f"missing ring updates before {phase}")
        if "dual_ready" not in lifetime:
            continue
        if kind == "session_end" or (kind == "output" and event["state"] in (
                "removed", "reconnected", "identity-changed", "blanked", "enabled")):
            raise RuntimeError("session, display power or monitor changed during the lock cycle")
        if kind != "frame" or not event["presentations"]:
            continue
        if stage in (*transition, "outputs_blanked", "stopping", "exit"):
            raise RuntimeError(f"video sent during {stage}")
        if stage in ("lock_refresh", "unlock_refresh"):
            updates = cycle["presentations"][stage]
            i = event["head"]
            if suspend and stage == "lock_refresh" and i not in enabled:
                raise RuntimeError("frame sent before monitor activation on resume")
            if i not in (0, 1) or event["presentations"] != 1:
                raise RuntimeError("expected one delivery to one of the two monitors")
            if not updates[i] and (not event["captured"] or event["changed_strips"] != 30 * 68):
                raise RuntimeError(f"head {i} missing a full fresh frame during {stage}")
            updates[i] += 1
    if index != len(phases):
        raise RuntimeError(f"missing {phases[index]} during the lock cycle")
    if count > 1 and validations != {0: 0, 1: 0}:
        raise RuntimeError("missing or failed Vulkan validation counters")
    if not suspend:
        for cycle in cycles:
            times = cycle["times_ns"]
            cycle["hidden_ms"] = (times["lock_displayed"] - times["lock_hidden"]) / 1e6
    return lifetime, cycles


def lock_cycle_evidence(events, locked, unlocked, *, glyph=False, suspend=False, pointer=None):
    lifetime, (result,) = lock_sequence_evidence(events, 1, glyph=glyph, suspend=suspend, pointer=pointer)
    times = result["times_ns"]
    times.update(lifetime)
    if not times["dual_ready"] <= locked <= times["lock_displayed"] < unlocked <= times["unlock_displayed"]:
        raise RuntimeError("KDE lock and unlock did not bracket the fresh lock pictures")
    result["unlocked_before_stop_ms"] = (times["outputs_blanked"] - times["unlock_displayed"]) / 1e6
    if suspend:
        result.update(park_ms=(times["suspend_ready"] - times["suspending"]) / 1e6,
                      resume_ms=(times["lock_displayed"] - times["resuming"]) / 1e6)
    return result


def check_lock_layouts(times, samples, unlocked, end):
    for phase, limit in (("lock_displayed", unlocked), ("unlock_displayed", end)):
        sample = samples.get(phase, {})
        if sample.get("error"):
            raise RuntimeError(f"{phase} desktop check failed: {sample['error']}")
        if not times[phase] <= sample.get("started_ns", 0) <= sample.get("finished_ns", 0) < limit:
            raise RuntimeError(f"could not check both displays during {phase}")


def check_repeat_lock(directory, state, outcome, receive, samples):
    """Match each repaint to its own independent KDE signals and live layout checks."""
    report = dict(verified=False, second=state["repeat_lock"], layout_checks=samples,
                  idle_timeout_s=state.get("idle_timeout_s"), observations=[])
    saved = state.get("original_idle_policy")
    if saved:
        report.update(original_idle_timeout_s=saved["timeout_s"],
                      idle_timeout_restored_s=outcome.get("idle_timeout_restored_s"))
    try:
        # The service has already returned the dock. Preserve any earlier
        # successful observation even if the second lock never arrived.
        try:
            for _ in range(2):
                locked, idle_ms = receive("locked", 1)
                observed = dict(locked_ns=locked, idle_ms=idle_ms)
                report["observations"].append(observed)
                observed["unlocked_ns"] = receive("unlocked", 1)
        except RuntimeError as error:
            report["observer_error"] = str(error)
        require_recovery(outcome, directory)
        if outcome["service_result"] != "success":
            detail = trial_error(directory) or outcome["service_result"]
            raise RuntimeError(f"lock trial interrupted ({detail}). DisplayLink restoration completed")
        if "observer_error" in report:
            completed = sum("unlocked_ns" in item for item in report["observations"])
            raise RuntimeError(f"Lock trial incomplete. Observed {completed} of 2 lock and unlock cycles. "
                               f"DisplayLink restored. {report['observer_error']}")
        with (directory / "events.jsonl").open() as stream:
            lifetime, cycles = lock_sequence_evidence(map(json.loads, stream), 2, glyph=state.get("lock_glyph"),
                                                       pointer=state.get("lock_pointer"))
        report["lock_pointer"] = state.get("lock_pointer")
        report.update(times_ns=lifetime, cycles=cycles)
        if len(samples) != 2:
            raise RuntimeError("expected separate desktop checks for both locks")
        for i, cycle in enumerate(cycles):
            observed = report["observations"][i]
            locked, unlocked = observed["locked_ns"], observed["unlocked_ns"]
            times = cycle["times_ns"]
            start = cycles[0]["times_ns"]["unlock_displayed"] if i else lifetime["dual_ready"]
            end = lifetime["outputs_blanked"] if i else cycles[1]["times_ns"]["lock_hidden"]
            if not start < locked <= times["lock_displayed"] < unlocked <= times["unlock_displayed"] < end:
                raise RuntimeError(f"KDE signals do not match the pictures for lock {i + 1}")
            # Independent D-Bus subscribers can run in either order. Never
            # pair a late repaint with a stale activation from minutes ago.
            if (abs(times["lock_refresh"] - locked) > 4_000_000_000
                    or abs(times["unlock_refresh"] - unlocked) > 4_000_000_000):
                raise RuntimeError(f"stale KDE signal or late repaint during lock {i + 1}")
            check_lock_layouts(times, samples[i], unlocked, end)
            cycle["lock_ms"] = (times["lock_displayed"] - locked) / 1e6
            cycle["unlock_ms"] = (times["unlock_displayed"] - unlocked) / 1e6
            cycle["active_ms"] = (unlocked - locked) / 1e6
        first, second = report["observations"]
        if state["repeat_lock"] == "idle":
            # KDE reports activation, not the cause. Check X11 inactivity at
            # the first warning as well as elapsed time since the first unlock.
            expected = state["idle_timeout_s"] * 1000
            gap = (second["locked_ns"] - first["unlocked_ns"]) / 1e6
            report["between_ms"] = gap
            if first["idle_ms"] >= expected - 2000:
                raise RuntimeError("The first lock also followed an idle timeout. The manual step is unconfirmed.")
            if not (expected - 2000 <= second["idle_ms"] <= expected + 5000 and gap >= expected - 3000):
                raise RuntimeError(f"second lock followed {second['idle_ms'] / 1000:.1f}s of idle time, "
                                   f"could not verify KDE's {expected / 1000:.0f}s idle timeout")
            if saved:
                if saved["timeout_s"] != 60 and outcome.get("idle_timeout_restored_s") != saved["timeout_s"]:
                    raise RuntimeError("missing confirmation of KDE timeout restoration")
                if idle_policy(state, directory, "idle-snapshot") != saved:
                    raise RuntimeError("KDE lock settings differ after recovery")
            elif kde_idle_timeout(state, directory) != state["idle_timeout_s"]:
                raise RuntimeError("KDE idle policy changed during the trial")
        report["unlocked_before_stop_ms"] = (lifetime["outputs_blanked"]
                                             - cycles[-1]["times_ns"]["unlock_displayed"]) / 1e6
        if report["unlocked_before_stop_ms"] < 5000:
            raise RuntimeError("trial stopped before the five-second check after the second unlock")
        verify_handback(directory, state, outcome, lifetime["exit"])
        receive("finished", 0)
        if state["repeat_lock"] == "idle":
            # KDE's ActiveChanged can include a grace period. A screen shown
            # briefly and dismissed by moving the mouse is inconclusive.
            # Even a longer interval cannot prove authentication took place.
            report["minimum_idle_lock_s"] = IDLE_LOCK_WAIT_S
            report["authentication_verified"] = None
            active_s = cycles[1]["active_ms"] / 1000
            if active_s < IDLE_LOCK_WAIT_S:
                raise RuntimeError(f"Lock trial incomplete. The automatic lock screen lasted {active_s:.2f}s. "
                                   f"The check needs {IDLE_LOCK_WAIT_S} seconds. DisplayLink and settings restored.")
        report["verified"] = True
    except Exception as error:
        report["error"] = str(error)
        raise
    finally:
        path = directory / "repeat-lock.json"
        save(path, report)
        os.chown(path, state["uid"], state["gid"])
    print("Display checks passed for both cycles. DisplayLink and the original layout are back.")
    if state["repeat_lock"] == "idle":
        print(f"The automatic lock screen stayed active for {active_s:.1f}s. "
              "Only you can confirm whether KDE asked for a password.")


def check_lock_cycle(directory, state, outcome, receive, samples):
    report = dict(verified=False)
    suspend = state.get("suspend_resume", False)
    try:
        report["layout_checks"] = samples
        # Both signals must already have occurred inside the trial. Never
        # wait for another manual lock or hold up the recovery service.
        locked = report["locked_ns"] = receive("locked", 1)
        unlocked = report["unlocked_ns"] = receive("unlocked", 1)
        with (directory / "events.jsonl").open() as stream:
            report.update(lock_cycle_evidence(map(json.loads, stream), locked, unlocked,
                                              glyph=state.get("lock_glyph", False), suspend=suspend,
                                              pointer=state.get("lock_pointer")))
        report["lock_pointer"] = state.get("lock_pointer")
        times = report["times_ns"]
        if suspend:
            # Recovery rewrites state.json from the original snapshot. Read
            # the wake evidence captured before that rollback instead.
            resumed = report["resume"] = outcome.get("resume")
            if not resumed or resumed["suspend_count"] != state["suspend_count"] + 1:
                raise RuntimeError("missing verified laptop suspend and resume")
            if not times["resuming"] <= resumed["checked_ns"] <= times["lock_refresh"]:
                raise RuntimeError("resume checks did not precede the fresh lock frames")
            if int(SUSPEND_COUNT.read_text()) != resumed["suspend_count"]:
                raise RuntimeError("laptop suspended again during the trial")
        check_lock_layouts(times, samples, unlocked, times["outputs_blanked"])
        verify_handback(directory, state, outcome, report["times_ns"]["exit"])
        report["verified"] = True
    except Exception as error:
        report["error"] = str(error)
        raise
    finally:
        path = directory / ("suspend-resume.json" if suspend else "lock-cycle.json")
        save(path, report)
        os.chown(path, state["uid"], state["gid"])
    if suspend:
        print(f"Laptop suspend and resume passed. Vino released the dock in {report['park_ms']:.0f} ms, "
              f"then refreshed both lock screens in {report['resume_ms']:.0f} ms after the resume signal. "
              "DisplayLink resumed after the trial and the original layout is verified.")
        return
    print("Lock cycle checks passed. Vino kept both monitors through lock and unlock. "
          f"Vino refreshed both lock screens {report['hidden_ms']:.0f} ms after hiding the desktop. "
          "DisplayLink resumed after the trial and the original layout is verified.")


def verify_handback(directory, state, outcome, exit_ns):
    invocation = outcome.get("official_invocation")
    if (not invocation or invocation == state["service"].get("InvocationID")
            or outcome.get("official_active_ns", 0) < exit_ns):
        raise RuntimeError("could not verify the final DisplayLink handover after Vino exited")
    verify_unlock(directory, state, invocation)


def check_dock_cycle(directory, state, outcome):
    report = dict(outcome.get("dock_cycle", {}), verified=False)
    try:
        if not outcome["restored"] and outcome.get("official") == "hotplug enabled" and not outcome["errors"]:
            raise RuntimeError("dock unavailable at handback. DisplayLink hotplug is enabled. "
                               "Plug the dock back in to restore the external screens")
        require_recovery(outcome, directory)
        if outcome["service_result"] != "success" or not report.get("exit_ns"):
            detail = report.get("error") or trial_error(directory) or (
                "trial stopped early" if outcome["service_result"] == "success" else outcome["service_result"])
            raise RuntimeError(f"dock cycle incomplete ({detail}). DisplayLink restoration completed")
        verify_handback(directory, state, outcome, report["exit_ns"])
        report["verified"] = True
    except Exception as error:
        report["error"] = str(error)
        raise
    finally:
        path = directory / "dock-cycle.json"
        save(path, report)
        os.chown(path, state["uid"], state["gid"])
    print(f"Dock cycle passed. Vino restored both screens {report['restart_ms'] / 1000:.2f}s after "
          "the dock interfaces returned. DisplayLink is back and the original layout is verified.")


def current_dock(state):
    """Only act on the original dock. A serial can identify it after a replug."""
    devices = display.docks()
    old = state["identity"]
    matches = [port for port, device in devices.items() if device["product"] == old["product"]
               and ((old["serial"] and device["serial"] == old["serial"])
                    or (port == state["dock"] and device == old))]
    if len(matches) > 1:
        raise RuntimeError("ambiguous returning dock")
    return matches[0] if matches else None


def check_release(state):
    # ExecStopPost runs after systemd has stopped the worker group. Allow
    # pending USB disconnect and connector status changes to settle.
    end = time.monotonic() + 3
    while True:
        try:
            port = current_dock(state)
            if not port or service().get("ActiveState") == "active":
                return
            bindings = display.interface_bindings(port)
        except (display.InventoryChanged, FileNotFoundError):
            if time.monotonic() >= end:
                raise
            time.sleep(.1)
            continue
        selected = {c["inode"] for c in state.get("dual_cards", [state["selected"]])}
        card_busy = any(c["inode"] in selected and c["status"] == "connected"
                        for c in display.cards())
        if not card_busy and not any(bindings.get(str(n)) for n in (0, 1)):
            return True
        if time.monotonic() >= end:
            raise RuntimeError("USB display interfaces or trial EVDI card are still busy")
        time.sleep(.1)


def restore_screens(state, outcome, deadline, *, may_start=True):
    # Require two matching observations so a late KDE layout write is visible.
    # Service recovery and display restoration can progress independently.
    previous = None
    last_error = None
    missing = []
    attempted_start = False
    last_write = None
    while time.monotonic() < deadline:
        try:
            port = current_dock(state)
            if port and may_start and not attempted_start and state["takeover"]:
                attempted_start = True
                try:
                    if service().get("ActiveState") != "active":
                        command(["systemctl", "start", SERVICE], timeout=12)
                except Exception as error:
                    outcome["errors"].append(f"service start failed: {error}")
            missing = [] if port else ["dock"]
            if not same_session(state):
                missing.append("original X11 session")
                outcome["displays"] = []
                last_error = None
                break
            current = outputs(state)
            args, absent, ambiguous, panel = display.recovery_layout(state, current)
            missing += absent
            outcome["displays"] = [o["name"] for o in state["managed"]
                                   if o["name"] not in absent + ambiguous]
            if args and not state["takeover"]:
                last_error = "layout changed before takeover"
                break
            if args:
                # Allow asynchronous KDE changes to settle. Reapply if the topology
                # changes or a later desktop update undoes a successful restore.
                if last_write != (current, args):
                    if not same_session(state):
                        raise RuntimeError("session changed during recovery")
                    desktop_command(state, args)
                    last_write = (current, args)
                last_error = "display layout or refresh has not settled"
                previous = None
            elif not panel:
                last_error = "cannot locate the laptop panel"
            elif ambiguous:
                last_error = "ambiguous monitors: " + ", ".join(ambiguous)
            else:
                last_write = None
                last_error = None
                panel_only = (state.get("dock_cycle") and not port
                              and all(o["name"] in absent for o in state["monitors"]))
                if previous == current and (not missing or panel_only):
                    break
                previous = current
        except Exception as error:
            previous = None
            last_error = str(error)
        time.sleep(max(0, min(.5, deadline - time.monotonic())))
    else:
        if not missing and not last_error:
            last_error = "display verification deadline expired"
    if last_error:
        outcome["errors"].append(last_error)
    outcome["missing"] = missing


def wait_for_screen_lock(directory, state, outcome, deadline):
    """Keep the service masked during KDE's transition from AboutToLock to ActiveChanged."""
    started = time.monotonic()
    wait = outcome["lock_wait"] = {}
    try:
        with until(min(deadline, started + 5)):
            result = session_command(state, session_guard(state, "wait-lock", directory), timeout=5)
        status = result.stdout.strip()
        wait["status"] = status if status in ("locked", "timeout", "inactive", "suspend", "shutdown",
                                               "logout", "service-lost") else "unknown"
    except subprocess.TimeoutExpired:
        wait["status"] = "timeout"
    except Exception as error:
        wait.update(status="unavailable", error=str(error))
    # A cancelled lock, logout or broken bus must never leave a persistent mask.
    # The physical check still requires positive confirmation and correct ordering.
    wait["elapsed_ms"] = (time.monotonic() - started) * 1000


def recover_devices(directory, state, outcome, *, release_reservation=None):
    end = time.monotonic() + 41
    errors = outcome["errors"]
    # A cold start reserves an already idle dock. Even if interrupted before
    # prepare(), recovery must check release and start the fallback driver.
    if release_reservation and state.get("cold_start"):
        state.update(takeover=True, released=True)
    if state.get("evdi_copy_restore_pending"):
        try:
            configuration = state["evdi_copy"]
            set_evdi_copy_rows(configuration, configuration["previous"])
            outcome["evdi_copy_rows_restored"] = configuration["previous"]
            state["evdi_copy_restore_pending"] = False
            save(directory / "state.json", state)
        except Exception as error:
            errors.append(f"EVDI batch restoration: {error}")
    may_start = True
    if state["takeover"]:
        try:
            with until(min(end - 20, time.monotonic() + 5)):
                released = check_release(state)
                if state.get("gpu_fault"):
                    outcome["release_verified"] = released is True
        except Exception as error:
            errors.append(f"worker release: {error}")
            may_start = False
    if (state.get("dual") and state["takeover"] and (state["mask_added"] or state.get("standalone"))
            and (directory / ".lock-pending").is_file()):
        # This must precede unmasking, since hotplug can also start the driver.
        wait_for_screen_lock(directory, state, outcome, end - 21)
    if (state.get("sleep_pipes") and state.get("released") and state["takeover"]
            and (state["mask_added"] or release_reservation) and may_start):
        try:
            if release_reservation:
                if service()["ActiveState"] in ("inactive", "failed"):
                    outcome["sleep_message_saved"] = preserve_sleep_message(directory, state, reserved=True)
            else:
                outcome["sleep_message_saved"] = preserve_sleep_message(directory, state)
        except Exception as error:
            # Still restore the desktop even if a path cannot be safely moved.
            errors.append(f"DisplayLink sleep message: {error}")
    if release_reservation and may_start:
        release_reservation()
    try:
        with until(min(end - 15, time.monotonic() + 6)):
            unmask_service(directory, state)
    except Exception as error:
        errors.append(f"service mask: {error}")
        may_start = False
    # Independent of the worker and its helper. They can both be killed
    # during the dark interval, including by the service watchdog.
    if state.get("sleep_wake") and (directory / ".wake-pending").exists():
        try:
            with until(min(end - 12, time.monotonic() + 5)):
                outcome["display_wake"] = wake_displays(directory, state)
        except Exception as error:
            errors.append(f"display wake: {error}")
    if state["compositor_restore_pending"]:
        try:
            with until(min(end - 13, time.monotonic() + 5)):
                if same_session(state) and not compositor_active(state):
                    set_compositor_active(state, True)
                state["compositor_restore_pending"] = False
                save(directory / "state.json", state)
        except Exception as error:
            errors.append(f"compositor restoration: {error}")
    try:
        with until(end - 7):
            restore_screens(state, outcome, end - 8, may_start=may_start)
    except Exception as error:
        errors.append(f"display restoration: {error}")
    with until(end):
        try:
            if EVDI_VERSION_PATH.read_text().strip() != state["evdi_version"]:
                errors.append("EVDI module changed during trial")
        except OSError as error:
            errors.append(f"EVDI verification: {error}")
        try:
            port = current_dock(state)
            if port:
                info = require_official()
                official_interfaces(port)
                outcome["official"] = "active"
                if state.get("sleep_pipes"):
                    require_sleep_pipes()
                    outcome["sleep_pipes"] = "restored"
                if any(state.get(k) for k in ("lock_check", "lock_cycle", "suspend_resume", "dock_cycle", "gpu_fault")):
                    # systemd reports microseconds on the same monotonic clock
                    # used by the worker and the unprivileged locker observer.
                    outcome["official_active_ns"] = int(info.get("ActiveEnterTimestampMonotonic") or 0) * 1000
                    outcome["official_invocation"] = info.get("InvocationID")
                if interface_bindings(port) != state["bindings"]:
                    errors.append("dock audio/network bindings changed")
            elif MASK.is_symlink() or MASK.exists() or service()["LoadState"] == "masked":
                errors.append("official service still masked after undock")
            else:
                outcome["official"] = "hotplug enabled"
                if "dock" not in outcome["missing"]:
                    outcome["missing"].append("dock")
        except Exception as error:
            errors.append(f"official driver verification: {error}")
        try:
            if same_session(state):
                if not state.get("greeter") and compositor_active(state) != state["compositor_was_active"]:
                    errors.append("compositor state differs from the original")
            elif "original X11 session" not in outcome["missing"]:
                outcome["missing"].append("original X11 session")
        except Exception as error:
            errors.append(f"desktop verification: {error}")


def export_logs(directory, state):
    # Staged programs, inputs and recovery metadata must remain root-owned.
    blocks = [d for d in directory.glob("block-*") if not d.is_symlink() and d.is_dir()]
    for folder in [directory, *blocks]:
        for path in folder.iterdir():
            if path.name in ("original.json", "state.json", "selection.json"):
                continue
            if path.suffix not in (".json", ".jsonl", ".stderr", ".data", ".txt") and path.name != "profile-kallsyms":
                continue
            if not path.is_symlink() and path.is_file():
                os.chmod(path, 0o600)
                os.chown(path, state["uid"], state["gid"])


def recover(directory, *, release_reservation=None):
    # Serialise repeated recovery attempts independently of the launcher's lock.
    with (directory / "recovery.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (directory / "complete").exists():
            return
        progress = json.loads((directory / "state.json").read_text())
        outcome = dict(service_result=os.environ.get("VINO_SERVICE_RESULT", os.environ.get("SERVICE_RESULT")),
                       errors=[], missing=[], restored=False)
        if progress.get("gpu_fault"):
            outcome.update(exit_code=os.environ.get("VINO_EXIT_CODE"),
                           exit_status=os.environ.get("VINO_EXIT_STATUS"),
                           post_stop_ns=os.environ.get("VINO_POST_STOP_NS"),
                           recovery_started_ns=time.monotonic_ns())
        if progress.get("mock"):
            time.sleep(progress.get("recovery_delay", 0))
            if progress.get("gpu_fault"):
                if not progress["takeover"] or progress["owner"] != "vino":
                    raise RuntimeError("mock driver was never handed to Vino")
                progress.update(takeover=False, owner="stock", handoffs=progress["handoffs"] + 1)
                save(directory / "state.json", progress)
                outcome.update(recovery_ns=time.monotonic_ns(), handoffs=progress["handoffs"])
            outcome.update(restored=True, recovery="complete")
            save(directory / "recovery.json", outcome)
            (directory / "complete").touch(mode=0o600)
            return
        state = json.loads((directory / "original.json").read_text())
        for key in ("mask_added", "takeover", "compositor_restore_pending", "evdi_copy_restore_pending"):
            state[key] = progress[key]
        if "original_idle_policy" in state:
            state["idle_restore_pending"] = progress.get("idle_restore_pending", False)
        if state.get("sleep_pipes"):
            state["released"] = progress.get("released", False)
        if state.get("suspend_resume") and "resume" in progress:
            # Preserve measurements separately from the protected recovery
            # inputs. In particular, never copy a changed USB identity here.
            outcome["resume"] = progress["resume"]
        if state.get("dock_cycle") and "dock_result" in progress:
            outcome["dock_cycle"] = progress["dock_result"]
        try:
            if release_reservation:
                recover_devices(directory, state, outcome, release_reservation=release_reservation)
            else:
                recover_devices(directory, state, outcome)
        except Exception as error:
            outcome["errors"].append(f"unexpected recovery failure: {error}")
        if "original_idle_policy" in state:
            try:
                restore_idle_timeout(directory, state, outcome)
            except Exception as error:
                outcome["errors"].append(f"KDE automatic lock timeout restoration failed. {error}")
        outcome["recovery"] = "failed" if outcome["errors"] else "partial" if outcome["missing"] else "complete"
        outcome["restored"] = outcome["recovery"] == "complete"
        if state.get("lock_check") or state.get("gpu_fault"):
            outcome["recovery_ns"] = time.monotonic_ns()
        save(directory / "recovery.json", outcome)
        if state.get("profile_cpu"):
            (directory / "worker").chmod(0o744)
        # Daily recovery records remain root-owned. The worker has a separate
        # session directory and can never modify the recovery inputs.
        if not state.get("daily"):
            export_logs(directory, state)
        if outcome["restored"]:
            (directory / "complete").touch(mode=0o600)
        if outcome["errors"]:
            raise RuntimeError("; ".join(outcome["errors"]))


def require_recovery(outcome, directory):
    if outcome["restored"]:
        return
    detail = ", ".join(outcome["missing"] + outcome["errors"])
    raise RuntimeError(f"display recovery {outcome['recovery']}: {detail} (see {directory}/recovery.json)")


def start_recovery(directory):
    stopped = time.monotonic_ns()
    state = json.loads((directory / "state.json").read_text())
    limit = 57 if state.get("idle_restore_pending") else 45
    args = ["systemd-run", *(["--user"] if state.get("mock") else []),
            "--quiet", "--no-block", "--collect", "--unit", f"vino-recover-{directory.name}",
            "--property", "Type=oneshot", "--property", f"TimeoutStartSec={limit}s",
            "--property", "TimeoutStopSec=2s", "--property", "KillMode=control-group",
            "--setenv", f"VINO_SERVICE_RESULT={os.environ.get('SERVICE_RESULT', 'unknown')}",
            "--setenv", f"VINO_POST_STOP_NS={stopped}",
            "--setenv", f"VINO_EXIT_CODE={os.environ.get('EXIT_CODE', '')}",
            "--setenv", f"VINO_EXIT_STATUS={os.environ.get('EXIT_STATUS', '')}",
            "--", "/usr/bin/python3", str(directory / "helper.py"), "recover", str(directory)]
    command(args, timeout=1.5)


def unit_command(directory, worker, duration, *, user=False, startup=30, watchdog=5, stop_timeout=2,
                 notify_access="all"):
    helper = f"/usr/bin/python3 {directory}/helper.py"
    args = ["systemd-run", *( ["--user"] if user else []), "--quiet", "--no-block", "--collect",
            "--unit", f"vino-trial-{directory.name}"]
    properties = ["Type=notify", f"NotifyAccess={notify_access}", "Restart=no", "KillMode=control-group", "LimitCORE=0",
                  f"TimeoutStartSec={startup}s", f"TimeoutStopSec={stop_timeout}s", f"TimeoutAbortSec={stop_timeout}s",
                  f"WatchdogSec={watchdog}s", "WatchdogSignal=SIGTERM", f"RuntimeMaxSec={duration}s",
                  f"ExecStartPre={helper} prepare {directory}", f"ExecStopPost={helper} recover-start {directory}",
                  f"Environment=VINO_SUPERVISED=1 VINO_TRIAL_DIR={directory}"]
    for prop in properties:
        args += ["--property", prop]
    return args + ["--", *map(str, worker)]


class TrialThermals:
    """Sample in the waiting launcher, away from capture, USB and the recovery unit."""

    def __init__(self, hwmon=Path("/sys/class/hwmon"), profile=Path("/sys/firmware/acpi/platform_profile")):
        spec = importlib.util.spec_from_file_location("comparison_monitor", HERE / "comparison-monitor.py")
        monitor = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(monitor)
        self.read = monitor.optional_number
        self.profile = profile
        # The ACPI fan can report a firmware target even when the real tachometer is still.
        self.sensors = [s for s in monitor.thermal_sensors(hwmon)
                        if (s["device"] == "thinkpad" and s["kind"] == "fan_rpm")
                        or (s["device"] == "k10temp" and s["label"] == "Tctl")]
        self.samples = []
        self.due = 0

    def sample(self, force=False):
        now = time.monotonic()
        if now < self.due and not force:
            return
        self.due = now + 1
        try:
            profile = self.profile.read_text().strip()
        except OSError:
            profile = None
        values = {}
        for sensor in self.sensors:
            v = self.read(sensor["path"], sensor["scale"])
            values[sensor["id"]] = v if v is not None and math.isfinite(v) else None
        self.samples.append(dict(monotonic_s=now, platform_profile=profile, values=values))

    def result(self):
        ranges = {}
        for s in self.sensors:
            values = [item["values"][s["id"]] for item in self.samples]
            present = [v for v in values if v is not None]
            if present:
                label = s["label"]
                if sum(sensor["label"] == label for sensor in self.sensors) > 1:
                    label = f"{label} ({s['id']})"
                ranges[label] = dict(start=values[0], end=values[-1], min=min(present),
                                     max=max(present), count=len(present), unit=s["kind"])
        return dict(sensors=self.sensors, samples=self.samples, ranges=ranges,
                    scope="Launcher including handover and recovery, use monotonic_s to align with worker events")


class TrialProgress:
    """Only display known lifecycle events. Logging must never gate recovery."""

    def __init__(self, directory, state):
        self.path = directory / ("dock-events.jsonl" if state.get("dock_cycle") else "events.jsonl")
        self.position = 0
        self.cards = {card["card"]: display.monitor_name(card["edid"]) for card in state["dual_cards"]}
        self.names = {}
        self.lock_check = state.get("lock_check", False)
        self.lock_cycle = state.get("lock_cycle", False)
        self.repeat_lock = state.get("repeat_lock")
        self.lock_reminder = None
        self.suspend_resume = state.get("suspend_resume", False)
        self.resuming = False
        self.state = state
        self.layout_checks = [] if self.repeat_lock else {}

    def sample_layout(self, phase):
        # Run in the launcher. X11 queries must never block the USB loop or
        # delay the independent recovery unit. Check only, never rearrange.
        checks = self.layout_checks
        if self.repeat_lock:
            if phase == "lock_displayed" or not checks:
                checks.append({})
            checks = checks[-1]
        sample = checks[phase] = dict(started_ns=time.monotonic_ns())
        try:
            with until(time.monotonic() + 2):
                if not same_session(self.state):
                    raise RuntimeError("original session changed")
                current = self.state
                if self.suspend_resume:
                    current = json.loads((self.path.parent / "state.json").read_text())
                    if "resume" not in current:
                        raise RuntimeError("missing dock verification after resume")
                if self.suspend_resume or self.repeat_lock:
                    guard = "check-locked" if phase == "lock_displayed" else "check"
                    session_command(current, session_guard(current, guard, self.path.parent))
                check_dual_cards(current)
                if layout_arguments(self.state["managed"], outputs(self.state), changes_only=True):
                    raise RuntimeError("monitor layout changed")
                owner = service()
                if owner["ActiveState"] != "inactive" or not owner["LoadState"].startswith("masked"):
                    raise RuntimeError("DisplayLink did not stay inactive and masked")
        except Exception as error:
            sample["error"] = str(error)
        sample["finished_ns"] = time.monotonic_ns()

    def message(self, event):
        kind = event.get("event")
        if (kind in ("session_end", "outputs_blanked", "exit")
                or event.get("phase") in ("lock_hidden", "lock_refresh", "stopping")
                or (kind == "output" and event.get("state") in ("removed", "blanked", "identity-changed"))):
            self.lock_reminder = None
        if self.state.get("dock_cycle"):
            return {
                "unplug": "Both screens ready. Unplug the dock from the laptop within 30s. Wait for the reconnect prompt.",
                "reconnect": "Laptop panel verified. Reconnect the same dock to the same laptop port within 30s.",
                "returning": "Dock identified. Starting Vino again and checking both monitors.",
                "reattached": "Vino is back on both screens. Try moving a window on each. Handback in 20 seconds.",
                "handover": "Vino finished. Returning both monitors to DisplayLink.",
            }.get(event.get("phase"))
        if kind == "monitor":
            self.names[event["head"]] = self.cards[event["card"]]
        elif kind == "dual_ready":
            if self.state.get("gpu_fault"):
                return ("Both screens ready. Move a window on either dock screen until Vino stops. "
                        "The simulated failure is intentional. Wait for DisplayLink recovery.")
            if self.suspend_resume:
                return ("Both screens ready. Choose Sleep in KDE now. Wake the laptop after about 10 seconds. "
                        "Wait for both lock screens, then unlock normally.")
            if self.repeat_lock:
                # The first prompt may appear while the terminal is moving
                # between screens. Remind once, only before the manual lock.
                self.lock_reminder = time.monotonic() + 8
                return ("\nBoth screens ready. STEP 1 of 2. Lock KDE now using your usual shortcut. "
                        f"When both lock screens appear, wait {IDLE_LOCK_WAIT_S} seconds, then unlock in KDE.")
            if self.lock_cycle:
                return ("Both screens ready. Lock KDE now. Wait for the lock screen on both monitors, "
                        "then unlock normally after about 10 seconds. Vino should keep driving both screens.")
            if self.lock_check:
                return ("Both screens ready. Lock KDE now using your normal shortcut. "
                        "Vino will stop and both monitors may go dark for a few seconds. "
                        "Wait about 15 seconds for DisplayLink to show the lock screen, then unlock normally.")
            return "Both screens ready. Trial timer started."
        elif kind == "wake_layout_verified":
            return "Both displays repainted and the original layout is verified. You can use the desktop again."
        elif kind == "session_end":
            if event.get("reason") == "lock":
                return "Lock detected. Vino is stopping and handing both monitors back to DisplayLink."
            return "Desktop session changed. Ending the trial."
        elif kind == "phase":
            phase = event.get("phase")
            if self.suspend_resume:
                if phase == "resuming":
                    self.resuming = True
                if self.resuming and phase == "lock_displayed":
                    return "Vino refreshed both lock screens after resume."
                return {"suspend_ready": "Both monitors blanked and the dock released for sleep.",
                        "resuming": "Checking the resumed session, dock and monitors.",
                        "unlock_displayed": "Both desktops refreshed. Let the trial timer finish.",
                        "stopping": "Returning both monitors to DisplayLink now."}.get(phase)
            if phase == "reconnected":
                return "Both displays are sending frames again. Checking the original layout."
            if self.repeat_lock and phase == "unlock_displayed":
                if len(self.layout_checks) == 2:
                    return "Both desktops refreshed after the second unlock. Wait for automatic restoration."
                if self.repeat_lock == "idle":
                    minutes = self.state["idle_timeout_s"] // 60
                    delay = "one minute" if minutes == 1 else f"{minutes} minutes"
                    return (f"\nSTEP 2 of 2. Leave the keyboard and mouse untouched for {delay}. "
                            f"After both lock screens appear, wait another {IDLE_LOCK_WAIT_S} seconds. "
                            "Then move the mouse and unlock in KDE if prompted.")
                return ("STEP 2 of 2. Lock KDE again. When both lock screens appear, "
                        f"wait {IDLE_LOCK_WAIT_S} seconds, then unlock in KDE.")
            if self.lock_cycle:
                return {"lock_hidden": "Lock detected. Hiding both pictures while KDE locks.",
                        "lock_glyph": "Sent 密 to both monitors while KDE locks.",
                        "lock_displayed": "Both monitors received fresh lock frames under Vino.",
                        "unlock_displayed": "Vino refreshed both desktops. Keep using them until the timer ends.",
                        "stopping": "Returning both monitors to DisplayLink now."}.get(phase)
        elif kind == "output":
            label = {"removed": "disconnected", "reconnected": "detected again",
                     "repainted": "received a fresh picture", "blanked": "blanked",
                     "wake-repainted": "repainted after wake",
                     "identity-changed": "identity changed"}.get(event["state"])
            if label:
                return f"{self.names[event['head']]} {label}"

    def poll(self):
        try:
            with self.path.open("rb") as stream:
                stream.seek(self.position)
                for line in stream:
                    if not line.endswith(b"\n"):
                        break
                    self.position += len(line)
                    if not any(tag in line for tag in (b'"dual_ready"', b'"wake_layout_verified"', b'"monitor"',
                                                        b'"output"', b'"session_end"', b'"phase"',
                                                        b'"outputs_blanked"', b'"exit"')):
                        continue
                    event = json.loads(line)
                    if (self.lock_cycle or self.resuming) and event.get("phase") in ("lock_displayed", "unlock_displayed"):
                        self.sample_layout(event["phase"])
                    message = self.message(event)
                    if message:
                        print(message, flush=True)
            if self.lock_reminder is not None and time.monotonic() >= self.lock_reminder:
                self.lock_reminder = None
                if not (self.path.parent / "recovery.json").exists():
                    print("Both screens ready. STEP 1 of 2. Waiting for your first manual KDE lock. "
                          f"Wait {IDLE_LOCK_WAIT_S} seconds after both lock screens appear, then unlock.", flush=True)
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            return


def wait_for_recovery(directory, maximum, thermals=None, progress=None):
    deadline = time.monotonic() + maximum
    while time.monotonic() < deadline:
        if progress:
            progress.poll()
        path = directory / "recovery.json"
        if path.is_file():
            return json.loads(path.read_text())
        if thermals:
            thermals.sample()
        time.sleep(0.2)
    raise RuntimeError(f"recovery did not finish; inspect {directory} and journalctl -u vino-trial-{directory.name}")


def worker_arguments(args, directory=None):
    result = [str(args.binary), "--dock", args.dock, "--head", str(args.head), "--card", str(args.card),
              "--encoder", args.encoder, "--source", args.source,
              "--duration", str(args.duration), "--fps", str(args.fps), "--cursor", args.cursor]
    if getattr(args, "dual", False):
        result += ["--second-card", str(args.second_card)]
        if getattr(args, "gpu_fault", None):
            result += ["--gpu-fault", args.gpu_fault]
    if args.device is not None:
        result += ["--device", str(args.device)]
    # Copied is also the historical worker default, so --binary can still select an older
    # known-good worker during recovery/comparison without requiring it to know the new flag.
    if getattr(args, "capture", "copied") != "copied":
        result += ["--capture", args.capture]
    if getattr(args, "comparison", "cpu") != "cpu":
        result += ["--comparison", args.comparison]
    if directory:
        result[0] = str(directory / "worker")
        result += ["--log", str(directory / "events.jsonl")]
    if args.validation:
        result.append("--validation")
    return result


def validate_capture(args):
    if getattr(args, "capture", "copied") == "shared":
        if (getattr(args, "action", None) not in ("run", "preflight")
                or getattr(args, "comparison", None) != "gpu" or not args.validation):
            raise ValueError("shared capture requires run or preflight with --comparison gpu --validation")
        if args.duration is None or not 1 <= args.duration <= 120:
            raise ValueError("shared capture requires a duration of 1 to 120 seconds")
        if (any(getattr(args, flag, False) for flag in (
                "gpu_fault", "sleep_wake", "suspend_resume", "dock_cycle", "lock_check", "lock_cycle",
                "repeat_lock", "one_minute_lock", "lock_glyph", "trace_motion", "profile_cpu", "no_compositor"))
                or getattr(args, "evdi_copy_rows", None) is not None):
            raise ValueError("shared capture needs a separate trial with normal compositing, "
                             "without tracing, profiling or --evdi-copy-rows")
    if getattr(args, "gpu_fault", None):
        if (not args.dual or args.action not in ("run", "preflight") or args.comparison != "gpu"
                or not args.validation or args.duration != 30):
            raise ValueError("--gpu-fault requires run or preflight with --dual --comparison gpu --validation (30s)")
        if (any(getattr(args, key, False) for key in ("lock_check", "lock_cycle", "repeat_lock", "sleep_wake",
                                                    "dock_cycle", "suspend_resume", "trace_motion", "profile_cpu"))
                or getattr(args, "evdi_copy_rows", None) is not None):
            raise ValueError("--gpu-fault needs a separate trial without EVDI changes, tracing or profiling")
    if getattr(args, "one_minute_lock", False):
        if getattr(args, "repeat_lock", None) != "idle":
            raise ValueError("--one-minute-lock requires --repeat-lock idle")
        if args.duration is not None and not 120 <= args.duration <= 150:
            raise ValueError("--one-minute-lock needs a trial limit of 120 to 150 seconds")
    if getattr(args, "repeat_lock", None):
        if (not getattr(args, "dual", False) or args.action not in ("run", "preflight")
                or not getattr(args, "lock_cycle", False)):
            raise ValueError("--repeat-lock requires a dual run or preflight")
        if any(getattr(args, k, False) for k in ("lock_check", "sleep_wake", "suspend_resume", "dock_cycle",
                                                "trace_motion", "profile_cpu")):
            raise ValueError("--repeat-lock needs a separate lock trial without tracing or profiling")
        if args.duration is not None and args.duration < 60:
            raise ValueError("--repeat-lock needs at least 60 seconds")
    if getattr(args, "dock_cycle", False):
        if not getattr(args, "dual", False) or args.action not in ("run", "preflight"):
            raise ValueError("--dock-cycle requires a dual run or preflight")
        if (any(getattr(args, flag, False) for flag in ("lock_check", "lock_cycle", "sleep_wake",
                                                       "suspend_resume", "trace_motion", "profile_cpu"))
                or getattr(args, "evdi_copy_rows", None) is not None):
            raise ValueError("--dock-cycle needs a separate trial with stock EVDI and no tracing or profiling")
        if args.duration not in (None, 120):
            raise ValueError("--dock-cycle uses a fixed 120 second limit")
    if getattr(args, "suspend_resume", False):
        if not getattr(args, "dual", False) or args.action not in ("run", "preflight"):
            raise ValueError("--suspend-resume requires a dual run or preflight")
        if any(getattr(args, flag, False) for flag in ("lock_check", "lock_cycle", "sleep_wake", "trace_motion")):
            raise ValueError("--suspend-resume needs a separate trial without lock or display power checks or tracing")
        if args.duration is not None and args.duration < 30:
            raise ValueError("--suspend-resume needs at least 30 awake seconds")
    if getattr(args, "lock_glyph", False) and not getattr(args, "lock_cycle", False):
        raise ValueError("--lock-glyph requires --dual --lock-cycle")
    if getattr(args, "lock_cycle", False):
        if not getattr(args, "dual", False) or args.action not in ("run", "preflight"):
            raise ValueError("--lock-cycle requires a dual run or preflight")
        if any(getattr(args, flag, False) for flag in ("lock_check", "sleep_wake", "trace_motion")):
            raise ValueError("--lock-cycle cannot run with --lock-check, --sleep-wake or --trace-motion")
        if args.duration is not None and args.duration < 30:
            raise ValueError("--lock-cycle needs at least 30 seconds")
    if getattr(args, "lock_check", False):
        if not getattr(args, "dual", False) or args.action not in ("run", "preflight"):
            raise ValueError("--lock-check requires a dual run or preflight")
        if getattr(args, "sleep_wake", False) or getattr(args, "trace_motion", False):
            raise ValueError("--lock-check cannot run with --sleep-wake or --trace-motion")
    if getattr(args, "sleep_wake", False):
        if not getattr(args, "dual", False) or args.action not in ("run", "preflight"):
            raise ValueError("--sleep-wake requires a dual run or preflight")
        if args.duration is not None and args.duration < 30:
            raise ValueError("--sleep-wake needs at least 30 seconds")
    if getattr(args, "dual", False) and (args.capture not in ("direct", "shared") or args.no_compositor):
        raise ValueError("--dual requires direct or shared capture and normal compositing")
    if getattr(args, "capture", "copied") in ("direct", "shared") and (
            args.encoder != "gpu" or args.source != "desktop" or args.cursor != "client"
            or args.head != 0):
        raise ValueError("native capture requires --encoder gpu --source desktop --cursor client --head 0")
    if getattr(args, "comparison", "cpu") == "gpu" and getattr(args, "capture", "copied") == "copied":
        raise ValueError("GPU comparison requires --capture direct or shared")


def cpu_profile_command(worker, output):
    # Inherit into the worker's threads. CPU-clock samples CPU execution, including
    # kernel work charged to the capture thread, rather than time waiting for USB.
    # DWARF unwinding works with the existing optimized binary's .eh_frame tables.
    return ["/usr/bin/perf", "record", "--event", "cpu-clock", "--freq", str(PROFILE_HZ),
            "--call-graph", "dwarf,8192", "--clockid", "mono", "--timestamp", "--sample-cpu",
            "--no-buildid-cache", "--output", str(output), "--", *map(str, worker)]


def prepare_cpu_profile(directory):
    # This must succeed before systemd runs prepare() or changes either display driver.
    # Keep symbols from this boot: unprivileged offline analysis cannot read their
    # addresses from /proc/kallsyms after the root-owned recording has finished.
    symbols = Path("/proc/kallsyms").read_text()
    if not any(line.split()[0].strip("0") for line in symbols.splitlines() if line.split()):
        raise RuntimeError("kernel symbol addresses are unavailable; CPU profile not started")
    symbol_file = directory / "profile-kallsyms"
    symbol_file.touch(mode=0o600, exist_ok=False)
    symbol_file.write_text(symbols)
    probe = directory / "profile-check.data"
    workload = ["/usr/bin/python3", "-c",
                "import time\nend = time.monotonic() + 0.35\nwhile time.monotonic() < end: pass"]
    result = command(cpu_profile_command(workload, probe), timeout=12)
    report = command(["/usr/bin/perf", "script", "--input", probe,
                      "--kallsyms", symbol_file, "--fields", "comm,pid,tid,time,event,ip,sym,dso"], timeout=12)
    if not report.stdout.strip():
        raise RuntimeError("CPU profiler recorded no preflight samples; displays were not changed")
    (directory / "profile-check.txt").write_text(result.stderr + report.stdout + report.stderr)
    save(directory / "profile.json", {
        "event": "cpu-clock", "frequency_hz": PROFILE_HZ, "call_graph": "dwarf,8192",
        "clock": "CLOCK_MONOTONIC", "scope": "worker and inherited threads/children; user and kernel CPU",
        "perf_version": command(["/usr/bin/perf", "--version"]).stdout.strip(),
        "kernel": os.uname().release,
        "worker_sha256": hashlib.sha256((directory / "worker").read_bytes()).hexdigest(),
        "record_command": cpu_profile_command([], directory / "profile.data")[:-1],
        "preflight_passed": True,
        "note": "Sampling adds overhead; this run diagnoses CPU costs, not an unprofiled CPU/power comparison",
    })


def repair_sleep_pipes(state):
    """Restart only the official driver, with independent layout recovery."""
    if sleep_pipe(PM_IN) and sleep_pipe(PM_OUT):
        print("Both DisplayLink sleep pipes are already present. No changes made.")
        return
    if not SLEEP_HOOK.exists() or not sleep_pipe(PM_OUT):
        raise RuntimeError("unrecognised DisplayLink sleep setup, leaving the driver running")
    state.update(sleep_pipes=True, repair_message=sleep_message())
    directory = Path(tempfile.mkdtemp(prefix="vino-repair-", dir="/var/tmp"))
    directory.chmod(0o755)
    stage_helper(directory)
    shutil.copyfile(HERE / "trial-session.py", directory / "trial-session.py")
    (directory / "trial-session.py").chmod(0o644)
    save_snapshot(directory, state)
    print(f"Repair logs: {directory}", flush=True)
    print("Restarting DisplayLink. Both external screens may briefly go dark.", flush=True)
    helper = directory / "helper.py"
    # The service owns the entire stop and recovery sequence. Closing the
    # terminal cannot strand the user with the official driver masked.
    command(["systemd-run", "--quiet", "--no-block", "--collect", "--unit", f"vino-trial-{directory.name}",
             "--property", "Type=oneshot", "--property", "TimeoutStartSec=30s",
             "--property", "TimeoutStopSec=5s", "--property", "Restart=no",
             "--property", f"ExecStopPost=/usr/bin/python3 {helper} recover-start {directory}",
             "--", "/usr/bin/python3", helper, "prepare", directory])
    outcome = wait_for_recovery(directory, 85)
    require_recovery(outcome, directory)
    if outcome["service_result"] != "success" or outcome.get("sleep_pipes") != "restored":
        raise RuntimeError(trial_error(directory) or "DisplayLink sleep pipe repair was not verified")
    print("DisplayLink is active. Both sleep pipes and the original layout are verified.")


def launch(args):
    validate_capture(args)
    if os.geteuid() != 0:
        raise RuntimeError("run requires sudo with DISPLAY and XAUTHORITY preserved; preflight and self-test do not")
    # Some shell hooks have run a second, silent copy of a pasted trial.
    # Require a visible prompt channel before changing KDE or the displays.
    if (getattr(args, "lock_cycle", False) or getattr(args, "gpu_fault", None)) and not sys.stdout.isatty():
        raise RuntimeError("This trial needs a terminal for its prompts. No settings or displays changed.")
    lock = open("/run/lock/vino-live-trial.lock", "w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if Path("/run/vino-daily/current.json").exists():
        raise RuntimeError("daily Vino handback still pending")
    # A launcher killed earlier may have released the lock while its unit is still recovering.
    if command(["systemctl", "list-units", "--all", "--no-legend", "vino-trial-*", "vino-recover-*", "vino-module-*"]).stdout.strip():
        raise RuntimeError("an earlier trial unit still exists; wait for its recovery")
    state = snapshot(args)
    if args.action == "repair-sleep":
        return repair_sleep_pipes(state)
    state["profile_cpu"] = args.profile_cpu
    pointer = prepare_lock_pointer(state)
    glyph = lock_glyph_mask(state) if state.get("lock_glyph") else None
    # /run is noexec on this laptop. Keep the root-owned executable snapshot on /var/tmp.
    if os.statvfs("/var/tmp").f_flag & os.ST_NOEXEC:
        raise RuntimeError("/var/tmp is noexec; no driver changes were made")
    directory = Path(tempfile.mkdtemp(prefix="vino-live-", dir="/var/tmp"))
    os.chmod(directory, 0o755)
    stage_helper(directory)
    shutil.copyfile(args.binary, directory / "worker")
    if glyph is not None:
        (directory / "lock-glyph.gray").write_bytes(glyph)
    if state.get("dual"):
        shutil.copyfile(HERE / "trial-session.py", directory / "trial-session.py")
        (directory / "trial-session.py").chmod(0o644)
    if state.get("dock_cycle"):
        shutil.copyfile(HERE / "dock-cycle.py", directory / "dock-cycle.py")
        (directory / "dock-cycle.py").chmod(0o700)
    if args.trace_motion:
        shutil.copyfile(Path(__file__).with_name("trace-desktop.py"), directory / "trace-desktop.py")
        os.chmod(directory / "trace-desktop.py", 0o644)
    os.chmod(directory / "helper.py", 0o700)
    os.chmod(directory / "worker", 0o700)
    print(f"Trial logs: {directory}", flush=True)
    # Exercise the actual staged executable before arming any device changes.
    args.device = check_worker(state, worker_arguments(args, directory))
    worker = worker_arguments(args, directory)
    if state["gpu_uuid"]:
        state["gpu_check_args"] = worker
    save_snapshot(directory, state, lock_pointer=pointer)
    if state.get("dock_cycle"):
        worker = ["/usr/bin/python3", directory / "dock-cycle.py"]
        print("Keep this terminal on the laptop and leave the lid open. Use non-sensitive content. "
              "Wait for each prompt. The dock carries power, USB, network and audio. "
              "Locking, suspending or pressing Ctrl+C ends the trial.", flush=True)
    if args.profile_cpu:
        prepare_cpu_profile(directory)
        worker = cpu_profile_command(worker, directory / "profile.data")
        print(f"CPU profiling ready: use the Dell for {args.duration} seconds after its desktop appears; "
              "the original layout will then be restored", flush=True)
    if state.get("gpu_fault"):
        print(f"Simulating {state['gpu_fault']} on the first matching GPU operation after 3s. "
              "Keep this terminal on the laptop, stay unlocked and use non-sensitive content. "
              "Both external screens may go dark briefly. Wait for 'Both screens ready'. "
              "Automatic handback after the fault or a 30s trial limit. Ctrl+C requests recovery.", flush=True)
    elif state.get("suspend_resume"):
        print("Use non-sensitive content. Wait for 'Both screens ready' before choosing Sleep in KDE. "
              f"Keep the lid open and dock connected. The {args.duration}s timer pauses during laptop sleep. "
              "Expect both monitors to go dark. After waking, wait for both lock screens and allow "
              "about 10 seconds before unlocking. Ctrl+C requests recovery.", flush=True)
    elif state.get("repeat_lock"):
        if "original_idle_policy" in state and state["original_idle_policy"]["timeout_s"] != 60:
            normal = state["original_idle_policy"]["timeout_s"] // 60
            print(f"KDE will use a one-minute lock timeout for this trial. "
                  f"Recovery will restore the original {normal}-minute timeout.", flush=True)
        print("Starting Vino. The screens may flicker. Keep this terminal on the laptop and the lid open. "
              "Use non-sensitive content. Wait for STEP 1 before locking.\n"
              f"Vino starts recovery five seconds after the second desktop refresh or at {args.duration}s. "
              "Press Ctrl+C once to cancel and restore the desktop.", flush=True)
    elif state.get("lock_cycle"):
        print("Use non-sensitive content. Wait for 'Both screens ready' before locking. "
              f"The {args.duration}s timer keeps running through lock and unlock. Expect a brief dark picture "
              "at lock. The usual driver switches can interrupt the signal at startup and shutdown. "
              "Ctrl+C requests recovery.", flush=True)
    elif state.get("lock_check"):
        print(f"Use non-sensitive content. Wait for 'Both screens ready', then lock KDE within {args.duration}s. "
              "Locking ends the trial. KDE may temporarily move windows to the laptop as the monitors "
              "disconnect and reconnect. Unlock within 90 seconds of recovery.", flush=True)
    elif args.dual and not state.get("dock_cycle"):
        print(f"Both external screens may briefly go blank. The {args.duration}s trial starts when "
              "both are ready. Locking, suspending or pressing Ctrl+C ends the trial.", flush=True)
    if state.get("sleep_wake"):
        print("Leave the mouse and keyboard alone. About six seconds after readiness all screens, including "
              "the laptop panel, will sleep for eight seconds and then wake automatically.", flush=True)
    # Optional host readings stay outside the supervised unit. They never gate recovery.
    thermals = None
    try:
        thermals = TrialThermals()
        thermals.sample()
    except (OSError, ImportError, ValueError) as error:
        print(f"Temperature and fan readings unavailable ({error})", file=sys.stderr)
        thermals = None
    progress = TrialProgress(directory, state) if args.dual else None
    with observe_lock(state, directory) as receive:
        supervise_trial(args, directory, state, worker, thermals, progress, receive)


def supervise_trial(args, directory, state, worker, thermals, progress, receive):
    temporary_policy = "original_idle_policy" in state
    interrupted = False
    command(unit_command(directory, worker, args.duration + 2,
                         startup=45 if state.get("dock_cycle") or temporary_policy else 30,
                         notify_access="main" if state.get("dock_cycle") or state.get("gpu_fault") else "all",
                         watchdog=12 if state.get("suspend_resume") or state.get("dock_cycle") else 5,
                         stop_timeout=5 if args.profile_cpu or state.get("dock_cycle") else 2))
    try:
        margin = 110 if temporary_policy else (100 if state.get("dock_cycle") else 80)
        outcome = wait_for_recovery(directory, args.duration + margin,
                                    thermals, progress)
    except KeyboardInterrupt:
        interrupted = True
        command(["systemctl", "stop", "--no-block", f"vino-trial-{directory.name}"])
        outcome = wait_for_recovery(directory, 65 if temporary_policy else 50, thermals)
    if state.get("gpu_fault") and outcome["restored"]:
        print("Desktop restored. Checking the worker exit and DisplayLink service.", flush=True)
    elif state.get("repeat_lock") and outcome["restored"]:
        print("Desktop restored. DisplayLink is active.", flush=True)
        if "idle_timeout_restored_s" in outcome:
            print(f"KDE lock timeout restored to {outcome['idle_timeout_restored_s'] // 60} minutes.", flush=True)
    else:
        print(json.dumps(outcome, indent=2))
    if thermals:
        thermals.sample(force=True)
        data = thermals.result()
        try:
            path = directory / "thermals.json"
            save(path, data)
            os.chown(path, state["uid"], state["gid"])
        except OSError as error:
            print(f"Unable to save thermal readings ({error})", file=sys.stderr)
        if not state.get("repeat_lock") and not state.get("gpu_fault"):
            for label, reading in data["ranges"].items():
                unit = "RPM" if reading["unit"] == "fan_rpm" else "°C"
                print(f"{label} (including recovery) ranged from {reading['min']:g} to {reading['max']:g} {unit}")
    if state.get("gpu_fault"):
        return check_gpu_fault(directory, state, outcome, interrupted=interrupted)
    if state.get("dock_cycle"):
        return check_dock_cycle(directory, state, outcome)
    if state.get("repeat_lock"):
        return check_repeat_lock(directory, state, outcome, receive, progress.layout_checks)
    require_recovery(outcome, directory)
    report = {}
    if state.get("sleep_wake"):
        result = directory / "sleep-wake.json"
        if result.exists():
            report = json.loads(result.read_text())
    if outcome["service_result"] != "success":
        detail = report.get("error") or trial_error(directory)
        reason = f": {detail}" if detail else ""
        raise RuntimeError(f"trial stopped with {outcome['service_result']}{reason}; DisplayLink restoration completed")
    if state.get("shared_capture"):
        if interrupted:
            raise RuntimeError("Shared capture trial interrupted. DisplayLink restoration completed.")
        with (directory / "events.jsonl").open() as stream:
            heads = shared_capture_evidence(map(json.loads, stream), state["dual"])
        for i, (copies, comparisons) in enumerate(heads):
            print(f"Head {i} verified {copies} GPU copies and {comparisons} GPU comparisons "
                  "with zero pixel uploads or CPU repairs.")
    if state.get("lock_check"):
        check_lock(directory, state, outcome, receive)
    if state.get("lock_cycle") or state.get("suspend_resume"):
        check_lock_cycle(directory, state, outcome, receive, progress.layout_checks)
    if state.get("sleep_wake"):
        if not report.get("verified"):
            detail = report.get("error") or "sleep and wake check incomplete"
            raise RuntimeError(f"{detail}. DisplayLink restoration completed")
        for i, head in enumerate(report["heads"]):
            name = progress.names.get(i, f"Head {i}")
            print(f"{name} after wake request: first full frame sent in {head['first_capture_ms']:.0f} ms, "
                  f"all three buffers in {head['repaint_ms']:.0f} ms, identity confirmed in {head['identity_ms']:.0f} ms")
        print("Sleep and wake checks passed on both outputs. DisplayLink restoration completed.")


def shared_capture_evidence(events, dual):
    """Verify a full GPU copy into native storage on each selected display."""
    count = 2 if dual else 1
    totals = {}
    final = None
    seen = set()
    compared = [0] * count
    for event in events:
        if event["event"] == "gpu_totals":
            head = event.get("head", None if dual else 0)
            if head not in range(count) or head in totals:
                raise RuntimeError("unexpected or duplicate shared GPU totals")
            totals[head] = event
        elif event["event"] == "exit":
            if final is not None or event.get("ok") is not True:
                raise RuntimeError("expected one successful shared capture exit")
            final = event
        elif event["event"] == "output" and event["state"] == "blanked":
            seen.discard(event["head"])
        elif event["event"] == "frame" and event["captured"]:
            # Cursor-only updates can reuse the same buffer. Each subsequent new
            # background needs comparison until a power cycle drops the baseline.
            head = event["head"]
            if head not in range(count):
                raise RuntimeError("unexpected shared capture output")
            if head in seen:
                compared[head] += 1
            seen.add(head)
    if final is None or len(totals) != count:
        raise RuntimeError("missing shared capture exit or GPU totals")
    outputs = final.get("outputs") if dual else [final]
    if not outputs or len(outputs) != count or (dual and [o.get("head") for o in outputs] != [0, 1]):
        raise RuntimeError("missing shared capture counters for the selected outputs")
    verified = []
    for head, output in enumerate(outputs):
        gpu = totals[head]
        stages = gpu.get("stages", {})
        copies = output.get("shared_capture_copies", 0)
        if (not 0 < output.get("captures", 0) <= copies or not 0 < output.get("shared_capture_imports", 0) <= copies
                or output.get("shared_capture_bytes") != copies * 1920 * 1080 * 4 or output.get("repair_bytes") != 0):
            raise RuntimeError(f"head {head} did not verify full GPU capture without CPU repairs")
        # The first image needs no comparison. A static output can stay on that image.
        comparisons = stages.get("compare_dispatches", -1)
        if (gpu.get("validation_errors") != 0 or stages.get("pixel_upload_bytes") != 0
                or output.get("frames_submitted", 0) <= 0 or stages.get("direct_dispatches", 0) <= 0
                or stages["direct_dispatches"] != gpu.get("dispatches")
                or comparisons < max(compared[head], output.get("unchanged_captures", 0))):
            raise RuntimeError(f"head {head} did not verify native GPU encoding and comparison")
        verified.append((copies, comparisons))
    return verified


def mock_worker(case):
    if case == "early-exit":
        sys.exit(7)
    if case == "startup-hang":
        time.sleep(20)
    notify("READY=1\nWATCHDOG=1")
    if case == "normal":
        time.sleep(0.3)
    elif case == "crash":
        os.kill(os.getpid(), signal.SIGKILL)
    elif case == "hang":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        time.sleep(20)
    elif case == "runtime-limit":
        while True:
            notify("WATCHDOG=1")
            time.sleep(0.2)
    elif case == "interrupt":
        os.kill(os.getpid(), signal.SIGINT)


def gpu_fault_evidence(case, private, events, marker, outcome):
    stage = "compare" if case.startswith("compare-") else "encode"
    clean = case.endswith("-error")
    expected = (("exit-code", "exited", "1") if clean else
                ("signal" if case == "crash" else "watchdog", "killed", "KILL"))
    actual = (outcome["service_result"], outcome.get("exit_code"), outcome.get("exit_status"))
    if case not in GPU_FAULTS or actual != expected:
        raise RuntimeError(f"unexpected worker termination {actual}, expected {expected}")
    if (marker["fault"] != case or marker["stage"] != stage or marker["head"] not in (0, 1)):
        raise RuntimeError("wrong GPU fault, stage or output")
    ready = [e for e in events if e["event"] == "dual_ready"]
    if len(ready) != 1 or any(e["event"] == "session_end" for e in events):
        raise RuntimeError("expected one uninterrupted dual session")
    injected = marker["monotonic_ns"]
    stopped = int(outcome["post_stop_ns"])
    recovered = outcome["recovery_ns"]
    delay = 0 if private else 3_000_000_000
    if not (0 < ready[0]["monotonic_ns"] <= injected - delay and injected <= stopped
            <= outcome["recovery_started_ns"] <= recovered):
        raise RuntimeError("fault, worker exit and recovery are out of order")
    if stopped - injected > 10_000_000_000 or recovered - stopped > 45_000_000_000:
        raise RuntimeError("GPU fault exceeded the stop or recovery deadline")
    if private:
        if marker["head"] != int(stage == "encode"):
            raise RuntimeError("wrong private GPU pool for the requested operation")
        if ready[0].get("validation_errors") != 0:
            raise RuntimeError("private GPU warmup failed validation")
    else:
        if (outcome.get("release_verified") is not True
                or not outcome["recovery_started_ns"] <= outcome["official_active_ns"] <= recovered):
            raise RuntimeError("missing USB/EVDI release or DisplayLink activation evidence")
        frames = [e for e in events if e["event"] == "frame" and (e["bytes"] or e["presentations"])]
        if {e["head"] for e in frames if e["bytes"] > 0 and e["presentations"] > 0
                and e["monotonic_ns"] <= ready[0]["monotonic_ns"]} != {0, 1}:
            raise RuntimeError("both monitors must have received frames before readiness")
        if any(e["monotonic_ns"] >= injected for e in frames):
            raise RuntimeError("frame submitted after GPU fault")
    exits = [e for e in events if e["event"] == "exit"]
    if clean:
        if (len(exits) != 1 or exits[0]["ok"] is not False
                or f"injected GPU failure at {stage}" not in str(exits[0]["error"])
                or not injected <= exits[0]["monotonic_ns"] <= stopped):
            raise RuntimeError("worker did not report the injected GPU error")
        if private:
            if exits[0].get("validation_errors") != 0:
                raise RuntimeError("private GPU validation failed")
        else:
            blanks = [e for e in events if e["event"] == "outputs_blanked"]
            if (len(blanks) != 1 or blanks[0]["active_before_stop"] != [True, True]
                    or not injected <= blanks[0]["monotonic_ns"] <= exits[0]["monotonic_ns"]):
                raise RuntimeError("missing controlled blanking of both outputs after the fault")
            totals = [e for e in events if e["event"] == "gpu_totals"]
            if (len(totals) != 2 or {e["head"] for e in totals} != {0, 1}
                    or any(e["validation_errors"] != 0 for e in totals)):
                raise RuntimeError("missing clean GPU validation totals for both heads")
    elif exits:
        raise RuntimeError("worker exited normally during an abrupt failure test")
    return dict(stage=stage, head=marker["head"], fault_ns=injected,
                time_to_stop_s=round((stopped - injected) / 1e9, 3),
                time_to_restoration_s=round((recovered - injected) / 1e9, 3))


def check_gpu_fault(directory, state, outcome, *, interrupted=False):
    private = bool(state.get("mock"))
    case = state["gpu_fault"]
    report = dict(fault=case, scope="private" if private else "live", verified=False,
                  service_result=outcome["service_result"], restored=outcome["restored"])
    try:
        require_recovery(outcome, directory)
        if interrupted or outcome.get("lock_wait") is not None:
            raise RuntimeError("GPU fault trial interrupted during takeover or recovery")
        marker_path = directory / "gpu-fault-marker.json"
        if not marker_path.is_file():
            reason = trial_error(directory) or "no matching GPU operation after readiness"
            raise RuntimeError(f"{case} was never injected. {reason}")
        marker = json.loads(marker_path.read_text())
        with (directory / "events.jsonl").open("rb") as stream:
            # A killed worker can leave an unfinished final buffered record.
            events = [json.loads(line) for line in stream if line.endswith(b"\n") or case.endswith("-error")]
        report.update(gpu_fault_evidence(case, private, events, marker, outcome))
        if private:
            # Exercise the same completed-recovery guard as a repeat request.
            with (directory / "recovery.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
            recover(directory)
            after = json.loads((directory / "state.json").read_text())
            if (after["owner"] != "stock" or after["takeover"] or after["handoffs"] != 1
                    or outcome.get("handoffs") != 1):
                raise RuntimeError("expected one simulated handback")
        else:
            # Observe beyond this service's five-second restart interval. Only
            # the launcher waits here, after independent restoration finished.
            elapsed = (time.monotonic_ns() - outcome["official_active_ns"]) / 1e9
            if elapsed < 0:
                raise RuntimeError("DisplayLink activation timestamp is in the future")
            time.sleep(max(0, 5.5 - elapsed))
            verify_handback(directory, state, outcome, int(outcome["post_stop_ns"]))
            if properties(["systemctl", "show", SERVICE], ("NRestarts",)).get("NRestarts") != "0":
                raise RuntimeError("DisplayLink restarted during recovery")
            report["official_invocation"] = outcome["official_invocation"]
            report["time_to_official_s"] = round((outcome["official_active_ns"] - report["fault_ns"]) / 1e9, 3)
        report["verified"] = True
    except Exception as error:
        report["error"] = str(error)
        raise
    finally:
        path = directory / "gpu-fault.json"
        save(path, report)
        if not private:
            os.chown(path, state["uid"], state["gid"])
    print(f"{case} passed. Worker stopped within {report['time_to_stop_s']:.3f}s. "
          f"{'Simulated dock' if private else 'DisplayLink and original layout'} restored "
          f"in {report['time_to_restoration_s']:.3f}s from injection.", flush=True)
    return report


def gpu_self_test(binary):
    if os.geteuid() == 0:
        raise RuntimeError("run gpu-self-test as your desktop user without sudo")
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise RuntimeError("build the release vino-gpu-live worker first")
    for case in GPU_FAULTS:
        directory = Path(tempfile.mkdtemp(prefix="vino-test-gpu-"))
        stage_helper(directory)
        state = dict(mock=True, takeover=False, gpu_fault=case, owner="stock", handoffs=0)
        save(directory / "state.json", state)
        print(f"Private buffers, simulated dock, {case} logs in {directory}", flush=True)
        worker = [binary.resolve(), "--private-gpu-fault", case, "--dock", "private",
                  "--card", "0", "--second-card", "1", "--capture", "direct", "--cursor", "client",
                  "--comparison", "gpu", "--validation"]
        command(unit_command(directory, worker, 20, user=True, startup=12, notify_access="main"))
        outcome = wait_for_recovery(directory, 40)
        check_gpu_fault(directory, state, outcome)
    print("All five private GPU cases passed. No dock or EVDI takeover was attempted.")


def self_test():
    report = []
    for case in ("normal", "early-exit", "startup-hang", "crash", "hang", "runtime-limit", "interrupt"):
        directory = Path(tempfile.mkdtemp(prefix="vino-test-"))
        stage_helper(directory)
        save(directory / "state.json", {"mock": True, "takeover": False,
                                       "recovery_delay": 3 if case in ("hang", "early-exit", "startup-hang") else 0})
        worker = [sys.executable, directory / "helper.py", "mock-worker", case]
        started = time.monotonic()
        command(unit_command(directory, worker, 3, user=True, startup=2, watchdog=1))
        outcome = wait_for_recovery(directory, 15)
        elapsed = time.monotonic() - started
        assert outcome["restored"], outcome
        assert (outcome["service_result"] == "success") == (case in ("normal", "interrupt")), outcome
        report.append(dict(case=case, elapsed_s=round(elapsed, 2), **outcome))
        print(json.dumps(report[-1]), flush=True)
    print("All supervision cases restored their simulated driver state; no display devices were opened")


def main():
    if len(sys.argv) > 1 and sys.argv[1] in ("prepare", "recover", "recover-start", "layout", "verify-dual",
                                           "trace-start", "watch-session", "sleep-wake", "check-resume", "mock-worker"):
        action = sys.argv[1]
        if action == "mock-worker":
            mock_worker(sys.argv[2])
        elif action == "prepare":
            directory = Path(sys.argv[2])
            try:
                prepare(directory)
            except Exception as error:
                try:
                    save(directory / "prepare-error.json", dict(error=str(error)[:2048]))
                except OSError:
                    pass
                raise
        else:
            {"recover": recover, "recover-start": start_recovery,
             "layout": configure_layout, "verify-dual": verify_dual_layout,
             "watch-session": watch_session, "sleep-wake": sleep_wake,
             "check-resume": check_resume,
             "trace-start": start_diagnostics}[action](Path(sys.argv[2]))
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("preflight", "run", "self-test", "gpu-self-test", "repair-sleep"))
    parser.add_argument("--gpu-fault", choices=GPU_FAULTS,
                        help="simulate one worker failure after dual readiness, then verify automatic handback")
    parser.add_argument("--binary", type=Path, default=ROOT / "revdi/target/release/vino-gpu-live")
    parser.add_argument("--dock", help="physical Ella port, auto-detected by default")
    parser.add_argument("--head", type=int, choices=(0, 1), default=0)
    parser.add_argument("--dual", action="store_true",
                        help="drive both active 1080p60 dock screens in the saved layout for 60s by default")
    parser.add_argument("--sleep-wake", action="store_true",
                        help="with --dual, sleep all X11 displays for eight seconds and check both repaints")
    parser.add_argument("--suspend-resume", action="store_true",
                        help="with --dual, verify one manual laptop suspend, wake and KDE unlock")
    parser.add_argument("--dock-cycle", action="store_true",
                        help="with --dual, unplug the whole dock once and reattach Vino on its return (120s limit)")
    parser.add_argument("--lock-check", action="store_true",
                        help="with --dual, observe a manual KDE lock, driver handback and normal unlock")
    parser.add_argument("--lock-cycle", action="store_true",
                        help="with --dual, keep Vino attached through a manual KDE lock and unlock")
    parser.add_argument("--repeat-lock", choices=("manual", "idle"),
                        help="with --dual, lock manually once, then manually again or via KDE's normal idle timer")
    parser.add_argument("--one-minute-lock", action="store_true",
                        help="with --repeat-lock idle, temporarily set KDE's automatic lock timeout to one minute")
    parser.add_argument("--lock-glyph", action="store_true",
                        help="with --lock-cycle, show 密 on both displays while KDE locks")
    parser.add_argument("--card", type=int, help="existing dock EVDI card, auto-detected by default")
    parser.add_argument("--device", type=int, help="Vulkan index, defaults to the unique integrated Radeon")
    parser.add_argument("--encoder", choices=("cpu", "gpu"), default="gpu")
    parser.add_argument("--source", choices=("pattern", "desktop"), default="desktop")
    parser.add_argument("--capture", choices=("copied", "direct", "shared"),
                        help="RGB snapshots, native CPU copy, or experimental DMA-buf GPU copy "
                             "(shared requires EVDI ABI 2 and --validation, maximum 120 seconds)")
    parser.add_argument("--comparison", choices=("cpu", "gpu"),
                        help="exact strip change detection, defaults to GPU for dual or shared and CPU otherwise")
    parser.add_argument("--cursor", choices=("client", "evdi"),
                        help="compose cursor events in the client, or use EVDI's combined capture for comparison")
    parser.add_argument("--no-compositor", action="store_true",
                        help="temporarily suspend KWin X11 compositing and restore it during recovery")
    parser.add_argument("--trace-motion", action="store_true",
                        help="record X11 window geometry and pointer positions during the supervised trial")
    parser.add_argument("--profile-cpu", action="store_true",
                        help="record worker user/kernel CPU call stacks with perf during a supervised run")
    parser.add_argument('--evdi-copy-rows', type=int, choices=(0, 32, 128),
                        help='temporarily set the prepared EVDI candidate batch size; recovery resets it to zero')
    parser.add_argument("--duration", type=int)
    parser.add_argument("--fps", type=int)
    parser.add_argument("--validation", action="store_true")
    args = parser.parse_args()
    if args.action == "gpu-self-test":
        private = argparse.ArgumentParser(description="Run all private GPU cases without a dock takeover.")
        private.add_argument("action", choices=("gpu-self-test",))
        private.add_argument("--binary", type=Path, default=args.binary)
        private.parse_args()
        return gpu_self_test(args.binary)
    if args.gpu_fault and args.duration is None:
        args.duration = 30
    if args.action == "repair-sleep":
        if len(sys.argv) != 2:
            parser.error("repair-sleep takes no trial options")
        args.dual = True
    args.capture = args.capture or ("direct" if args.dual else "copied")
    if args.capture == "shared" and args.duration is None:
        args.duration = 60
    args.cursor = args.cursor or ("client" if args.dual or args.capture == "shared" else "evdi")
    args.comparison = args.comparison or ("gpu" if args.dual or args.capture == "shared" else "cpu")
    if args.repeat_lock:
        args.lock_cycle = True
    try:
        validate_capture(args)
    except ValueError as error:
        parser.error(str(error))
    if args.no_compositor and args.source != "desktop":
        parser.error("--no-compositor requires --source desktop")
    if args.trace_motion and args.source != "desktop":
        parser.error("--trace-motion requires --source desktop")
    if args.profile_cpu and args.action != "run":
        parser.error("--profile-cpu requires run; profiler access is checked before display takeover")
    if args.duration is None:
        args.duration = 40 if args.sleep_wake else (60 if args.dual or args.source == "pattern" else 900)
        if args.suspend_resume:
            args.duration = 90
        if args.dock_cycle:
            args.duration = 120
        if args.repeat_lock:
            args.duration = 150 if args.one_minute_lock else (1200 if args.repeat_lock == "idle" else 120)
    args.fps = args.fps if args.fps is not None else (10 if args.source == "pattern" else 60)
    maximum = 1200 if args.repeat_lock == "idle" else 900
    if not 1 <= args.duration <= maximum or not 1 <= args.fps <= 60 or (args.card is not None and not 0 <= args.card < 64):
        parser.error(f"duration must be 1..{maximum}, fps 1..60, and card 0..63")
    if args.action == "self-test":
        self_test()
    elif args.action == "preflight":
        state = snapshot(args)
        prepare_lock_pointer(state)
        if state.get("lock_glyph"):
            lock_glyph_mask(state)
        check_worker(state, worker_arguments(args))
        with observe_lock(state):
            print(json.dumps(discovery_report(state), indent=2))
    else:
        launch(args)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"live-trial: {error}", file=sys.stderr)
        sys.exit(1)
