# SPDX-License-Identifier: GPL-2.0-or-later
"""Fake devices, real local descriptor transport. Never open a dock or DRM card."""
from contextlib import ExitStack
import errno
import hashlib
import importlib.util
import os
from pathlib import Path
import socket
import stat
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("broker", Path(__file__).with_name("daily_broker.py"))
broker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(broker)


def descriptors():
    return set(os.listdir("/proc/self/fd"))


class DeviceNodeTests(unittest.TestCase):
    def test_refuse_aliases_and_changed_device(self):
        path = Path("/fake/card0")
        node = SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=os.makedev(226, 0), st_ino=4, st_dev=12)
        other = SimpleNamespace(**dict(vars(node), st_ino=5))
        alias = SimpleNamespace(**dict(vars(node), st_mode=stat.S_IFLNK))
        with (patch.object(Path, "lstat", side_effect=[alias, node, node, node]),
              patch.object(os, "open", return_value=8) as opened,
              patch.object(os, "close") as closed,
              patch.object(os, "fstat", side_effect=[other, node])):
            for minor in (0, 2):
                with self.assertRaisesRegex(RuntimeError, "unexpected"), ExitStack() as stack:
                    broker._open_node(stack, path, 226, minor)
            opened.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "changed"), ExitStack() as stack:
                broker._open_node(stack, path, 226, 0)
            closed.assert_called_once_with(8)
            with ExitStack() as stack:
                self.assertEqual(broker._open_node(stack, path, 226, 0), 8)
                self.assertEqual(opened.call_args.args[1],
                                 os.O_RDWR | os.O_NOCTTY | os.O_CLOEXEC | os.O_NOFOLLOW)
            self.assertEqual(closed.call_count, 2)


class BrokerTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.drm = root / "drm"
        self.usb = root / "usb"
        self.module = root / "module"
        for key, path in [("DRM", self.drm), ("USB", self.usb), ("MODULE", self.module)]:
            self.enterContext(patch.object(broker, key, path))
        (self.module / "parameters").mkdir(parents=True)
        (self.module / "parameters/shared_capture_abi").write_text("2\n")
        (self.module / "srcversion").write_text("candidate\n")
        self.port = "8-1.2"
        self.dock = self.usb / self.port
        self.dock.mkdir(parents=True)
        self.identity = dict(instance=19, product="4307", serial=hashlib.sha256(b"test").hexdigest()[:12])
        for name, value in [("busnum", "8"), ("devnum", "19"), ("dev", "189:914"),
                            ("idVendor", "17e9"), ("idProduct", "4307"), ("serial", "test")]:
            (self.dock / name).write_text(value + "\n")
        for i in (0, 1):
            interface = self.usb / f"{self.port}:1.{i}"
            interface.mkdir()
            (interface / "bInterfaceNumber").write_text(f"{i:02x}\n")
        self.cards = []
        (root / "evdi").mkdir()
        for i in (0, 2):
            path = self.drm / f"card{i}"
            (path / "device").mkdir(parents=True)
            (path / "device/driver").symlink_to(root / "evdi")
            (path / "dev").write_text(f"226:{i}\n")
            connector = self.drm / f"card{i}-DVI-I-1"
            connector.mkdir()
            (connector / "status").write_text("disconnected\n")
            self.cards.append(dict(card=i, inode=path.stat().st_ino, connector=connector.name, driver="evdi"))
        self.state = dict(dock=self.port, identity=self.identity, dual_cards=self.cards, evdi_version="candidate")
        self.opened = {}
        self.attributes = {}
        self.acquires = []
        self.auth_error = errno.EACCES
        self.usb_error = self.acquire_error = None
        self.node = self.enterContext(patch.object(broker, "_open_node", self.open_node))
        self.ioctl = self.enterContext(patch.object(broker.fcntl, "ioctl", side_effect=self.handle_ioctl))

    def open_node(self, stack, path, major, minor):
        self.assertIn((str(path), major, minor), {
            ("/dev/bus/usb/008/019", 189, 914), ("/dev/dri/card0", 226, 0), ("/dev/dri/card2", 226, 2)})
        fd = os.memfd_create(path.name)
        stack.callback(os.close, fd)
        self.opened[path.name] = fd
        return fd

    def handle_ioctl(self, fd, op, arg):
        if op == 0x4004551e:
            self.assertEqual(fd, self.opened["019"])
            self.assertEqual(arg, struct.pack("=I", 3))
            if self.usb_error:
                raise OSError(self.usb_error, "privilege drop failed")
            return 0
        if op == 0x40046411:
            self.assertEqual(arg, bytes(4))
            if self.auth_error:
                raise OSError(self.auth_error, "AUTH_MAGIC")
            return 0
        self.assertEqual(op, 0xc0506445)
        self.assertEqual(len(arg), 80)
        self.assertEqual(bytes(arg), struct.pack("=IIii", 2, 0, -1, -1) + bytes(64))
        self.acquires.append(fd)
        if self.acquire_error:
            raise OSError(self.acquire_error, "ACQUIRE")
        first = os.memfd_create("image")
        second = os.memfd_create("sync")
        os.write(first, b"image")
        os.write(second, b"sync")
        values = dict(version=2, flags=0, buf=first, fence=second, width=1920, height=1080,
                      pitch=7680, fmt=int.from_bytes(b"XR24", "little"), offset=0, modifier=0,
                      size=8294400, token=123, reserved0=0, reserved1=0)
        values.update(self.attributes)
        struct.pack_into("=IIiiIIIIQQQQQQ", arg, 0, *values.values())
        return 0

    def worker(self):
        service = self.enterContext(broker.Broker(self.state))
        env = service.environment()
        self.assertEqual(set(env), {"VINO_USB_FD", "VINO_DRM_FD_0", "VINO_DRM_FD_2",
                                    "VINO_ACQUIRE_FD_0", "VINO_ACQUIRE_FD_2"})
        self.assertEqual(set(map(int, env.values())), set(service.pass_fds()))
        self.assertTrue(all(not os.get_inheritable(fd) for fd in service.pass_fds()))
        peers = [self.enterContext(socket.fromfd(int(env[f"VINO_ACQUIRE_FD_{i}"]),
                                                 socket.AF_UNIX, socket.SOCK_SEQPACKET)) for i in (0, 2)]
        for peer in peers:
            peer.settimeout(1)
        service.parent_started()
        self.assertEqual(service.pass_fds(), ())
        with self.assertRaises(OSError):
            os.fstat(int(env["VINO_USB_FD"]))
        return service, peers

    def test_notifications_share_the_wait_without_consuming_or_starving_requests(self):
        service, peers = self.worker()
        reader, writer = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        with reader, writer:
            service.watch_notifications(reader)
            self.assertFalse(service.poll(0))
            self.acquire_error = errno.EAGAIN
            for peer in peers:
                peer.sendmsg([b"A"])
            writer.send(b"WATCHDOG=1")
            self.assertTrue(service.poll(.1))
            self.assertEqual(reader.recv(64), b"WATCHDOG=1")
            for peer in peers:
                self.assertEqual(peer.recv(4), struct.pack("=i", errno.EAGAIN))
            self.assertFalse(service.poll(0))

    def test_abi_and_descriptor_order_on_both_channels(self):
        service, peers = self.worker()
        before = descriptors()
        for _ in range(30):
            for peer in peers:
                peer.sendmsg([b"A"])
            service.poll(.1)
            self.assertCountEqual(self.acquires[-2:], [self.opened["card0"], self.opened["card2"]])
            for peer in peers:
                data, rights, _, _ = peer.recvmsg(84, socket.CMSG_SPACE(8), socket.MSG_CMSG_CLOEXEC)
                self.assertEqual(len(rights), 1)
                level, kind, raw = rights[0]
                with ExitStack() as stack:
                    image, fence = struct.unpack("=ii", raw)
                    for fd in image, fence:
                        stack.callback(os.close, fd)
                        self.assertFalse(os.get_inheritable(fd))
                    self.assertEqual((level, kind), (socket.SOL_SOCKET, socket.SCM_RIGHTS))
                    self.assertEqual((os.pread(image, 5, 0), os.pread(fence, 4, 0)), (b"image", b"sync"))
                    self.assertEqual(len(data), 84)
                    self.assertEqual(struct.unpack_from("=iIIii", data), (0, 2, 0, -1, -1))
                    self.assertEqual(struct.unpack_from("=Q", data, 60), (123,))
        self.assertEqual(descriptors(), before)

    def test_eagain_or_device_error_has_no_rights_and_never_retries_in_broker(self):
        service, (client, _) = self.worker()
        for error in [errno.EAGAIN, errno.ENODEV, errno.EBUSY, errno.EPERM]:
            self.acquire_error = error
            client.sendmsg([b"A"])
            service.poll(.1)
            data, ancillary, _, _ = client.recvmsg(84, socket.CMSG_SPACE(8))
            self.assertEqual(data, struct.pack("=i", error))
            self.assertEqual(ancillary, [])
        self.assertEqual(self.acquires, [self.opened["card0"]] * 4)

    def control_reply(self, service, client, packet):
        self.ioctl.reset_mock()
        client.sendmsg([packet])
        service.poll(.1)
        data, ancillary, flags, _ = client.recvmsg(84, socket.CMSG_SPACE(8))
        self.assertEqual(ancillary, [])
        self.assertFalse(flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC))
        self.assertEqual(self.ioctl.call_count, 1)
        return data

    def test_update_reports_pending_or_ready_from_ioctl_return_value(self):
        service, (first, second) = self.worker()
        self.ioctl.side_effect = [0, 1, 2]
        for client, card, status in [(first, "card0", 0), (second, "card2", -1)]:
            self.assertEqual(self.control_reply(service, client, b"U"), struct.pack("=i", status))
            self.ioctl.assert_called_once_with(self.opened[card], 0xc0046441, bytes(4))
            self.assertIsInstance(self.ioctl.call_args.args[2], bytearray)
        with self.assertRaisesRegex(RuntimeError, "invalid EVDI update result"):
            self.control_reply(service, first, b"U")

    def test_release_forwards_only_the_token_to_the_selected_card(self):
        service, (_, client) = self.worker()
        self.ioctl.side_effect = None
        self.ioctl.return_value = 0
        token = 0xfedcba9876543210
        reply = self.control_reply(service, client, b"R" + struct.pack("=Q", token))
        self.assertEqual(reply, struct.pack("=i", 0))
        self.ioctl.assert_called_once_with(self.opened["card2"], 0xc0106446, struct.pack("=QII", token, 0, 0))

    def test_cursor_handle_limits_and_full_width_mapping_offset(self):
        service, (client, _) = self.worker()
        offset = 0x12345678000

        def map_cursor(fd, op, arg):
            self.assertEqual((fd, op), (self.opened["card0"], 0xc01064b3))
            self.assertIsInstance(arg, bytearray)
            self.assertEqual(arg, struct.pack("=IIQ", handle, 0, 0))
            struct.pack_into("=Q", arg, 8, offset)
            return 0

        self.ioctl.side_effect = map_cursor
        for handle in (1, 1024):
            reply = self.control_reply(service, client, b"M" + struct.pack("=I", handle))
            self.assertEqual(reply, struct.pack("=iQ", 0, offset))

    def test_control_errors_return_only_positive_errno_without_retrying(self):
        service, (client, _) = self.worker()
        for packet, error in [(b"U", errno.ENODEV), (b"R" + struct.pack("=Q", 1), errno.ESTALE),
                              (b"M" + struct.pack("=I", 1), errno.ENOENT)]:
            self.ioctl.side_effect = OSError(error, "ioctl failed")
            self.assertEqual(self.control_reply(service, client, packet), struct.pack("=i", error))

    def test_reject_worker_packets_with_extra_bytes_invalid_command_or_descriptors(self):
        service, (client, _) = self.worker()
        before = descriptors()
        self.ioctl.reset_mock()
        rights = [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack("=i", client.fileno()))]
        release = b"R" + struct.pack("=Q", 1)
        mapping = b"M" + struct.pack("=I", 1)
        invalid = [b"AB", b"B", b"UU", b"R", release[:-1], release + b"x", b"R" + bytes(8),
                   b"M", mapping[:-1], mapping + b"x", b"M" + bytes(4), b"M" + struct.pack("=I", 1025)]
        for extra, packets in [([], invalid), (rights, [b"A", b"U", release, mapping])]:
            for packet in packets:
                with self.subTest(packet=packet, rights=bool(extra)):
                    client.sendmsg([packet], extra)
                    with self.assertRaisesRegex(RuntimeError, "invalid capture request"):
                        service.poll(.1)
        self.assertEqual(descriptors(), before)
        self.ioctl.assert_not_called()

    def test_close_both_fds_if_result_corrupt_or_peer_disconnects_during_capture(self):
        service, (client, _) = self.worker()
        before = descriptors()
        for self.attributes in [dict(flags=5), dict(reserved1=1), dict(width=1), dict(token=0),
                                dict(modifier=1), dict(pitch=8001), dict(size=1), dict(offset=8)]:
            client.sendmsg([b"A"])
            with self.assertRaisesRegex(RuntimeError, "invalid EVDI"):
                service.poll(.1)
            self.assertEqual(descriptors(), before)
        self.attributes = {}

        def disconnect(fd, op, arg):
            self.handle_ioctl(fd, op, arg)
            client.close()

        self.ioctl.side_effect = disconnect
        client.sendmsg([b"A"])
        service.poll(.1)
        # Only the two ends of the closing channel should have disappeared.
        self.assertEqual(len(descriptors()), len(before) - 2)

    def test_closing_first_channel_still_services_final_acquire_on_second(self):
        service, (first, second) = self.worker()
        first.sendmsg([b"A"])
        first.close()  # POLLIN | POLLHUP. Its pending request must be discarded.
        second.sendmsg([b"A"])
        service.poll(.1)
        data, rights, _, _ = second.recvmsg(84, socket.CMSG_SPACE(8), socket.MSG_CMSG_CLOEXEC)
        with ExitStack() as stack:
            for fd in struct.unpack("=ii", rights[0][2]):
                stack.callback(os.close, fd)
            self.assertEqual(len(data), 84)
            self.assertEqual(self.acquires, [self.opened["card2"]])
        second.close()
        with self.assertRaises(EOFError):
            service.poll(.1)

    def test_finite_wait_and_stuck_peer_during_shutdown(self):
        service, (first, second) = self.worker()
        service.poll(0)
        for duration in [-1, 1.01, float("nan"), float("inf")]:
            with self.assertRaises(ValueError):
                service.poll(duration)
        second.close()
        with patch.object(broker.time, "monotonic", return_value=10) as clock:
            service.poll(.1)
            clock.return_value = 12.99
            self.acquire_error = errno.EAGAIN
            first.sendmsg([b"A"])
            service.poll(.1)
            self.assertEqual(first.recvmsg(4)[0], struct.pack("=i", errno.EAGAIN))
            clock.return_value = 13
            first.sendmsg([b"A"])
            with self.assertRaisesRegex(RuntimeError, "three seconds"):
                service.poll(.1)
            self.assertEqual(self.acquires, [self.opened["card0"]])

    def test_subprocess_stall_with_outstanding_capture_then_death_drops_every_fd(self):
        before = descriptors()
        script = """
import os, signal
os.write(int(os.environ['VINO_ACQUIRE_FD_2']), b'A')
signal.pause()
"""
        with broker.Broker(self.state) as service:
            with subprocess.Popen([sys.executable, "-I", "-c", script],
                                  env=service.environment(), pass_fds=service.pass_fds()) as child:
                try:
                    service.parent_started()
                    service.poll(1)
                    self.assertEqual(self.acquires, [self.opened["card2"]])
                    service.poll(.005)
                finally:
                    child.kill()
                    child.wait(timeout=2)
                with self.assertRaises(EOFError):
                    service.poll(.1)
        self.assertEqual(descriptors(), before)

    def test_partial_startup_failures_close_fds(self):
        before = descriptors()
        self.usb_error = errno.ENOTTY
        with self.assertRaises(OSError), broker.Broker(self.state):
            self.fail("failed to restrict USB")
        self.usb_error = None
        for self.auth_error in [None, errno.EINVAL, errno.EPERM]:
            with self.assertRaises((OSError, RuntimeError)), broker.Broker(self.state):
                self.fail("unexpected DRM master probe")
        self.auth_error = errno.EACCES
        self.cards[1]["inode"] += 1
        with self.assertRaisesRegex(RuntimeError, "changed"), broker.Broker(self.state):
            self.fail("stale card inode")
        self.assertEqual(descriptors(), before)

    def test_invalid_sysfs_selections_fail_closed(self):
        for key, value in [("dock", "../../elsewhere"), ("evdi_version", "stale"),
                           ("dual_cards", self.cards[:1] * 2), ("identity", dict(self.identity, serial=None))]:
            with self.assertRaises(RuntimeError), broker.Broker(dict(self.state, **{key: value})):
                self.fail("invalid selection accepted")
        for path, bad in [(self.dock / "devnum", "21"), (self.dock / "dev", "189:7"),
                          (self.dock / "idProduct", "1234"), (self.dock / "idVendor", "9999"),
                          (self.module / "parameters/shared_capture_abi", "1"),
                          (self.drm / "card2-DVI-I-1/status", "connected")]:
            original = path.read_text()
            path.write_text(bad)
            with self.assertRaises(RuntimeError), broker.Broker(self.state):
                self.fail(f"accepted {path}")
            path.write_text(original)
        (self.usb / f"{self.port}:1.0/driver").symlink_to(self.dock)
        with self.assertRaisesRegex(RuntimeError, "busy"), broker.Broker(self.state):
            self.fail("display interface still claimed")
