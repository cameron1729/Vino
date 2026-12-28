#!/usr/bin/python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Decide whether DisplayLinkManager may start, including before login."""
import importlib.util
import json
from pathlib import Path
import re
import stat
import sys


HERE = Path(__file__).resolve().parent
RUNTIME = Path("/run/vino-daily")
DATA = Path("/var/lib/vino-daily")
OWNER = 0


def _helper(name):
    # ExecCondition runs in isolated Python. Load only the installed siblings
    # and only after checking the controller's independent recovery markers.
    spec = importlib.util.spec_from_file_location(name, HERE / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _record(path):
    """The controller publishes each record atomically in a private directory."""
    try:
        parent = path.parent.lstat()
        if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != OWNER or parent.st_mode & 0o022):
            return False
        info = path.lstat()
    except FileNotFoundError:
        return False
    return (stat.S_ISREG(info.st_mode) and info.st_uid == OWNER
            and not info.st_mode & 0o022 and info.st_nlink == 1)


def _reservation():
    # Only the controller may publish fallback, after releasing all devices.
    # Keep pending recovery exclusive even if disable removed enabled.json.
    if _record(RUNTIME / "fallback"):
        return False
    if _record(RUNTIME / "current.json"):
        return True
    return None


def ready(config, inventory=None):
    """Check the preferred dock and running EVDI without querying a desktop."""
    try:
        if (type(config.get("uid")) is not int or config["uid"] <= 0
                or not isinstance(config.get("profile"), dict) or not config["profile"]
                or not re.fullmatch("[0-9a-f]{12}", config.get("serial", ""))):
            return False
        display = _helper("display_state")
        _, dock = display.select_dock(display.docks() if inventory is None else inventory, None)
        if dock["serial"] != config["serial"]:
            return False
        module = _helper("daily_module")
        loaded = (module.temporary_configuration() if module.TRIAL.exists()
                  else module.installed_configuration())
        return loaded["srcversion"] == module.CANDIDATE
    except Exception:
        # Missing helpers, unsupported kernels or a changing USB inventory
        # must leave the original service available.
        return False


def skip_vendor():
    """Return True only while Vino reserves the dock or can start directly."""
    decision = _reservation()
    if decision is not None:
        return decision
    selected = False
    enabled = DATA / "enabled.json"
    if _record(enabled):
        try:
            with enabled.open("rb") as stream:
                raw = stream.read(512 * 1024 + 1)
            selected = len(raw) <= 512 * 1024 and ready(json.loads(raw))
        except (OSError, ValueError, RecursionError):
            pass
    # Loading module metadata can take time. A handover or explicit fallback
    # published meanwhile takes priority over the discovery result.
    decision = _reservation()
    return selected if decision is None else decision


def main():
    try:
        return int(skip_vendor())  # ExecCondition skips on 1, proceeds on 0.
    except OSError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
