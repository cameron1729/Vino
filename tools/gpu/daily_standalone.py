# SPDX-License-Identifier: GPL-2.0-or-later
"""Start Vino from free devices. Keep session transitions separate from driver failures."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time


class SeatUnavailable(RuntimeError):
    """The requested display session cannot yet be verified."""


def overdue(trial, login, runtime, config):
    """Allow 30 seconds for the same graphical seat and USB instance to settle."""
    path = runtime / "seat-wait.json"
    try:
        dock, identity = trial.display.select_dock(trial.display.docks(), None)
        seat = login.graphical_seat(trial) if identity["serial"] == config["serial"] else None
    except (OSError, RuntimeError, KeyError, subprocess.SubprocessError):
        seat = None
    if not seat:
        path.unlink(missing_ok=True)
        return False
    key = dict(dock=dock, identity=identity, seat=seat)
    now = time.monotonic()
    if path.is_file():
        old = json.loads(path.read_text())
        if old["key"] == key:
            return now - old["start"] >= 30
    trial.save(path, dict(key=key, start=now))
    return False


def guard(state):
    if not state.get("standalone"):
        return "check"
    return "check-greeter" if state.get("greeter") else "check-daily"


def idle(trial):
    info = trial.service()
    return (info.get("ActiveState") in ("inactive", "failed") and not int(info.get("MainPID") or 0)
            and info.get("LoadState") == "loaded" and not os.path.lexists(trial.MASK))


def candidate(trial, auto, login, config, *, report_failure=False):
    """Check the active seat, power state and dock without opening any devices."""
    if not auto._idle() or not idle(trial):
        return None
    devices = trial.display.docks()
    if len(devices) != 1:
        return None
    dock, identity = trial.display.select_dock(devices, None)
    if identity["serial"] != config["serial"]:
        return None
    state = login.discover(trial, auto, config["uid"])
    try:
        if state is None:
            raise SeatUnavailable("cannot verify the active login screen or desktop")
        state.update(dock=dock, identity=identity, standalone=True)
        if not state["greeter"]:
            if trial.display_power(state) != "On":
                return None
            if not trial.compositor_active(state):
                raise SeatUnavailable("KWin compositing is unavailable")
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        if report_failure:
            raise SeatUnavailable(str(error)) from error
        return None
    return state


def snapshot(trial, layout, base, profile, version):
    """Build selection from the saved monitor pair and today's free cards."""
    dock = base["dock"]
    interfaces = trial.display.interface_bindings(dock)
    if (any(interfaces.get(str(i), "missing") for i in (0, 1))
            or any(str(i) not in interfaces for i in range(2, 7))):
        raise RuntimeError("dock busy or incomplete")
    shared = trial.evdi_shared_configuration(daily=True)
    if shared["srcversion"] != version:
        raise RuntimeError("standalone capture requires the verified EVDI module")
    state = dict(base, daily=True, standalone=True, dual=True, duration=0, shared_capture=True,
                 bindings={k: v for k, v in interfaces.items() if int(k) >= 2},
                 evdi_version=version, evdi_shared=shared, lock_cycle=not base["greeter"],
                 compositor_was_active=not base["greeter"], compositor_restore_pending=False,
                 evdi_copy_restore_pending=False, mask_added=False, takeover=False,
                 cold_start=True, sleep_pipes=trial.SLEEP_HOOK.exists(), released=False)
    state.update(layout.select(trial, state, profile))
    verify(trial, state)
    return state


def verify(trial, state):
    if not idle(trial) or trial.login_session(state) != state["session"]:
        raise RuntimeError("the active login or display driver changed during startup")
    trial.verify_hardware(state, released=True)
    trial.session_command(state, trial.session_guard(state, guard(state)), timeout=5)


def prepare(trial, directory, state):
    # The protected reservation is now visible to the vendor service. No
    # xrandr change is needed until the worker confirms both physical EDIDs.
    verify(trial, state)
    if os.path.lexists(trial.PM_OUT):
        raise RuntimeError("unexpected DisplayLink sleep pipe")
    if os.path.lexists(trial.PM_IN):
        trial.sleep_message()
    state.update(takeover=True, released=True)
    trial.save(directory / "state.json", state)


def transitioning(trial, state, *, starting=False):
    """Use logind and sysfs to distinguish a replaced seat or dock from a crash."""
    try:
        if trial.display.docks().get(state["dock"]) != state["identity"]:
            return True
        try:
            current = trial.login_session(state)
        except RuntimeError:
            return not trial.same_session(state)
        if not current or current["Active"] != "yes" or any(
                current[k] != state["session"][k] for k in ("Id", "Leader", "TimestampMonotonic")):
            return True
        if starting and current.get("LockedHint") != state["session"].get("LockedHint"):
            return True
        flags = trial.command(["/usr/bin/busctl", "--system", "get-property",
                               "org.freedesktop.login1", "/org/freedesktop/login1",
                               "org.freedesktop.login1.Manager", "PreparingForSleep",
                               "PreparingForShutdown"], timeout=2).stdout.splitlines()
        return "b true" in flags
    except (OSError, RuntimeError, KeyError, subprocess.SubprocessError):
        return False


def park(trial, directory, state, result):
    """Finish a login, suspend or disconnect without starting another driver."""
    progress = json.loads((directory / "state.json").read_text())
    if progress["takeover"]:
        trial.check_release(state)
    if progress["mask_added"]:
        trial.unmask_service(directory, progress)
    if trial.owns_mask(directory):
        raise RuntimeError("the runtime service mask is still present")
    outcome = dict(service_result=result, errors=[], missing=[], recovery="complete",
                   restored=False, parked=True, official="standby")
    trial.save(directory / "recovery.json", outcome)
    (directory / "complete").touch(mode=0o600)


def fallback(trial, runtime, reason):
    trial.save(runtime / "fallback", dict(reason=reason, time=time.monotonic()))


def restore_idle(trial, runtime, data, *, reason):
    """Restore an idle dock when no worker or pending handback owns it."""
    if (runtime / "current.json").exists():
        raise RuntimeError("cannot start DisplayLink until Vino releases the devices")
    if not trial.display.docks() or trial.service().get("ActiveState") == "active":
        return
    if not idle(trial):
        raise RuntimeError("DisplayLink has an existing override or a service job in progress")
    # The vendor sleep hook can leave a two-byte regular file even when
    # DisplayLink never ran on this boot. Never move a FIFO or unknown file.
    if os.path.lexists(trial.PM_IN):
        with tempfile.TemporaryDirectory(prefix="sleep-", dir=data) as folder:
            trial.preserve_sleep_message(Path(folder), {}, reserved=True)
    fallback(trial, runtime, reason)
    trial.command(["/usr/bin/systemctl", "start", trial.SERVICE], timeout=15)
    trial.require_official()
