# SPDX-License-Identifier: GPL-2.0-or-later
"""Desktop selection and bounded retry policy for the opt-in Vino timer.

The controller owns the opt-in record, serialises starts and repeats discovery
under the trial lock before handover. The timer never starts a display service
itself. All desktop and user-bus queries run as the selected desktop user.
"""

import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import sys
import tempfile
import time


RUNTIME = Path("/run/vino-daily")
TRIAL_LOCK = Path("/run/lock/vino-live-trial.lock")
LATCH = "auto-latch.json"
STATUS = "auto-status.json"
SUSPEND_COUNT = Path("/sys/power/suspend_stats/success")
SECOND = 1_000_000_000
RETRY = 60 * SECOND
STABLE = 600 * SECOND
RECONNECT = 20 * SECOND
PHASES = ("running", "retry", "hold", "reconnect")
SESSION_KEYS = ("Id", "User", "Type", "Display", "TimestampMonotonic", "Leader", "Active", "LockedHint")


def _key(state):
    # A USB reset can give the same dock a new port or device number.
    # Neither event should turn a crash into an automatic restart loop.
    session = state["session"]
    return dict(uid=state["uid"], serial=state["identity"]["serial"], session=session["Id"],
                leader=session["Leader"], timestamp=session["TimestampMonotonic"])


def _suspends():
    try:
        return int(SUSPEND_COUNT.read_text())
    except (OSError, ValueError):
        return None


def _trusted(directory, *, public=False):
    info = directory.lstat()
    owners = (0, os.geteuid()) if public else (os.geteuid(),)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid not in owners or info.st_mode & 0o022:
        raise RuntimeError("unsafe auto-start state directory")


def _read(directory):
    try:
        _trusted(directory)
        path = directory / LATCH
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077
            or info.st_nlink != 1 or info.st_size > 1024):
        raise RuntimeError("unsafe auto-start latch")
    data = json.loads(path.read_bytes())
    fields = {"key", "phase", "instance", "suspends", "started", "until", "retried", "absent", "interruptions"}
    if (not isinstance(data, dict) or set(data) != fields or data["phase"] not in PHASES
            or type(data["retried"]) is not bool or type(data["absent"]) is not bool
            or data["suspends"] is not None and type(data["suspends"]) is not int
            or any(type(data[k]) is not int or data[k] < 0
                   for k in ("instance", "started", "until", "interruptions"))):
        raise ValueError("invalid auto-start latch")
    key = data["key"]
    if (not isinstance(key, dict) or set(key) != {"uid", "serial", "session", "leader", "timestamp"}
            or type(key["uid"]) is not int or key["uid"] <= 0
            or not all(isinstance(v, str) and v for k, v in key.items() if k != "uid")
            or not re.fullmatch("[0-9a-f]{12}", key["serial"])):
        raise ValueError("invalid auto-start identity")
    return data


def _save(directory, data):
    # Publish a separate status without any identity, display or session data.
    # The desktop can read this short explanation, never the private latch.
    _trusted(directory)
    for name, record in ((LATCH, data), (STATUS, {k: data[k] for k in ("phase", "until")})):
        with tempfile.NamedTemporaryFile(dir=directory, mode="w", delete=False) as stream:
            path = Path(stream.name)
            try:
                json.dump(record, stream)
                stream.flush()
                os.fchmod(stream.fileno(), 0o600 if name == LATCH else 0o644)
                path.replace(directory / name)
            finally:
                path.unlink(missing_ok=True)


def _resumed(attempt):
    previous = attempt["suspends"]
    now = _suspends()
    return previous is not None and now is not None and now > previous


def _returned(attempt, state):
    # An observed physical absence and a fresh device instance are both
    # required. A reset or a port change alone cannot undo a crash hold.
    return attempt["absent"] and attempt["instance"] != state["identity"]["instance"]


def blocked(directory, state):
    """Allow a new login or wake, a settled replug, or one delayed retry."""
    try:
        current = _read(directory)
        if not current or current["key"] != _key(state):
            return False
        if current["phase"] == "running":
            return True
        if _resumed(current):
            return False
        if time.monotonic_ns() < current["until"]:
            return True
        return current["phase"] == "hold" and not _returned(current, state)
    except (OSError, RuntimeError, ValueError):
        return True


def reason(directory=RUNTIME):
    """A non-sensitive description suitable for unprivileged status output."""
    try:
        _trusted(directory, public=True)
        path = directory / STATUS
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022 or info.st_size > 256
                or info.st_uid != directory.stat().st_uid):
            raise ValueError
        data = json.loads(path.read_bytes())
        phase = data["phase"]
        if phase not in PHASES or type(data["until"]) is not int:
            raise ValueError
        remaining = (data["until"] - time.monotonic_ns() + SECOND - 1) // SECOND
        if phase == "running":
            return "Vino start recorded"
        if phase == "hold":
            return "Automatic retry failed. Start manually, reconnect the dock, resume or sign in again."
        if remaining > 0:
            if phase == "reconnect":
                return f"Waiting {remaining}s for the dock and monitors to settle"
            return f"One automatic retry available in {remaining}s"
        return "Waiting for the unlocked desktop, dock and both monitors"
    except FileNotFoundError:
        return None
    except (OSError, RuntimeError, KeyError, TypeError, ValueError):
        return "Auto-start status unavailable"


def arm(directory, state, *, manual=False):
    """Record the attempt before stopping DisplayLink. A manual start grants a fresh retry."""
    key = _key(state)
    last = None if manual else _read(directory)
    same = (last and last["key"] == key and not _resumed(last)
            and not _returned(last, state))
    _save(directory, dict(key=key, phase="running", instance=state["identity"]["instance"],
                          suspends=_suspends(), started=time.monotonic_ns(), until=0,
                          retried=bool(same and last["phase"] in ("retry", "hold")),
                          interruptions=last["interruptions"] if same else 0, absent=False))


def reset(directory):
    """Explicit operator request under the controller's lock."""
    if not directory.exists():
        return
    _trusted(directory)
    (directory / LATCH).unlink(missing_ok=True)
    (directory / STATUS).unlink(missing_ok=True)


def _ended(directory, attempt, *, disconnected=False, stable=False):
    now = time.monotonic_ns()
    if disconnected:
        # If the dock or cable flaps, increase the delay up to ten minutes.
        count = 1 if stable else min(6, attempt["interruptions"] + 1)
        delay = min(STABLE, RECONNECT * (2 ** (count - 1)))
        attempt.update(phase="reconnect", until=now + delay, interruptions=count)
    else:
        phase = "hold" if attempt["retried"] and not stable else "retry"
        attempt.update(phase=phase, until=now + RETRY)
    _save(directory, attempt)


def finish(directory, state, *, clean_lock=False, disconnected=False, clean_stop=False):
    """Record recovery once. Failure delays start from handback, not from launch."""
    attempt = _read(directory)
    if not attempt or attempt["key"] != _key(state) or attempt["phase"] != "running":
        return
    if clean_lock or clean_stop or _resumed(attempt):
        reset(directory)
        return
    stable = time.monotonic_ns() - attempt["started"] >= STABLE
    _ended(directory, attempt, disconnected=disconnected, stable=stable)


def _observe(directory, uid, serial, absent):
    """Called only by the serialised timer after confirming the service is inactive."""
    attempt = _read(directory)
    if not attempt or attempt["key"]["uid"] != uid or attempt["key"]["serial"] != serial:
        return
    if attempt["phase"] == "running":
        # A killed preparation can leave a start record without ever
        # publishing current.json. Give it the same bounded retry budget.
        _ended(directory, attempt)
    if absent and attempt["phase"] == "hold" and not attempt["absent"]:
        attempt["absent"] = True
        _save(directory, attempt)


def _idle():
    # The trial, module and comparison launchers also hold this lock. Never
    # create it or follow an untrusted link in the shared /run/lock directory.
    try:
        fd = os.open(TRIAL_LOCK, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return True
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1:
            return False
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


def _login(trial, uid):
    sid = trial.command(["/usr/bin/loginctl", "show-user", uid, "-p", "Display", "--value"],
                        timeout=2).stdout.strip()
    if not re.fullmatch(r"[a-zA-Z0-9]{1,32}", sid):
        return None
    expected = dict(Id=sid, User=str(uid), Seat="seat0", Type="x11", Desktop="KDE",
                    Remote="no", Class="user", Active="yes", State="active", LockedHint="no")
    session = trial.properties(["/usr/bin/loginctl", "show-session", sid],
                               (*SESSION_KEYS, "Seat", "Remote", "Class", "Desktop", "State"))
    if (not all(session.get(k) == v for k, v in expected.items())
            or not re.fullmatch(r":[0-9]{1,5}", session.get("Display", ""))
            or not all(re.fullmatch(r"[1-9][0-9]*", session.get(k, ""))
                       for k in ("Leader", "TimestampMonotonic"))):
        return None
    return {k: session[k] for k in SESSION_KEYS}


def _valid_path(uid, path):
    # SDDM uses a private file in /tmp on this laptop. Keep the accepted paths
    # narrow even if the desktop user changes their systemd environment.
    return isinstance(path, str) and bool(re.fullmatch(
        rf"(?:/tmp|/run/user/{uid})/xauth_[A-Za-z0-9]{{1,64}}", path))


def _desktop_authority(sid, display):
    """Read only the selected desktop fields. Never print the environment or cookie."""
    uid = os.getuid()
    if uid == 0 or os.geteuid() != uid:
        raise RuntimeError("expected an unprivileged desktop account")
    import dbus

    manager = dbus.SessionBus().get_object("org.freedesktop.systemd1", "/org/freedesktop/systemd1",
                                           introspect=False)
    values = dbus.Interface(manager, "org.freedesktop.DBus.Properties").Get(
        "org.freedesktop.systemd1.Manager", "Environment", timeout=2)
    expected = dict(DISPLAY=display, XDG_SESSION_ID=sid, XDG_SESSION_TYPE="x11", XDG_CURRENT_DESKTOP="KDE")
    fields = {}
    for item in values:
        key, _, value = item.partition("=")
        if key in expected or key == "XAUTHORITY":
            if key in fields:
                raise RuntimeError("ambiguous desktop environment")
            fields[key] = value
    authority = fields.pop("XAUTHORITY", "")
    if fields != expected or not _valid_path(uid, authority):
        raise RuntimeError("stale desktop environment")
    info = os.lstat(authority)
    if (info.st_uid != uid or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
            or info.st_nlink != 1 or not info.st_size):
        raise RuntimeError("unsafe X11 authority file")
    return authority


def _authority(account, session):
    uid = account.pw_uid
    runtime = f"/run/user/{uid}"
    env = dict(PATH="/usr/bin:/bin", XDG_RUNTIME_DIR=runtime,
               DBUS_SESSION_BUS_ADDRESS=f"unix:path={runtime}/bus")
    drop = {} if os.geteuid() else dict(user=uid, group=account.pw_gid, extra_groups=[])
    args = ["/usr/bin/python3", "-I", __file__, session["Id"], session["Display"]]
    result = subprocess.run(args, env=env, **drop, timeout=4, check=True,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    authority = result.stdout.decode("ascii").removesuffix("\n")
    if not _valid_path(uid, authority):
        raise RuntimeError("invalid desktop response")
    return authority


def candidate(trial, uid, serial, *, directory=RUNTIME, manual=False):
    """Select an awake desktop. Timer ticks also record a confirmed USB absence."""
    if (type(uid) is not int or uid <= 0 or os.geteuid() not in (0, uid)
            or not isinstance(serial, str) or not re.fullmatch("[0-9a-f]{12}", serial)):
        return None
    try:
        if not _idle() or os.path.lexists(trial.MASK):
            return None
        inventory = trial.display.docks()
        if not manual:
            if (directory / "current.json").exists():
                return None
            _observe(directory, uid, serial, not inventory)
        dock, identity = trial.display.select_dock(inventory, None)
        if identity.get("serial") != serial:
            return None
        session = _login(trial, uid)
        if not session:
            return None
        state = dict(uid=uid, display=session["Display"], session=session, dock=dock, identity=identity)
        if not manual and blocked(directory, state):
            return None
        if trial.command(["/usr/bin/systemctl", "list-units", "--all", "--no-legend", "--no-pager",
                          "vino-trial-*", "vino-recover-*", "vino-module-*"], timeout=3).stdout.strip():
            return None
        trial.require_official()
        trial.official_interfaces(dock)
        account = pwd.getpwuid(uid)
        state.update(user=account.pw_name, runtime_dir=f"/run/user/{uid}", xauthority=_authority(account, session))
        # The existing guard checks the real KDE screen locker and logind
        # sleep/shutdown flags even when LockedHint has not caught up.
        trial.session_command(state, trial.session_guard(state, "check"), timeout=5)
        trial.require_display_power(state, "On")
        # USB ownership can precede the EDIDs and the final desktop layout by
        # several seconds. Wait for the next tick instead of consuming a start.
        screens = trial.outputs(state)
        selection = trial.display.select_displays(screens, trial.display.cards())
        trial.display.dual_cards(dict(selection, outputs=screens))
        if not _idle() or trial.login_session(state) != session:
            return None
        return state
    except (OSError, RuntimeError, KeyError, ValueError, OverflowError, subprocess.SubprocessError):
        # Races during login, logout, USB changes and recovery are ordinary.
        # The next timer tick can check again without touching either driver.
        return None


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(2)
    try:
        print(_desktop_authority(*sys.argv[1:]))
    except Exception:
        sys.exit(1)
