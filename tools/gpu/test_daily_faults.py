# SPDX-License-Identifier: GPL-2.0-or-later
"""Exercise Vino's daily supervisor with sockets and locked temporary files.

Ordinary unittest discovery stays local. Run the additional watchdog and
ExecStopPost checks as the desktop user with
    /usr/bin/python3 -I -S tools/gpu/test_daily_faults.py --systemd
These use disposable user units. No real dock, display service or GPU is used.
"""
from contextlib import ExitStack
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve()
PYTHON = ["/usr/bin/python3", "-I", "-S"]
READY = "READY=1\nWATCHDOG=1"
WATCHDOG = "WATCHDOG=1"
DEVICES = ("usb", "card0", "card2")
STOP_CASES = ("manual-stop", "stuck-stop")
CASES = ("normal", "early-exit", "crash", "protocol", "startup-hang", "hang", "broker-killed", *STOP_CASES)
BAD_NOTIFY = ("unrelated", "malformed", "duplicate", "out-of-order")
LEASES = ("image0", "fence0", "image2", "fence2")


def module(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPT.with_name(name + ".py"))
    obj = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(obj)
    return obj


def worker(case, directory):
    """The process being monitored. It can only talk to the test supervisor."""
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    if case == "early-exit":
        return 7
    if case in STOP_CASES:
        signal.signal(signal.SIGTERM, stop)
    if case in ("startup-hang", "hang", "broker-killed"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if case == "startup-hang":
        time.sleep(12)
        return 8
    with ExitStack() as stack, socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
        leases = []

        def release_frames():
            for channel, token in leases:
                channel.send(b"R" + token)
                if channel.recv(5) != bytes(4):
                    raise RuntimeError("mock frame release failed")

        if case != "forged":
            # Hold both fake frames and fences through any fault. An inherited
            # handle that outlives either process must prevent handback.
            for i in (0, 2):
                device = stack.enter_context(socket.socket(fileno=int(os.environ[f"VINO_ACQUIRE_FD_{i}"])))
                device.settimeout(2)
                device.send(b"U")
                if device.recv(5) != struct.pack("=i", -1):
                    raise RuntimeError("mock update was not ready")
                device.send(b"A")
                data, rights, flags, _ = socket.recv_fds(device, 84, 2)
                for fd in rights:
                    stack.callback(os.close, fd)
                if flags or len(data) != 84 or data[:4] != bytes(4) or len(rights) != 2:
                    raise RuntimeError("incomplete mock capture")
                leases.append((device, data[60:68]))

        def send(message):
            sender.sendto(message.encode(), str(directory / "notify"))

        if case == "malformed":
            send(READY + "\nMAINPID=1")
        elif case == "out-of-order":
            send(WATCHDOG)
        elif case == "duplicate":
            send(READY)
            send(READY)
        elif case == "unrelated":
            # A helper with the same UID cannot report readiness for its parent.
            subprocess.run([*PYTHON, SCRIPT, "forged", directory], check=True, timeout=2)
        elif case == "forged":
            send(READY)
            return 0
        else:
            send(READY)
        if case in BAD_NOTIFY:
            time.sleep(1)
            return 0
        if case in ("hang", "broker-killed"):
            time.sleep(12)
            return 8
        if case in STOP_CASES:
            deadline = time.monotonic() + 8
            while not stopping and time.monotonic() < deadline:
                time.sleep(.05)
            if not stopping:
                return 12
            (directory / "stop-received").touch()
            if case == "stuck-stop":
                time.sleep(12)
                return 13
            release_frames()
            return 0
        # Synchronise on the monitor forwarding readiness so an early EOF
        # cannot be mistaken for a crash after entering steady state.
        deadline = time.monotonic() + 2
        while not (directory / "ready").exists():
            if time.monotonic() >= deadline:
                return 9
            time.sleep(.02)
        if case == "crash":
            os.kill(os.getpid(), signal.SIGKILL)
        if case == "protocol":
            device.send(b"A!")
            time.sleep(1)
            return 10
        send(WATCHDOG)
        while not (directory / "heartbeat").exists():
            if time.monotonic() >= deadline:
                return 11
            time.sleep(.02)
        release_frames()
    return 0


def locked_file(stack, path):
    file = stack.enter_context(path.open("ab"))
    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return file.fileno()


def simulate(case, directory, *, unit=False):
    """Use the production broker and monitor except hardware opens and telemetry."""
    daily = module("daily")
    broker = module("daily_broker")
    state = dict(dock="fake", identity={}, evdi_version="fake",
                 dual_cards=[dict(card=i, inode=i + 1) for i in (0, 2)])
    notify = daily.trial.notify

    def record(message):
        if unit:
            notify(message)
        if message == READY:
            (directory / "ready").touch(exist_ok=False)
            if unit and case == "broker-killed":
                os.kill(os.getpid(), signal.SIGKILL)
        elif message == WATCHDOG:
            (directory / "heartbeat").touch()
        else:
            raise AssertionError(f"unexpected notification {message!r}")

    cards = {}

    def card(stack, selected, _version):
        fd = locked_file(stack, directory / f"card{selected['card']}")
        cards[fd] = selected["card"]
        return fd

    def capture_ioctl(fd, op, frame):
        i = cards[fd]
        if op == broker.REQUEST_UPDATE and frame == bytes(4):
            return 1
        if op == broker.RELEASE and frame == struct.pack("=QII", i + 1, 0, 0):
            return 0
        if op != broker.ACQUIRE:
            raise AssertionError("unexpected ioctl")
        handles = []
        for kind in ("image", "fence"):
            handle = os.open(directory / f"{kind}{i}", os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            handles.append(handle)
        broker.FRAME.pack_into(frame, 0, 2, 0, *handles, 1920, 1080, 7680, broker.XRGB8888,
                               0, 0, 8294400, i + 1, 0, 0)

    with ExitStack() as stack:
        stack.enter_context(patch.object(broker, "_open_card", card))
        stack.enter_context(patch.object(broker, "_open_usb",
                                         lambda stack, *_: locked_file(stack, directory / "usb")))
        stack.enter_context(patch.object(broker.fcntl, "ioctl", capture_ioctl))
        stack.enter_context(patch.object(daily.trial, "notify", record))
        metrics = stack.enter_context(patch.object(daily.daily_metrics, "Metrics"))
        metrics.return_value.summary.return_value = {}
        channel = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM))
        channel.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        channel.bind(str(directory / "notify"))
        channel.setblocking(False)
        devices = stack.enter_context(broker.Broker(state))
        (directory / "owner").write_text("vino")
        child = subprocess.Popen([*PYTHON, SCRIPT, case, directory], env=devices.environment(),
                                 pass_fds=devices.pass_fds(), stdin=subprocess.DEVNULL)
        try:
            if unit and case in STOP_CASES:
                # Simulate the supervisor forwarding ExecStop to its worker.
                # In stuck-stop both processes must be killed by systemd.
                signal.signal(signal.SIGTERM, lambda *_: child.terminate())
            devices.parent_started()
            try:
                code = daily.monitor(child, devices, channel, directory, 6)
            except RuntimeError as error:
                (directory / "error").write_text(str(error))
                return 1
            return code
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=2)
            (directory / "child-exit").write_text(str(child.returncode))


def handback(directory):
    # A file lock follows each inherited open file description. Taking all
    # locks proves both processes have released their copies of the handles.
    with ExitStack() as stack:
        leased = LEASES if (directory / "ready").exists() else ()
        for name in DEVICES + leased:
            if not (directory / name).is_file():
                raise RuntimeError(f"{name} was never opened")
            locked_file(stack, directory / name)
        if (directory / "owner").read_text() != "vino":
            raise RuntimeError("unexpected or repeated simulated handback")
        (directory / "owner").write_text("stock")
        with (directory / "recovery.tmp").open("x") as record:
            json.dump({k: os.environ.get(k) for k in ("SERVICE_RESULT", "EXIT_CODE", "EXIT_STATUS")}, record)
        (directory / "recovery.tmp").replace(directory / "recovery.json")


class DailyFaultTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
            try:
                channel.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
            except PermissionError as error:
                raise unittest.SkipTest("the sandbox blocks Unix socket credentials") from error

    def exercise(self, case, *, ready):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            directory = Path(tmp)
            code = simulate(case, directory)
            handback(directory)
            self.assertEqual((directory / "owner").read_text(), "stock")
            self.assertEqual((directory / "ready").exists(), ready, case)
            self.assertEqual((directory / "heartbeat").exists(), case == "normal")
            self.assertEqual(code == 0, case == "normal")
            if case == "protocol":
                self.assertIn("invalid capture request", (directory / "error").read_text())
            if case in BAD_NOTIFY:
                self.assertIn("worker notification", (directory / "error").read_text())
            if case == "crash":
                self.assertEqual((directory / "child-exit").read_text(), str(-signal.SIGKILL))

    def test_normal_exit_releases_all_handles(self):
        self.exercise("normal", ready=True)

    def test_worker_exit_before_readiness(self):
        self.exercise("early-exit", ready=False)

    def test_worker_crash_after_readiness(self):
        self.exercise("crash", ready=True)

    def test_bad_broker_message_fails_closed(self):
        self.exercise("protocol", ready=True)

    def test_other_process_cannot_claim_readiness(self):
        self.exercise("unrelated", ready=False)

    def test_only_exact_worker_messages_are_accepted(self):
        self.exercise("malformed", ready=False)

    def test_watchdog_requires_readiness_first(self):
        self.exercise("out-of-order", ready=False)

    def test_cannot_claim_readiness_twice(self):
        self.exercise("duplicate", ready=True)


def systemd_case(case):
    with tempfile.TemporaryDirectory(prefix="vino-daily-test-", dir="/tmp") as tmp:
        directory = Path(tmp)
        # Keep the unit name and ExecStopPost arguments independent of the
        # checkout path, including any spaces or systemd specifiers in it.
        properties = ["Type=notify", "NotifyAccess=main", "Restart=no", "KillMode=control-group",
                      "LimitCORE=0", "WatchdogSec=2s", "WatchdogSignal=SIGKILL", "TimeoutStartSec=4s",
                      "KillSignal=SIGKILL",
                      "TimeoutStopSec=5s", "TimeoutAbortSec=1s", "RuntimeMaxSec=8s",
                      f"ExecStop=/usr/bin/python3 -I -S test_daily_faults.py graceful {tmp}",
                      f"ExecStopPost=/usr/bin/python3 -I -S test_daily_faults.py handback {tmp}"]
        args = ["/usr/bin/systemd-run", "--user", "--collect", "--wait", "--quiet", "--no-ask-password",
                "--unit", directory.name, "--working-directory", str(SCRIPT.parent)]
        for prop in properties:
            args.extend(["--property", prop])
        if case in STOP_CASES:
            args.remove("--wait")  # Wait only for Type=notify readiness.
        result = subprocess.run([*args, "--", *PYTHON, SCRIPT, "simulate", case, tmp],
                                capture_output=True, text=True, timeout=22)
        if case in STOP_CASES:
            result.check_returncode()
            result = subprocess.run(["/usr/bin/systemctl", "--user", "stop", directory.name + ".service"],
                                    capture_output=True, text=True, timeout=15, check=True)
            if not (directory / "stop-received").exists():
                raise RuntimeError(f"{case} worker did not receive the graceful stop")
            if (directory / "child-exit").exists() != (case == "manual-stop"):
                raise RuntimeError(f"{case} expected a different worker termination")
        record = directory / "recovery.json"
        # With a startup failure systemd-run can return as soon as the start
        # job fails. ExecStopPost may still be acquiring the device locks.
        deadline = time.monotonic() + 3
        while not record.is_file() and time.monotonic() < deadline:
            time.sleep(.05)
        if not record.is_file() or (directory / "owner").read_text() != "stock":
            raise RuntimeError(f"{case} missing simulated handback. {result.stderr}")
        outcome = json.loads(record.read_text())
        expected = {"normal": "success", "broker-killed": "signal", "startup-hang": "timeout",
                    "manual-stop": "success", "stuck-stop": "signal", "hang": "watchdog"}.get(case, "exit-code")
        if outcome["SERVICE_RESULT"] != expected or (result.returncode == 0) != (case in ("normal", *STOP_CASES)):
            raise RuntimeError(f"{case} unexpected service result {outcome}. {result.stderr}")
        if (directory / "ready").exists() != (case not in ("early-exit", "startup-hang")):
            raise RuntimeError(f"{case} missing or premature readiness")
        if case == "broker-killed" and outcome["EXIT_STATUS"] != "KILL":
            raise RuntimeError(f"expected a supervisor SIGKILL, got {outcome}")
        print(f"{case} passed ({expected}). Simulated handback completed.", flush=True)


if __name__ == "__main__":
    args = sys.argv[1:]
    if args == ["--systemd"]:
        if os.geteuid() == 0:
            sys.exit("Run the simulated service tests as the desktop user")
        for case in CASES:
            systemd_case(case)
    elif args[:1] == ["simulate"] and len(args) == 3 and args[1] in CASES:
        sys.exit(simulate(args[1], Path(args[2]), unit=True))
    elif args[:1] == ["handback"] and len(args) == 2:
        handback(Path(args[1]))
    elif args[:1] == ["graceful"] and len(args) == 2:
        module("daily").graceful()
    elif len(args) == 2 and args[0] in (*CASES, *BAD_NOTIFY, "forged"):
        sys.exit(worker(args[0], Path(args[1])))
    else:
        unittest.main()
