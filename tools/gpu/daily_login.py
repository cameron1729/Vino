# SPDX-License-Identifier: GPL-2.0-or-later
"""Select the active desktop or SDDM greeter without consulting either driver."""

import os
from pathlib import Path
import pwd
import re
import stat
import subprocess


CGROUP = Path("/sys/fs/cgroup/user.slice")
PROC = Path("/proc")
GREETER = Path("/usr/bin/sddm-greeter")
LOGINCTL = "/usr/bin/loginctl"


def _seat(trial):
    sid = trial.command([LOGINCTL, "show-seat", "seat0", "-p", "ActiveSession", "--value"],
                        timeout=2).stdout.strip()
    if not re.fullmatch(r"[A-Za-z0-9]{1,32}", sid):
        raise RuntimeError("no active seat0 session")
    return sid


def graphical_seat(trial):
    """Identify a stable local login without needing access to its X server."""
    sid = _seat(trial)
    fields = ("Id", "TimestampMonotonic", "Seat", "Class", "Type", "Remote", "Active", "State", "LockedHint")
    seat = trial.properties([LOGINCTL, "show-session", sid], fields)
    if (seat.get("Id") != sid or seat.get("Seat") != "seat0" or seat.get("Remote") != "no"
            or seat.get("Active") != "yes" or seat.get("State") != "active"
            or seat.get("Class") not in ("greeter", "user") or seat.get("Type") not in ("x11", "wayland")
            or seat.get("LockedHint") not in ("yes", "no") or not seat.get("TimestampMonotonic")):
        return None
    flags = trial.command(["/usr/bin/busctl", "--system", "get-property", "org.freedesktop.login1",
                           "/org/freedesktop/login1", "org.freedesktop.login1.Manager", "PreparingForSleep",
                           "PreparingForShutdown"], timeout=2).stdout.splitlines()
    return seat if flags == ["b false", "b false"] and _seat(trial) == sid else None


def _environment(raw, sid, uid, auto):
    # SDDM creates a private /tmp/xauth_* for its greeter. Never copy a
    # cookie, inspect another user's process or use Xorg's server authority.
    allowed = {b"DISPLAY", b"XAUTHORITY", b"XDG_SESSION_ID", b"XDG_SESSION_TYPE",
               b"XDG_SESSION_CLASS", b"XDG_SEAT"}
    fields = {}
    for item in raw.split(b"\0"):
        key, _, value = item.partition(b"=")
        if key in allowed:
            if key in fields:
                raise RuntimeError("ambiguous greeter environment")
            fields[key] = value.decode("ascii")
    display = fields.pop(b"DISPLAY", "").removesuffix(".0")
    authority = fields.pop(b"XAUTHORITY", "")
    expected = {b"XDG_SESSION_ID": sid, b"XDG_SESSION_TYPE": "x11",
                b"XDG_SESSION_CLASS": "greeter", b"XDG_SEAT": "seat0"}
    if (not re.fullmatch(r":[0-9]{1,5}", display) or not auto._valid_path(uid, authority)
            or any(value != expected[key] for key, value in fields.items())):
        raise RuntimeError("unexpected greeter display or session")
    info = os.lstat(authority)
    if (info.st_uid != uid or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
            or info.st_nlink != 1 or not info.st_size):
        raise RuntimeError("unsafe greeter authority")
    return display, authority


def _greeter(session, uid, auto):
    sid = session["Id"]
    if session["Scope"] != f"session-{sid}.scope":
        raise RuntimeError("unexpected greeter scope")
    # On this host the PAM leader is sddm-helper. Select the greeter itself
    # from that session's unified cgroup, even when logind omits Display.
    group = f"user-{uid}.slice/session-{sid}.scope"
    executable = GREETER.lstat()
    if not stat.S_ISREG(executable.st_mode) or executable.st_uid or executable.st_mode & 0o022:
        raise RuntimeError("unexpected greeter executable")
    with (CGROUP / group / "cgroup.procs").open("rb") as stream:
        pids = stream.read(65537)
    if len(pids) > 65536:
        raise RuntimeError("unexpected greeter scope size")
    found = []
    for pid in set(pids.decode("ascii").split()):
        if not re.fullmatch(r"[1-9][0-9]{0,9}", pid):
            raise RuntimeError("unexpected greeter process")
        try:
            # Pin the process directory across checks so PID reuse cannot
            # redirect the environment read to a different session.
            proc = os.open(PROC / pid, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_PATH)
            try:
                if os.fstat(proc).st_uid != uid or not os.path.samestat(
                        os.stat("exe", dir_fd=proc), executable):
                    continue
                with os.fdopen(os.open("cgroup", os.O_RDONLY, dir_fd=proc)) as source:
                    if source.read(512).strip() != f"0::/user.slice/{group}":
                        raise RuntimeError("greeter left its session")
                with os.fdopen(os.open("environ", os.O_RDONLY, dir_fd=proc), "rb") as source:
                    data = source.read(131073)
                if len(data) > 131072 or not data.endswith(b"\0"):
                    raise RuntimeError("invalid greeter environment")
                found.append(_environment(data, sid, uid, auto))
            finally:
                os.close(proc)
        except (FileNotFoundError, ProcessLookupError):
            # A short-lived helper may exit during enumeration.
            continue
    if len(found) != 1:
        raise RuntimeError("expected one SDDM greeter")
    return found[0]


def discover(trial, auto, owner):
    """Return the verified local seat or None during login, logout or sleep."""
    if type(owner) is not int or owner <= 0 or os.geteuid() not in (0, owner):
        return None
    try:
        sid = _seat(trial)
        fields = (*auto.SESSION_KEYS, "Seat", "Remote", "Class", "Desktop", "State", "Service", "Name", "Scope")
        login = trial.properties([LOGINCTL, "show-session", sid], fields)
        expected = dict(Id=sid, Seat="seat0", Type="x11", Remote="no", Active="yes", State="active")
        if (any(login.get(k) != v for k, v in expected.items())
                or login["LockedHint"] not in ("yes", "no")
                or not all(re.fullmatch(r"[1-9][0-9]*", login[k]) for k in ("Leader", "TimestampMonotonic"))):
            return None
        greeter = login["Class"] == "greeter"
        locked = login["LockedHint"] == "yes"
        if greeter:
            if os.geteuid() or locked or login["Service"] != "sddm-greeter" or login["Name"] != "sddm":
                return None
            account = pwd.getpwnam("sddm")
        else:
            if login["Class"] != "user" or login["Desktop"] != "KDE":
                return None
            account = pwd.getpwuid(owner)
        uid = account.pw_uid
        if (not uid or not account.pw_gid or login["User"] != str(uid)
                or login["Name"] != account.pw_name or (greeter and uid == owner)):
            return None
        if greeter:
            display, authority = _greeter(login, uid, auto)
            if login.get("Display") and login["Display"] != display:
                return None
            login["Display"] = display
        else:
            display = login["Display"]
            if not re.fullmatch(r":[0-9]{1,5}", display):
                return None
            authority = auto._authority(account, login)
        session = {k: login[k] for k in auto.SESSION_KEYS}
        state = dict(uid=uid, gid=account.pw_gid, user=account.pw_name, display=display, xauthority=authority,
                     runtime_dir=f"/run/user/{uid}", session=session, greeter=greeter, initially_locked=locked)
        action = "check-greeter" if greeter else "check-daily"
        trial.session_command(state, trial.session_guard(state, action), timeout=5)
        if _seat(trial) == sid and trial.login_session(state) == session:
            return state
    except (OSError, RuntimeError, KeyError, ValueError, OverflowError, subprocess.SubprocessError):
        # No session is a normal state during boot and seat changes.
        pass
    return None
