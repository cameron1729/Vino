// SPDX-License-Identifier: GPL-2.0-or-later
//! Daily workers consume the supervisor's existing device handles. An
//! unsupervised check can only inspect sysfs and run private GPU probes.

use super::Cli;
use anyhow::{ensure, Context, Result};
use std::os::fd::RawFd;

pub(super) const MAX_SECONDS: u64 = 8 * 60 * 60;

pub(super) fn requested() -> bool {
    std::env::var("VINO_DAILY").as_deref() == Ok("1")
}

pub(super) fn duration(value: &str) -> Result<u64, String> {
    parse_duration(value, requested())
}

fn parse_duration(value: &str, daily: bool) -> Result<u64, String> {
    // Zero is the supervisor's permanent mode. Ordinary trials still need
    // a positive limit, and timed daily sessions stop within eight hours.
    let (min, limit) = if daily { (0, MAX_SECONDS) } else { (1, 1200) };
    value
        .parse()
        .ok()
        .filter(|v| (min..=limit).contains(v))
        .ok_or_else(|| format!("duration must be in {min}..={limit}"))
}

pub(super) fn verify_credentials(status: &str) -> Result<u32> {
    let field = |name: &str| {
        status
            .lines()
            .find_map(|line| line.strip_prefix(name))
            .map(str::trim)
            .with_context(|| format!("missing process field {name}"))
    };
    let ids = field("Uid:")?
        .split_ascii_whitespace()
        .map(str::parse::<u32>)
        .collect::<Result<Vec<_>, _>>()?;
    ensure!(
        ids.len() == 4 && ids[0] != 0 && ids.iter().all(|id| *id == ids[0]),
        "the daily worker requires an unprivileged desktop account"
    );
    ensure!(
        field("NoNewPrivs:")? == "1",
        "daily worker requires NoNewPrivileges"
    );
    for name in ["CapEff:", "CapPrm:", "CapAmb:", "CapInh:"] {
        ensure!(
            u64::from_str_radix(field(name)?, 16)? == 0,
            "unexpected capabilities on daily worker ({name})"
        );
    }
    Ok(ids[0])
}

fn descriptors(cards: [i32; 2], get: impl Fn(&str) -> Option<String>) -> Result<Vec<RawFd>> {
    let mut names = vec!["VINO_USB_FD".to_owned()];
    for card in cards {
        names.push(format!("VINO_DRM_FD_{card}"));
        names.push(format!("VINO_ACQUIRE_FD_{card}"));
    }
    let mut fds = Vec::with_capacity(names.len());
    for name in names {
        let value = get(&name).with_context(|| format!("missing {name}"))?;
        let fd = value.parse::<RawFd>()?;
        ensure!(
            fd >= 3 && fd.to_string() == value && !fds.contains(&fd),
            "invalid or duplicate daily descriptor {name}"
        );
        fds.push(fd);
    }
    Ok(fds)
}

fn protect_fds(fds: &[RawFd]) -> Result<()> {
    for &fd in fds {
        // SAFETY: F_SETFD changes descriptor flags only. EBADF is fatal.
        if unsafe { libc::fcntl(fd, libc::F_SETFD, libc::FD_CLOEXEC) } < 0 {
            return Err(std::io::Error::last_os_error())
                .context("securing inherited daily descriptors");
        }
    }
    Ok(())
}

pub(super) fn initialise(args: &Cli) -> Result<u32> {
    ensure!(
        std::env::var("VINO_SUPERVISED").as_deref() == Ok("1")
            && std::env::var_os("NOTIFY_SOCKET").is_some(),
        "daily GPU capture requires supervision"
    );
    // SAFETY: change only this process. Protect the pending framebuffer
    // imports from other processes running under the desktop account.
    if unsafe { libc::prctl(libc::PR_SET_DUMPABLE, 0, 0, 0, 0) } != 0 {
        return Err(std::io::Error::last_os_error()).context("protecting daily worker");
    }
    let uid = verify_credentials(&std::fs::read_to_string("/proc/self/status")?)?;
    let cards = [
        i32::from(args.card),
        i32::from(args.second_card.context("missing second card")?),
    ];
    let fds = descriptors(cards, |key| std::env::var(key).ok())?;
    protect_fds(&fds)?;
    // SAFETY: the supervisor transfers exclusive ownership of each DRM and
    // ACQUIRE pair on exec. All five descriptors are distinct, open, above
    // stderr and have no Rust owner. This runs once before any helper,
    // thread or Vulkan loader starts. USB retains its separate descriptor.
    unsafe { vino_chimera::revdi::initialise_daily(&cards) }?;
    Ok(uid)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::fd::AsRawFd;
    use std::os::unix::net::UnixStream;

    #[test]
    fn only_the_daily_supervisor_can_request_an_unlimited_session() {
        assert_eq!(parse_duration("0", true), Ok(0));
        assert!(parse_duration("0", false).is_err());
        assert_eq!(parse_duration("1200", false), Ok(1200));
        assert!(parse_duration("1201", false).is_err());
        assert_eq!(parse_duration("28800", true), Ok(MAX_SECONDS));
        assert!(parse_duration("28801", true).is_err());
    }

    #[test]
    fn no_privileged_daily_worker_or_partial_credentials() {
        let status = "Uid:\t127 127 127 127\nNoNewPrivs:\t1\nCapEff:\t0\nCapPrm:\t0\nCapAmb:\t0\nCapInh:\t0\n";
        assert_eq!(verify_credentials(status).unwrap(), 127);
        for bad in [
            "0 0 0 0",
            "127 0 127 127",
            "127 127 0 127",
            "127 127 127",
            "",
        ] {
            assert!(verify_credentials(&status.replace("127 127 127 127", bad)).is_err());
        }
        for key in ["CapEff", "CapPrm", "CapAmb", "CapInh"] {
            assert!(verify_credentials(
                &status.replace(&format!("{key}:\t0"), &format!("{key}:\t100"))
            )
            .is_err());
            assert!(verify_credentials(&status.replace(key, "other")).is_err());
        }
        assert!(verify_credentials(&status.replace("Privs:\t1", "Privs:\t0")).is_err());
    }

    #[test]
    fn reject_missing_aliased_and_stdio_descriptors() {
        let get = |key: &str| {
            Some(
                match key {
                    "VINO_USB_FD" => 7,
                    "VINO_DRM_FD_0" => 3,
                    "VINO_ACQUIRE_FD_0" => 4,
                    "VINO_DRM_FD_2" => 5,
                    "VINO_ACQUIRE_FD_2" => 6,
                    _ => return None,
                }
                .to_string(),
            )
        };
        assert_eq!(descriptors([0, 2], get).unwrap(), [7, 3, 4, 5, 6]);
        assert!(descriptors([0, 4], get).is_err());
        for value in ["0", "1", "2", "-1", "3", "5", "6", "+7", "a", ""] {
            assert!(descriptors([0, 2], |name| {
                if name == "VINO_USB_FD" {
                    Some(value.to_owned())
                } else {
                    get(name)
                }
            })
            .is_err());
        }
    }

    #[test]
    fn supervisor_handles_cannot_leak_to_a_helper() {
        let (a, b) = UnixStream::pair().unwrap();
        let fds = [a.as_raw_fd(), b.as_raw_fd()];
        for fd in fds {
            // SAFETY: neither operation transfers ownership.
            assert_eq!(unsafe { libc::fcntl(fd, libc::F_SETFD, 0) }, 0);
        }
        protect_fds(&fds).unwrap();
        for fd in fds {
            // SAFETY: F_GETFD only reads flags on our live descriptors.
            assert_eq!(unsafe { libc::fcntl(fd, libc::F_GETFD) }, libc::FD_CLOEXEC);
        }
        assert!(protect_fds(&[-1]).is_err());
    }
}
