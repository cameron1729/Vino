// SPDX-License-Identifier: GPL-2.0-or-later
#[path = "live/daily.rs"]
mod daily;
#[path = "live/events.rs"]
mod events;
#[path = "live/fault.rs"]
mod fault;
#[path = "live/watch.rs"]
mod watch;

use anyhow::{bail, ensure, Context, Result};
use clap::{Parser, ValueEnum};
use serde_json::json;
use std::fs::{self, File};
use std::os::linux::net::SocketAddrExt;
use std::os::unix::fs::MetadataExt;
use std::os::unix::net::{SocketAddr, UnixDatagram};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};
use vino_chimera::{
    session::PresentStats,
    surface::CursorBitmap,
    trial::{
        self, CaptureDiagnostics, CaptureMode, CaptureStats, ComparisonMode, CursorMode, Observer,
        Source,
    },
};
use vino_gpu_encoder::{
    gpu::{self, DeviceInfo, GpuEncoder},
    CpuEncoder,
};

static STOP: AtomicBool = AtomicBool::new(false);
extern "C" fn stop(_: libc::c_int) {
    STOP.store(true, Ordering::Relaxed);
}

fn monotonic_ns() -> Result<u64> {
    let mut now = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    // SAFETY: now is writable. This clock matches Python's monotonic_ns.
    ensure!(
        unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, &mut now) } == 0,
        "cannot read the monotonic clock"
    );
    Ok(now.tv_sec as u64 * 1_000_000_000 + now.tv_nsec as u64)
}

#[derive(Clone, Copy, Debug, ValueEnum)]
enum Backend {
    Cpu,
    Gpu,
}
#[derive(Clone, Copy, Debug, ValueEnum)]
enum Input {
    Pattern,
    Desktop,
}

#[derive(Clone, Copy, Debug, ValueEnum)]
enum CursorHandling {
    Client,
    Evdi,
}

#[derive(Clone, Copy, Debug, ValueEnum)]
enum CaptureHandling {
    Copied,
    Direct,
    Shared,
}

#[derive(Clone, Copy, Debug, ValueEnum)]
enum ComparisonHandling {
    Cpu,
    Gpu,
}

#[derive(Parser)]
#[command(
    about = "Supervised Ella display worker. VINO_DAILY=1 selects standalone dual GPU capture with broker protocol 2 and optional validation for continuous use."
)]
struct Cli {
    #[arg(long)]
    dock: String,
    #[arg(long, default_value_t=0, value_parser=clap::value_parser!(u8).range(0..=1))]
    head: u8,
    /// Existing /dev/dri/cardN index; never creates EVDI cards.
    #[arg(long, value_parser=clap::value_parser!(u8).range(0..64))]
    card: u8,
    /// Second existing EVDI card selected by the supervisor for dual capture.
    #[arg(long, value_parser=clap::value_parser!(u8).range(0..64))]
    second_card: Option<u8>,
    /// Select the unique integrated Radeon unless a Vulkan index was supplied.
    #[arg(long)]
    device: Option<usize>,
    #[arg(long, value_enum, default_value = "gpu")]
    encoder: Backend,
    #[arg(long, value_enum, default_value = "desktop")]
    source: Input,
    /// Direct capture shares native mapped buffers with the GPU and requires client cursor events.
    #[arg(long, value_enum, default_value = "copied")]
    capture: CaptureHandling,
    #[arg(long, value_enum, default_value = "cpu")]
    comparison: ComparisonHandling,
    /// Compose cursor events in the client, or retain EVDI's combined capture for comparison.
    #[arg(long, value_enum, default_value = "evdi")]
    cursor: CursorHandling,
    #[arg(skip = daily::requested())]
    daily: bool,
    /// Seconds. Only the supervised daily service can request zero (no timer).
    #[arg(long, value_parser=daily::duration)]
    duration: Option<u64>,
    #[arg(long, value_parser=clap::value_parser!(u32).range(1..=60))]
    fps: Option<u32>,
    #[arg(long)]
    log: Option<PathBuf>,
    /// Validate arguments, EVDI/USB sysfs identity and GPU creation without claiming devices.
    #[arg(long)]
    check: bool,
    #[arg(long)]
    validation: bool,
    /// Require a matching supervised fault trial in the staged selection.
    #[arg(long, value_enum)]
    gpu_fault: Option<fault::Fault>,
    /// Use only private test buffers under a temporary user service.
    #[arg(long, value_enum, hide = true, conflicts_with_all = ["gpu_fault", "check"])]
    private_gpu_fault: Option<fault::Fault>,
}

impl Cli {
    fn continuous_daily(&self) -> bool {
        self.daily && self.duration == Some(0) && !self.check
    }
}

#[derive(serde::Deserialize)]
struct SelectedCard {
    card: u8,
    inode: u64,
    connector: String,
}

#[derive(serde::Deserialize)]
struct LockPointer {
    width: usize,
    height: usize,
    pixels: Vec<u32>,
}

impl LockPointer {
    fn into_bitmap(mut self) -> Result<CursorBitmap> {
        ensure!(
            (1..=128).contains(&self.width)
                && (1..=128).contains(&self.height)
                && self.pixels.len() == self.width * self.height
                && self.pixels.iter().any(|p| p >> 24 != 0),
            "invalid lock pointer"
        );
        // Xcursor supplies premultiplied ARGB. The CPU and Vulkan compositors
        // both apply alpha at blend time, so undo it once before either runs.
        for pixel in &mut self.pixels {
            let [alpha, red, green, blue] = pixel.to_be_bytes();
            let straight = |channel: u8| {
                let a = u32::from(alpha);
                (u32::from(channel) * 255 + a / 2)
                    .checked_div(a)
                    .unwrap_or(0)
                    .min(255) as u8
            };
            *pixel = u32::from_be_bytes([alpha, straight(red), straight(green), straight(blue)]);
        }
        Ok(CursorBitmap::new(
            self.width,
            self.height,
            self.width,
            self.pixels,
        )?)
    }
}

#[derive(serde::Deserialize)]
struct Selection {
    #[serde(default)]
    daily: bool,
    shared_capture_abi: Option<u32>,
    gpu_fault: Option<fault::Fault>,
    #[serde(default)]
    sleep_wake: bool,
    suspend_count: Option<u64>,
    #[serde(default)]
    lock_cycle: bool,
    #[serde(default)]
    initially_locked: bool,
    #[serde(default)]
    repeat_lock: bool,
    #[serde(default)]
    lock_glyph: bool,
    lock_pointer: Option<LockPointer>,
    dock: String,
    instance: u32,
    #[serde(flatten)]
    first: SelectedCard,
    second: Option<SelectedCard>,
    gpu_uuid: Option<String>,
    monitors: Vec<String>,
}

impl SelectedCard {
    fn verify_card(&self) -> Result<()> {
        let root = PathBuf::from("/sys/class/drm");
        let card = root.join(format!("card{}", self.card));
        ensure!(
            card.metadata()?.ino() == self.inode
                && card.join("device/driver").canonicalize()?.ends_with("evdi"),
            "selected EVDI card was replaced"
        );
        ensure!(
            self.connector.starts_with(&format!("card{}-", self.card))
                && !self.connector.contains('/')
                && fs::read_to_string(root.join(&self.connector).join("status"))?.trim()
                    == "disconnected",
            "selected EVDI card is still connected"
        );
        Ok(())
    }
}
impl Selection {
    fn verify_mode(&self, args: &Cli) -> Result<()> {
        ensure!(
            self.daily == args.daily,
            "daily mode differs from the supervised selection"
        );
        self.verify_capture(args.capture)?;
        self.verify_lock_trial(args.duration)?;
        self.verify_fault(args)
    }

    fn verify_capture(&self, capture: CaptureHandling) -> Result<()> {
        let shared = matches!(capture, CaptureHandling::Shared);
        let desktop = self.daily && shared && self.second.is_some() && self.lock_cycle;
        ensure!(
            !self.initially_locked || desktop,
            "a locked start requires supervised daily KDE capture"
        );
        ensure!(
            self.shared_capture_abi == shared.then_some(SHARED_CAPTURE_ABI),
            "shared capture ABI differs from the supervised selection"
        );
        if shared {
            ensure!(
                (desktop || (!self.lock_cycle && self.lock_pointer.is_none()))
                    && !self.repeat_lock
                    && !self.lock_glyph
                    && !self.sleep_wake
                    && self.suspend_count.is_none()
                    && self.gpu_fault.is_none(),
                "unsupported shared capture selection"
            );
        }
        Ok(())
    }

    fn verify_fault(&self, args: &Cli) -> Result<()> {
        ensure!(
            args.gpu_fault == self.gpu_fault,
            "GPU fault differs from the supervised selection"
        );
        if self.gpu_fault.is_some() {
            ensure!(
                self.second.is_some()
                    && !self.lock_cycle
                    && !self.lock_glyph
                    && self.lock_pointer.is_none()
                    && !self.repeat_lock
                    && !self.sleep_wake
                    && self.suspend_count.is_none(),
                "GPU faults require a separate dual trial"
            );
        }
        Ok(())
    }

    fn verify_lock_trial(&self, duration: Option<u64>) -> Result<()> {
        ensure!(
            !self.repeat_lock
                || (self.second.is_some()
                    && self.lock_cycle
                    && self.suspend_count.is_none()
                    && !self.sleep_wake),
            "repeated locks require a separate dual lock trial"
        );
        ensure!(
            self.daily || self.repeat_lock || duration.is_none_or(|d| d <= 900),
            "only daily mode or a repeated lock trial can run longer than 900 seconds"
        );
        Ok(())
    }

    fn verify_cards(&self) -> Result<()> {
        self.first.verify_card()?;
        if let Some(second) = &self.second {
            second.verify_card()?;
        }
        Ok(())
    }

    fn pair(&self, edids: [&str; 2]) -> Result<[i32; 2]> {
        let second = self.second.as_ref().context("second EVDI card missing")?;
        ensure!(
            self.first.card != second.card && self.monitors.len() == 2 && edids[0] != edids[1],
            "two distinct cards and physical monitors required"
        );
        for edid in edids {
            self.verify_monitor(edid)?;
        }
        let mut cards = [i32::from(self.first.card), i32::from(second.card)];
        if self.monitors[0] != edids[0] {
            cards.swap(0, 1);
        }
        Ok(cards)
    }

    fn verify_dock(&self) -> Result<()> {
        let port = PathBuf::from("/sys/bus/usb/devices").join(&self.dock);
        ensure!(
            fs::read_to_string(port.join("devnum"))?
                .trim()
                .parse::<u32>()?
                == self.instance,
            "selected dock reconnected during handover"
        );
        Ok(())
    }

    fn verify_monitor(&self, edid: &str) -> Result<()> {
        ensure!(
            !edid.is_empty() && self.monitors.iter().filter(|e| *e == edid).count() == 1,
            "physical dock output does not match the expected monitor selection"
        );
        Ok(())
    }
}

#[derive(Default, Clone, Copy)]
struct HeadTotals {
    previous: PreviousCapture,
    captures: u64,
    superseded: u64,
    frames: u64,
    bytes: u64,
    max_frame_age: Duration,
    long_frame_ages: u64,
    diagnostics: CaptureDiagnostics,
}

#[derive(Default, Clone, Copy)]
struct PreviousCapture {
    captures: u64,
    superseded: u64,
    diagnostics: CaptureDiagnostics,
}

impl HeadTotals {
    fn disconnected(&mut self) {
        self.previous = PreviousCapture {
            captures: self.captures,
            superseded: self.superseded,
            diagnostics: self.diagnostics,
        };
    }

    fn update(&mut self, captures: u64, superseded: u64, mut diagnostics: CaptureDiagnostics) {
        self.captures = self.previous.captures + captures;
        self.superseded = self.previous.superseded + superseded;
        let old = self.previous.diagnostics;
        diagnostics.unchanged += old.unchanged;
        diagnostics.event_waits += old.event_waits;
        diagnostics.grab_time += old.grab_time;
        diagnostics.comparison_time += old.comparison_time;
        diagnostics.shared_capture_copies += old.shared_capture_copies;
        diagnostics.shared_capture_duplicates += old.shared_capture_duplicates;
        diagnostics.shared_capture_bytes += old.shared_capture_bytes;
        diagnostics.shared_capture_imports += old.shared_capture_imports;
        diagnostics.shared_capture_time += old.shared_capture_time;
        diagnostics.ddcci_requests += old.ddcci_requests;
        diagnostics.ddcci_submitted += old.ddcci_submitted;
        diagnostics.ddcci_negative += old.ddcci_negative;
        diagnostics.ddcci_slowest = diagnostics.ddcci_slowest.max(old.ddcci_slowest);
        // The registered capture pool lives across EVDI connections.
        diagnostics.repair_time = diagnostics.repair_time.max(old.repair_time);
        diagnostics.repair_bytes = diagnostics.repair_bytes.max(old.repair_bytes);
        diagnostics.pool_exhaustions = diagnostics.pool_exhaustions.max(old.pool_exhaustions);
        diagnostics.pool_peak_leases = diagnostics.pool_peak_leases.max(old.pool_peak_leases);
        self.diagnostics = diagnostics;
    }
}

struct Log {
    fault: Option<fault::Trigger>,
    watch: Option<watch::Watch>,
    lock_pending: bool,
    sleep_wake: Option<std::process::Child>,
    head: u8,
    outputs: [HeadTotals; 2],
    selection: Selection,
    file: events::Journal,
    started: Instant,
    health_at: Instant,
    notify_at: Instant,
    ready: bool,
    frames: u64,
    captures: u64,
    superseded_captures: u64,
    cursor_events: u64,
    bytes: u64,
    cpu_start: f64,
    capture_diagnostics: CaptureDiagnostics,
    loop_iterations: u64,
    sensor: Option<PathBuf>,
    validation: Option<[gpu::ValidationCounter; 2]>,
}

fn lock_marker(dir: &str, daily: bool) -> PathBuf {
    let mut path = PathBuf::from(dir);
    if daily {
        path.push("runtime");
    }
    path.join(".lock-pending")
}

fn mark_lock(marker: &std::path::Path, pending: bool) -> Result<()> {
    let result = if pending {
        File::create_new(marker).map(drop)
    } else {
        fs::remove_file(marker)
    };
    match result {
        Err(e) if pending && e.kind() == std::io::ErrorKind::AlreadyExists => Ok(()),
        Err(e) if !pending && e.kind() == std::io::ErrorKind::NotFound => Ok(()),
        other => other.context("recording the lock for DisplayLink recovery"),
    }
}

fn helper_command(dir: &str, action: &str, daily: bool) -> std::process::Command {
    let mut cmd = std::process::Command::new("/usr/bin/python3");
    if daily {
        cmd.arg("-I")
            .env_remove("NOTIFY_SOCKET")
            .env_remove("WATCHDOG_USEC");
        for (key, _) in std::env::vars_os() {
            if key.to_str().is_some_and(|k| {
                k == "VINO_USB_FD"
                    || k.starts_with("VINO_DRM_FD_")
                    || k.starts_with("VINO_ACQUIRE_FD_")
            }) {
                cmd.env_remove(key);
            }
        }
    }
    cmd.arg(format!("{dir}/helper.py")).arg(action).arg(dir);
    cmd
}

impl Log {
    fn new(selection: Selection, head: u8, file: events::Journal) -> Self {
        let now = Instant::now();
        Self {
            fault: None,
            watch: None,
            lock_pending: false,
            sleep_wake: None,
            selection,
            head,
            outputs: [HeadTotals::default(); 2],
            file,
            started: now,
            health_at: now,
            notify_at: now,
            ready: false,
            frames: 0,
            captures: 0,
            superseded_captures: 0,
            cursor_events: 0,
            bytes: 0,
            cpu_start: cpu_seconds(),
            capture_diagnostics: CaptureDiagnostics::default(),
            loop_iterations: 0,
            sensor: None,
            validation: None,
        }
    }

    /// Timed trials still record phase boundaries. During daily sessions
    /// the watcher alone owns the marker so an older queued unlock can
    /// never remove a newer lock warning.
    fn record_lock(&self) -> Result<()> {
        if self.selection.daily {
            return Ok(());
        }
        let marker = lock_marker(&std::env::var("VINO_TRIAL_DIR")?, false);
        mark_lock(&marker, self.lock_pending)
    }

    fn emit(&mut self, mut value: serde_json::Value) -> Result<()> {
        value["elapsed_s"] = json!(self.started.elapsed().as_secs_f64());
        value["monotonic_ns"] = json!(monotonic_ns()?);
        self.file.event(value)
    }
}
impl trial::DualObserver for Log {
    fn initially_locked(&self) -> bool {
        self.selection.initially_locked
    }

    fn repeat_lock(&self) -> bool {
        self.selection.repeat_lock
    }

    fn pair(&mut self, edids: [&[u8]; 2]) -> Result<[i32; 2], String> {
        let hex = edids.map(|bytes| bytes.iter().map(|b| format!("{b:02x}")).collect::<String>());
        let cards = self
            .selection
            .pair([&hex[0], &hex[1]])
            .map_err(|e| e.to_string())?;
        self.selection
            .verify_dock()
            .and_then(|_| self.selection.verify_cards())
            .map_err(|e| e.to_string())?;
        for (head, edid) in hex.into_iter().enumerate() {
            self.emit(json!({"event":"monitor","head":head,"card":cards[head],"edid":edid}))
                .map_err(|e| e.to_string())?;
        }
        Ok(cards)
    }

    fn check_card(&self, index: i32) -> Result<(), String> {
        let card = std::iter::once(&self.selection.first)
            .chain(&self.selection.second)
            .find(|c| i32::from(c.card) == index)
            .ok_or("unselected EVDI card")?;
        self.selection
            .verify_dock()
            .and_then(|_| card.verify_card())
            .map_err(|e| e.to_string())
    }

    fn output_event(&mut self, head: u8, event: &str) -> Result<(), String> {
        if event == "removed" {
            self.outputs[usize::from(head)].disconnected();
        }
        self.emit(json!({"event":"output","head":head,"state":event}))
            .and_then(|_| self.file.flush())
            .map_err(|e| e.to_string())
    }

    fn arm_session(
        &self,
        wake: std::sync::mpsc::SyncSender<()>,
    ) -> Result<std::sync::Arc<std::sync::OnceLock<Instant>>, String> {
        self.watch
            .as_ref()
            .ok_or("missing dual session watcher")?
            .arm(wake)
            .map_err(|e| e.to_string())
    }

    fn session_event(&mut self) -> Result<Option<trial::SessionEvent>, String> {
        let watch = self.watch.as_mut().ok_or("missing dual session watcher")?;
        let Some(reason) = watch.next().map_err(|e| e.to_string())? else {
            return Ok(None);
        };
        match reason.as_str() {
            "suspending" => {
                self.lock_pending = true;
                Ok(Some(trial::SessionEvent::Suspend))
            }
            "locking" => {
                self.lock_pending = true;
                Ok(Some(trial::SessionEvent::Locking {
                    guard: watch.guard(),
                }))
            }
            "locked" | "unlocked" | "resumed" => {
                let locked = reason != "unlocked";
                self.lock_pending = locked;
                Ok(Some(trial::SessionEvent::Refresh {
                    locked,
                    resumed: reason == "resumed",
                    guard: watch.guard(),
                }))
            }
            _ => {
                self.lock_pending |= reason == "lock";
                let delay = watch.notice_delay().map(|d| d.as_secs_f64() * 1000.0);
                self.emit(json!({"event":"session_end","reason":reason,"notice_delay_ms":delay}))
                    .map_err(|e| e.to_string())?;
                Ok(Some(trial::SessionEvent::Stop))
            }
        }
    }

    fn outputs_blanked(&mut self, active: [bool; 2]) -> Result<(), String> {
        self.emit(json!({"event":"outputs_blanked","active_before_stop":active}))
            .map_err(|e| e.to_string())
    }

    fn head_frame(
        &mut self,
        head: u8,
        capture: CaptureStats,
        stats: PresentStats,
    ) -> Result<(), String> {
        self.head = head;
        self.frame(capture, stats)
    }

    fn head_totals(
        &mut self,
        head: u8,
        captures: u64,
        superseded: u64,
        diagnostics: CaptureDiagnostics,
    ) {
        let output = &mut self.outputs[usize::from(head)];
        output.update(captures, superseded, diagnostics);
        self.captures = self.outputs.iter().map(|s| s.captures).sum();
        self.superseded_captures = self.outputs.iter().map(|s| s.superseded).sum();
        let [a, b] = self.outputs.map(|s| s.diagnostics);
        self.capture_diagnostics = CaptureDiagnostics {
            unchanged: a.unchanged + b.unchanged,
            event_waits: a.event_waits + b.event_waits,
            comparison_time: a.comparison_time + b.comparison_time,
            shared_capture_copies: a.shared_capture_copies + b.shared_capture_copies,
            shared_capture_duplicates: a.shared_capture_duplicates + b.shared_capture_duplicates,
            shared_capture_bytes: a.shared_capture_bytes + b.shared_capture_bytes,
            shared_capture_imports: a.shared_capture_imports + b.shared_capture_imports,
            shared_capture_time: a.shared_capture_time + b.shared_capture_time,
            repair_bytes: a.repair_bytes + b.repair_bytes,
            repair_time: a.repair_time + b.repair_time,
            grab_time: a.grab_time + b.grab_time,
            pool_peak_leases: a.pool_peak_leases.max(b.pool_peak_leases),
            pool_exhaustions: a.pool_exhaustions + b.pool_exhaustions,
            ..CaptureDiagnostics::default()
        };
    }
}

impl Log {
    fn head_report(&self) -> Option<Vec<serde_json::Value>> {
        self.selection.second.as_ref()?;
        Some(
            self.outputs
                .iter()
                .enumerate()
                .map(|(head, totals)| {
                    json!({
                        "head":head, "frames_submitted":totals.frames, "bytes":totals.bytes,
                        "validation_errors":self.validation.as_ref().map(|c| c[head].errors()),
                        "captures":totals.captures, "superseded_captures":totals.superseded,
                        "unchanged_captures":totals.diagnostics.unchanged,
                        "ddcci_requests":totals.diagnostics.ddcci_requests,
                        "ddcci_submitted":totals.diagnostics.ddcci_submitted,
                        "ddcci_negative":totals.diagnostics.ddcci_negative,
                        "ddcci_slowest_ms":totals.diagnostics.ddcci_slowest.as_secs_f64()*1000.0,
                        "grab_ms":totals.diagnostics.grab_time.as_secs_f64()*1000.0,
                        "comparison_ms":totals.diagnostics.comparison_time.as_secs_f64()*1000.0,
                        "shared_capture_copies":totals.diagnostics.shared_capture_copies,
                        "shared_capture_duplicates":totals.diagnostics.shared_capture_duplicates,
                        "shared_capture_bytes":totals.diagnostics.shared_capture_bytes,
                        "shared_capture_imports":totals.diagnostics.shared_capture_imports,
                        "shared_capture_ms":totals.diagnostics.shared_capture_time.as_secs_f64()*1000.0,
                        "repair_bytes":totals.diagnostics.repair_bytes,
                        "pool_peak_leases":totals.diagnostics.pool_peak_leases,
                        "pool_exhaustions":totals.diagnostics.pool_exhaustions,
                        "max_frame_age_ms":totals.max_frame_age.as_secs_f64()*1000.0,
                        "long_frame_ages":totals.long_frame_ages
                    })
                })
                .collect(),
        )
    }
}

impl Observer for Log {
    fn phase(&mut self, phase: &str) -> Result<(), String> {
        if self.selection.daily && self.ready && phase == "stopping" {
            // Sample CPU before the capture threads exit and /proc loses their counters.
            self.health()?;
        }
        if matches!(phase, "lock_hidden" | "unlock_refresh" | "suspend_ready") {
            self.record_lock().map_err(|e| e.to_string())?;
        }
        self.emit(json!({"event":"phase","phase":phase}))
            .map_err(|e| e.to_string())?;
        self.file.flush().map_err(|e| e.to_string())?;
        if phase == "lock_refresh" && self.selection.suspend_count.is_some() {
            // Recheck the USB address after reading both physical EDIDs,
            // before the scheduler can activate either output.
            self.selection.verify_dock().map_err(|e| e.to_string())?;
        }
        if phase == "suspend_ready" {
            let expected = self.selection.suspend_count.ok_or("unexpected suspend")?;
            let count = fs::read_to_string("/sys/power/suspend_stats/success")
                .map_err(|e| e.to_string())?;
            if count.trim().parse::<u64>().ok() != Some(expected) {
                return Err("laptop slept before the dock was released".into());
            }
            suspend_watchdog(true).map_err(|e| e.to_string())?;
            return self
                .watch
                .as_mut()
                .ok_or("missing suspend watcher")?
                .parked()
                .map_err(|e| e.to_string());
        }
        let action = match phase {
            // Start X11 diagnostics before connecting EVDI. After a modeset, X11 can
            // wait for our first capture, so waiting for a new X client there deadlocks.
            "engaging" if !self.selection.daily => Some("trace-start"),
            "resuming" => {
                suspend_watchdog(false).map_err(|e| e.to_string())?;
                Some("check-resume")
            }
            "waiting_for_mode" | "reconnecting" => Some("layout"),
            "running" | "reconnected" if self.selection.second.is_some() => Some("verify-dual"),
            _ => None,
        };
        if let Some(action) = action {
            let directory =
                std::env::var("VINO_TRIAL_DIR").map_err(|_| "missing trial directory")?;
            let output = helper_command(&directory, action, self.selection.daily)
                .output()
                .map_err(|e| e.to_string())?;
            if !output.status.success() {
                return Err(format!(
                    "trial {action} failed: {}",
                    String::from_utf8_lossy(&output.stderr).trim()
                ));
            }
            if action == "check-resume" {
                // The same dock can receive a new USB address after sleep.
                // Only the privileged helper can authorise that change.
                self.selection.instance = String::from_utf8_lossy(&output.stdout)
                    .trim()
                    .parse()
                    .map_err(|_| "invalid USB address after resume")?;
                self.selection.verify_dock().map_err(|e| e.to_string())?;
                notify(b"WATCHDOG=1").map_err(|e| e.to_string())?;
            }
        }
        Ok(())
    }
    fn connected(&mut self, edid: &[u8]) -> Result<(), String> {
        let hex: String = edid.iter().map(|b| format!("{b:02x}")).collect();
        // This callback precedes both the EVDI connection and pattern activation.
        self.selection
            .verify_monitor(&hex)
            .and_then(|_| self.selection.verify_dock())
            .and_then(|_| self.selection.verify_cards())
            .map_err(|e| e.to_string())?;
        self.emit(json!({"event":"monitor","head":self.head,"edid":hex}))
            .map_err(|e| e.to_string())
    }
    fn frame(&mut self, capture: CaptureStats, stats: PresentStats) -> Result<(), String> {
        if self.selection.second.is_none() {
            self.captures = self.captures.max(capture.sequence);
        }
        let totals = &mut self.outputs[usize::from(self.head)];
        totals.frames += u64::from(stats.presentations > 0);
        totals.bytes += stats.bytes as u64;
        self.cursor_events += capture.cursor_events;
        self.frames += u64::from(stats.presentations > 0);
        self.bytes += stats.bytes as u64;
        // Queue age is the wait between capture completion and the encoder
        // taking a new snapshot. Cursor-only updates reuse earlier images.
        if capture.captured && stats.presentations > 0 {
            totals.max_frame_age = totals.max_frame_age.max(capture.age);
            totals.long_frame_ages += u64::from(capture.age > Duration::from_millis(50));
        }
        if self.selection.daily {
            return Ok(());
        }
        self.emit(json!({"event":"frame","head":self.head,"captured":capture.captured,"capture_ms":capture.elapsed.as_secs_f64()*1000.0,
            "content_changed":capture.content_changed,
            "capture_sequence":capture.sequence,"capture_age_ms":capture.age.as_secs_f64()*1000.0,
            "damage_rects":capture.damage_rects,"damage_pixels":capture.damage_pixels,
            "cursor_events":capture.cursor_events,"cursor_composite_ms":capture.cursor_composite.as_secs_f64()*1000.0,
            "changed_strips":stats.changed_strips,"changed_bounds":stats.changed_bounds,
            "encode_ms":stats.encode_time.as_secs_f64()*1000.0,"usb_ms":stats.usb_time.as_secs_f64()*1000.0,
            "bytes":stats.bytes,"presentations":stats.presentations})).map_err(|e|e.to_string())
    }
    fn capture_totals(&mut self, captures: u64, superseded: u64) {
        self.captures = captures;
        self.superseded_captures = superseded;
    }
    fn capture_diagnostics(&mut self, diagnostics: CaptureDiagnostics) {
        self.capture_diagnostics = diagnostics;
    }
    fn progress(&mut self, ready: bool) -> Result<(), String> {
        self.loop_iterations += 1;
        if ready && !self.ready {
            notify(b"READY=1\nWATCHDOG=1").map_err(|e| e.to_string())?;
            self.ready = true;
            if self.selection.second.is_some() {
                self.emit(json!({"event":"dual_ready"}))
                    .map_err(|e| e.to_string())?;
                self.file.flush().map_err(|e| e.to_string())?;
                if self.selection.daily {
                    self.file.layout_verified();
                    self.health()?;
                }
                if let Some(trigger) = &self.fault {
                    trigger.arm();
                }
                if self.selection.sleep_wake {
                    // Keep the cycle in the supervised worker's cgroup. It must
                    // never block video, keepalives or the lock watcher.
                    let dir = std::env::var("VINO_TRIAL_DIR").map_err(|e| e.to_string())?;
                    self.sleep_wake = Some(
                        std::process::Command::new("/usr/bin/python3")
                            .arg(format!("{dir}/helper.py"))
                            .arg("sleep-wake")
                            .arg(dir)
                            .stdin(std::process::Stdio::null())
                            .spawn()
                            .map_err(|e| format!("start display power check: {e}"))?,
                    );
                }
            }
        }
        if self.notify_at.elapsed() >= Duration::from_secs(1) {
            if let Some(child) = self.sleep_wake.as_mut() {
                if let Some(status) = child.try_wait().map_err(|e| e.to_string())? {
                    self.sleep_wake = None;
                    if !status.success() {
                        return Err(format!(
                            "display power check failed ({status}), see sleep-wake.json"
                        ));
                    }
                    self.emit(json!({"event":"wake_layout_verified"}))
                        .map_err(|e| e.to_string())?;
                }
            }
            self.selection
                .verify_dock()
                .map_err(|e| format!("dock disconnected or replaced: {e}"))?;
            if self.ready {
                notify(b"WATCHDOG=1").map_err(|e| e.to_string())?;
            }
            self.notify_at = Instant::now();
        }
        let health_period = if self.selection.daily { 10 } else { 1 };
        if (self.ready || !self.selection.daily)
            && self.health_at.elapsed() >= Duration::from_secs(health_period)
        {
            self.health()?;
        }
        Ok(())
    }
    fn stopping(&self) -> bool {
        STOP.load(Ordering::Relaxed)
    }
}

impl Log {
    fn health(&mut self) -> Result<(), String> {
        self.emit(
            json!({"event":"health","frames_submitted":self.frames,"captures":self.captures,
            "cursor_events":self.cursor_events,"superseded_captures":self.superseded_captures,
            "bytes":self.bytes,"process_cpu_seconds":cpu_seconds()-self.cpu_start,
            "unchanged_captures":self.capture_diagnostics.unchanged,
            "capture_event_waits":self.capture_diagnostics.event_waits,
            "rgb_conversion_ms":self.capture_diagnostics.conversion_time.as_secs_f64()*1000.0,
            "rgb_comparison_ms":self.capture_diagnostics.comparison_time.as_secs_f64()*1000.0,
            "snapshot_bytes":self.capture_diagnostics.snapshot_bytes,
            "repair_bytes":self.capture_diagnostics.repair_bytes,
            "repair_ms":self.capture_diagnostics.repair_time.as_secs_f64()*1000.0,
            "grab_ms":self.capture_diagnostics.grab_time.as_secs_f64()*1000.0,
            "pool_peak_leases":self.capture_diagnostics.pool_peak_leases,
            "pool_exhaustions":self.capture_diagnostics.pool_exhaustions,
            "shared_capture_copies":self.capture_diagnostics.shared_capture_copies,
            "shared_capture_duplicates":self.capture_diagnostics.shared_capture_duplicates,
            "shared_capture_bytes":self.capture_diagnostics.shared_capture_bytes,
            "shared_capture_imports":self.capture_diagnostics.shared_capture_imports,
            "shared_capture_ms":self.capture_diagnostics.shared_capture_time.as_secs_f64()*1000.0,
            "presentation_loop_iterations":self.loop_iterations,
            "thread_cpu":thread_cpu(),"gpu_sensor":self.sensor.as_deref().map(sensor_sample),
            "queue_capacity":1,"outputs":self.head_report()}),
        )
        .map_err(|e| e.to_string())?;
        self.file.flush().map_err(|e| e.to_string())?;
        self.health_at = Instant::now();
        Ok(())
    }
}

// These periodic diagnostics are optional. A missing counter must not stop display
// recovery or be presented as zero activity. GPU readings cover the device, not just Vino.
fn thread_cpu() -> Vec<serde_json::Value> {
    // SAFETY: sysconf has no pointer arguments and only reads the clock-tick scale.
    let ticks = unsafe { libc::sysconf(libc::_SC_CLK_TCK) };
    if ticks <= 0 {
        return Vec::new();
    }
    let Ok(tasks) = fs::read_dir("/proc/self/task") else {
        return Vec::new();
    };
    tasks
        .flatten()
        .filter_map(|task| {
            let text = fs::read_to_string(task.path().join("stat")).ok()?;
            let (left, rest) = text.rsplit_once(')')?;
            let (tid, name) = left.split_once('(')?;
            let fields: Vec<_> = rest.split_whitespace().collect();
            let user = fields.get(11)?.parse::<u64>().ok()?;
            let system = fields.get(12)?.parse::<u64>().ok()?;
            Some(json!({"tid":tid.trim().parse::<u32>().ok()?,"name":name,
            "user_seconds":user as f64 / ticks as f64,
            "system_seconds":system as f64 / ticks as f64}))
        })
        .collect()
}

fn sensor_for(info: &vino_gpu_encoder::gpu::DeviceInfo) -> Option<PathBuf> {
    let mut matches = Vec::new();
    for entry in fs::read_dir("/sys/class/drm").ok()?.flatten() {
        let name = entry.file_name();
        let name = name.to_str()?;
        if !name
            .strip_prefix("card")
            .is_some_and(|n| !n.is_empty() && n.bytes().all(|c| c.is_ascii_digit()))
        {
            continue;
        }
        let device = entry.path().join("device");
        if fs::read_to_string(device.join("vendor"))
            .ok()
            .as_deref()
            .map(str::trim)
            != Some(format!("0x{:04x}", info.vendor_id).as_str())
            || fs::read_to_string(device.join("device"))
                .ok()
                .as_deref()
                .map(str::trim)
                != Some(format!("0x{:04x}", info.device_id).as_str())
        {
            continue;
        }
        let Ok(hwmons) = fs::read_dir(device.join("hwmon")) else {
            continue;
        };
        for hw in hwmons.flatten() {
            if fs::read_to_string(hw.path().join("name"))
                .ok()
                .as_deref()
                .map(str::trim)
                == Some("amdgpu")
            {
                matches.push(hw.path());
            }
        }
    }
    (matches.len() == 1).then(|| matches.remove(0))
}

fn sensor_sample(hwmon: &std::path::Path) -> serde_json::Value {
    let read = |path: PathBuf| {
        fs::read_to_string(path)
            .ok()?
            .trim()
            .parse::<f64>()
            .ok()
            .filter(|v| v.is_finite())
    };
    json!({"scope":"whole AMD device; not Vino alone or whole-laptop power",
        "reported_watts":read(hwmon.join("power1_average")).map(|v| v / 1e6),
        "temperature_c":read(hwmon.join("temp1_input")).map(|v| v / 1e3),
        "gpu_clock_mhz":read(hwmon.join("freq1_input")).map(|v| v / 1e6),
        "gpu_busy_percent":hwmon.parent().and_then(std::path::Path::parent).and_then(|p| read(p.join("gpu_busy_percent")))})
}

fn cpu_seconds() -> f64 {
    let mut t = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    // SAFETY: a valid writable timespec and a process CPU clock identifier.
    unsafe {
        libc::clock_gettime(libc::CLOCK_PROCESS_CPUTIME_ID, &mut t);
    }
    t.tv_sec as f64 + t.tv_nsec as f64 / 1e9
}

// Only the parked interval needs a longer service watchdog. Bring back
// systemd's original interval before checking the session or reopening USB.
fn suspend_watchdog(parked: bool) -> Result<()> {
    let original = std::env::var("WATCHDOG_USEC")?.parse::<u64>()?;
    ensure!(original > 0, "missing suspend watchdog");
    let grace = trial::RESUME_SIGNAL_TIMEOUT + Duration::from_secs(5);
    let interval = if parked {
        Duration::from_micros(original).max(grace)
    } else {
        Duration::from_micros(original)
    };
    notify(format!("WATCHDOG_USEC={}\nWATCHDOG=1", interval.as_micros()).as_bytes())
}

fn notify(message: &[u8]) -> Result<()> {
    let path = std::env::var("NOTIFY_SOCKET").context("missing systemd notification socket")?;
    let addr = if let Some(name) = path.strip_prefix('@') {
        SocketAddr::from_abstract_name(name)?
    } else {
        SocketAddr::from_pathname(path)?
    };
    UnixDatagram::unbound()?.send_to_addr(message, &addr)?;
    Ok(())
}

const SHARED_CAPTURE_ABI: u32 = 2;

fn validate_capture_arguments(args: &Cli) -> Result<()> {
    if args.daily {
        ensure!(
            args.second_card.is_some() && matches!(args.capture, CaptureHandling::Shared),
            "daily mode requires two displays with shared capture"
        );
    }
    if matches!(args.capture, CaptureHandling::Shared) {
        let (min, limit) = if args.daily {
            (0, daily::MAX_SECONDS)
        } else {
            (1, 120)
        };
        ensure!(
            args.validation || args.continuous_daily(),
            "shared capture requires --validation for preflight and timed sessions"
        );
        ensure!(
            matches!(args.comparison, ComparisonHandling::Gpu)
                && args
                    .duration
                    .is_some_and(|duration| (min..=limit).contains(&duration))
                && args.gpu_fault.is_none()
                && args.private_gpu_fault.is_none(),
            "shared capture requires GPU comparison and --duration {min}..{limit}"
        );
    }
    if args.gpu_fault.is_some() || args.private_gpu_fault.is_some() {
        ensure!(
            args.second_card.is_some()
                && matches!(args.comparison, ComparisonHandling::Gpu)
                && args.validation
                && (args.private_gpu_fault.is_some() || args.duration == Some(30)),
            "GPU faults require a validated dual GPU comparison trial with a 30 second limit"
        );
    }
    // Read-only preflight has no selection file. Live activation also
    // checks the staged lock policy before opening either display.
    ensure!(
        args.second_card.is_some() || args.duration.is_none_or(|d| d <= 900),
        "single display duration exceeds 900 seconds"
    );
    if let Some(second) = args.second_card {
        ensure!(
            second != args.card && !matches!(args.capture, CaptureHandling::Copied),
            "dual trial requires distinct cards and direct or shared capture"
        );
    }
    ensure!(
        matches!(args.capture, CaptureHandling::Copied)
            || (matches!(args.encoder, Backend::Gpu)
                && matches!(args.source, Input::Desktop)
                && matches!(args.cursor, CursorHandling::Client)
                && args.head == 0),
        "direct and shared capture require --encoder gpu --source desktop --cursor client --head 0"
    );
    ensure!(
        !matches!(args.comparison, ComparisonHandling::Gpu)
            || !matches!(args.capture, CaptureHandling::Copied),
        "GPU comparison requires --capture direct or shared"
    );
    Ok(())
}

type SharedCopier = Box<dyn vino_chimera::shared_capture::SharedCaptureCopy>;

fn shared_pair(encoders: &[GpuEncoder; 2], daily: bool) -> Result<[SharedCopier; 2]> {
    let create = if daily {
        GpuEncoder::create_desktop_copier
    } else {
        GpuEncoder::create_verified_shared_capture_copier
    };
    Ok([
        Box::new(create(&encoders[0])?),
        Box::new(create(&encoders[1])?),
    ])
}

fn shared_copier(mode: CaptureHandling, encoder: &GpuEncoder) -> Result<Option<SharedCopier>> {
    if matches!(mode, CaptureHandling::Shared) {
        Ok(Some(Box::new(
            encoder.create_verified_shared_capture_copier()?,
        )))
    } else {
        Ok(None)
    }
}

fn direct_pool(
    args: CaptureHandling,
    encoder: &mut GpuEncoder,
) -> Result<Option<std::sync::Arc<vino_chimera::capture_pool::CapturePool>>> {
    if matches!(args, CaptureHandling::Copied) {
        return Ok(None);
    }
    ensure!(
        encoder.info.vendor_id == 0x1002 && encoder.info.device_type == "INTEGRATED_GPU",
        "the direct desktop trial requires an integrated AMD GPU"
    );
    Ok(Some(encoder.create_capture_pool(1920, 1080, 1088)?))
}

fn preflight(args: &Cli) -> Result<()> {
    validate_capture_arguments(args)?;
    if matches!(args.capture, CaptureHandling::Shared) {
        ensure!(
            fs::read_to_string("/sys/module/evdi/parameters/shared_capture_abi")
                .map(|value| value.trim().parse() == Ok(SHARED_CAPTURE_ABI))
                .unwrap_or(false),
            "shared capture requires the prepared experimental EVDI module (ABI {SHARED_CAPTURE_ABI})"
        );
    }
    // Accept only a sysfs leaf name, never a user-supplied path traversal.
    ensure!(
        !args.dock.is_empty()
            && args
                .dock
                .bytes()
                .all(|b| b.is_ascii_digit() || b == b'-' || b == b'.'),
        "invalid dock path"
    );
    let usb = PathBuf::from("/sys/bus/usb/devices").join(&args.dock);
    ensure!(
        fs::read_to_string(usb.join("idVendor"))?.trim() == "17e9"
            && fs::read_to_string(usb.join("idProduct"))?.trim() == "4307",
        "expected Ella 17e9:4307"
    );
    for card in std::iter::once(args.card).chain(args.second_card) {
        let driver = fs::canonicalize(format!("/sys/class/drm/card{card}/device/driver"))?;
        ensure!(
            driver.file_name().is_some_and(|n| n == "evdi"),
            "card {card} is not EVDI"
        );
    }
    let version = fs::read_to_string("/sys/devices/evdi/version")?;
    ensure!(
        version.trim() == "1.15.1",
        "first trial requires installed EVDI 1.15.1; found {}",
        version.trim()
    );
    Ok(())
}

fn select_radeon(devices: &[DeviceInfo]) -> Result<&DeviceInfo> {
    let mut candidates = devices.iter().filter(|d| {
        d.vendor_id == 0x1002
            && d.device_type == "INTEGRATED_GPU"
            && d.api_version >= ash::vk::API_VERSION_1_2
    });
    let gpu = candidates
        .next()
        .context("no integrated Radeon with Vulkan 1.2")?;
    ensure!(
        candidates.next().is_none(),
        "multiple integrated Radeons, specify --device"
    );
    Ok(gpu)
}

fn open_gpu(args: &Cli, expected: Option<&str>) -> Result<GpuEncoder> {
    let discovered = if args.device.is_none() {
        Some(select_radeon(&gpu::devices()?)?.clone())
    } else {
        None
    };
    let index = args.device.or_else(|| discovered.as_ref().map(|d| d.index));
    let mut encoder = if args.continuous_daily() {
        GpuEncoder::desktop(index, args.validation)
    } else {
        GpuEncoder::new(index, args.validation)
    }?;
    for uuid in [
        expected,
        discovered.as_ref().map(|d| d.device_uuid.as_str()),
    ]
    .into_iter()
    .flatten()
    {
        ensure!(
            encoder.info.device_uuid == uuid,
            "Vulkan device changed since discovery"
        );
    }
    if matches!(args.comparison, ComparisonHandling::Gpu) {
        encoder.prepare_comparison()?;
    }
    Ok(encoder)
}

type DirectPool = std::sync::Arc<vino_chimera::capture_pool::CapturePool>;

fn dual_resources(
    args: &Cli,
    expected: Option<&str>,
) -> Result<([GpuEncoder; 2], [DirectPool; 2])> {
    let mut a = open_gpu(args, expected)?;
    let mut b = open_gpu(args, Some(&a.info.device_uuid))?;
    let pools = [
        direct_pool(args.capture, &mut a)?.context("missing first capture pool")?,
        direct_pool(args.capture, &mut b)?.context("missing second capture pool")?,
    ];
    ensure!(pools[0].id() != pools[1].id(), "overlapping capture pools");
    Ok(([a, b], pools))
}

fn dual_trial(args: &Cli, config: &trial::Config, log: &mut Log) -> Result<()> {
    let mask = if log.selection.lock_glyph {
        ensure!(log.selection.lock_cycle, "lock glyph requires a lock cycle");
        let dir = PathBuf::from(std::env::var("VINO_TRIAL_DIR")?);
        Some(fs::read(dir.join("lock-glyph.gray"))?)
    } else {
        None
    };
    let suspend = log.selection.suspend_count.is_some();
    if log.selection.initially_locked {
        mark_lock(&lock_marker(&std::env::var("VINO_TRIAL_DIR")?, true), true)?;
    }
    let pointer = log
        .selection
        .lock_pointer
        .take()
        .map(LockPointer::into_bitmap)
        .transpose()?;
    if log.selection.lock_cycle || suspend {
        log.emit(match &pointer {
            Some(bitmap) => json!({"event":"lock_pointer","source":"theme",
                                   "width":bitmap.width(),"height":bitmap.height()}),
            None => json!({"event":"lock_pointer","source":"builtin"}),
        })?;
    }
    let watcher = watch::Watch::start(
        log.selection.lock_cycle || suspend,
        suspend,
        log.selection.daily,
    )?;
    if let Some(failure) = log.selection.gpu_fault {
        let path = PathBuf::from(std::env::var("VINO_TRIAL_DIR")?).join("gpu-fault-marker.json");
        log.fault = Some(fault::Trigger::new(failure, &path, Some(watcher.guard()))?);
    }
    log.watch = Some(watcher);
    let (mut encoders, pools) = dual_resources(args, log.selection.gpu_uuid.as_deref())?;
    if log.selection.daily && args.validation {
        log.validation = Some(encoders.each_ref().map(GpuEncoder::validation_counter));
    }
    log.sensor = sensor_for(&encoders[0].info);
    log.emit(json!({"event":"gpu","device":encoders[0].info,"encoders":2,
        "gpu_timestamps":encoders.iter().all(GpuEncoder::has_timestamps)}))?;
    let result = if matches!(args.capture, CaptureHandling::Shared) {
        let copiers = shared_pair(&encoders, args.daily)?;
        if log.selection.daily {
            trial::run_dual_daily(config, &mut encoders, pools, copiers, pointer, log)
        } else {
            trial::run_dual_shared(config, &mut encoders, pools, copiers, log)
        }
    } else if let Some(trigger) = log.fault.clone() {
        let mut checked = fault::wrap(&mut encoders, &trigger);
        trial::run_dual(config, &mut checked, pools, None, None, log)
    } else {
        trial::run_dual(config, &mut encoders, pools, mask.as_deref(), pointer, log)
    };
    // Retry a terminal lock warning here if the watcher could not persist it.
    if log.lock_pending {
        log.record_lock()?;
    }
    for (head, encoder) in encoders.iter().enumerate() {
        let mut stages = json!(encoder.stage_times);
        if args.daily && !encoder.has_timestamps() {
            for key in ["transform_ms", "pack_ms", "fused_ms", "compare_gpu_ms"] {
                stages[key] = serde_json::Value::Null;
            }
        }
        log.emit(
            json!({"event":"gpu_totals","head":head,"dispatches":encoder.dispatches,
                        "encoded_strips":encoder.encoded_strips,"stages":stages,
                        "validation_errors":(!args.daily || args.validation).then(|| encoder.validation_errors())}),
        )?;
    }
    result.map_err(anyhow::Error::msg)?;
    ensure!(
        encoders.iter().all(|gpu| gpu.validation_errors() == 0),
        "Vulkan validation errors"
    );
    Ok(())
}

fn main() -> Result<()> {
    let args = Cli::parse();
    ensure!(
        args.daily || std::env::var_os("VINO_DAILY").is_none(),
        "invalid daily mode"
    );
    let daily_uid = if args.daily && !args.check {
        validate_capture_arguments(&args)?;
        Some(daily::initialise(&args)?)
    } else {
        None
    };
    if let Some(failure) = args.private_gpu_fault {
        validate_capture_arguments(&args)?;
        let dir = PathBuf::from(std::env::var("VINO_TRIAL_DIR")?);
        // This branch never opens a display, even when staging fails.
        let state: serde_json::Value = serde_json::from_slice(&fs::read(dir.join("state.json"))?)?;
        // SAFETY: geteuid has no preconditions.
        ensure!(
            unsafe { libc::geteuid() } != 0
                && args.dock == "private"
                && std::env::var("VINO_SUPERVISED").as_deref() == Ok("1")
                && std::env::var_os("NOTIFY_SOCKET").is_some()
                && state["mock"] == true
                && state["takeover"] == true
                && state["gpu_fault"] == json!(failure),
            "private GPU tests require the staged user service"
        );
        return fault::private(&args, failure, &dir);
    }
    preflight(&args)?;
    if args.check {
        let shared_abi =
            matches!(args.capture, CaptureHandling::Shared).then_some(SHARED_CAPTURE_ABI);
        if let Some(second) = args.second_card {
            let (encoders, _pools) = dual_resources(&args, None)?;
            if shared_abi.is_some() {
                shared_pair(&encoders, args.daily)?;
            }
            ensure!(
                encoders.iter().all(|gpu| gpu.validation_errors() == 0),
                "Vulkan validation errors"
            );
            println!(
                "{}",
                json!({"preflight":"ok","selection_abi":1,"dual_session_watch":true,"dual_gpu_fault":true,
                "daily":args.daily,
                "daily_standalone":args.daily,
                "daily_unlimited":args.daily && args.duration == Some(0),
                "validation_enabled":args.validation,"gpu_timestamps":encoders.iter().all(GpuEncoder::has_timestamps),
                "dual_lock_check":true,"dual_lock_handover":true,"dual_lock_cycle":true,"dual_repeat_lock":true,
                "dual_lock_glyph":true,"dual_lock_pointer":true,"dual_sleep_wake":true,"dual_suspend_resume":true,"gpu":encoders[0].info,
                "capture":format!("{:?}",args.capture).to_lowercase(),
                "shared_capture_abi":shared_abi, "implicit_sync_verified":shared_abi.is_some(),
                "comparison":format!("{:?}",args.comparison).to_lowercase(),"capture_slots":4,
                "cards":[args.card,second],"encoders":2})
            );
        } else if matches!(args.encoder, Backend::Gpu) {
            let mut gpu = open_gpu(&args, None)?;
            let pool = direct_pool(args.capture, &mut gpu)?;
            let copier = shared_copier(args.capture, &gpu)?;
            ensure!(gpu.validation_errors() == 0, "Vulkan validation errors");
            println!(
                "{}",
                serde_json::to_string(&json!({"preflight":"ok","selection_abi":1,"gpu":gpu.info,
                    "capture":format!("{:?}",args.capture).to_lowercase(),
                    "shared_capture_abi":shared_abi,"implicit_sync_verified":copier.is_some(),
                    "comparison":format!("{:?}",args.comparison).to_lowercase(),
                    "capture_slots":if pool.is_some() {4} else {0}}))?
            );
        } else {
            println!("{{\"preflight\":\"ok\",\"selection_abi\":1,\"encoder\":\"cpu\"}}");
        }
        return Ok(());
    }
    ensure!(
        std::env::var("VINO_SUPERVISED").as_deref() == Ok("1")
            && std::env::var_os("NOTIFY_SOCKET").is_some(),
        "launch with tools/gpu/live-trial.py; supervision is required"
    );
    let directory = PathBuf::from(std::env::var("VINO_TRIAL_DIR")?);
    let selection: Selection =
        serde_json::from_slice(&fs::read(directory.join("selection.json"))?)?;
    ensure!(
        args.dock == selection.dock
            && args.card == selection.first.card
            && args.second_card == selection.second.as_ref().map(|c| c.card)
            && matches!(args.encoder, Backend::Gpu) == selection.gpu_uuid.is_some(),
        "worker arguments differ from the supervised selection"
    );
    selection.verify_mode(&args)?;
    selection.verify_dock()?;
    selection.verify_cards()?;
    // SAFETY: the handlers only store to a lock-free AtomicBool.
    unsafe {
        libc::signal(libc::SIGINT, stop as *const () as libc::sighandler_t);
        libc::signal(libc::SIGTERM, stop as *const () as libc::sighandler_t);
    }
    let source = match args.source {
        Input::Pattern => Source::Pattern,
        Input::Desktop => Source::Desktop,
    };
    let config = trial::Config {
        dock: args.dock.clone(),
        head: args.head,
        card: i32::from(args.card),
        source,
        cursor: match args.cursor {
            CursorHandling::Client => CursorMode::Client,
            CursorHandling::Evdi => CursorMode::Evdi,
        },
        capture: match args.capture {
            CaptureHandling::Copied => CaptureMode::Copied,
            CaptureHandling::Direct => CaptureMode::Direct,
            CaptureHandling::Shared => CaptureMode::Shared,
        },
        comparison: match args.comparison {
            ComparisonHandling::Cpu => ComparisonMode::Cpu,
            ComparisonHandling::Gpu => ComparisonMode::Gpu,
        },
        duration: Duration::from_secs(args.duration.unwrap_or(if source == Source::Pattern {
            60
        } else {
            900
        })),
        fps: args
            .fps
            .unwrap_or(if source == Source::Pattern { 10 } else { 60 }),
    };
    let file = events::open(
        &directory,
        args.log.as_ref().context("--log is required")?,
        args.daily,
    )?;
    let mut log = Log::new(selection, config.head, file);
    let mut start = json!({"event":"start","encoder":format!("{:?}",args.encoder).to_lowercase(),
        "source":format!("{:?}",args.source).to_lowercase(),"dock":config.dock,"head":config.head,
        "card":config.card,"second_card":args.second_card,"fps_cap":config.fps,"duration_s":config.duration.as_secs(),
        "capture_mode":if source == Source::Desktop {"independent"} else {"pattern"},
        "capture_storage":format!("{:?}",args.capture).to_lowercase(),
        "comparison":format!("{:?}",args.comparison).to_lowercase(),
        "cursor_mode":format!("{:?}",args.cursor).to_lowercase()});
    if let Some(uid) = daily_uid {
        start["daily"] = json!(true);
        start["validation_enabled"] = json!(args.validation);
        start["lock_cycle"] = json!(log.selection.lock_cycle);
        start["initially_locked"] = json!(log.selection.initially_locked);
        start["uid"] = json!(uid);
        start["no_new_privs"] = json!(true);
        start["effective_capabilities"] = json!(0);
    }
    log.emit(start)?;
    let result = match args.encoder {
        Backend::Gpu if args.second_card.is_some() => {
            dual_trial(&args, &config, &mut log).map_err(|e| format!("{e:#}"))
        }
        Backend::Gpu => match open_gpu(&args, log.selection.gpu_uuid.as_deref()) {
            Ok(mut encoder) => {
                log.sensor = sensor_for(&encoder.info);
                log.emit(json!({"event":"gpu","device":encoder.info}))?;
                log.emit(json!({"event":"diagnostics","sensor":log.sensor,
                    "scope":"cumulative capture/CPU counters; device-wide AMD sensors"}))?;
                let pool = direct_pool(args.capture, &mut encoder)?;
                let copier = shared_copier(args.capture, &encoder)?;
                let result =
                    trial::run_with_capture_sources(&config, &mut encoder, &mut log, pool, copier);
                log.emit(json!({"event":"gpu_totals","dispatches":encoder.dispatches,
                    "validation_errors":encoder.validation_errors(),
                    "encoded_strips":encoder.encoded_strips,"stages":encoder.stage_times}))?;
                result
            }
            Err(e) => Err(format!("GPU initialization: {e:#}")),
        },
        Backend::Cpu => match CpuEncoder::new(1) {
            Ok(mut encoder) => trial::run(&config, &mut encoder, &mut log),
            Err(e) => Err(format!("CPU initialization: {e:#}")),
        },
    };
    log.emit(
        json!({"event":"exit","outputs":log.head_report(),"ok":result.is_ok(),"error":result.as_ref().err(),
        "frames_submitted":log.frames,"captures":log.captures,"superseded_captures":log.superseded_captures,
        "unchanged_captures":log.capture_diagnostics.unchanged,
        "shared_capture_copies":log.capture_diagnostics.shared_capture_copies,
        "shared_capture_duplicates":log.capture_diagnostics.shared_capture_duplicates,
        "shared_capture_bytes":log.capture_diagnostics.shared_capture_bytes,
        "shared_capture_imports":log.capture_diagnostics.shared_capture_imports,
        "shared_capture_ms":log.capture_diagnostics.shared_capture_time.as_secs_f64()*1000.0,
        "repair_bytes":log.capture_diagnostics.repair_bytes,
        "process_cpu_seconds":cpu_seconds()-log.cpu_start}),
    )?;
    log.file.flush()?;
    if let Err(error) = result {
        bail!("{error}");
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lock_pointer_preserves_padding_and_unpremultiplies_edges() {
        let pointer = LockPointer {
            width: 2,
            height: 2,
            pixels: vec![0, 0xff4d4d4d, 0x80402010, 0x80_80_80_80],
        };
        assert_eq!(
            pointer.into_bitmap().unwrap().pixels(),
            &[0, 0xff4d4d4d, 0x80804020, 0x80ffffff]
        );
        for (width, height, pixels) in [
            (0, 1, vec![]),
            (1, 1, vec![0]),
            (2, 2, vec![0xffffffff]),
            (1, 129, vec![0xffffffff; 129]),
            (usize::MAX, 2, vec![]),
        ] {
            assert!(LockPointer {
                width,
                height,
                pixels
            }
            .into_bitmap()
            .is_err());
        }
    }

    #[test]
    fn reconnect_keeps_worker_totals_without_counting_pool_repairs_twice() {
        let mut head = HeadTotals::default();
        let stats = CaptureDiagnostics {
            unchanged: 2,
            shared_capture_copies: 5,
            shared_capture_duplicates: 5,
            shared_capture_imports: 1,
            shared_capture_bytes: 500,
            shared_capture_time: Duration::from_millis(5),
            repair_bytes: 90,
            ..Default::default()
        };
        head.update(5, 1, stats);
        head.disconnected();
        head.update(0, 0, Default::default());
        assert_eq!(head.diagnostics.repair_bytes, 90);
        head.update(4, 1, stats);
        assert_eq!(head.diagnostics.shared_capture_copies, 10);
        assert_eq!(head.diagnostics.shared_capture_duplicates, 10);
        assert_eq!(head.diagnostics.shared_capture_bytes, 1000);
        assert_eq!(head.diagnostics.shared_capture_imports, 2);
        assert_eq!(
            head.diagnostics.shared_capture_time,
            Duration::from_millis(10)
        );
        assert_eq!(
            (
                head.captures,
                head.superseded,
                head.diagnostics.unchanged,
                head.diagnostics.repair_bytes
            ),
            (9, 2, 4, 90)
        );
    }

    fn dual_selection() -> serde_json::Value {
        json!({
            "dock":"1-1","instance":2,"card":6,"inode":11,"connector":"card6-DVI-I-1",
            "second":{"card":2,"inode":9,"connector":"card2-DVI-I-1"},
            "monitors":["abcd","1234"],"gpu_uuid":"gpu"
        })
    }

    #[test]
    fn two_physical_connectors_are_bound_by_identity_in_either_order() {
        let selection: Selection = serde_json::from_value(dual_selection()).unwrap();
        assert_eq!(selection.pair(["1234", "abcd"]).unwrap(), [2, 6]);
        assert_eq!(selection.pair(["abcd", "1234"]).unwrap(), [6, 2]);
        for ids in [["abcd", "abcd"], ["1234", ""], ["1234", "ffff"]] {
            assert!(selection.pair(ids).is_err());
        }
    }

    #[test]
    fn daily_capture_needs_explicit_supervision_and_a_shared_dual_session() -> Result<()> {
        let mut daily_args = DUAL_GPU;
        daily_args[4] = "--capture=shared";
        let mut args = Cli::try_parse_from(daily_args)?;
        args.daily = true;
        let mut selection: Selection = serde_json::from_value(dual_selection())?;
        selection.shared_capture_abi = Some(2);
        assert!(selection.verify_mode(&args).is_err());
        selection.daily = true;
        for duration in [None, Some(daily::MAX_SECONDS + 1)] {
            args.duration = duration;
            assert!(validate_capture_arguments(&args).is_err());
        }
        for seconds in [1, 120, 121, 1200, daily::MAX_SECONDS, 0] {
            args.duration = Some(seconds);
            validate_capture_arguments(&args)?;
            selection.verify_mode(&args)?;
        }
        args.daily = false;
        assert!(selection.verify_mode(&args).is_err());
        assert!(validate_capture_arguments(&args).is_err());
        args.daily = true;
        args.duration = Some(30);
        args.gpu_fault = Some(fault::Fault::Crash);
        assert!(validate_capture_arguments(&args).is_err());
        args.gpu_fault = None;
        args.private_gpu_fault = Some(fault::Fault::CompareError);
        assert!(validate_capture_arguments(&args).is_err());
        args.private_gpu_fault = None;
        for flag in [
            "initially_locked",
            "repeat_lock",
            "lock_glyph",
            "sleep_wake",
        ] {
            let mut flags = dual_selection();
            flags[flag] = json!(true);
            flags["daily"] = json!(true);
            flags["shared_capture_abi"] = json!(2);
            assert!(serde_json::from_value::<Selection>(flags)?
                .verify_mode(&args)
                .is_err());
        }
        selection.suspend_count = Some(1);
        assert!(selection.verify_mode(&args).is_err());
        args.validation = false;
        assert!(validate_capture_arguments(&args).is_err());
        args.validation = true;
        args.comparison = ComparisonHandling::Cpu;
        assert!(validate_capture_arguments(&args).is_err());
        args.comparison = ComparisonHandling::Gpu;
        args.capture = CaptureHandling::Direct;
        assert!(validate_capture_arguments(&args).is_err());
        args.capture = CaptureHandling::Shared;
        args.second_card = None;
        assert!(validate_capture_arguments(&args).is_err());
        Ok(())
    }

    #[test]
    fn only_continuous_daily_capture_can_skip_shared_validation() -> Result<()> {
        let mut daily_args = DUAL_GPU;
        daily_args[4] = "--capture=shared";
        let mut args = Cli::try_parse_from(daily_args)?;
        args.daily = true;
        for duration in [0, 1, daily::MAX_SECONDS] {
            args.duration = Some(duration);
            for check in [true, false] {
                args.check = check;
                let continuous = duration == 0 && !check;
                assert_eq!(args.continuous_daily(), continuous);
                args.validation = true;
                validate_capture_arguments(&args)?;
                args.validation = false;
                assert_eq!(validate_capture_arguments(&args).is_ok(), continuous);
            }
        }
        args.duration = Some(0);
        args.daily = false;
        assert!(!args.continuous_daily());
        assert!(validate_capture_arguments(&args).is_err());
        Ok(())
    }

    #[test]
    fn daily_kde_accepts_a_confirmed_locked_start_and_a_themed_cursor() -> Result<()> {
        let mut daily_args = DUAL_GPU;
        daily_args[4] = "--capture=shared";
        let mut args = Cli::try_parse_from(daily_args)?;
        args.daily = true;
        args.duration = Some(0);
        let mut flags = dual_selection();
        flags["daily"] = json!(true);
        flags["shared_capture_abi"] = json!(2);
        // The greeter has no KDE watcher or themed cursor.
        serde_json::from_value::<Selection>(flags.clone())?.verify_mode(&args)?;
        flags["lock_pointer"] = json!({"width":1, "height":1, "pixels":[4294967295u32]});
        assert!(serde_json::from_value::<Selection>(flags.clone())?
            .verify_mode(&args)
            .is_err());
        flags["lock_cycle"] = json!(true);
        for initial in [true, false] {
            flags["initially_locked"] = json!(initial);
            let selection = serde_json::from_value::<Selection>(flags.clone())?;
            selection.verify_mode(&args)?;
            assert_eq!(selection.initially_locked, initial);
            assert_eq!(
                selection.lock_pointer.unwrap().into_bitmap()?.pixels(),
                &[u32::MAX]
            );
            for rejected in ["repeat_lock", "sleep_wake", "lock_glyph"] {
                let mut incompatible = flags.clone();
                incompatible[rejected] = json!(true);
                assert!(serde_json::from_value::<Selection>(incompatible)?
                    .verify_mode(&args)
                    .is_err());
            }
        }
        flags["daily"] = json!(false);
        args.daily = false;
        args.duration = Some(60);
        assert!(serde_json::from_value::<Selection>(flags)?
            .verify_mode(&args)
            .is_err());
        Ok(())
    }

    #[test]
    fn daily_capture_aggregates_frames_before_final_health_without_per_frame_logging() -> Result<()>
    {
        let dir = std::env::temp_dir().join(format!(
            "vino-daily-events-{}-{}",
            std::process::id(),
            monotonic_ns()?
        ));
        fs::create_dir(&dir)?;
        let path = dir.join("events.jsonl");
        File::create_new(&path)?;
        let mut selection: Selection = serde_json::from_value(dual_selection())?;
        selection.daily = true;
        let mut log = Log::new(selection, 0, events::open(&dir, &path, true)?);
        log.ready = true;
        log.file.layout_verified();
        for (captured, age_ms, presentations) in [
            (true, 50, 1),
            (true, 51, 1),
            (false, 100, 1),
            (true, 150, 0),
        ] {
            let capture = CaptureStats {
                captured,
                age: Duration::from_millis(age_ms),
                ..Default::default()
            };
            let display = PresentStats {
                presentations,
                bytes: 64,
                ..Default::default()
            };
            log.frame(capture, display).map_err(anyhow::Error::msg)?;
        }
        log.phase("stopping").map_err(anyhow::Error::msg)?;
        drop(log);
        assert!(events::open(&dir, &path, true).is_err());
        let data = fs::read_to_string(&path)?;
        fs::remove_file(&path)?;
        fs::remove_dir(dir)?;
        let lines = data
            .lines()
            .map(serde_json::from_str::<serde_json::Value>)
            .collect::<Result<Vec<_>, _>>()?;
        assert_eq!(lines.len(), 2);
        assert_eq!(lines[0]["event"], "health");
        assert_eq!(lines[0]["frames_submitted"], 3);
        assert_eq!(lines[0]["bytes"], 256);
        assert_eq!(lines[0]["outputs"][0]["long_frame_ages"], 1);
        assert_eq!(lines[0]["outputs"][0]["max_frame_age_ms"], 51.0);
        assert_eq!(
            lines[0]["outputs"][0].get("validation_errors"),
            Some(&json!(null))
        );
        assert_eq!(lines[1]["phase"], "stopping");
        Ok(())
    }

    #[test]
    fn daily_recovery_marker_uses_a_separate_writable_directory() {
        let root = "/run/example";
        assert_eq!(
            lock_marker(root, false),
            PathBuf::from("/run/example/.lock-pending")
        );
        assert_eq!(
            lock_marker(root, true),
            PathBuf::from("/run/example/runtime/.lock-pending")
        );
        let helper = helper_command(root, "watch-session", true);
        assert_eq!(
            helper.get_args().collect::<Vec<_>>(),
            ["-I", "/run/example/helper.py", "watch-session", root]
        );
        assert!(helper
            .get_envs()
            .any(|(k, v)| k == "NOTIFY_SOCKET" && v.is_none()));
    }

    #[test]
    fn only_a_supervised_repeat_lock_can_wait_for_a_long_idle_timeout() {
        let mut selection: Selection = serde_json::from_value(dual_selection()).unwrap();
        selection.lock_cycle = true;
        assert!(selection.verify_lock_trial(Some(900)).is_ok());
        assert!(selection.verify_lock_trial(Some(901)).is_err());
        selection.repeat_lock = true;
        assert!(selection.verify_lock_trial(Some(1200)).is_ok());
        selection.lock_cycle = false;
        assert!(selection.verify_lock_trial(None).is_err());
        selection.lock_cycle = true;
        selection.suspend_count = Some(3);
        assert!(selection.verify_lock_trial(None).is_err());
        selection.suspend_count = None;
        selection.sleep_wake = true;
        assert!(selection.verify_lock_trial(None).is_err());
        selection.sleep_wake = false;
        selection.second = None;
        assert!(selection.verify_lock_trial(None).is_err());

        let mut args = vec![
            "worker",
            "--dock",
            "1-1",
            "--card",
            "1",
            "--duration",
            "1200",
        ];
        assert!(validate_capture_arguments(&Cli::try_parse_from(&args).unwrap()).is_err());
        args.extend([
            "--second-card",
            "3",
            "--capture",
            "direct",
            "--cursor",
            "client",
        ]);
        assert!(validate_capture_arguments(&Cli::try_parse_from(&args).unwrap()).is_ok());
        args[6] = "1201";
        assert!(Cli::try_parse_from(&args).is_err());
    }

    const DUAL_GPU: [&str; 8] = [
        "worker",
        "--dock=1-1",
        "--card=6",
        "--second-card=2",
        "--capture=direct",
        "--cursor=client",
        "--comparison=gpu",
        "--validation",
    ];

    #[test]
    fn gpu_fault_requires_validated_dual_gpu_and_bounded_live_duration() -> Result<()> {
        let mut live = DUAL_GPU.to_vec();
        live.extend(["--gpu-fault", "compare-error"]);
        assert!(validate_capture_arguments(&Cli::try_parse_from(&live)?).is_err());
        for limit in ["--duration=29", "--duration=31"] {
            let args = Cli::try_parse_from(live.iter().copied().chain([limit]))?;
            assert!(validate_capture_arguments(&args).is_err());
        }
        live.push("--duration=30");
        let mut private = DUAL_GPU.to_vec();
        private[1] = "--dock=private";
        private.extend(["--private-gpu-fault", "encode-hang"]);
        for conflict in [&["--check"][..], &["--gpu-fault", "crash"]] {
            assert!(Cli::try_parse_from(private.iter().chain(conflict)).is_err());
        }
        for args in [live, private] {
            validate_capture_arguments(&Cli::try_parse_from(&args)?)?;
            for required in ["--validation", "--second-card=2", "--comparison=gpu"] {
                let missing = Cli::try_parse_from(args.iter().copied().filter(|a| *a != required))?;
                assert!(
                    validate_capture_arguments(&missing).is_err(),
                    "missing {required}"
                );
            }
        }
        Ok(())
    }

    #[test]
    fn gpu_fault_must_match_staged_selection_and_run_alone() -> Result<()> {
        let ordinary = Cli::try_parse_from(DUAL_GPU)?;
        let normal: Selection = serde_json::from_value(dual_selection())?;
        normal.verify_fault(&ordinary)?;
        let mut staged = dual_selection();
        let live = |name| {
            Cli::try_parse_from(
                DUAL_GPU
                    .into_iter()
                    .chain(["--duration=30", "--gpu-fault", name]),
            )
        };
        for name in [
            "compare-error",
            "encode-error",
            "compare-hang",
            "encode-hang",
            "crash",
        ] {
            let cli = live(name)?;
            staged["gpu_fault"] = json!(name);
            let selected: Selection = serde_json::from_value(staged.clone())?;
            selected.verify_fault(&cli)?;
            assert!(normal.verify_fault(&cli).is_err());
            assert!(selected.verify_fault(&ordinary).is_err());
        }
        staged["gpu_fault"] = json!("compare-error");
        let selected: Selection = serde_json::from_value(staged.clone())?;
        assert!(selected.verify_fault(&live("encode-error")?).is_err());
        let cli = live("compare-error")?;
        for (field, value) in [
            ("second", json!(null)),
            ("lock_cycle", json!(true)),
            ("lock_glyph", json!(true)),
            (
                "lock_pointer",
                json!({"width":1,"height":1,"pixels":[0xffffffff_u32]}),
            ),
            ("repeat_lock", json!(true)),
            ("sleep_wake", json!(true)),
            ("suspend_count", json!(1)),
        ] {
            let mut invalid = staged.clone();
            invalid[field] = value;
            let selected: Selection = serde_json::from_value(invalid)?;
            assert!(selected.verify_fault(&cli).is_err(), "{field}");
        }
        Ok(())
    }

    #[test]
    fn dual_capture_rejects_a_shared_card_or_an_unsupported_path() {
        let args = [
            "worker",
            "--dock",
            "3-1",
            "--card",
            "2",
            "--cursor",
            "client",
            "--second-card",
            "3",
        ];
        assert!(validate_capture_arguments(&Cli::try_parse_from(args).unwrap()).is_err());
        let mut direct = args.to_vec();
        direct.extend(["--capture", "direct"]);
        assert!(validate_capture_arguments(&Cli::try_parse_from(&direct).unwrap()).is_ok());
        let gpu =
            Cli::try_parse_from(direct.iter().copied().chain(["--comparison", "gpu"])).unwrap();
        assert!(validate_capture_arguments(&gpu).is_ok());
        let mut invalid = direct.clone();
        invalid[8] = "2";
        assert!(validate_capture_arguments(&Cli::try_parse_from(&invalid).unwrap()).is_err());
        for extra in [
            ["--head", "1"],
            ["--source", "pattern"],
            ["--encoder", "cpu"],
        ] {
            let cli = Cli::try_parse_from(direct.iter().copied().chain(extra)).unwrap();
            assert!(validate_capture_arguments(&cli).is_err());
        }
    }

    #[test]
    #[ignore = "requires a Radeon and validation layer, uses private capture buffers only"]
    fn two_private_gpu_pools_match_the_cpu_and_reject_crossed_frames() -> Result<()> {
        use vino_chimera::{
            capture_pool::CaptureRect,
            scanout::StripEncoder,
            surface::{CursorSnapshot, NativeAllocationId, NativeSurface},
        };
        use vino_gpu_encoder::ella;
        let args = Cli::try_parse_from([
            "worker",
            "--dock",
            "1-1",
            "--card",
            "2",
            "--second-card",
            "3",
            "--capture",
            "direct",
            "--cursor",
            "client",
            "--comparison",
            "gpu",
            "--validation",
        ])?;
        let (mut gpu, pools) = dual_resources(&args, None)?;
        let mut cpu = CpuEncoder::new(1)?;
        let dock = ella();
        let coords = [(0, 0), (64, 0), (960, 544), (1856, 1072)];
        let full = CaptureRect {
            x1: 0,
            y1: 0,
            x2: 1920,
            y2: 1080,
        };
        let mut previous: Vec<vino_chimera::capture_pool::FrameLease> = Vec::new();
        // Exercise the return to native captures after each of the two glyphs.
        for turn in 0..5 {
            let mut leases = Vec::new();
            for (head, pool) in pools.iter().enumerate() {
                let mut writer = pool.acquire().map_err(anyhow::Error::msg)?;
                // Leave one output unchanged while its neighbour changes every turn.
                let colour = [
                    if head == 0 { turn * 17 } else { 0 },
                    33 + head as u8 * 100,
                    237,
                    0,
                ];
                for pixel in writer.pixels_mut()[..1920 * 1080 * 4]
                    .as_chunks_mut::<4>()
                    .0
                {
                    *pixel = colour;
                }
                leases.push(
                    writer
                        .complete_grab(&[full])
                        .map_err(anyhow::Error::msg)?
                        .unwrap(),
                );
            }
            for (i, frame) in leases.iter().enumerate() {
                let bitmap = if turn == 1 || turn == 3 {
                    let mut pixels = vec![0; 32 * 32];
                    pixels[4 * 32 + 4] = 0xff4d4d4d;
                    pixels[5 * 32 + 4] = 0x80402010;
                    LockPointer {
                        width: 32,
                        height: 32,
                        pixels,
                    }
                    .into_bitmap()?
                } else {
                    CursorBitmap::new(2, 2, 2, vec![0xff0000ff; 4])?
                };
                let cursor = CursorSnapshot::new(
                    Some(std::sync::Arc::new(bitmap)),
                    (63 + i as i32, turn.into()),
                    1,
                );
                let surface = NativeSurface::new(
                    frame.pixels(),
                    1920,
                    1088,
                    1080,
                    1920 * 4,
                    NativeAllocationId {
                        pool: frame.pool_id(),
                        slot: frame.slot_id(),
                    },
                    Some(&cursor),
                )?;
                if let Some(old) = previous.get(i) {
                    let before = NativeSurface::new(
                        old.pixels(),
                        1920,
                        1088,
                        1080,
                        1920 * 4,
                        NativeAllocationId {
                            pool: old.pool_id(),
                            slot: old.slot_id(),
                        },
                        Some(&cursor),
                    )?;
                    let mut flags = vec![false; 30 * 68];
                    let mut oracle = flags.clone();
                    surface.changed_strips(before, 64, 16, &mut oracle)?;
                    gpu[i].compare_native(before, surface, &mut flags)?;
                    assert_eq!(flags, oracle);
                    assert_eq!(flags.contains(&true), i == 0);
                    assert!(gpu[1 - i]
                        .compare_native(before, surface, &mut flags)
                        .is_err());
                }
                let mut rgb = vec![0; 1920 * 1088 * 3];
                for (x, y) in coords {
                    for row in y..y + 16 {
                        for col in x..x + 64 {
                            let start = (row * 1920 + col) * 3;
                            rgb[start..start + 3].copy_from_slice(&surface.rgb_at(col, row));
                        }
                    }
                }
                let expected = cpu.encode_strips(dock, 1920, &rgb, &coords)?;
                assert_eq!(
                    gpu[i].encode_native_strips(dock, surface, &coords)?,
                    expected
                );
                assert!(gpu[1 - i]
                    .encode_native_strips(dock, surface, &coords)
                    .is_err());
                if turn == 1 || turn == 3 {
                    // Both cycles alternate native captures with a cursor-free RGB glyph.
                    rgb.fill(0);
                    let ink = (544 * 1920 + 960) * 3;
                    rgb[ink..ink + 3].copy_from_slice(&[216, 80, 59]);
                    assert_eq!(
                        gpu[i].encode_strips(dock, 1920, &rgb, &coords)?,
                        cpu.encode_strips(dock, 1920, &rgb, &coords)?
                    );
                }
                assert_eq!(gpu[i].validation_errors(), 0);
            }
            previous = leases;
        }
        assert!(gpu.iter().all(|g| g.stage_times.compare_dispatches == 4));
        Ok(())
    }

    #[test]
    fn discovery_selects_one_eligible_gpu_and_preserves_explicit_indices() {
        let gpu = DeviceInfo {
            index: 3,
            name: "Radeon".into(),
            vendor_id: 0x1002,
            device_id: 0,
            device_type: "INTEGRATED_GPU".into(),
            api_version: ash::vk::API_VERSION_1_2,
            driver_version: 1,
            device_uuid: "test".into(),
        };
        let software = DeviceInfo {
            device_type: "CPU".into(),
            index: 0,
            ..gpu.clone()
        };
        assert!(select_radeon(std::slice::from_ref(&software)).is_err());
        assert_eq!(select_radeon(&[software, gpu.clone()]).unwrap().index, 3);
        assert!(select_radeon(&[gpu.clone(), gpu]).is_err());
        let mut args = vec!["worker", "--dock", "1-1", "--card", "1"];
        assert_eq!(Cli::try_parse_from(&args).unwrap().device, None);
        args.extend(["--device", "0"]);
        assert_eq!(Cli::try_parse_from(args).unwrap().device, Some(0));
    }

    #[test]
    fn only_an_unambiguous_expected_monitor_can_activate() {
        let mut selection: Selection = serde_json::from_value(json!({
            "dock":"1-1","instance":4,"card":2,"inode":15,"connector":"card2-DVI-I-1",
            "gpu_uuid":null,"monitors":["1234"]
        }))
        .unwrap();
        assert!(selection.verify_monitor("1234").is_ok());
        assert!(selection.verify_monitor("12").is_err());
        assert!(selection.verify_monitor("abcd").is_err());
        selection.monitors.push("1234".into());
        assert!(selection.verify_monitor("1234").is_err());
    }

    #[test]
    fn copied_is_default_and_direct_rejects_unsupported_combinations() {
        let base = ["worker", "--dock", "8-1.2", "--card", "0"];
        let default = Cli::try_parse_from(base).unwrap();
        assert!(matches!(default.capture, CaptureHandling::Copied));
        assert!(validate_capture_arguments(&default).is_ok());
        let mut direct = base.to_vec();
        direct.extend(["--capture", "direct", "--cursor", "client"]);
        assert!(validate_capture_arguments(&Cli::try_parse_from(&direct).unwrap()).is_ok());
        for extra in [
            ["--encoder", "cpu"],
            ["--source", "pattern"],
            ["--head", "1"],
        ] {
            let mut args = direct.clone();
            args.extend(extra);
            assert!(validate_capture_arguments(&Cli::try_parse_from(args).unwrap()).is_err());
        }
        let mut kernel_cursor = base.to_vec();
        kernel_cursor.extend(["--capture", "direct"]);
        assert!(validate_capture_arguments(&Cli::try_parse_from(kernel_cursor).unwrap()).is_err());
    }
    #[test]
    fn shared_capture_needs_matching_supervision_and_a_short_validated_run() -> Result<()> {
        let mut args = Cli::try_parse_from([
            "worker",
            "--dock",
            "3-1",
            "--card",
            "6",
            "--second-card",
            "2",
            "--capture",
            "shared",
            "--cursor",
            "client",
            "--comparison",
            "gpu",
            "--validation",
            "--duration",
            "120",
        ])?;
        validate_capture_arguments(&args)?;
        let mut selection: Selection = serde_json::from_value(dual_selection())?;
        for abi in [None, Some(1), Some(3)] {
            selection.shared_capture_abi = abi;
            assert!(selection.verify_capture(args.capture).is_err());
        }
        selection.shared_capture_abi = Some(2);
        selection.verify_capture(args.capture)?;
        assert!(selection.verify_capture(CaptureHandling::Direct).is_err());
        selection.lock_cycle = true;
        assert!(selection.verify_capture(args.capture).is_err());
        for limit in [None, Some(0), Some(121)] {
            args.duration = limit;
            assert!(validate_capture_arguments(&args).is_err());
        }
        args.duration = Some(60);
        args.validation = false;
        assert!(validate_capture_arguments(&args).is_err());
        args.validation = true;
        args.comparison = ComparisonHandling::Cpu;
        assert!(validate_capture_arguments(&args).is_err());
        Ok(())
    }

    #[test]
    fn gpu_comparison_and_shared_capture_require_supported_native_source() {
        let base = [
            "worker",
            "--dock",
            "8-1.2",
            "--card",
            "0",
            "--comparison",
            "gpu",
        ];
        assert!(validate_capture_arguments(&Cli::try_parse_from(base).unwrap()).is_err());
        for capture in ["direct", "shared"] {
            let mut args = base.to_vec();
            args.extend(["--capture", capture, "--cursor", "client"]);
            if capture == "shared" {
                args.extend(["--duration", "60", "--validation"]);
            }
            assert!(validate_capture_arguments(&Cli::try_parse_from(&args).unwrap()).is_ok());
            for extra in [
                ["--encoder", "cpu"],
                ["--source", "pattern"],
                ["--head", "1"],
            ] {
                let mut invalid = args.clone();
                invalid.extend(extra);
                assert!(
                    validate_capture_arguments(&Cli::try_parse_from(invalid).unwrap()).is_err()
                );
            }
        }
    }
}
