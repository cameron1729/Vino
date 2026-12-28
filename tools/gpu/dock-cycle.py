#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Supervise a single physical undock and return inside the live trial service."""
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("trial", HERE / ("helper.py" if (HERE / "helper.py").exists()
                                                              else "live-trial.py"))
trial = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trial)
display = trial.display


def returned_dock(state):
    """Wait for enumeration, but reject a different device or an ambiguous selection."""
    try:
        devices = display.docks()
        if not devices:
            return None
        port, identity = display.select_dock(devices, state["dock"])
        if not identity["serial"]:
            return None
        if identity["serial"] != state["identity"]["serial"]:
            raise RuntimeError("a different dock was connected")
        if identity["instance"] == state["identity"]["instance"]:
            raise RuntimeError("the original USB address was reused, cannot prove a fresh connection")
        bindings = display.interface_bindings(port)
    except (display.InventoryChanged, FileNotFoundError):
        return None
    if bindings == {"0": None, "1": None, **state["bindings"]}:
        return identity
    return None


def check_owner(directory):
    info = trial.service()
    if (not trial.owns_mask(directory) or not info["LoadState"].startswith("masked")
            or info["ActiveState"] != "inactive" or int(info["MainPID"])):
        raise RuntimeError("DisplayLink did not stay inactive under the trial's mask")


def worker_result(path, code, *, unplugged):
    """Only a confirmed physical removal can explain a lost USB transfer."""
    counts = [0, 0]
    validation = {}
    ready = blanked = ended = None
    with path.open() as events:
        for event in map(json.loads, events):
            kind = event["event"]
            if kind == "session_end":
                raise RuntimeError("desktop session ended during the dock cycle")
            if kind == "output" and event["state"] in ("removed", "identity-changed"):
                raise RuntimeError("a monitor changed separately during the dock cycle")
            if kind == "frame" and ready is None and event["presentations"]:
                head = event["head"]
                if not counts[head] and not (event["captured"] and event["changed_strips"] == 2040):
                    raise RuntimeError(f"head {head} did not start with a full fresh frame")
                counts[head] += event["presentations"]
            elif kind == "dual_ready":
                if ready is not None or min(counts) < 3:
                    raise RuntimeError("incomplete initial display buffers")
                ready = event["monotonic_ns"]
            elif kind == "outputs_blanked":
                blanked = event["active_before_stop"]
            elif kind == "gpu_totals":
                validation[event["head"]] = event["validation_errors"]
            elif kind == "exit":
                ended = event
    if ready is None or not ended or ended["monotonic_ns"] <= ready:
        raise RuntimeError("missing Vino readiness or final worker record")
    if validation != {0: 0, 1: 0}:
        raise RuntimeError("missing or failed Vulkan validation counters")
    error = ended.get("error") or ""
    usb_loss = ("device disconnected (NoDevice)" in error or "USB error:" in error
                or "USB transfer timed out" in error or error.startswith("dock disconnected or replaced:"))
    clean = code == 0 and ended["ok"] and not error
    if not clean and not (unplugged and code == 1 and not ended["ok"] and usb_loss):
        raise RuntimeError(f"Vino worker failed ({code}) {error}")
    if not unplugged and blanked != [True, True]:
        raise RuntimeError("both returned outputs must remain active through handback")
    result = dict(ready_ns=ready, exit_ns=ended["monotonic_ns"], initial_presentations=counts)
    if error:
        result["transport_on_removal"] = error
    return result


@contextmanager
def session_watch(directory, state):
    """Observe even a short lock or session switch between the two workers."""
    args, env = trial.session_invocation(state, trial.session_guard(state, "watch", directory))
    with subprocess.Popen(args, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as watcher:
        last = None
        pending = b""

        def check():
            nonlocal last, pending
            timeout = 5 if last is None else 0
            if select.select([watcher.stdout], [], [], timeout)[0]:
                chunk = watcher.stdout.read(128)
                if not chunk or len(pending) + len(chunk) > 256:
                    raise RuntimeError("lost the dock cycle session watcher")
                *lines, pending = (pending + chunk).split(b"\n")
                for line in lines:
                    if line == b"lock":
                        (directory / ".lock-pending").touch(mode=0o600)
                    if line != (b"ready" if last is None else b"alive"):
                        raise RuntimeError("desktop session changed during the dock cycle")
                    last = time.monotonic()
            if last is None or time.monotonic() - last >= 4 or watcher.poll() is not None:
                raise RuntimeError("dock cycle session watcher stalled or exited")

        try:
            check()
            yield check
        finally:
            watcher.stdin.close()
            try:
                watcher.wait(timeout=2)
            except subprocess.TimeoutExpired:
                watcher.kill()


def stop_worker(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=1)
            raise RuntimeError("Vino worker did not release the displays before the deadline")


class DockCycle:
    def __init__(self, directory, state, check_session):
        self.directory = directory
        self.state = state
        self.check_session = check_session
        self.port = display.USB / state["dock"]
        self.log = directory / "events.jsonl"
        self.report = state["dock_result"] = {}
        self.last_notify = None

    def phase(self, name):
        with (self.directory / "dock-events.jsonl").open("a") as stream:
            print(json.dumps(dict(event="phase", phase=name, monotonic_ns=time.monotonic_ns())), file=stream)

    def tick(self):
        self.check_session()
        if not trial.owns_mask(self.directory):
            raise RuntimeError("lost the DisplayLink service mask")
        now = time.monotonic()
        if self.last_notify is None or now - self.last_notify >= 1:
            trial.notify("WATCHDOG=1")
            self.last_notify = now

    def worker(self, *, returning):
        # A private notification socket prevents a late heartbeat from the
        # first worker being taken as readiness of the second.
        name = "return" if returning else "initial"
        path = self.directory / f"{name}.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
            channel.bind(str(path))
            path.chmod(0o600)
            channel.setblocking(False)
            env = dict(os.environ, NOTIFY_SOCKET=str(path))
            self.tick()
            process = subprocess.Popen(self.state["gpu_check_args"], stdin=subprocess.DEVNULL, env=env)
            try:
                self.monitor(process, channel, returning)
            finally:
                stop_worker(process)
                path.unlink(missing_ok=True)
        self.tick()
        return worker_result(self.log, process.returncode, unplugged=not returning)

    def monitor(self, process, channel, returning):
        ready = heartbeat = exited = None
        deadline = time.monotonic() + 25
        while True:
            self.tick()
            now = time.monotonic()
            if process.poll() is not None:
                # libusb can report a lost transfer before sysfs removes the port.
                exited = exited or now
                if ready is None or returning or now - exited > 2:
                    raise RuntimeError(trial.trial_error(self.directory) or "Vino exited unexpectedly")
            if not self.port.exists():
                if ready is None or returning:
                    raise RuntimeError("unexpected dock removal")
                self.report["absent_ns"] = time.monotonic_ns()
                return
            if ready is not None and (heartbeat is None or now - heartbeat >= 5):
                raise RuntimeError("Vino capture or USB stalled")
            if now >= deadline:
                if ready is None:
                    raise RuntimeError("Vino did not bring up both screens in time")
                if not returning:
                    raise RuntimeError("no dock removal within 30 seconds of readiness")
                with trial.until(now + 4):
                    trial.verify_dual_layout(self.directory)
                    check_owner(self.directory)
                self.tick()
                return
            if select.select([channel], [], [], .1)[0]:
                packet = channel.recv(256).splitlines()
                if b"WATCHDOG=1" in packet:
                    heartbeat = time.monotonic()
                if b"READY=1" in packet and ready is None:
                    check_owner(self.directory)
                    self.tick()
                    ready = time.monotonic()
                    deadline = ready + (20 if returning else 30)
                    if not returning:
                        trial.notify("READY=1\nWATCHDOG=1")
                    self.phase("reattached" if returning else "unplug")

    def panel_only(self):
        deadline = time.monotonic() + 6
        previous = None
        with trial.until(deadline):
            while time.monotonic() < deadline:
                self.tick()
                if self.port.exists():
                    raise RuntimeError("dock returned before the laptop panel could be verified")
                try:
                    trial.verify_evdi(self.state, released=True)
                    # RandR can still show the previous geometry just after
                    # the kernel disconnects both cards. Let KDE settle first.
                    if not trial.same_session(self.state):
                        raise RuntimeError("desktop session ended during unplug")
                    current = trial.outputs(self.state)
                    present = [o for o in current if o["connected"] or o["mode"]]
                    if (len(present) == 1 and present[0]["edid"] == self.state["panel"]["edid"]
                            and previous == current and trial.configure_panel(self.state) == current):
                        check_owner(self.directory)
                        self.tick()
                        if self.port.exists():
                            raise RuntimeError("dock returned during laptop panel verification")
                        self.report["panel_ns"] = time.monotonic_ns()
                        return
                    previous = current
                except trial.DevicesBusy:
                    previous = None
                time.sleep(.2)
        raise RuntimeError("the laptop panel did not settle after removing the dock")

    def reattach(self):
        self.tick()
        self.phase("reconnect")
        deadline = time.monotonic() + 30
        previous = None
        while time.monotonic() < deadline:
            self.tick()
            identity = returned_dock(self.state)
            if identity and previous == identity:
                break
            previous = identity
            time.sleep(.2)
        else:
            raise RuntimeError("original dock and free display interfaces did not return within 30 seconds")
        self.report["returned_ns"] = time.monotonic_ns()
        # Keep original.json immutable. Only this new worker can use the updated selection.
        self.state["identity"] = identity
        with trial.until(time.monotonic() + 6):
            check_owner(self.directory)
            trial.verify_block(self.state)
            trial.session_command(self.state, trial.session_guard(self.state, "check", self.directory), timeout=3)
            trial.verify_hardware(self.state, released=True)
        self.tick()
        trial.stage_selection(self.directory, self.state)
        self.report["address_changed"] = True
        trial.save(self.directory / "state.json", self.state)
        self.phase("returning")

    def run(self):
        before = self.report["before"] = self.worker(returning=False)
        self.log.rename(self.directory / "before-undock.jsonl")
        self.panel_only()
        self.reattach()
        after = self.report["after"] = self.worker(returning=True)
        if not (before["ready_ns"] < self.report["absent_ns"] <= self.report["panel_ns"]
                and self.report["absent_ns"] - before["exit_ns"] <= 2_100_000_000
                and before["exit_ns"] <= self.report["panel_ns"] < self.report["returned_ns"] < after["ready_ns"]
                and after["exit_ns"] - after["ready_ns"] >= 20_000_000_000):
            raise RuntimeError("incomplete dock disconnect and return sequence")
        self.report["restart_ms"] = (after["ready_ns"] - self.report["returned_ns"]) / 1e6
        self.report["exit_ns"] = after["exit_ns"]
        self.phase("handover")


def main():
    os.umask(0o077)
    state = json.loads((HERE / "state.json").read_text())
    if (os.environ.get("VINO_SUPERVISED") != "1" or os.environ.get("VINO_TRIAL_DIR") != str(HERE)
            or not os.environ.get("NOTIFY_SOCKET") or not state.get("dock_cycle") or not state["dual"]
            or not state["panel_ready"] or not state["identity"]["serial"] or "dock_result" in state
            or state["gpu_check_args"][0] != str(HERE / "worker")):
        raise RuntimeError("expected a prepared, supervised dual dock cycle")
    try:
        with session_watch(HERE, state) as check_session:
            DockCycle(HERE, state, check_session).run()
    except Exception as error:
        state.setdefault("dock_result", {})["error"] = str(error)[:2048]
        raise
    finally:
        trial.save(HERE / "state.json", state)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"dock-cycle: {error}", file=sys.stderr)
        sys.exit(1)
