//! Daily workers receive one pre-opened usbfs file from their supervisor.
//! A libusb device wrapped around a file descriptor lacks a parent chain,
//! so ask usbfs for the physical path before passing the file to libusb.

use super::Error;
use std::ffi::OsStr;
use std::fs::File;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::os::unix::fs::{FileTypeExt, MetadataExt};

// linux/usbdevice_fs.h, struct usbdevfs_conninfo_ex.
#[repr(C)]
#[derive(Default)]
struct Connection {
    size: u32,
    bus: u32,
    address: u32,
    speed: u32,
    num_ports: u8,
    ports: [u8; 7],
}

impl Connection {
    fn matches(&self, bus: u8, ports: &[u8]) -> bool {
        self.size as usize >= size_of::<Self>()
            && self.bus == u32::from(bus)
            && usize::from(self.num_ports) == ports.len()
            && self.ports.get(..ports.len()) == Some(ports)
    }
}

fn descriptor(mode: Option<&OsStr>, usb: Option<&OsStr>) -> Result<Option<RawFd>, Error> {
    if mode.is_none() && usb.is_none() {
        return Ok(None);
    }
    if mode != Some(OsStr::new("1")) {
        return Err(Error::UnsafeDevice("invalid daily USB environment".into()));
    }
    usb.and_then(OsStr::to_str)
        .filter(|value| value.bytes().all(|b| b.is_ascii_digit()))
        .and_then(|value| value.parse::<RawFd>().ok())
        .filter(|fd| *fd > 2)
        .map(Some)
        .ok_or_else(|| Error::UnsafeDevice("missing or invalid VINO_USB_FD".into()))
}

fn private_file(fd: RawFd) -> Result<File, Error> {
    // SAFETY: F_GETFD and F_DUPFD_CLOEXEC take no pointers. The worker
    // protects all inherited files before launching any subprocess.
    if unsafe { libc::fcntl(fd, libc::F_GETFD) } != libc::FD_CLOEXEC {
        return Err(Error::UnsafeDevice(
            "expected close-on-exec USB file".into(),
        ));
    }
    // Own a separate descriptor, leaving the inherited one with the worker.
    let copy = unsafe { libc::fcntl(fd, libc::F_DUPFD_CLOEXEC, 3) };
    if copy < 0 {
        return Err(Error::UnsafeDevice(format!(
            "cannot duplicate USB file: {}",
            std::io::Error::last_os_error()
        )));
    }
    // SAFETY: fcntl returned a fresh, owned descriptor.
    Ok(unsafe { File::from_raw_fd(copy) })
}

fn verified_usb(file: File, bus: u8, ports: &[u8]) -> Result<OwnedFd, Error> {
    let metadata = file
        .metadata()
        .map_err(|e| Error::UnsafeDevice(e.to_string()))?;
    if !metadata.file_type().is_char_device() || libc::major(metadata.rdev()) != 189 {
        return Err(Error::UnsafeDevice("expected a usbfs device".into()));
    }
    let mut info = Connection::default();
    let request = libc::_IOR::<Connection>(b'U' as u32, 32);
    // SAFETY: USBDEVFS_CONNINFO_EX writes at most the encoded size.
    if unsafe { libc::ioctl(file.as_raw_fd(), request, &mut info) } != 0
        || !info.matches(bus, ports)
    {
        return Err(Error::UnsafeDevice(
            "inherited USB file does not match the selected physical port".into(),
        ));
    }
    // USBDEVFS_DROP_PRIVILEGES intersects the previous mask. Repeat the
    // broker's restriction to interfaces 0 and 1 before any libusb work.
    let allowed = 0b11u32;
    let request = libc::_IOW::<u32>(b'U' as u32, 30);
    // SAFETY: the kernel copies the 32-bit interface mask from allowed.
    if unsafe { libc::ioctl(file.as_raw_fd(), request, &allowed) } != 0 {
        return Err(Error::UnsafeDevice(format!(
            "cannot restrict USB interface claims: {}",
            std::io::Error::last_os_error()
        )));
    }
    Ok(file.into())
}

pub(super) fn inherited_usb(bus: u8, ports: &[u8]) -> Result<Option<OwnedFd>, Error> {
    let fd = descriptor(
        std::env::var_os("VINO_DAILY").as_deref(),
        std::env::var_os("VINO_USB_FD").as_deref(),
    )?;
    fd.map(|fd| verified_usb(private_file(fd)?, bus, ports))
        .transpose()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_an_ordinary_trial_can_fall_back_to_device_discovery() {
        let daily = Some(OsStr::new("1"));
        let usb = Some(OsStr::new("3"));
        assert_eq!(descriptor(None, None).unwrap(), None);
        assert_eq!(descriptor(daily, usb).unwrap(), Some(3));
        assert!(descriptor(None, usb).is_err());
        assert!(descriptor(Some(OsStr::new("0")), usb).is_err());
        assert!(descriptor(daily, None).is_err());
        for value in [
            "",
            "0",
            "1",
            "2",
            "+3",
            "-3",
            "4 ",
            "4.0",
            "0x4",
            "2147483648",
        ] {
            assert!(descriptor(daily, Some(OsStr::new(value))).is_err());
        }
    }

    #[test]
    fn usbfs_connection_requires_exact_bus_and_path() {
        assert_eq!(size_of::<Connection>(), 24);
        let mut info = Connection {
            size: 24,
            bus: 8,
            num_ports: 2,
            ports: [1, 2, 0, 0, 0, 0, 0],
            ..Default::default()
        };
        assert!(info.matches(8, &[1, 2]));
        assert!(!info.matches(7, &[1, 2]));
        assert!(!info.matches(8, &[2, 1]));
        assert!(!info.matches(8, &[1]));
        info.size = 23;
        assert!(!info.matches(8, &[1, 2]));
        info.size = 24;
        info.num_ports = 8;
        assert!(!info.matches(8, &[1; 8]));
    }

    #[test]
    fn non_usb_file_is_rejected_without_consuming_the_inherited_file() {
        let original = File::open("/dev/null").unwrap();
        let file = private_file(original.as_raw_fd()).unwrap();
        assert_ne!(original.as_raw_fd(), file.as_raw_fd());
        // SAFETY: F_GETFD has no pointer argument.
        assert_eq!(
            unsafe { libc::fcntl(file.as_raw_fd(), libc::F_GETFD) },
            libc::FD_CLOEXEC
        );
        assert!(verified_usb(file, 8, &[1, 2]).is_err());
        assert!(original.metadata().is_ok());
        assert!(private_file(-1).is_err());
    }
}
