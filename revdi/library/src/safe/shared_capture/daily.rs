// SPDX-License-Identifier: LGPL-2.1-or-later
//! Keep the daily worker's recurring DRM ioctls in the supervisor. Switching
//! processes on the same open DRM file can wait for an RCU grace period.

use super::{AcquireFrame, Error};
use crate::safe::MAX_DEVICE_INDEX;
use std::collections::{BTreeMap, BTreeSet};
use std::fs::File;
use std::io;
use std::mem::{size_of, size_of_val};
use std::os::fd::{AsRawFd, FromRawFd, IntoRawFd, OwnedFd, RawFd};
use std::os::unix::fs::{FileTypeExt, MetadataExt};
use std::sync::{Mutex, OnceLock};

type Card = (OwnedFd, OwnedFd);
static CARDS: OnceLock<Mutex<BTreeMap<i32, Card>>> = OnceLock::new();

fn descriptor(value: &str) -> io::Result<RawFd> {
    value
        .parse::<RawFd>()
        .ok()
        .filter(|&fd| fd > 2 && value.bytes().all(|b| b.is_ascii_digit()))
        .ok_or_else(|| io::Error::other("expected an inherited descriptor above stderr"))
}

fn validate_drm(index: i32, drm: OwnedFd) -> io::Result<OwnedFd> {
    let file = File::from(drm);
    let actual = file.metadata()?;
    let expected = std::fs::metadata(format!("/dev/dri/card{index}"))?;
    let fd = file.as_raw_fd();
    // SAFETY: F_GETFL takes no further arguments. The file remains open.
    let flags = unsafe { libc::fcntl(fd, libc::F_GETFL) };
    if !actual.file_type().is_char_device()
        || (actual.dev(), actual.ino(), actual.rdev())
            != (expected.dev(), expected.ino(), expected.rdev())
        || flags < 0
        || flags & libc::O_ACCMODE != libc::O_RDWR
        || crate::drm_is_master(fd)
    {
        return Err(io::Error::other(
            "expected the selected non-master DRM file",
        ));
    }
    Ok(file.into())
}

fn validate_socket(fd: RawFd) -> io::Result<()> {
    let mut kind = 0i32;
    let mut len = size_of_val(&kind) as libc::socklen_t;
    // SAFETY: both output buffers have the indicated sizes.
    unsafe {
        if libc::getsockopt(
            fd,
            libc::SOL_SOCKET,
            libc::SO_TYPE,
            (&mut kind as *mut i32).cast(),
            &mut len,
        ) < 0
            || kind != libc::SOCK_SEQPACKET
        {
            return Err(io::Error::other(
                "expected a SOCK_SEQPACKET capture channel",
            ));
        }
        let mut address: libc::sockaddr_storage = std::mem::zeroed();
        len = size_of_val(&address) as libc::socklen_t;
        if libc::getpeername(
            fd,
            (&mut address as *mut libc::sockaddr_storage).cast(),
            &mut len,
        ) < 0
            || i32::from(address.ss_family) != libc::AF_UNIX
        {
            return Err(io::Error::other(
                "expected a connected Unix capture channel",
            ));
        }
    }
    Ok(())
}

/// Claim the supervisor's per-card DRM and capture descriptors before starting
/// capture threads or spawning any helper. Each card may be opened only once.
///
/// # Safety
/// The supervisor must have transferred exclusive ownership of the numbered
/// descriptors to this process. No other Rust object may own these numbers.
/// On error the worker must exit without spawning additional processes.
pub unsafe fn initialise_daily(cards: &[i32]) -> io::Result<()> {
    if std::env::var("VINO_DAILY").as_deref() != Ok("1")
        || CARDS.get().is_some()
        || cards.len() != 2
        || cards[0] == cards[1]
    {
        return Err(io::Error::other(
            "expected two fresh daily capture channels",
        ));
    }
    let mut seen = BTreeSet::new();
    let mut channels = BTreeMap::new();
    for &index in cards {
        if !(0..MAX_DEVICE_INDEX).contains(&index) {
            return Err(io::Error::other("invalid daily card index"));
        }
        let mut adopt = |key: &str| -> io::Result<OwnedFd> {
            let name = format!("VINO_{key}_FD_{index}");
            let raw = descriptor(&std::env::var(&name).map_err(|_| io::Error::other(name))?)?;
            if !seen.insert(raw) {
                return Err(io::Error::other("duplicate daily descriptor"));
            }
            // SAFETY: F_SETFD accepts an integer and cannot close the file.
            if unsafe { libc::fcntl(raw, libc::F_SETFD, libc::FD_CLOEXEC) } < 0 {
                return Err(io::Error::last_os_error());
            }
            // SAFETY: unique, open and transferred by the supervisor.
            Ok(unsafe { OwnedFd::from_raw_fd(raw) })
        };
        let drm = validate_drm(index, adopt("DRM")?)?;
        let socket = adopt("ACQUIRE")?;
        validate_socket(socket.as_raw_fd())?;
        channels.insert(index, (drm, socket));
    }
    CARDS
        .set(Mutex::new(channels))
        .map_err(|_| io::Error::other("daily channels already claimed"))
}

pub(in crate::safe) fn take(index: i32) -> Result<Option<Card>, Error> {
    match CARDS.get() {
        Some(cards) => cards
            .lock()
            .map_err(|_| Error::OpenDevice(index))?
            .remove(&index)
            .map(Some)
            .ok_or(Error::OpenDevice(index)),
        None if std::env::var_os("VINO_DAILY").is_some() => Err(Error::OpenDevice(index)),
        None => Ok(None),
    }
}

fn iovec<T: ?Sized>(value: &mut T) -> libc::iovec {
    libc::iovec {
        iov_base: (value as *mut T).cast(),
        iov_len: size_of_val(value),
    }
}

/// Each card has one outstanding request. Only a broker response may report
/// retryable EAGAIN. Shut down on transport failure so even a cleanup request
/// cannot read a late reply to the previous call.
///
/// # Safety
/// `msg` must describe valid writable buffers for recvmsg. The caller must
/// collect any delivered rights even on a malformed or truncated packet.
unsafe fn exchange(socket: &OwnedFd, request: &[u8], msg: &mut libc::msghdr) -> Result<usize, i32> {
    let fd = socket.as_raw_fd();
    let fail = |errno| {
        libc::shutdown(fd, libc::SHUT_RDWR);
        Err(errno)
    };
    if libc::send(
        fd,
        request.as_ptr().cast(),
        request.len(),
        libc::MSG_DONTWAIT | libc::MSG_NOSIGNAL,
    ) != request.len() as isize
    {
        return fail(libc::EIO);
    }
    let mut poll = libc::pollfd {
        fd,
        events: libc::POLLIN,
        revents: 0,
    };
    match libc::poll(&mut poll, 1, 500) {
        1 if poll.revents & libc::POLLIN != 0 => (),
        0 => return fail(libc::ETIMEDOUT),
        _ => return fail(libc::EIO),
    }
    let n = libc::recvmsg(fd, msg, libc::MSG_CMSG_CLOEXEC | libc::MSG_DONTWAIT);
    if n < 0 {
        return fail(libc::EIO);
    }
    Ok(n as usize)
}

// A status word followed by the requested payload on success. Only
// REQUEST_UPDATE can report an immediately ready frame (status -1).
fn command(socket: &OwnedFd, request: &[u8], payload: &mut [u8]) -> Result<bool, i32> {
    let mut status = 0i32;
    let mut iov = [iovec(&mut status), iovec(payload)];
    // SAFETY: the status and payload buffers live across recvmsg. Zero
    // ancillary space lets Linux discard any rights and report MSG_CTRUNC.
    let mut msg: libc::msghdr = unsafe { std::mem::zeroed() };
    msg.msg_iov = iov.as_mut_ptr();
    msg.msg_iovlen = iov.len();
    let n = unsafe { exchange(socket, request, &mut msg)? };
    if msg.msg_flags & (libc::MSG_TRUNC | libc::MSG_CTRUNC) != 0 {
        return Err(libc::EPROTO);
    }
    match (status, n) {
        (0, len) if len == 4 + payload.len() => Ok(false),
        (-1, 4) if request == b"U" => Ok(true),
        (1..=4095, 4) => Err(status),
        _ => Err(libc::EPROTO),
    }
}

pub(crate) fn request_update(socket: &OwnedFd) -> Result<bool, i32> {
    command(socket, b"U", &mut [])
}

pub(super) fn release(socket: &OwnedFd, token: u64) -> Result<(), i32> {
    if token == 0 {
        return Err(libc::EINVAL);
    }
    let mut request = [b'R'; 9];
    request[1..].copy_from_slice(&token.to_ne_bytes());
    command(socket, &request, &mut []).map(|_| ())
}

pub(crate) fn map_dumb(socket: &OwnedFd, handle: u32) -> Result<u64, i32> {
    if !(1..=crate::CursorObjects::MAX_HANDLE).contains(&handle) {
        return Err(libc::EINVAL);
    }
    let mut request = [b'M'; 5];
    request[1..].copy_from_slice(&handle.to_ne_bytes());
    let mut offset = [0; 8];
    command(socket, &request, &mut offset)?;
    Ok(u64::from_ne_bytes(offset))
}

const RIGHTS_LEN: usize = size_of::<[RawFd; 2]>();
// SAFETY: the payload size is a small constant, with no possible overflow.
const CONTROL_SIZE: usize = unsafe { libc::CMSG_SPACE(RIGHTS_LEN as u32) as usize };

pub(super) fn acquire(socket: &OwnedFd, output: &mut AcquireFrame) -> Result<(), i32> {
    // Separate iovecs keep the native ABI struct aligned after the four-byte
    // status. Never treat the broker's integer fields as local descriptors.
    let mut status = 0i32;
    let mut frame = AcquireFrame::default();
    let mut iov = [iovec(&mut status), iovec(&mut frame)];
    let mut control = [0usize; CONTROL_SIZE / size_of::<usize>()];
    // SAFETY: the zeroed message header has no input address. All buffers
    // remain live and writable until recvmsg completes.
    let mut msg: libc::msghdr = unsafe { std::mem::zeroed() };
    msg.msg_iov = iov.as_mut_ptr();
    msg.msg_iovlen = iov.len();
    msg.msg_control = control.as_mut_ptr().cast();
    msg.msg_controllen = size_of_val(&control);
    let n = unsafe { exchange(socket, b"A", &mut msg)? };
    let full = n == size_of_val(&status) + size_of_val(&frame) && status == 0;
    if full {
        // Preserve a token for the common RELEASE cleanup even on bad rights.
        output.token = frame.token;
    }
    // Collect every delivered file before rejecting even a truncated packet.
    // The buffer fits at most one control header and two rights. Linux closes
    // any surplus descriptors that do not fit.
    let mut received = [None, None];
    // SAFETY: recvmsg constructs the ancillary header and installs fresh
    // descriptors. Control storage is aligned as required by CMSG_FIRSTHDR.
    unsafe {
        if let Some(cmsg) = libc::CMSG_FIRSTHDR(&msg).as_ref() {
            if cmsg.cmsg_level != libc::SOL_SOCKET || cmsg.cmsg_type != libc::SCM_RIGHTS {
                return Err(libc::EPROTO);
            }
            let count = (cmsg.cmsg_len - libc::CMSG_LEN(0) as usize) / size_of::<RawFd>();
            let data = libc::CMSG_DATA(cmsg).cast::<RawFd>();
            for (i, slot) in received.iter_mut().take(count).enumerate() {
                *slot = Some(OwnedFd::from_raw_fd(*data.add(i)));
            }
        }
    }
    if msg.msg_flags & (libc::MSG_CTRUNC | libc::MSG_TRUNC) != 0 {
        return Err(libc::EPROTO);
    }
    if n == size_of_val(&status) && (1..=4095).contains(&status) && msg.msg_controllen == 0 {
        return Err(status);
    }
    if !full || frame.dmabuf_fd != -1 || frame.ready_fence_fd != -1 {
        return Err(libc::EPROTO);
    }
    let [Some(dmabuf), Some(fence)] = received else {
        return Err(libc::EPROTO);
    };
    *output = AcquireFrame {
        dmabuf_fd: dmabuf.into_raw_fd(),
        ready_fence_fd: fence.into_raw_fd(),
        ..frame
    };
    Ok(())
}

#[cfg(test)]
pub(in crate::safe) mod tests {
    use super::*;
    use crate::safe::FD_TESTS;
    use std::io::Read;
    use std::os::unix::net::UnixStream;

    pub(in crate::safe) fn channels() -> (OwnedFd, OwnedFd) {
        let mut raw = [-1; 2];
        // SAFETY: socketpair fills the two slots with distinct new descriptors.
        unsafe {
            assert_eq!(
                libc::socketpair(
                    libc::AF_UNIX,
                    libc::SOCK_SEQPACKET | libc::SOCK_CLOEXEC,
                    0,
                    raw.as_mut_ptr()
                ),
                0
            );
            (OwnedFd::from_raw_fd(raw[0]), OwnedFd::from_raw_fd(raw[1]))
        }
    }

    pub(in crate::safe) fn read_request(socket: &OwnedFd) -> Vec<u8> {
        let mut request = [0; 9];
        // SAFETY: recv writes at most the given length. MSG_TRUNC reports
        // the original length so oversized commands cannot pass the check.
        let n = unsafe {
            libc::recv(
                socket.as_raw_fd(),
                request.as_mut_ptr().cast(),
                request.len(),
                libc::MSG_DONTWAIT | libc::MSG_TRUNC,
            )
        };
        assert!((1..=9).contains(&n), "unexpected request length {n}");
        request[..n as usize].to_vec()
    }

    pub(in crate::safe) fn reply_offset(socket: &OwnedFd, offset: u64) {
        let mut data = [0; 12];
        data[4..].copy_from_slice(&offset.to_ne_bytes());
        send_reply(socket, &mut data, &[]);
    }

    pub(in crate::safe::shared_capture) fn reply(
        socket: &OwnedFd,
        status: i32,
        frame: Option<AcquireFrame>,
        rights: &[RawFd],
        extra: bool,
    ) {
        let mut data = status.to_ne_bytes().to_vec();
        if let Some(frame) = frame {
            // SAFETY: the fixed 80-byte kernel record has no padding.
            data.extend_from_slice(unsafe {
                std::slice::from_raw_parts(
                    (&frame as *const AcquireFrame).cast(),
                    size_of_val(&frame),
                )
            });
        }
        if extra {
            data.push(0);
        }
        send_reply(socket, &mut data, rights);
    }

    fn send_reply(socket: &OwnedFd, data: &mut [u8], rights: &[RawFd]) {
        let mut iov = iovec(data);
        let mut control = [0usize; 8];
        // SAFETY: all buffers live across sendmsg. Control space is checked
        // before writing the SCM_RIGHTS header and its payload.
        unsafe {
            let mut msg: libc::msghdr = std::mem::zeroed();
            msg.msg_iov = &mut iov;
            msg.msg_iovlen = 1;
            if !rights.is_empty() {
                let len = size_of_val(rights) as u32;
                msg.msg_controllen = libc::CMSG_SPACE(len) as usize;
                assert!(msg.msg_controllen <= size_of_val(&control));
                msg.msg_control = control.as_mut_ptr().cast();
                let cmsg = libc::CMSG_FIRSTHDR(&msg);
                (*cmsg).cmsg_level = libc::SOL_SOCKET;
                (*cmsg).cmsg_type = libc::SCM_RIGHTS;
                (*cmsg).cmsg_len = libc::CMSG_LEN(len) as usize;
                std::ptr::copy_nonoverlapping(
                    rights.as_ptr(),
                    libc::CMSG_DATA(cmsg).cast(),
                    rights.len(),
                );
            }
            assert_eq!(
                libc::sendmsg(socket.as_raw_fd(), &msg, libc::MSG_NOSIGNAL),
                data.len() as isize
            );
        }
    }

    #[test]
    fn only_connected_seqpacket_channels_and_inherited_numbers_are_accepted() {
        for invalid in [
            "",
            "-1",
            "0",
            "1",
            "2",
            " 3",
            "3 ",
            "+4",
            "4.0",
            "4294967296",
        ] {
            assert!(descriptor(invalid).is_err());
        }
        assert_eq!(descriptor("32").unwrap(), 32);
        let (stream, _other) = UnixStream::pair().unwrap();
        assert!(validate_socket(stream.as_raw_fd()).is_err());
        let (socket, _peer) = channels();
        validate_socket(socket.as_raw_fd()).unwrap();
    }

    #[test]
    fn invalid_packets_close_all_installed_rights_and_ignore_remote_fd_numbers() {
        let _guard = FD_TESTS.read().unwrap();
        let (worker, broker) = channels();
        let valid = AcquireFrame {
            token: 7,
            ..Default::default()
        };
        let forged = AcquireFrame {
            dmabuf_fd: worker.as_raw_fd(),
            ready_fence_fd: broker.as_raw_fd(),
            ..valid
        };
        for (status, frame, count, extra) in [
            (0, None, 0, false),
            (-libc::EAGAIN, None, 0, false),
            (4096, None, 0, false),
            (libc::EAGAIN, None, 1, false),
            (libc::EAGAIN, Some(valid), 2, false),
            (0, Some(valid), 0, false),
            (0, Some(valid), 1, false),
            (0, Some(valid), 3, false),
            (0, Some(valid), 2, true),
            (0, Some(forged), 2, false),
        ] {
            let (fd, mut peer) = UnixStream::pair().unwrap();
            peer.set_nonblocking(true).unwrap();
            reply(&broker, status, frame, &vec![fd.as_raw_fd(); count], extra);
            drop(fd);
            let mut output = AcquireFrame::default();
            assert_eq!(acquire(&worker, &mut output), Err(libc::EPROTO));
            assert_eq!((output.dmabuf_fd, output.ready_fence_fd), (-1, -1));
            assert_eq!(
                output.token,
                if status == 0 && frame.is_some() { 7 } else { 0 }
            );
            assert_eq!(peer.read(&mut [0]).unwrap(), 0);
            validate_socket(worker.as_raw_fd()).unwrap();
            validate_socket(broker.as_raw_fd()).unwrap();
        }
    }

    #[test]
    fn control_replies_require_exact_status_payload_and_no_rights() {
        let _guard = FD_TESTS.read().unwrap();
        let (worker, broker) = channels();
        for (status, expected) in [
            (0, Ok(false)),
            (-1, Ok(true)),
            (libc::EPERM, Err(libc::EPERM)),
            (-2, Err(libc::EPROTO)),
            (4096, Err(libc::EPROTO)),
        ] {
            reply(&broker, status, None, &[], false);
            assert_eq!(request_update(&worker), expected);
        }
        reply(&broker, 0, None, &[], true);
        assert_eq!(request_update(&worker), Err(libc::EPROTO));
        reply(&broker, -1, None, &[], false);
        assert_eq!(release(&worker, 1), Err(libc::EPROTO));
        reply(&broker, libc::ESTALE, None, &[], false);
        assert_eq!(release(&worker, 1), Err(libc::ESTALE));
        for len in [3, 4, 11, 13] {
            send_reply(&broker, &mut [0; 13][..len], &[]);
            assert_eq!(map_dumb(&worker, 1), Err(libc::EPROTO));
        }
        let mut error_with_offset = [0; 12];
        error_with_offset[..4].copy_from_slice(&libc::ENOENT.to_ne_bytes());
        send_reply(&broker, &mut error_with_offset, &[]);
        assert_eq!(map_dumb(&worker, 1), Err(libc::EPROTO));

        let (fd, mut peer) = UnixStream::pair().unwrap();
        peer.set_nonblocking(true).unwrap();
        let rights = [fd.as_raw_fd()];
        reply(&broker, 0, None, &rights, false);
        assert_eq!(request_update(&worker), Err(libc::EPROTO));
        reply(&broker, libc::EAGAIN, None, &rights, false);
        assert_eq!(release(&worker, 1), Err(libc::EPROTO));
        send_reply(&broker, &mut [0; 12], &rights);
        drop(fd);
        assert_eq!(map_dumb(&worker, 1), Err(libc::EPROTO));
        assert_eq!(peer.read(&mut [0]).unwrap(), 0);
    }

    #[test]
    fn invalid_tokens_and_handles_never_reach_the_broker() {
        let (worker, broker) = channels();
        assert_eq!(release(&worker, 0), Err(libc::EINVAL));
        assert_eq!(map_dumb(&worker, 0), Err(libc::EINVAL));
        assert_eq!(map_dumb(&worker, 1025), Err(libc::EINVAL));
        reply_offset(&broker, 1 << 35);
        assert_eq!(map_dumb(&worker, 1024), Ok(1 << 35));
        assert_eq!(
            read_request(&broker),
            [b"M".as_slice(), &1024u32.to_ne_bytes()].concat()
        );
    }

    #[test]
    #[ignore = "integration with the companion Python broker over private Unix sockets"]
    fn python_broker_interoperability() {
        use std::process::{Command, Stdio};
        let script = r#"
import errno, importlib.util, os, socket, struct, sys
spec = importlib.util.spec_from_file_location('broker', sys.argv[1])
broker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(broker)
def fake_ioctl(fd, op, arg):
    assert fd == -1 and op == expected
    if op == 0xc0046441:
        assert arg == bytes(4)
        return int(count > 0)
    if op == 0xc01064b3:
        assert arg == struct.pack('=IIQ', 1024, 0, 0)
        if count == 0:
            raise OSError(errno.ENOENT, 'missing handle')
        struct.pack_into('=Q', arg, 8, (1 << 35) + count * 4096)
        return 0
    token = (1 << 63) + count
    if op == 0xc0106446:
        assert arg == struct.pack('=QII', token, 0, 0)
        return 0
    assert op == 0xc0506445 and arg == broker.REQUEST
    if count == 0:
        raise BlockingIOError(errno.EAGAIN, 'retry')
    a, b = os.memfd_create('image'), os.memfd_create('sync')
    os.write(a, b'image')
    os.write(b, b'sync')
    arg[:] = broker.FRAME.pack(2, 0, a, b, 1920, 1080, 7680, broker.XRGB8888,
                               0, 0, 8294400, token, 0, 0)
    return 0
broker.fcntl.ioctl = fake_ioctl
with socket.socket(fileno=0) as channel:
    channel.settimeout(2)
    print('ready', flush=True)
    for count in range(33):
        operations = [broker.REQUEST_UPDATE, broker.MAP_DUMB, broker.ACQUIRE]
        if count:
            operations.append(broker.RELEASE)
        for expected in operations:
            broker._serve(channel, -1)
"#;
        let (worker, broker) = channels();
        let mut command = Command::new("/usr/bin/python3");
        command
            .args([
                "-IB",
                "-c",
                script,
                concat!(
                    env!("CARGO_MANIFEST_DIR"),
                    "/../../tools/gpu/daily_broker.py"
                ),
            ])
            .stdin(Stdio::from(broker))
            .stdout(Stdio::piped());
        let mut child = {
            let _guard = FD_TESTS.write().unwrap();
            command.spawn().unwrap()
        };
        let mut ready = [0; 6];
        child.stdout.take().unwrap().read_exact(&mut ready).unwrap();
        assert_eq!(&ready, b"ready\n");
        let mut frame = AcquireFrame::default();
        assert_eq!(request_update(&worker), Ok(false));
        assert_eq!(map_dumb(&worker, 1024), Err(libc::ENOENT));
        assert_eq!(acquire(&worker, &mut frame), Err(libc::EAGAIN));
        for count in 1..=32 {
            assert_eq!(request_update(&worker), Ok(true));
            assert_eq!(map_dumb(&worker, 1024), Ok((1 << 35) + count * 4096));
            acquire(&worker, &mut frame).unwrap();
            let (image, fence) = super::super::take_descriptors(&mut frame).unwrap();
            assert_eq!(
                (frame.version, frame.width, frame.height, frame.token),
                (2, 1920, 1080, (1 << 63) + count)
            );
            assert_eq!(File::from(image).metadata().unwrap().len(), 5);
            assert_eq!(File::from(fence).metadata().unwrap().len(), 4);
            release(&worker, frame.token).unwrap();
        }
        assert!(child.wait().unwrap().success());
    }

    #[test]
    fn broker_disconnect_and_timeout_are_fatal_without_a_retry() {
        let _guard = FD_TESTS.read().unwrap();
        let (worker, broker) = channels();
        assert_eq!(
            acquire(&worker, &mut AcquireFrame::default()),
            Err(libc::ETIMEDOUT)
        );
        assert_eq!(read_request(&broker), b"A");
        // A late broker reply cannot be consumed by a different operation.
        assert_eq!(
            unsafe {
                libc::send(
                    broker.as_raw_fd(),
                    [0u8; 4].as_ptr().cast(),
                    4,
                    libc::MSG_NOSIGNAL,
                )
            },
            -1
        );
        assert_eq!(release(&worker, 1), Err(libc::EIO));
        let (worker, broker) = channels();
        drop(broker);
        assert_eq!(
            acquire(&worker, &mut AcquireFrame::default()),
            Err(libc::EIO)
        );
    }
}
