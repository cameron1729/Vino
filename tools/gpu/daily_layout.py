# SPDX-License-Identifier: GPL-2.0-or-later
"""Rebuild the selected desktop on free EVDI cards before the dock has a driver."""
import re


def _geometry(output):
    mode = output["mode"]
    if (not isinstance(mode, str) or not re.fullmatch(r"[1-9]\d{0,4}x[1-9]\d{0,4}", mode)
            or type(output["primary"]) is not bool
            or not all(type(output[k]) is int and 0 <= output[k] < 32768 for k in ("x", "y"))
            or not isinstance(output["edid"], str)
            or not re.fullmatch(r"(?:[0-9a-f]{256}){1,256}", output["edid"])
            or not isinstance(output["rate"], str)
            or not re.fullmatch(r"[1-9]\d{0,2}(?:\.\d+)?", output["rate"])):
        raise RuntimeError("invalid saved display geometry or identity")
    return tuple(map(int, mode.split("x")))


def _check(saved):
    panel, monitors = saved["panel"], saved["monitors"]
    if (not isinstance(saved["gpu_uuid"], str) or not re.fullmatch("[0-9a-f]{32}", saved["gpu_uuid"])
            or not isinstance(monitors, list) or len(monitors) != 2):
        raise RuntimeError("expected a saved Radeon and two dock monitors")
    _geometry(panel)
    for monitor in monitors:
        if (_geometry(monitor) != (1920, 1080) or abs(float(monitor["rate"]) - 60) >= .01
                or type(monitor["card"]) is not int or not 0 <= monitor["card"] < 64):
            raise RuntimeError("expected two 1080p60 monitors with valid card preferences")
    screens = [panel, *monitors]
    if (len({o["edid"] for o in screens}) != 3 or sum(o["primary"] for o in screens) > 1
            or monitors[0]["card"] == monitors[1]["card"]):
        raise RuntimeError("ambiguous saved display layout")


def profile(state):
    """Return only the layout and GPU identity from a verified dual snapshot."""
    def screen(output):
        return {k: output[k] for k in ("edid", "mode", "rate", "x", "y", "primary")}

    try:
        monitors = {o["edid"]: screen(o) for o in state["monitors"]}
        saved = dict(panel=screen(state["panel"]), gpu_uuid=state["gpu_uuid"],
                     monitors=[dict(monitors[c["edid"]], card=c["card"]) for c in state["dual_cards"]])
        _check(saved)
    except (KeyError, TypeError) as error:
        raise RuntimeError("incomplete dual display snapshot") from error
    return saved


def _place_panel(original, panel, monitors):
    # The greeter may use the panel's native resolution. Preserve the original
    # centring or edge alignment, keeping both monitors fixed relative to one
    # another. RandR positions are relative to the top left of the whole layout.
    old, new = _geometry(original), _geometry(panel)
    for axis, before, after, size in zip(("x", "y"), old, new, (1920, 1080)):
        start = min(o[axis] for o in monitors)
        end = max(o[axis] for o in monitors) + size
        pos = original[axis]
        if before != after:
            if pos + before <= start or pos + before == end:
                pos += before - after
            elif abs(2 * pos + before - start - end) <= 1:
                pos = (start + end - after) // 2
        panel[axis] = pos
        offset = min(start, pos)
        for screen in (panel, *monitors):
            screen[axis] -= offset


def _choose_cards(devices, monitors):
    evdi = [d for d in devices if d["driver"] == "evdi"]
    if any(d["status"] != "disconnected" or d["edid"] for d in evdi):
        raise RuntimeError("EVDI still has an attached or busy output")
    free = {d["card"]: d for d in evdi if 0 <= d["card"] < 64}
    if (len(free) < 2 or len({d["inode"] for d in free.values()}) != len(free)
            or len({d["card"] for d in evdi}) != len(evdi)):
        raise RuntimeError("need two distinct free EVDI cards")
    # Reserve both surviving preferences before reassigning a renumbered card.
    pair = [free.pop(m["card"], None) for m in monitors]
    for i, monitor in enumerate(monitors):
        device = pair[i] or free.pop(min(free))
        pair[i] = dict(device, edid=monitor["edid"])
    return pair, sorted(free)


def select(trial, state, profile):
    """Select disconnected devices. Physical EDIDs are confirmed before CONNECT."""
    try:
        _check(profile)
        saved, monitors = profile["panel"], profile["monitors"]
        if not all(trial.display.valid_edid(o["edid"]) for o in (saved, *monitors)):
            raise RuntimeError("invalid EDID in saved display layout")
    except (KeyError, TypeError) as error:
        raise RuntimeError("incomplete saved display layout") from error
    screens = trial.outputs(state)
    active = [o for o in screens if o["mode"]]
    if (len(active) != 1 or not active[0]["name"].startswith(("eDP", "LVDS"))
            or not active[0]["connected"] or active[0]["edid"] != saved["edid"]
            or sum(o["connected"] and o["edid"] == saved["edid"] for o in screens) != 1):
        raise RuntimeError("expected only the original laptop panel active")
    devices = trial.display.cards()
    if sum(d["driver"] == "amdgpu" and d["status"] == "connected"
           and d["edid"] == saved["edid"] for d in devices) != 1:
        raise RuntimeError("laptop panel does not match a unique AMD connector")
    cards, spare = _choose_cards(devices, monitors)
    # Never save or guess X11 connector names. configure_dual_layout resolves
    # the current names by EDID after the worker checks both physical displays.
    targets = [dict(m, name=c["connector"], connected=True) for m, c in zip(monitors, cards)]
    for target in targets:
        del target["card"]
    panel = dict(active[0], primary=saved["primary"])
    _place_panel(saved, panel, targets)
    return dict(panel=panel, managed=[panel, *targets], monitors=targets, outputs=screens,
                selected=cards[0], dual_cards=cards, devices=devices, spare_cards=spare,
                gpu_uuid=profile["gpu_uuid"])
