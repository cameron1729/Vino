// SPDX-License-Identifier: GPL-2.0-or-later
//! The desktop user reports session changes. Each transition invalidates
//! the current video permission, even during encoding.

use anyhow::{ensure, Context, Result};
use std::io::{BufRead, BufReader, Read, Write};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{self, Receiver, SyncSender, TryRecvError};
use std::sync::{Arc, OnceLock};
use std::time::{Duration, Instant};

const TIMEOUT: Duration = Duration::from_secs(4);

// Bound each signal independently. A working day of one-second heartbeats
// exceeds the old whole-stream limit well before the first hour.
fn read_signal(input: &mut impl BufRead) -> Option<String> {
    let mut line = String::new();
    input.take(64).read_line(&mut line).ok()?;
    (line.pop() == Some('\n')).then_some(line)
}

pub(super) struct Watch {
    child: Child,
    signals: Receiver<(String, Arc<OnceLock<Instant>>)>,
    last: Instant,
    parked: bool,
    ended_at: Arc<OnceLock<Instant>>,
    wake: Arc<OnceLock<SyncSender<()>>>,
}

impl Watch {
    pub(super) fn start(cycle: bool, suspend: bool, daily: bool) -> Result<Self> {
        let dir = std::env::var("VINO_TRIAL_DIR")?;
        Self::launch(
            &mut super::helper_command(&dir, "watch-session", daily),
            cycle,
            suspend,
            Some((super::lock_marker(&dir, daily), daily)),
        )
    }

    fn launch(
        cmd: &mut Command,
        cycle: bool,
        suspend: bool,
        lock_marker: Option<(PathBuf, bool)>,
    ) -> Result<Self> {
        let mut child = cmd.stdin(Stdio::piped()).stdout(Stdio::piped()).spawn()?;
        let pipe = child.stdout.take().context("missing session watch pipe")?;
        let (tx, signals) = mpsc::sync_channel(8);
        let mut ended_at = Arc::new(OnceLock::new());
        let wake = Arc::new(OnceLock::<SyncSender<()>>::new());
        let mut watch = Self {
            child,
            signals,
            last: Instant::now(),
            parked: false,
            ended_at: ended_at.clone(),
            wake: wake.clone(),
        };
        std::thread::Builder::new()
            .name("session-watch".into())
            .spawn(move || {
                let mut input = BufReader::new(pipe);
                for index in 0usize.. {
                    let Some(signal) = read_signal(&mut input) else {
                        break;
                    };
                    let expected = if index == 0 { "ready" } else { "alive" };
                    let lock_event = matches!(signal.as_str(), "locking" | "locked" | "unlocked");
                    let sleep_event = matches!(signal.as_str(), "suspending" | "resumed");
                    let transition =
                        index > 0 && ((cycle && lock_event) || (suspend && sleep_event));
                    if signal != expected {
                        // Stop even a frame already being encoded. A queued
                        // capture wake alone cannot prevent that submission.
                        ended_at.get_or_init(Instant::now);
                        // A stalled presentation loop may never consume a lock
                        // warning. Persist transitions in arrival order, before
                        // the watchdog can trigger independent recovery.
                        if let Some((path, daily)) = lock_marker.as_ref() {
                            let update = match signal.as_str() {
                                "lock" => Some(true),
                                "locking" if *daily && transition => Some(true),
                                "unlocked" if *daily && transition => Some(false),
                                _ => None,
                            };
                            if let Some(pending) = update {
                                if let Err(error) = super::mark_lock(path, pending) {
                                    eprintln!("cannot update lock marker: {error}");
                                    break;
                                }
                            }
                        }
                        if !transition {
                            if lock_event || sleep_event {
                                break;
                            }
                            let _ = tx.try_send((signal, ended_at.clone()));
                            break;
                        }
                        // Never clear a stop in place. Even a complete lock/unlock
                        // in the queue must invalidate the old frame permanently.
                        ended_at = Arc::new(OnceLock::new());
                    }
                    if tx.try_send((signal, ended_at.clone())).is_err() {
                        break;
                    }
                    if transition {
                        if let Some(scheduler) = wake.get() {
                            let _ = scheduler.try_send(());
                        }
                    }
                }
                ended_at.get_or_init(Instant::now);
                drop(tx);
                if let Some(scheduler) = wake.get() {
                    let _ = scheduler.try_send(());
                }
            })?;
        let first = watch
            .signals
            .recv_timeout(TIMEOUT)
            .context("session watcher did not start")?;
        ensure!(first.0 == "ready", "desktop unavailable at trial start");
        watch.last = Instant::now();
        Ok(watch)
    }

    pub(super) fn arm(&self, wake: SyncSender<()>) -> Result<Arc<OnceLock<Instant>>> {
        ensure!(self.wake.set(wake).is_ok(), "session wake already armed");
        Ok(self.ended_at.clone())
    }

    pub(super) fn notice_delay(&self) -> Option<Duration> {
        self.ended_at.get().map(Instant::elapsed)
    }

    pub(super) fn parked(&mut self) -> Result<()> {
        self.child
            .stdin
            .as_mut()
            .context("missing sleep acknowledgement pipe")?
            .write_all(b"S")?;
        // Only after USB release. The worker can thaw before the watcher or
        // logind. LockCycle::Suspended bounds this wait even if alive messages
        // keep arriving without a resume signal.
        self.parked = true;
        Ok(())
    }

    pub(super) fn next(&mut self) -> Result<Option<String>> {
        loop {
            match self.signals.try_recv() {
                Ok((event, _)) if event == "alive" => self.last = Instant::now(),
                Ok((event, next))
                    if matches!(
                        event.as_str(),
                        "locking" | "locked" | "unlocked" | "suspending" | "resumed"
                    ) =>
                {
                    ensure!(
                        !self.parked || event == "resumed",
                        "unexpected session change while parked"
                    );
                    self.parked = false;
                    self.last = Instant::now();
                    self.ended_at = next;
                    return Ok(Some(event));
                }
                Ok((event, _))
                    if matches!(
                        event.as_str(),
                        "lock" | "suspend" | "shutdown" | "inactive" | "logout"
                    ) =>
                {
                    return Ok(Some(event));
                }
                Ok(_) | Err(TryRecvError::Disconnected) => {
                    anyhow::bail!("lost desktop session watcher")
                }
                Err(TryRecvError::Empty) => {
                    ensure!(
                        self.parked || self.last.elapsed() < TIMEOUT,
                        "desktop session watcher stalled"
                    );
                    return Ok(None);
                }
            }
        }
    }

    pub(super) fn guard(&self) -> Arc<OnceLock<Instant>> {
        self.ended_at.clone()
    }
}

impl Drop for Watch {
    fn drop(&mut self) {
        drop(self.child.stdin.take());
        // Give the unprivileged process time to leave the buses and runuser
        // time to reap it. The enclosing service also owns the whole cgroup.
        for _ in 0..20 {
            if !matches!(self.child.try_wait(), Ok(None)) {
                return;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn working_day_keeps_watching_for_lock_and_rejects_overlong_or_partial_lines() {
        let trace = format!("ready\n{}lock\n", "alive\n".repeat(28_800));
        let mut input = trace.as_bytes();
        assert_eq!(read_signal(&mut input).as_deref(), Some("ready"));
        for _ in 0..28_800 {
            assert_eq!(read_signal(&mut input).as_deref(), Some("alive"));
        }
        assert_eq!(read_signal(&mut input).as_deref(), Some("lock"));
        assert_eq!(read_signal(&mut input), None);
        assert_eq!(read_signal(&mut "ready".as_bytes()), None);
        let long = format!("{}\n", "x".repeat(10_000));
        let mut input = long.as_bytes();
        assert_eq!(read_signal(&mut input), None);
        assert_eq!(input.len(), long.len() - 64);
    }

    fn simulation(script: &str) -> Result<Watch> {
        Watch::launch(
            Command::new("/usr/bin/python3").args(["-I", "-c", script]),
            false,
            false,
            None,
        )
    }

    #[test]
    fn incomplete_start_or_watcher_loss_ends_trial() {
        assert!(simulation("print('lock')").is_err());
        let mut watch = simulation("print('ready')").unwrap();
        watch.child.wait().unwrap();
        let deadline = Instant::now() + Duration::from_secs(2);
        while watch.next().is_ok() {
            assert!(Instant::now() < deadline);
            std::thread::sleep(Duration::from_millis(5));
        }
    }

    #[test]
    fn a_queued_cycle_revokes_every_earlier_frame_even_before_consumption() {
        use std::io::Write;
        let script = "import sys; print('ready', flush=True); input(); print('locking\\nlocked\\nunlocked', flush=True); input(); print('suspend', flush=True)";
        let mut watch = Watch::launch(
            Command::new("/usr/bin/python3").args(["-I", "-c", script]),
            true,
            false,
            None,
        )
        .unwrap();
        let (tx, rx) = mpsc::sync_channel(8);
        let old = watch.arm(tx).unwrap();
        writeln!(watch.child.stdin.as_mut().unwrap()).unwrap();
        for _ in 0..3 {
            rx.recv_timeout(Duration::from_secs(2)).unwrap();
        }
        assert!(old.get().is_some());
        for event in ["locking", "locked", "unlocked"] {
            assert_eq!(watch.next().unwrap().as_deref(), Some(event));
            assert_eq!(watch.guard().get().is_some(), event != "unlocked");
        }
        let resumed = watch.guard();
        writeln!(watch.child.stdin.as_mut().unwrap()).unwrap();
        rx.recv_timeout(Duration::from_secs(2)).unwrap();
        assert!(resumed.get().is_some());
        assert_eq!(watch.next().unwrap().as_deref(), Some("suspend"));
    }

    #[test]
    fn two_cycles_revoke_all_previous_video_permissions_even_with_a_queued_relock() {
        let script = r#"import sys
print('ready', flush=True)
input()
print('locking\nlocked\nunlocked\nalive\nlocking\nlocked\nunlocked', flush=True)
sys.stdin.read()
"#;
        let mut watch = Watch::launch(
            Command::new("/usr/bin/python3").args(["-I", "-c", script]),
            true,
            false,
            None,
        )
        .unwrap();
        let (tx, rx) = mpsc::sync_channel(8);
        let mut previous = vec![watch.arm(tx).unwrap()];
        writeln!(watch.child.stdin.as_mut().unwrap()).unwrap();
        for _ in 0..6 {
            rx.recv_timeout(Duration::from_secs(2)).unwrap();
        }
        for event in ["locking", "locked", "unlocked"].repeat(2) {
            assert_eq!(watch.next().unwrap().as_deref(), Some(event));
            let next = watch.guard();
            for guard in &previous {
                assert!(guard.get().is_some());
                assert!(!Arc::ptr_eq(guard, &next));
            }
            previous.push(next);
        }
        assert!(watch.next().unwrap().is_none());
        assert!(watch.guard().get().is_none());
    }

    fn parked_watch(script: &str) -> (Watch, Receiver<()>, Arc<OnceLock<Instant>>) {
        let mut watch = Watch::launch(
            Command::new("/usr/bin/python3").args(["-I", "-c", script]),
            true,
            true,
            None,
        )
        .unwrap();
        let (tx, rx) = mpsc::sync_channel(2);
        let desktop = watch.arm(tx).unwrap();
        writeln!(watch.child.stdin.as_mut().unwrap()).unwrap();
        rx.recv_timeout(Duration::from_secs(2)).unwrap();
        assert!(desktop.get().is_some());
        assert_eq!(watch.next().unwrap().as_deref(), Some("suspending"));
        let sleeping = watch.guard();
        assert!(watch.next().unwrap().is_none());
        watch.parked().unwrap();
        assert!(sleeping.get().is_none());
        (watch, rx, desktop)
    }

    #[test]
    fn suspend_allows_the_worker_to_thaw_before_the_watch_and_logind() {
        let script = "import sys; print('ready',flush=True); input(); print('suspending',flush=True); assert sys.stdin.read(1)=='S'; input(); print('resumed',flush=True); sys.stdin.read()";
        let (mut watch, rx, desktop) = parked_watch(script);
        let sleeping = watch.guard();
        // On the laptop the worker ran after a 9.257 s gap, 135 ms before
        // logind could signal resume. No video is permitted in that gap.
        watch.last = Instant::now() - Duration::from_millis(9257);
        assert!(watch.next().unwrap().is_none());
        assert!(desktop.get().is_some());
        writeln!(watch.child.stdin.as_mut().unwrap()).unwrap();
        rx.recv_timeout(Duration::from_secs(2)).unwrap();
        assert_eq!(watch.next().unwrap().as_deref(), Some("resumed"));
        assert!(sleeping.get().is_some());
        assert!(watch.guard().get().is_none());
        assert!(desktop.get().is_some());
        watch.last = Instant::now() - TIMEOUT;
        assert!(watch.next().unwrap_err().to_string().contains("stalled"));
    }

    #[test]
    fn losing_the_watcher_while_parked_still_ends_the_trial() {
        let script = "import sys; print('ready',flush=True); input(); print('suspending',flush=True); assert sys.stdin.read(1)=='S'; input()";
        let (mut watch, rx, _) = parked_watch(script);
        writeln!(watch.child.stdin.as_mut().unwrap()).unwrap();
        rx.recv_timeout(Duration::from_secs(2)).unwrap();
        assert!(watch.next().unwrap_err().to_string().contains("lost"));
    }

    #[test]
    fn an_unrequested_cycle_cannot_resume_an_ordinary_trial() {
        let mut watch = simulation("print('ready\\nlocked', flush=True)").unwrap();
        watch.child.wait().unwrap();
        let deadline = Instant::now() + Duration::from_secs(2);
        while watch.guard().get().is_none() {
            assert!(Instant::now() < deadline);
            std::thread::yield_now();
        }
        while let Ok(event) = watch.next() {
            assert!(event.is_none() && Instant::now() < deadline);
        }
    }

    #[test]
    fn lock_interrupts_encoding_and_warns_recovery_before_the_worker_can_poll() {
        use std::io::Write;
        let marker = std::env::temp_dir().join(format!(
            "vino-locked-{}-{}",
            std::process::id(),
            super::super::monotonic_ns().unwrap()
        ));
        let script = "print('ready', flush=True); input(); print('lock', flush=True); import sys; sys.stdin.read()";
        let mut watch = Watch::launch(
            Command::new("/usr/bin/python3").args(["-I", "-c", script]),
            false,
            false,
            Some((marker.clone(), false)),
        )
        .unwrap();
        let (tx, rx) = mpsc::sync_channel(1);
        let stopped = watch.arm(tx).unwrap();
        assert!(stopped.get().is_none());
        writeln!(watch.child.stdin.as_mut().unwrap()).unwrap();
        rx.recv_timeout(Duration::from_secs(2)).unwrap();
        assert!(stopped.get().is_some());
        assert!(marker.is_file());
        std::fs::remove_file(marker).unwrap();
        assert_eq!(watch.next().unwrap().as_deref(), Some("lock"));
        assert!(watch.notice_delay().is_some());
    }

    #[test]
    fn daily_lock_marker_tracks_the_watcher_even_before_the_scheduler_catches_up() {
        let dir = std::env::temp_dir().join(format!(
            "vino-lock-marker-{}-{}",
            std::process::id(),
            super::super::monotonic_ns().unwrap()
        ));
        std::fs::create_dir(&dir).unwrap();
        let marker = dir.join(".lock-pending");
        super::super::mark_lock(&marker, true).unwrap();
        let script = r#"import sys
print('ready', flush=True)
input()
print('unlocked', flush=True)
input()
print('locking\nlocked\nunlocked\nlocking', flush=True)
input()
print('suspend', flush=True)
sys.stdin.read()
"#;
        let mut watch = Watch::launch(
            Command::new("/usr/bin/python3").args(["-I", "-c", script]),
            true,
            false,
            Some((marker.clone(), true)),
        )
        .unwrap();
        let (tx, rx) = mpsc::sync_channel(8);
        let old = watch.arm(tx).unwrap();
        writeln!(watch.child.stdin.as_mut().unwrap()).unwrap();
        rx.recv_timeout(Duration::from_secs(2)).unwrap();
        assert!(old.get().is_some());
        assert!(!marker.exists());
        writeln!(watch.child.stdin.as_mut().unwrap()).unwrap();
        for _ in 0..4 {
            rx.recv_timeout(Duration::from_secs(2)).unwrap();
        }
        assert!(marker.exists());
        for event in ["unlocked", "locking", "locked", "unlocked", "locking"] {
            assert_eq!(watch.next().unwrap().as_deref(), Some(event));
            assert!(marker.exists());
        }
        writeln!(watch.child.stdin.as_mut().unwrap()).unwrap();
        rx.recv_timeout(Duration::from_secs(2)).unwrap();
        assert_eq!(watch.next().unwrap().as_deref(), Some("suspend"));
        assert!(marker.exists());
        std::fs::remove_file(marker).unwrap();
        std::fs::remove_dir(dir).unwrap();
    }

    #[test]
    fn short_lock_is_terminal_and_missing_heartbeat_is_a_fault() {
        let mut watch =
            simulation("print('ready\\nalive\\nlock', flush=True); import sys; sys.stdin.read()")
                .unwrap();
        let deadline = Instant::now() + Duration::from_secs(2);
        while watch.next().unwrap() != Some("lock".into()) {
            assert!(Instant::now() < deadline);
            std::thread::sleep(Duration::from_millis(5));
        }
        let mut watch =
            simulation("print('ready', flush=True); import sys; sys.stdin.read()").unwrap();
        watch.last = Instant::now() - TIMEOUT;
        assert!(watch.next().is_err());
    }
}
