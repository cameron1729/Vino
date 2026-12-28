# SPDX-License-Identifier: GPL-2.0-or-later
"""Read-only hardware inventory and X11 layout decisions for supervised trials."""
import hashlib
from pathlib import Path
import re

USB = Path("/sys/bus/usb/devices")
DRM = Path("/sys/class/drm")


def fingerprint(text):
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def monitor_name(edid):
    data = bytes.fromhex(edid)
    for offset in range(54, 126, 18):
        if data[offset:offset + 4] == b"\0\0\0\xfc":
            text = data[offset + 5:offset + 18].split(b"\n")[0].strip()
            if text and all(32 <= c < 127 for c in text):
                return text.decode("ascii")
    return fingerprint(edid)


def valid_edid(edid):
    try:
        data = bytes.fromhex(edid)
    except ValueError:
        return False
    return (len(data) >= 128 and data[:8] == b"\0" + b"\xff" * 6 + b"\0"
            and len(data) == 128 * (1 + data[126])
            and all(sum(data[i:i + 128]) % 256 == 0 for i in range(0, len(data), 128)))


class InventoryChanged(RuntimeError):
    """A USB device disappeared partway through an inventory scan."""


def docks():
    result = {}
    for path in USB.glob("*-*"):
        if not re.fullmatch(r"\d+-\d+(?:\.\d+)*", path.name):
            continue
        try:
            if (path / "idVendor").read_text().strip() != "17e9":
                continue
            serial = (path / "serial").read_text().strip() if (path / "serial").exists() else ""
            result[path.name] = dict(product=(path / "idProduct").read_text().strip(),
                                     instance=int((path / "devnum").read_text()),
                                     serial=fingerprint(serial) if serial else None)
        except FileNotFoundError as error:
            raise InventoryChanged("USB topology changed during discovery") from error
    return result


def select_dock(inventory, override):
    if not inventory:
        raise RuntimeError("no DisplayLink dock connected")
    if len(inventory) != 1:
        raise RuntimeError("multiple DisplayLink devices would be affected by stopping the service")
    port, identity = next(iter(inventory.items()))
    if identity["product"] != "4307":
        raise RuntimeError("expected Ella 17e9:4307")
    if override is not None and override != port:
        raise RuntimeError(f"--dock does not match the connected Ella dock at {port}")
    return port, identity


def interface_bindings(dock):
    result = {}
    for path in sorted(USB.glob(f"{dock}:1.*")):
        number = int((path / "bInterfaceNumber").read_text(), 16)
        driver = path / "driver"
        result[str(number)] = driver.resolve(strict=True).name if driver.is_symlink() else None
    return result


def cards():
    result = []
    for card in DRM.glob("card*"):
        if not re.fullmatch(r"card\d+", card.name):
            continue
        driver = card / "device/driver"
        if not driver.is_symlink():
            continue
        kind = driver.resolve(strict=True).name
        if kind not in ("evdi", "amdgpu"):
            continue
        for output in DRM.glob(card.name + "-*"):
            if not (output / "status").exists():
                continue
            status = (output / "status").read_text().strip()
            edid = (output / "edid").read_bytes().hex() if status == "connected" else ""
            if kind == "amdgpu" and not edid:
                continue
            result.append(dict(card=int(card.name[4:]), driver=kind, inode=card.stat().st_ino,
                               connector=output.name, status=status, edid=edid))
    return sorted(result, key=lambda row: (row["card"], row["connector"]))


def parse_outputs(text):
    """Accept xrandr --props fixtures and --current --verbose with transform information."""
    outputs = []
    current = None
    edid = verbose_mode = False
    lines = iter(text.splitlines())
    for line in lines:
        match = re.match(r"^(\S+) (connected|disconnected)(?: (primary))?(?: (\d+x\d+)([+-]\d+)([+-]\d+))?", line)
        if match:
            name, status, primary, mode, x, y = match.groups()
            current = dict(name=name, connected=status == "connected", primary=bool(primary),
                           mode=mode, x=int(x or 0), y=int(y or 0), rate=None, edid="")
            if mode:
                suffix = re.sub(r"^\s*(?:\(0x[\da-fA-F]+\)\s*)?", "", line[match.end():])
                if not re.match(r"^(?:normal\s+)?\(normal\b", suffix) or "panning " in suffix:
                    raise RuntimeError("only unrotated, unreflected outputs without panning are supported")
            outputs.append(current)
            edid = verbose_mode = False
        elif current is not None:
            if line.strip() == "EDID:":
                edid = True
            elif edid and re.fullmatch(r"[0-9a-fA-F]{32}", line.strip()):
                current["edid"] += line.strip().lower()
            else:
                edid = False
                if current["mode"] and line.lstrip().startswith("Transform:"):
                    matrix = " ".join([line.split(":", 1)[1], next(lines, ""), next(lines, "")])
                    if list(map(float, matrix.split())) != [1, 0, 0, 0, 1, 0, 0, 0, 1]:
                        raise RuntimeError("non-identity X11 transforms cannot be restored")
                if current["mode"] and line.lstrip().startswith(current["mode"] + " "):
                    verbose_mode = "*current" in line
                    rate = re.search(r"(\d+(?:\.\d+)?)\*", line)
                    if rate:
                        current["rate"] = rate[1]
                if verbose_mode and line.strip().startswith("v:"):
                    rate = re.search(r"clock\s+([\d.]+)Hz", line)
                    if rate:
                        current["rate"] = rate[1]
                    verbose_mode = False
    return outputs


def match_output(saved, current):
    matches = [o for o in current if o["connected"] and o["edid"] and o["edid"] == saved["edid"]]
    if len(matches) != 1:
        raise RuntimeError(f"cannot uniquely locate saved monitor {saved['name']}")
    return matches[0]


def select_displays(outputs, devices, override=None, comparison=False):
    connected = [o for o in outputs if o["connected"]]
    panels = [o for o in connected if o["mode"] and o["name"].startswith(("eDP", "LVDS"))]
    if len(panels) != 1:
        raise RuntimeError("expected one active laptop panel")
    for output in connected:
        if not valid_edid(output["edid"]):
            raise RuntimeError(f"missing or invalid EDID for {output['name']}")
        match_output(output, connected)
        if output["mode"] and not output["rate"]:
            raise RuntimeError(f"cannot determine refresh for {output['name']}")
    if any(o["mode"] and not o["connected"] for o in outputs):
        raise RuntimeError("X11 still has an active disconnected output")
    panel = panels[0]
    panel_cards = [d for d in devices if d["driver"] == "amdgpu" and d["edid"] == panel["edid"]]
    if len(panel_cards) != 1:
        raise RuntimeError("laptop panel does not match a unique AMD connector")
    evdi = [d for d in devices if d["driver"] == "evdi"]
    attached = [d for d in evdi if d["status"] == "connected"]
    if not 1 <= len(attached) <= 2 or len({d["edid"] for d in attached}) != len(attached):
        raise RuntimeError("expected one or two distinct EVDI monitors")
    monitors = []
    for device in attached:
        if not valid_edid(device["edid"]) or device["edid"] == panel["edid"]:
            raise RuntimeError(f"invalid EVDI monitor identity on {device['connector']}")
        monitors.append(match_output(dict(device, name=device["connector"]), connected))
    managed = [panel, *monitors]
    if comparison and any(o["mode"] and o not in managed for o in outputs):
        raise RuntimeError("the comparison would disrupt another active output")
    eligible = [d for d in attached if d["card"] < 64]
    if comparison:
        dell = [o for o in monitors if o["edid"].startswith("00ffffffffffff0010ac")]
        if len(dell) != 1:
            raise RuntimeError("expected one Dell monitor on the dock")
        eligible = [d for d in eligible if d["edid"] == dell[0]["edid"]]
    if override is not None:
        eligible = [d for d in eligible if d["card"] == override]
    if not eligible:
        raise RuntimeError("no eligible EVDI card for this selection, check --card")
    selected = min(eligible, key=lambda d: d["card"])
    return dict(panel=panel, managed=managed, monitors=monitors, selected=selected,
                devices=devices, spare_cards=[d["card"] for d in evdi if d["status"] == "disconnected"])


def dual_cards(state):
    """Pair the two active external screens with existing cards by EDID."""
    monitors = state["monitors"]
    if len(monitors) != 2 or any(o["mode"] != "1920x1080" or not o["rate"]
                                 or abs(float(o["rate"]) - 60) >= .01 for o in monitors):
        raise RuntimeError("dual capture requires two active 1920x1080 dock monitors at 60 Hz")
    if any(o["mode"] and o not in state["managed"] for o in state["outputs"]):
        raise RuntimeError("dual capture requires only the laptop and two dock screens active")
    first = state["selected"]
    other = [d for d in state["devices"] if d["driver"] == "evdi" and d["status"] == "connected"
             and d["card"] != first["card"] and d["card"] < 64 and d["inode"] != first["inode"]]
    if len(other) != 1 or {first["edid"], other[0]["edid"]} != {o["edid"] for o in monitors}:
        raise RuntimeError("dual capture requires two distinct matched EVDI cards")
    return [first, other[0]]


def same_mode(saved, current):
    if not saved["mode"]:
        return not current["mode"]
    return (all(saved[k] == current[k] for k in ("mode", "x", "y", "primary"))
            and bool(saved["rate"] and current["rate"])
            and abs(float(saved["rate"]) - float(current["rate"])) < .01)


def layout_arguments(saved, current, *, managed=None, changes_only=False):
    """Limit writes to known identities. Legacy module callers pass a full snapshot."""
    managed = saved if managed is None else managed
    wanted = [o for o in saved if o["mode"]]
    identities = {o["edid"] for o in managed if o["edid"]}
    active = {o["edid"] for o in wanted}
    args = []
    if not any(o["primary"] for o in wanted) and any(
            o["primary"] and o["edid"] in identities for o in current):
        args.append("--noprimary")
    for old in wanted:
        new = match_output(old, current)
        if changes_only and same_mode(old, new):
            continue
        args += ["--output", new["name"], "--mode", old["mode"], "--pos", f"{old['x']}x{old['y']}",
                 "--rotate", "normal", "--reflect", "normal"]
        if old["primary"]:
            args.append("--primary")
        if old["rate"]:
            args += ["--rate", old["rate"]]
    for output in current:
        if output["mode"] and output["edid"] in identities - active:
            match_output(output, current)
            args += ["--output", output["name"], "--off"]
    return args


def trial_layout(state, target):
    panel = state["panel"]
    width = int(panel["mode"].split("x")[0])
    external_primary = any(o["primary"] and o not in state["managed"] for o in state["outputs"])
    return [dict(panel, x=0, y=0, primary=not external_primary),
            dict(target, mode="1920x1080", x=width, y=0, primary=False, rate="60")]


def recovery_layout(state, current):
    """Plan changes for the present subset, without assigning a reused output name."""
    present, missing, ambiguous = [], [], []
    for saved in state["managed"]:
        matches = [o for o in current if o["connected"] and o["edid"] == saved["edid"]]
        if len(matches) == 1:
            present.append(saved)
        elif not matches:
            missing.append(saved["name"])
        else:
            ambiguous.append(saved["name"])
    panel = state["panel"]
    if panel not in present:
        return [], missing, ambiguous, False
    # RandR normalises the top-left corner when an edge monitor is removed.
    if missing or ambiguous:
        active = [o for o in present if o["mode"]]
        unrelated = [o for o in current if o["mode"] and o["edid"] not in {p["edid"] for p in state["managed"]}]
        x = 0 if unrelated else min(o["x"] for o in active)
        y = 0 if unrelated else min(o["y"] for o in active)
        fallback = (not any(o["primary"] for o in active + unrelated)
                    and any(o["primary"] for o in state["managed"]))
        present = [dict(o, x=o["x"] - x, y=o["y"] - y,
                        primary=o["primary"] or (fallback and o == panel)) for o in present]
    args = layout_arguments(present, current, managed=present, changes_only=True)
    return args, missing, ambiguous, True
