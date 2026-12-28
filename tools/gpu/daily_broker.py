# SPDX-License-Identifier: GPL-2.0-or-later
"""Broker EVDI capture on two fixed files for one supervised desktop worker.

Enter after the supervisor confirms DisplayLink released the selected devices.
The worker is trusted with the display contents, including potentially writable
DMA-bufs. It must finish GPU reads before requesting RELEASE from the broker.
On any protocol failure stop the worker and close the broker before handback.
"""
from contextlib import ExitStack
import errno
import fcntl
import hashlib
import math
import os
from pathlib import Path
import re
import select
import socket
import stat
import struct
import time


DRM = Path("/sys/class/drm")
USB = Path("/sys/bus/usb/devices")
MODULE = Path("/sys/module/evdi")

# Linux x86-64 UAPI. Keep ACQUIRE and RELEASE in sync with evdi-shared-capture.h.
AUTH_MAGIC = 0x40046411
DROP_PRIVILEGES = 0x4004551E
REQUEST_UPDATE = 0xC0046441
ACQUIRE = 0xC0506445
RELEASE = 0xC0106446
MAP_DUMB = 0xC01064B3
MAX_CURSOR_HANDLE = 1024  # Match CursorObjects::MAX_HANDLE in revdi/library.
FRAME = struct.Struct("=IIiiIIIIQQQQQQ")
REQUEST = FRAME.pack(2, 0, -1, -1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
XRGB8888 = int.from_bytes(b"XR24", "little")


def _open_node(stack, path, major, minor):
    expected = os.makedev(major, minor)
    before = path.lstat()
    if not stat.S_ISCHR(before.st_mode) or before.st_rdev != expected:
        raise RuntimeError(f"unexpected device node at {path}")
    fd = os.open(path, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NOCTTY)
    stack.callback(os.close, fd)
    after = os.fstat(fd)
    if fd < 3 or not os.path.samestat(before, after) or after.st_rdev != expected:
        raise RuntimeError(f"device changed while opening {path}")
    return fd


def _check_card(card, version):
    number = card["card"]
    name = card["connector"]
    if (type(number) is not int or not 0 <= number < 64 or card["driver"] != "evdi"
            or not re.fullmatch(rf"card{number}-[A-Za-z0-9-]+", name)):
        raise RuntimeError("invalid EVDI selection")
    device = DRM / f"card{number}"
    if ((MODULE / "srcversion").read_text().strip() != version
            or (MODULE / "parameters/shared_capture_abi").read_text().strip() != "2"
            or device.stat().st_ino != card["inode"]
            or (device / "device/driver").resolve(strict=True).name != "evdi"
            or (device / "dev").read_text().strip() != f"226:{number}"
            or (DRM / name / "status").read_text().strip() != "disconnected"):
        raise RuntimeError(f"EVDI card {number} is busy or changed")


def _open_card(stack, card, version):
    _check_card(card, version)
    number = card["card"]
    fd = _open_node(stack, Path(f"/dev/dri/card{number}"), 226, number)
    _check_card(card, version)
    # AUTH_MAGIC with magic zero returns EACCES only on a non-master file.
    try:
        fcntl.ioctl(fd, AUTH_MAGIC, bytes(4))
    except OSError as error:
        if error.errno == errno.EACCES:
            return fd
        raise
    raise RuntimeError("cannot confirm non-master EVDI file")


def _usb_address(port, identity):
    if not re.fullmatch(r"[1-9][0-9]{0,2}-[1-9][0-9]{0,2}(?:\.[1-9][0-9]{0,2}){0,6}", port):
        raise RuntimeError("invalid USB port")
    dock = USB / port
    bus = int((dock / "busnum").read_text())
    address = int((dock / "devnum").read_text())
    minor = (bus - 1) * 128 + address - 1
    serial = (dock / "serial").read_text().strip() if (dock / "serial").exists() else ""
    fingerprint = hashlib.sha256(serial.encode()).hexdigest()[:12] if serial else None
    if (not 1 <= bus <= 255 or not port.startswith(f"{bus}-") or not 1 <= address <= 127
            or (dock / "dev").read_text().strip() != f"189:{minor}"
            or (dock / "idVendor").read_text().strip() != "17e9"
            or (dock / "idProduct").read_text().strip() != "4307"
            or identity != dict(product="4307", instance=address, serial=fingerprint)):
        raise RuntimeError("Ella dock changed during handover")
    for i in (0, 1):
        interface = USB / f"{port}:1.{i}"
        if (int((interface / "bInterfaceNumber").read_text(), 16) != i
                or os.path.lexists(interface / "driver")):
            raise RuntimeError("Ella display interface is busy or changed")
    return Path(f"/dev/bus/usb/{bus:03}/{address:03}"), minor


def _open_usb(stack, port, identity):
    path, minor = _usb_address(port, identity)
    fd = _open_node(stack, path, 189, minor)
    if _usb_address(port, identity) != (path, minor):
        raise RuntimeError("USB device changed while opening")
    # Irreversibly restrict interface claims on this file to display and control.
    fcntl.ioctl(fd, DROP_PRIVILEGES, struct.pack("=I", 0b11))
    return fd


def _control(drm, request):
    # Keep recurring ioctls in the same process as ACQUIRE. Switching the
    # shared DRM file's PID can wait for an RCU grace period on every frame.
    if request == b"U":
        # A mutable buffer makes ioctl return the driver's readiness result.
        ready = fcntl.ioctl(drm, REQUEST_UPDATE, bytearray(4))
        if ready not in (0, 1):
            raise RuntimeError("invalid EVDI update result")
        return struct.pack("=i", -ready)  # Positive statuses are errno values.
    if len(request) == 9 and request[:1] == b"R":
        token, = struct.unpack_from("=Q", request, 1)
        if token:
            fcntl.ioctl(drm, RELEASE, struct.pack("=QII", token, 0, 0))
            return bytes(4)
    if len(request) == 5 and request[:1] == b"M":
        handle, = struct.unpack_from("=I", request, 1)
        if 1 <= handle <= MAX_CURSOR_HANDLE:
            mapping = bytearray(struct.pack("=IIQ", handle, 0, 0))
            fcntl.ioctl(drm, MAP_DUMB, mapping)
            offset, = struct.unpack_from("=Q", mapping, 8)
            return struct.pack("=iQ", 0, offset)
    raise RuntimeError("invalid capture request")


def _serve(channel, drm):
    # The longest request is RELEASE. A zero ancillary buffer discards any
    # incoming SCM_RIGHTS in the kernel.
    request, _, flags, _ = channel.recvmsg(9, 0)
    if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
        raise RuntimeError("invalid capture request")
    if not request:
        raise EOFError("capture worker disconnected")
    if request == b"A":
        return _acquire(channel, drm)
    try:
        reply = _control(drm, request)
    except OSError as error:
        reply = struct.pack("=i", error.errno)
    if channel.sendmsg([reply], [], socket.MSG_NOSIGNAL) != len(reply):
        raise RuntimeError("short capture reply")


def _acquire(channel, drm):
    frame = bytearray(REQUEST)
    try:
        fcntl.ioctl(drm, ACQUIRE, frame)
    except OSError as error:
        # In particular EAGAIN goes back to the capture thread for its normal
        # retry scheduling. Never spin waiting for a frame in the broker.
        if channel.sendmsg([struct.pack("=i", error.errno)], [], socket.MSG_NOSIGNAL) != 4:
            raise RuntimeError("short capture error reply")
        return
    (version, flags, buf, fence, width, height, pitch, fmt, offset, modifier,
     size, token, reserved0, reserved1) = FRAME.unpack(frame)
    try:
        if (buf < 3 or fence < 3 or buf == fence or os.get_inheritable(buf)
                or os.get_inheritable(fence) or version != 2 or flags or not token
                or reserved0 or reserved1 or offset or modifier or fmt != XRGB8888
                or (width, height) != (1920, 1080) or not 7680 <= pitch <= 8192
                or pitch % 4 or not pitch * 1080 <= size <= pitch * 1088 + 65535):
            raise RuntimeError("invalid EVDI capture result")
        struct.pack_into("=ii", frame, 8, -1, -1)
        rights = [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack("=ii", buf, fence))]
        if channel.sendmsg([bytes(4), frame], rights, socket.MSG_NOSIGNAL) != 4 + FRAME.size:
            raise RuntimeError("short capture reply")
    finally:
        for fd in {buf, fence}:
            if fd >= 3:
                os.close(fd)


class Broker:
    """Single-use context. Pass the prepared descriptors only to the worker."""

    def __init__(self, state):
        self._state = state
        self._resources = ExitStack()
        self._child = ExitStack()
        self._channels = {}
        self._drain_until = None
        self._poll = select.poll()
        self._notify_fd = None
        self._fds = {}

    def __enter__(self):
        state, self._state = self._state, None
        cards = state["dual_cards"]
        if len(cards) != 2 or any(cards[0][k] == cards[1][k] for k in ("card", "inode")):
            raise RuntimeError("expected two distinct EVDI cards")
        with ExitStack() as resources:
            resources.enter_context(self._child)
            self._fds["VINO_USB_FD"] = _open_usb(self._child, state["dock"], state["identity"])
            for card in cards:
                drm = _open_card(resources, card, state["evdi_version"])
                server, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                resources.enter_context(server)
                self._child.enter_context(client)
                server.setblocking(False)
                self._channels[server.fileno()] = (server, drm)
                self._poll.register(server, select.POLLIN)
                self._fds[f'VINO_DRM_FD_{card["card"]}'] = drm
                self._fds[f'VINO_ACQUIRE_FD_{card["card"]}'] = client.fileno()
            self._resources = resources.pop_all()
        return self

    def environment(self):
        return {name: str(value) for name, value in self._fds.items()}

    def pass_fds(self):
        return tuple(self._fds.values())

    def parent_started(self):
        """Close child-only copies promptly after Popen so a crash signals EOF."""
        self._fds.clear()
        self._child.close()

    def watch_notifications(self, channel):
        """Wake the supervisor on a datagram without reading it in the broker."""
        self._notify_fd = channel.fileno()
        self._poll.register(channel, select.POLLIN)

    def poll(self, timeout):
        """Serve at most one request per card and report pending notifications."""
        if not 0 <= timeout <= 1:
            raise ValueError("expected a timeout of at most one second")
        if not self._channels:
            raise EOFError("capture worker disconnected")
        if self._drain_until is not None:
            timeout = min(timeout, max(0, self._drain_until - time.monotonic()))
        notified = False
        for fd, flags in self._poll.poll(math.ceil(timeout * 1000)):
            if fd == self._notify_fd:
                if flags != select.POLLIN:
                    raise RuntimeError("worker notification socket failed")
                notified = True
                continue
            # An abrupt exit can report POLLIN and POLLERR alongside POLLHUP.
            # Never acquire a new frame for a peer that cannot receive it.
            if not flags & select.POLLHUP:
                if flags != select.POLLIN:
                    raise RuntimeError("capture socket failed")
                if self._drain_until is not None and time.monotonic() >= self._drain_until:
                    break
                try:
                    _serve(*self._channels[fd])
                    continue
                except (EOFError, BrokenPipeError, ConnectionResetError):
                    pass  # The peer closed after poll returned.
            # The two capture threads may exit independently. Keep servicing
            # a final request on the other card while the worker joins them.
            self._poll.unregister(fd)
            channel, _ = self._channels.pop(fd)
            channel.close()
            if not self._channels:
                raise EOFError("capture worker disconnected")
            self._drain_until = time.monotonic() + 3
        if self._drain_until is not None and time.monotonic() >= self._drain_until:
            raise RuntimeError("second capture channel did not close within three seconds")
        return notified

    def __exit__(self, *exc):
        self._fds.clear()
        self._resources.close()
