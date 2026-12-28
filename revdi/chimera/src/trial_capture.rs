// SPDX-License-Identifier: GPL-2.0-or-later

//! Capture acknowledges EVDI independently of the encoder and its presentation cadence.
//! The device is created, used and dropped on this thread; no Send assertion for its C handle.
//! One replaceable surface plus recycled storage bounds memory and avoids stale-frame queues.

use crate::capture_pool::{CapturePool, CaptureRect, FrameLease, WriteLease, CAPTURE_SLOTS};
use crate::revdi::{self, DeviceEvent, RevdiCard};
use crate::shared_capture::{SharedCaptureCopy, SharedCopyStats, SharedFramebuffer};
use crate::trial::{CaptureDiagnostics, CaptureStats, CursorMode};
use std::os::{fd::AsFd, unix::net::UnixDatagram};
use std::sync::{
    atomic::{AtomicBool, Ordering},
    mpsc::SyncSender,
    Arc, Condvar, Mutex, MutexGuard,
};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

const EVENT_LIMIT: usize = 64;
// The kernel allows 50 ms from sending the request. Allow for delivery latency
// and never intentionally complete an expired transaction on an untagged ioctl.
const DDC_BUDGET: Duration = Duration::from_millis(40);
const STALL_LIMIT: Duration = Duration::from_secs(3);
// DRM readiness and the stop/response socket wake this early. The timeout
// bounds heartbeat checks while the desktop is idle.
const EVENT_WAIT: Duration = Duration::from_millis(50);

struct Surface {
    rgb: Vec<u8>,
    stats: CaptureStats,
    completed: Instant,
}

struct NativeSurface {
    frame: FrameLease,
    stats: CaptureStats,
    completed: Instant,
}

struct Mailbox {
    latest: Option<Surface>,
    latest_native: Option<NativeSurface>,
    spare: Vec<u8>,
    events: Vec<DeviceEvent>,
    control_request: Option<Instant>,
    response: Option<(Instant, Option<Vec<u8>>)>,
    connected: bool,
    asleep: bool,
    fresh_required: bool,
    // The pool's baseline must still represent a queued or consumed
    // background from this uninterrupted run of accepted shared captures.
    shared_baseline_eligible: bool,
    // The presentation loop can invalidate a grab while the ioctl or
    // partial-frame repair is still running on the capture thread.
    fresh_since: Option<Instant>,
    // One EVDI update can still be pending in the kernel at lock confirmation.
    discard_lock_flip: bool,
    progress: Instant,
    error: Option<String>,
    finished: bool,
    captures: u64,
    superseded: u64,
    diagnostics: CaptureDiagnostics,
}

impl Mailbox {
    fn new() -> Self {
        Self {
            latest: None,
            latest_native: None,
            spare: Vec::new(),
            events: Vec::new(),
            control_request: None,
            response: None,
            connected: false,
            asleep: false,
            fresh_required: false,
            shared_baseline_eligible: false,
            fresh_since: None,
            discard_lock_flip: false,
            progress: Instant::now(),
            error: None,
            finished: false,
            captures: 0,
            superseded: 0,
            diagnostics: CaptureDiagnostics::default(),
        }
    }

    /// Swap whole owned buffers only. The consumer never reads storage the producer can modify.
    fn publish(&mut self, rgb: &mut Vec<u8>, mut stats: CaptureStats) {
        self.captures += 1;
        stats.sequence = self.captures;
        let previous = self.latest.replace(Surface {
            rgb: std::mem::take(rgb),
            stats,
            completed: Instant::now(),
        });
        *rgb = if let Some(previous) = previous {
            self.superseded += 1;
            previous.rgb
        } else {
            std::mem::take(&mut self.spare)
        };
    }

    fn check(&self, now: Instant) -> Result<(), String> {
        if let Some(error) = &self.error {
            return Err(format!("capture thread: {error}"));
        }
        if self.finished {
            return Err("capture thread exited unexpectedly".into());
        }
        if now.saturating_duration_since(self.progress) > STALL_LIMIT {
            return Err("capture thread made no progress for three seconds".into());
        }
        Ok(())
    }

    fn has_pending_modeset(&self) -> bool {
        self.events
            .iter()
            .any(|event| matches!(event, DeviceEvent::Mode(_) | DeviceEvent::Dpms(_)))
    }

    fn discard_before(&mut self, now: Instant) {
        self.latest_native = None;
        self.shared_baseline_eligible = false;
        self.fresh_since = Some(now);
        self.fresh_required = true;
    }

    fn accepts_grab(&self, started: Instant) -> bool {
        !self.asleep && self.fresh_since.is_none_or(|since| started > since)
    }

    fn publish_native(&mut self, frame: FrameLease, mut stats: CaptureStats) {
        if self.asleep {
            return;
        }
        self.captures += 1;
        stats.sequence = self.captures;
        if self
            .latest_native
            .replace(NativeSurface {
                frame,
                stats,
                completed: Instant::now(),
            })
            .is_some()
        {
            self.superseded += 1;
        }
    }
}

/// Compare outside the mailbox lock: capture can keep acknowledging and publishing while
/// the consumer reads its own buffers. Exact equality skips expensive strip hashing of
/// unchanged full-screen damage without trusting EVDI's rectangles or a hash collision.
fn take_surface(shared: &Mutex<Mailbox>, rgb: &mut Vec<u8>) -> Option<CaptureStats> {
    let mut surface = lock(shared).latest.take()?;
    surface.stats.age = surface.completed.elapsed();
    let started = Instant::now();
    surface.stats.content_changed = *rgb != surface.rgb;
    let elapsed = started.elapsed();
    std::mem::swap(rgb, &mut surface.rgb);
    let mut state = lock(shared);
    state.spare = surface.rgb;
    state.diagnostics.unchanged += u64::from(!surface.stats.content_changed);
    state.diagnostics.comparison_time += elapsed;
    Some(surface.stats)
}

fn lock(shared: &Mutex<Mailbox>) -> MutexGuard<'_, Mailbox> {
    shared.lock().unwrap_or_else(|e| e.into_inner())
}

/// A bounded signal can wake one scheduler for either screen. The actual
/// work stays in the mailboxes, so a full channel already covers this wake.
struct Wake {
    reader: UnixDatagram,
    writer: UnixDatagram,
    local: Condvar,
    scheduler: Option<SyncSender<()>>,
}

impl Wake {
    fn new(scheduler: Option<SyncSender<()>>) -> std::io::Result<Self> {
        let (reader, writer) = UnixDatagram::pair()?;
        reader.set_nonblocking(true)?;
        writer.set_nonblocking(true)?;
        Ok(Self {
            reader,
            writer,
            local: Condvar::new(),
            scheduler,
        })
    }

    // The mailbox owns the payload. A full socket already has a wake pending.
    fn interrupt(&self) -> Result<(), String> {
        loop {
            match self.writer.send(&[1]) {
                Ok(_) => return Ok(()),
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => return Ok(()),
                Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                Err(e) => return Err(format!("wake capture: {e}")),
            }
        }
    }

    fn drain(&self) -> Result<(), String> {
        loop {
            match self.reader.recv(&mut [0]) {
                Ok(_) => (),
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => return Ok(()),
                Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                Err(e) => return Err(format!("drain capture wake: {e}")),
            }
        }
    }

    fn notify_one(&self) {
        self.local.notify_one();
        if let Some(tx) = &self.scheduler {
            let _ = tx.try_send(());
        }
    }
}

pub struct CaptureWorker {
    shared: Arc<Mutex<Mailbox>>,
    wake: Arc<Wake>,
    stopping: Arc<AtomicBool>,
    thread: Option<JoinHandle<Result<(), String>>>,
}

impl CaptureWorker {
    pub fn start(index: i32, cursor: CursorMode, edid: Vec<u8>) -> Result<Self, String> {
        Self::start_inner(index, cursor, edid, None, None, None)
    }

    pub fn start_direct(
        index: i32,
        cursor: CursorMode,
        edid: Vec<u8>,
        pool: Arc<CapturePool>,
        scheduler: Option<SyncSender<()>>,
    ) -> Result<Self, String> {
        if cursor != CursorMode::Client
            || (pool.width(), pool.height(), pool.stride()) != (1920, 1080, 1920 * 4)
        {
            return Err("direct capture requires client cursor and a 1920x1080 XRGB pool".into());
        }
        Self::start_inner(index, cursor, edid, Some(pool), None, scheduler)
    }

    /// Check the copier registration and release any old baseline before
    /// the trial claims the dock. A shared pool must never need CPU repairs.
    pub fn prepare_shared(
        pool: &CapturePool,
        copier: &dyn SharedCaptureCopy,
    ) -> Result<(), String> {
        if copier.pool_id() != pool.id() {
            return Err("shared copier belongs to a different capture pool".into());
        }
        if (pool.width(), pool.height(), pool.stride()) != (1920, 1080, 1920 * 4) {
            return Err("shared capture requires a 1920x1080 XRGB pool".into());
        }
        if pool.stats().repair_bytes != 0 {
            return Err("shared capture requires a pool without earlier CPU repairs".into());
        }
        pool.reset_connection()
    }

    pub fn start_shared(
        index: i32,
        cursor: CursorMode,
        edid: Vec<u8>,
        pool: Arc<CapturePool>,
        copier: Box<dyn SharedCaptureCopy>,
        scheduler: Option<SyncSender<()>>,
    ) -> Result<Self, String> {
        if cursor != CursorMode::Client || copier.pool_id() != pool.id() {
            return Err("shared capture requires client cursor and a matching pool".into());
        }
        Self::start_inner(index, cursor, edid, Some(pool), Some(copier), scheduler)
    }

    fn start_inner(
        index: i32,
        cursor: CursorMode,
        edid: Vec<u8>,
        pool: Option<Arc<CapturePool>>,
        copier: Option<Box<dyn SharedCaptureCopy>>,
        scheduler: Option<SyncSender<()>>,
    ) -> Result<Self, String> {
        let shared = Arc::new(Mutex::new(Mailbox::new()));
        let wake = Arc::new(Wake::new(scheduler).map_err(|e| format!("capture wake socket: {e}"))?);
        let stopping = Arc::new(AtomicBool::new(false));
        let worker_shared = Arc::clone(&shared);
        let worker_wake = Arc::clone(&wake);
        let worker_stopping = Arc::clone(&stopping);
        let thread = thread::Builder::new()
            .name(format!("vino-capture-{index}"))
            .spawn(move || {
                let result = if let Some(pool) = pool {
                    if let Some(mut copier) = copier {
                        capture_shared(
                            index,
                            &edid,
                            &pool,
                            copier.as_mut(),
                            &worker_shared,
                            &worker_wake,
                            &worker_stopping,
                        )
                    } else {
                        capture_direct(
                            index,
                            &edid,
                            &pool,
                            &worker_shared,
                            &worker_wake,
                            &worker_stopping,
                        )
                    }
                } else {
                    capture(
                        index,
                        cursor,
                        &edid,
                        &worker_shared,
                        &worker_wake,
                        &worker_stopping,
                    )
                };
                let mut state = lock(&worker_shared);
                state.error = result.as_ref().err().cloned();
                state.finished = true;
                worker_wake.notify_one();
                result
            })
            .map_err(|e| format!("start capture thread: {e}"))?;
        let worker = Self {
            shared,
            wake,
            stopping,
            thread: Some(thread),
        };
        // Xrandr must see CONNECT before the main thread runs its layout hook. Capture
        // is already live by then, so a modeset cannot wait on the layout hook to finish.
        loop {
            worker.check()?;
            let state = lock(&worker.shared);
            if state.connected {
                drop(state);
                return Ok(worker);
            }
            drop(
                worker
                    .wake
                    .local
                    .wait_timeout(state, EVENT_WAIT)
                    .unwrap_or_else(|e| e.into_inner()),
            );
        }
    }

    pub fn check(&self) -> Result<(), String> {
        lock(&self.shared).check(Instant::now())?;
        if self
            .thread
            .as_ref()
            .is_some_and(|thread| thread.is_finished())
        {
            return Err("capture thread exited unexpectedly".into());
        }
        Ok(())
    }

    pub fn events(&self) -> Vec<DeviceEvent> {
        std::mem::take(&mut lock(&self.shared).events)
    }

    pub fn totals(&self) -> (u64, u64, CaptureDiagnostics) {
        let state = lock(&self.shared);
        (state.captures, state.superseded, state.diagnostics)
    }

    pub fn take(&self, rgb: &mut Vec<u8>) -> Option<CaptureStats> {
        take_surface(&self.shared, rgb)
    }

    pub fn has_pending_modeset(&self) -> bool {
        lock(&self.shared).has_pending_modeset()
    }

    /// Keep acknowledging EVDI page flips, with no old baseline or queued
    /// pixels crossing a screen lock. The outstanding slot stays reserved.
    pub fn require_new_image(&self) {
        let mut state = lock(&self.shared);
        state.discard_before(Instant::now());
        state.discard_lock_flip = false;
    }

    /// A shared ACQUIRE started after KDE confirms the lock could still
    /// consume an update queued before confirmation. Drain that flip, then
    /// wait for a new compositor update before showing any picture.
    pub fn require_new_lock_image(&self) {
        let mut state = lock(&self.shared);
        state.discard_before(Instant::now());
        state.discard_lock_flip = true;
    }

    pub fn pending_at(&self) -> Option<Instant> {
        lock(&self.shared)
            .latest_native
            .as_ref()
            .map(|s| s.completed)
    }

    /// Move out the newest immutable lease. The consumer performs one per-strip comparison
    /// including cursor composition, retaining its previous input until that comparison ends.
    pub fn take_direct(&self) -> Option<(FrameLease, CaptureStats)> {
        let mut state = lock(&self.shared);
        if self.wake.scheduler.is_some() && state.has_pending_modeset() {
            return None;
        }
        let mut surface = state.latest_native.take()?;
        surface.stats.age = surface.completed.elapsed();
        Some((surface.frame, surface.stats))
    }

    pub fn direct_comparison(&self, captured: bool, changed: bool, elapsed: Duration) {
        let mut state = lock(&self.shared);
        state.diagnostics.comparison_time += elapsed;
        state.diagnostics.unchanged += u64::from(captured && !changed);
    }

    /// Sleep until there is eligible image work, a control event, failure, or maintenance.
    /// Holding the same mutex for the predicate and wait prevents lost notifications.
    pub fn wait(&self, frame_due: Instant, maintenance: Instant, repaint: bool) {
        let mut state = lock(&self.shared);
        loop {
            if !state.events.is_empty() || state.error.is_some() || state.finished {
                return;
            }
            let deadline = if repaint || state.latest.is_some() || state.latest_native.is_some() {
                frame_due.min(maintenance)
            } else {
                maintenance
            };
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                return;
            }
            (state, _) = self
                .wake
                .local
                .wait_timeout(state, remaining)
                .unwrap_or_else(|e| e.into_inner());
        }
    }

    pub fn ddcci(
        &self,
        request: evdi::safe::DdcciRequest,
        transfer: impl FnOnce(u16, u16, &[u8]) -> Result<Option<Vec<u8>>, String>,
    ) -> Result<(), String> {
        let received = request.received_at;
        let current = |state: &Mailbox| {
            state.control_request == Some(received) && received.elapsed() < DDC_BUDGET
        };
        if !current(&lock(&self.shared)) {
            return Ok(());
        }
        let mut response = transfer(request.address, request.flags, &request.buffer)?;
        // EVDI 1.15.1 checks the original I2C length even for a successful
        // write. Return that same buffer when the dock has no data to send.
        if request.flags & 1 == 0 && response.as_ref().is_some_and(Vec::is_empty) {
            response = Some(request.buffer);
        }
        let mut state = lock(&self.shared);
        if current(&state) {
            state.response = Some((received, response));
            drop(state);
            self.wake.interrupt()?;
        }
        Ok(())
    }

    pub fn request_stop(&self) {
        if !self.stopping.swap(true, Ordering::AcqRel) {
            let _ = self.wake.interrupt();
        }
    }

    pub fn stop(&mut self) -> Result<(), String> {
        self.request_stop();
        if let Some(thread) = self.thread.take() {
            thread.join().map_err(|_| "capture thread panicked")??;
        }
        Ok(())
    }
}

impl Drop for CaptureWorker {
    fn drop(&mut self) {
        // The existing external watchdog/stop timeout also bounds a stuck ioctl or destructor.
        let _ = self.stop();
    }
}

fn take_response(shared: &Mutex<Mailbox>) -> Option<(Instant, Option<Vec<u8>>)> {
    let mut state = lock(shared);
    state.progress = Instant::now();
    let (received, response) = state.response.take()?;
    if state.control_request == Some(received) && received.elapsed() < DDC_BUDGET {
        state.control_request = None;
        Some((received, response))
    } else {
        None
    }
}

fn service_capture(
    card: &mut RevdiCard,
    shared: &Mutex<Mailbox>,
    wake: &Wake,
) -> Result<(), String> {
    // An EVDI response has no request ID. Check first for a newer request
    // that arrived while the dock was answering this one.
    publish_events(
        shared,
        wake,
        card.try_events(Duration::ZERO, None)
            .map_err(|e| e.to_string())?,
    )?;
    if let Some((received, reply)) = take_response(shared) {
        card.ddcci_response(reply.as_deref().unwrap_or_default(), reply.is_some());
        let mut state = lock(shared);
        let stats = &mut state.diagnostics;
        stats.ddcci_submitted += 1;
        stats.ddcci_negative += u64::from(reply.is_none());
        stats.ddcci_slowest = stats.ddcci_slowest.max(received.elapsed());
    }
    Ok(())
}

fn wait_capture(
    card: &mut RevdiCard,
    shared: &Mutex<Mailbox>,
    wake: &Wake,
    timeout: Duration,
) -> Result<(), String> {
    lock(shared).diagnostics.event_waits += 1;
    let events = card
        .try_events(timeout, Some(wake.reader.as_fd()))
        .map_err(|e| e.to_string())?;
    wake.drain()?;
    publish_events(shared, wake, events)
}

fn capture(
    index: i32,
    cursor: CursorMode,
    edid: &[u8],
    shared: &Mutex<Mailbox>,
    wake: &Wake,
    stopping: &AtomicBool,
) -> Result<(), String> {
    let client_cursor = cursor == CursorMode::Client;
    let mut card = RevdiCard::open_existing(index, client_cursor).map_err(|e| e.to_string())?;
    if client_cursor && !card.cursor_events_enabled() {
        return Err("EVDI could not enable separate cursor events".into());
    }
    card.connect(edid, 1920 * 1080, 1920 * 1080 * 60)
        .map_err(|e| e.to_string())?;
    lock(shared).connected = true;
    wake.notify_one();
    let mut rgb = Vec::new();
    while !stopping.load(Ordering::Acquire) {
        service_capture(&mut card, shared, wake)?;
        if let Some(mode) = card.mode() {
            revdi::validate_trial_mode(mode)?;
        }
        let started = Instant::now();
        let frame = card
            .try_next_frame(Duration::ZERO)
            .map_err(|e| e.to_string())?;
        let stats = if let Some(frame) = frame {
            lock(shared).diagnostics.grab_time += started.elapsed();
            let mut stats = CaptureStats {
                captured: true,
                damage_rects: frame.damage.len(),
                damage_pixels: frame
                    .damage
                    .iter()
                    .map(|rect| {
                        let width = (rect.x2.clamp(0, 1920) - rect.x1.clamp(0, 1920)).max(0);
                        let height = (rect.y2.clamp(0, 1080) - rect.y1.clamp(0, 1080)).max(0);
                        width as usize * height as usize
                    })
                    .sum(),
                ..CaptureStats::default()
            };
            let conversion = Instant::now();
            revdi::copy_trial_rgb(&frame, &mut rgb)?;
            let converted = conversion.elapsed();
            lock(shared).diagnostics.conversion_time += converted;
            lock(shared).diagnostics.snapshot_bytes += rgb.len() as u64;
            stats.elapsed = started.elapsed();
            Some(stats)
        } else {
            None
        };
        // try_next_frame can process a mode change or a cursor mapping failure too.
        if let Some(mode) = card.mode() {
            revdi::validate_trial_mode(mode)?;
        }
        if client_cursor && !card.cursor_events_enabled() {
            return Err(
                "EVDI disabled separate cursor events after a cursor bitmap mapping failure".into(),
            );
        }
        if let Some(stats) = stats {
            lock(shared).publish(&mut rgb, stats);
            wake.notify_one();
        } else {
            // Request/grab never waits on the presentation loop. Once a request is pending,
            // wait on DRM readiness itself, which also delivers non-frame events immediately.
            wait_capture(&mut card, shared, wake, EVENT_WAIT)?;
        }
    }
    Ok(())
}

#[cfg(test)]
fn equal_xrgb(a: &[u8], b: &[u8]) -> bool {
    crate::surface::xrgb8888_eq(a, b)
}

fn capture_direct(
    index: i32,
    edid: &[u8],
    pool: &Arc<CapturePool>,
    shared: &Mutex<Mailbox>,
    wake: &Wake,
    stopping: &AtomicBool,
) -> Result<(), String> {
    let mut card = RevdiCard::open_existing(index, true).map_err(|e| e.to_string())?;
    if !card.cursor_events_enabled() {
        return Err("EVDI could not enable separate cursor events".into());
    }
    let mut buffers = Vec::with_capacity(CAPTURE_SLOTS);
    for slot in 0..CAPTURE_SLOTS {
        let storage = pool.storage(slot);
        let owner: Arc<dyn Send + Sync> = storage.clone();
        // SAFETY: the registration retains allocation ownership, while only the matching
        // WriteLease below ever authorizes a grab. All storage was checked by CapturePool.
        buffers.push(
            unsafe {
                evdi::safe::ExternalBuffer::new(
                    slot as i32 + 1,
                    storage.mapped_ptr(),
                    storage.len(),
                    (pool.width(), pool.height(), pool.stride()),
                    owner,
                )
            }
            .map_err(|e| e.to_string())?,
        );
    }
    card.register_external_buffers(buffers)
        .map_err(|e| e.to_string())?;
    card.connect(edid, 1920 * 1080, 1920 * 1080 * 60)
        .map_err(|e| e.to_string())?;
    lock(shared).connected = true;
    wake.notify_one();
    let mut writer = None;
    while !stopping.load(Ordering::Acquire) {
        service_capture(&mut card, shared, wake)?;
        if let Some(mode) = card.mode() {
            revdi::validate_trial_mode(mode)?;
        }
        if !card.cursor_events_enabled() {
            return Err("EVDI disabled separate cursor events during direct capture".into());
        }
        if writer.is_none() {
            writer = Some(pool.acquire()?);
        }
        let target = writer.as_mut().unwrap();
        let started = Instant::now();
        // SAFETY: target holds the exclusive reservation across every timeout and late reply;
        // registration and pool owners keep memory valid. No reader/GPU can use this slot.
        let grabbed =
            unsafe { card.try_next_external_frame(target.slot_id() as i32 + 1, Duration::ZERO) }
                .map_err(|e| e.to_string())?;
        let grab_time = started.elapsed();
        if let Some(mode) = card.mode() {
            revdi::validate_trial_mode(mode)?;
        }
        if !card.cursor_events_enabled() {
            return Err("EVDI disabled separate cursor events during direct capture".into());
        }
        // The capture call can consume a power event or DDC/CI request.
        // Process it before publishing pixels or going back to sleep.
        publish_events(shared, wake, card.drain_events())?;
        if let Some(frame) = grabbed {
            if wake.scheduler.is_some() {
                let mut state = lock(shared);
                if !state.accepts_grab(started) {
                    // The request has been acknowledged. Keep the slot and
                    // discard any partial coverage when the output wakes.
                    continue;
                }
                if std::mem::take(&mut state.fresh_required) {
                    target.require_fresh_pixels();
                }
            }
            let damage = frame
                .damage
                .iter()
                .map(|r| CaptureRect {
                    x1: r.x1,
                    y1: r.y1,
                    x2: r.x2,
                    y2: r.y2,
                })
                .collect::<Vec<_>>();
            let complete = target.complete_grab(&damage)?;
            let pool_stats = pool.stats();
            {
                let mut state = lock(shared);
                state.diagnostics.grab_time += grab_time;
                state.diagnostics.repair_time = pool_stats.repair_time;
                state.diagnostics.repair_bytes = pool_stats.repair_bytes;
                state.diagnostics.pool_peak_leases = pool_stats.peak_leases;
                state.diagnostics.pool_exhaustions = pool_stats.exhaustions;
            }
            if let Some(frame) = complete {
                writer = None;
                let mut state = lock(shared);
                if !state.accepts_grab(started) {
                    continue;
                }
                state.publish_native(
                    frame,
                    CaptureStats {
                        captured: true,
                        damage_rects: damage.len(),
                        damage_pixels: damage
                            .iter()
                            .map(|r| {
                                let width = (r.x2.clamp(0, 1920) - r.x1.clamp(0, 1920)).max(0);
                                let height = (r.y2.clamp(0, 1080) - r.y1.clamp(0, 1080)).max(0);
                                width as usize * height as usize
                            })
                            .sum(),
                        elapsed: started.elapsed(),
                        ..CaptureStats::default()
                    },
                );
                wake.notify_one();
            }
        } else {
            wait_capture(&mut card, shared, wake, EVENT_WAIT)?;
        }
    }
    // `card` unregisters the retained allocations before this function's pool borrow ends.
    // Frame leases held by the consumer independently retain the pool through GPU completion.
    Ok(())
}

// A busy DMA reservation needs a short retry because DRM may never issue
// another ready event. Repeated EAGAIN counts as a stall even when other
// events are still arriving and refreshing the capture thread heartbeat.
#[derive(Default)]
struct SharedRetry {
    since: Option<Instant>,
    backoff: Duration,
}

impl SharedRetry {
    fn delay(&mut self, now: Instant, retry_pending: bool) -> Result<Duration, String> {
        if !retry_pending {
            *self = Self::default();
            return Ok(EVENT_WAIT);
        }
        let since = *self.since.get_or_insert(now);
        let remaining = STALL_LIMIT.saturating_sub(now.saturating_duration_since(since));
        if remaining.is_zero() {
            return Err("shared framebuffer acquisition stalled for three seconds".into());
        }
        self.backoff = (self.backoff * 2).clamp(Duration::from_millis(1), EVENT_WAIT);
        Ok(self.backoff.min(remaining))
    }
}

// Expiry can acknowledge the flip while the GPU is still reading the
// framebuffer. Require a successful release as well as a completed copy
// before handing any pixels to the scheduler.
struct ReleasedCopy(SharedCopyStats);

impl ReleasedCopy {
    fn finish(
        copy: Result<SharedCopyStats, String>,
        release: Result<(), revdi::Error>,
    ) -> Result<Self, String> {
        let stats = copy?;
        release.map_err(|e| format!("shared framebuffer release: {e}"))?;
        Ok(Self(stats))
    }
}

/// Hold the kernel read lease only while the GPU snapshots the framebuffer. The ACK is
/// released before strip comparison, encoding or USB, preserving the compositor's frame cadence.
fn capture_shared(
    index: i32,
    edid: &[u8],
    pool: &Arc<CapturePool>,
    copier: &mut dyn SharedCaptureCopy,
    shared: &Mutex<Mailbox>,
    wake: &Wake,
    stopping: &AtomicBool,
) -> Result<(), String> {
    let mut card = RevdiCard::open_existing(index, true).map_err(|e| e.to_string())?;
    if !card.cursor_events_enabled() {
        return Err("EVDI could not enable separate cursor events".into());
    }
    card.enable_shared_capture().map_err(|e| e.to_string())?;
    card.connect(edid, 1920 * 1080, 1920 * 1080 * 60)
        .map_err(|e| e.to_string())?;
    lock(shared).connected = true;
    wake.notify_one();
    // Keep the reservation across idle polls. Acquiring a slot scans
    // stale rows and may allocate a coverage map before the first frame.
    let mut writer = pool.acquire()?;
    let mut retry = SharedRetry::default();
    while !stopping.load(Ordering::Acquire) {
        service_capture(&mut card, shared, wake)?;
        if let Some(mode) = card.mode() {
            revdi::validate_trial_mode(mode)?;
        }
        if !card.cursor_events_enabled() {
            return Err("EVDI disabled separate cursor events during shared capture".into());
        }
        let started = Instant::now();
        let copied = if let Some(frame) = card
            .try_next_shared_frame(Duration::ZERO)
            .map_err(|e| format!("shared framebuffer acquire: {e}"))?
        {
            let info = frame.info();
            if (info.width, info.height) != (1920, 1080) {
                return Err("shared framebuffer changed dimensions during capture".into());
            }
            let copy = copier.copy_frame(
                SharedFramebuffer {
                    fd: frame.dmabuf(),
                    producer_fence: Some(frame.ready_fence()),
                    width: info.width,
                    height: info.height,
                    stride: info.stride,
                    offset: info.offset,
                    modifier: info.modifier,
                    format: info.format,
                    size: info.size,
                },
                &mut writer,
            );
            // A failed GPU copy must also release its EVDI token.
            Some(ReleasedCopy::finish(copy, frame.finish())?)
        } else {
            None
        };
        // Acquiring the lease can also dispatch mode, power and DDC/CI
        // events. Apply those before a snapshot reaches the scheduler.
        if let Some(mode) = card.mode() {
            revdi::validate_trial_mode(mode)?;
        }
        if !card.cursor_events_enabled() {
            return Err("EVDI disabled separate cursor events during shared capture".into());
        }
        publish_events(shared, wake, card.drain_events())?;
        if stopping.load(Ordering::Acquire) {
            break;
        }
        if let Some(stats) = copied {
            publish_shared(pool, writer, started, stats, shared, wake)?;
            writer = pool.acquire()?;
            retry = SharedRetry::default();
        } else {
            let timeout = retry.delay(
                Instant::now(),
                card.shared_retry_pending() && !lock(shared).asleep,
            )?;
            wait_capture(&mut card, shared, wake, timeout)?;
        }
    }
    Ok(())
}

fn publish_shared(
    pool: &CapturePool,
    mut writer: WriteLease,
    started: Instant,
    ReleasedCopy(stats): ReleasedCopy,
    shared: &Mutex<Mailbox>,
    wake: &Wake,
) -> Result<(), String> {
    let pixels = pool.width() * pool.height();
    if writer.pool_id() != pool.id() || stats.bytes != (pixels * 4) as u64 {
        return Err("incomplete shared framebuffer snapshot".into());
    }
    let mut state = lock(shared);
    // A late or sleeping grab cannot satisfy the lock boundary. Only a
    // successfully released full copy started afterwards can drain it.
    let accepted = state.accepts_grab(started) && !std::mem::take(&mut state.discard_lock_flip);
    let eligible = accepted && !state.has_pending_modeset();
    let duplicate = eligible
        && state.shared_baseline_eligible
        && !state.fresh_required
        && stats.same_background;
    let frame = if duplicate {
        // Keep the queued or consumed baseline. Advancing it could pin a
        // fourth slot while the presenter compares two and one is queued.
        None
    } else {
        // Full coverage bypasses the capture pool's stale-pixel repair path.
        Some(
            writer
                .complete_grab(&[CaptureRect {
                    x1: 0,
                    y1: 0,
                    x2: pool.width() as i32,
                    y2: pool.height() as i32,
                }])?
                .ok_or("missing shared snapshot")?,
        )
    };
    let pool_stats = pool.stats();
    let elapsed = started.elapsed();
    state.diagnostics.grab_time += elapsed;
    state.diagnostics.shared_capture_copies += 1;
    state.diagnostics.shared_capture_bytes += stats.bytes;
    state.diagnostics.shared_capture_imports += stats.imports;
    state.diagnostics.shared_capture_time += stats.elapsed;
    state.diagnostics.pool_peak_leases = pool_stats.peak_leases;
    state.diagnostics.pool_exhaustions = pool_stats.exhaustions;
    state.diagnostics.repair_bytes = pool_stats.repair_bytes;
    if pool_stats.repair_bytes != 0 {
        return Err("unexpected CPU repair during shared capture".into());
    }
    state.shared_baseline_eligible = eligible;
    if !accepted {
        return Ok(());
    }
    if let Some(frame) = frame {
        state.fresh_required = false;
        state.publish_native(
            frame,
            CaptureStats {
                captured: true,
                damage_rects: 1,
                damage_pixels: pixels,
                elapsed,
                ..CaptureStats::default()
            },
        );
        wake.notify_one();
    } else {
        state.captures += 1;
        state.diagnostics.unchanged += 1;
        state.diagnostics.shared_capture_duplicates += 1;
    }
    Ok(())
}

fn publish_events(
    shared: &Mutex<Mailbox>,
    wake: &Wake,
    events: Vec<DeviceEvent>,
) -> Result<(), String> {
    if !events.is_empty() {
        let mut state = lock(shared);
        for event in events {
            if matches!(event, DeviceEvent::Mode(_) | DeviceEvent::Dpms(_)) {
                // The presenter may drain the event before the next copy.
                state.shared_baseline_eligible = false;
            }
            if let DeviceEvent::Ddcci(request) = &event {
                state.diagnostics.ddcci_requests += 1;
                state.control_request = Some(request.received_at);
                state.response = None;
            }
            if wake.scheduler.is_some() {
                if let DeviceEvent::Dpms(value) = &event {
                    state.asleep = *value != 0;
                    if state.asleep {
                        // A queued OFF and ON can arrive in one batch. Even
                        // then a copy started before OFF must stay discarded.
                        state.discard_before(Instant::now());
                    }
                }
            }
            // Only the last position before a different event needs to survive.
            if matches!(event, DeviceEvent::CursorMove(_))
                && matches!(state.events.last(), Some(DeviceEvent::CursorMove(_)))
            {
                state.events.pop();
            }
            if state.events.len() >= EVENT_LIMIT {
                return Err("capture event queue overflow".into());
            }
            state.events.push(event);
        }
        wake.notify_one();
    }
    Ok(())
}

#[cfg(test)]
pub(crate) fn test_pool(width: usize, height: usize) -> Arc<CapturePool> {
    use crate::capture_pool::CaptureStorage;
    use std::cell::UnsafeCell;

    struct Ram(Box<[UnsafeCell<u8>]>);
    // SAFETY: the pool grants exclusive write access to each owned slot.
    unsafe impl Sync for Ram {}
    // SAFETY: fixed-size, initialised storage that lives as long as the pool.
    unsafe impl CaptureStorage for Ram {
        fn mapped_ptr(&self) -> *mut u8 {
            self.0.as_ptr().cast_mut().cast()
        }
        fn len(&self) -> usize {
            self.0.len()
        }
    }
    let stride = width * 4;
    let len = stride * height.next_multiple_of(16);
    let storage = (0..CAPTURE_SLOTS)
        .map(|_| Arc::new(Ram((0..len).map(|_| UnsafeCell::new(0)).collect())) as _)
        .collect();
    // SAFETY: these slots are uniquely allocated for this pool.
    unsafe { CapturePool::new(storage, width, height, stride) }.unwrap()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn native_comparison_ignores_unused_x_but_detects_every_color_byte() {
        assert!(equal_xrgb(
            &[1, 2, 3, 0, 4, 5, 6, 255],
            &[1, 2, 3, 99, 4, 5, 6, 0]
        ));
        for channel in 0..3 {
            let mut b = [1, 2, 3, 0];
            b[channel] ^= 1;
            assert!(!equal_xrgb(&[1, 2, 3, 0], &b));
        }
        assert!(!equal_xrgb(&[1, 2, 3, 0], &[]));
    }

    fn worker() -> CaptureWorker {
        CaptureWorker {
            shared: Arc::new(Mutex::new(Mailbox::new())),
            wake: Arc::new(Wake::new(None).unwrap()),
            stopping: Arc::new(AtomicBool::new(false)),
            thread: None,
        }
    }

    #[test]
    fn only_a_ready_shared_update_gets_a_short_retry_and_persistent_contention_backs_off() {
        let mut retry = SharedRetry::default();
        let now = Instant::now();
        assert_eq!(retry.delay(now, false), Ok(EVENT_WAIT));
        for ms in [1, 2, 4, 8, 16, 32, 50, 50] {
            assert_eq!(retry.delay(now, true), Ok(Duration::from_millis(ms)));
        }
        assert_eq!(retry.delay(now, false), Ok(EVENT_WAIT));
        assert_eq!(retry.delay(now, true), Ok(Duration::from_millis(1)));
    }

    #[test]
    fn repeated_busy_acquires_cannot_hide_a_stalled_frame_or_expire_a_sleeping_screen() {
        let mut retry = SharedRetry::default();
        let now = Instant::now();
        let deadline = now + STALL_LIMIT;
        retry.delay(now, true).unwrap();
        let remaining = Duration::from_micros(40);
        assert_eq!(retry.delay(deadline - remaining, true), Ok(remaining));
        assert!(retry.delay(deadline, true).unwrap_err().contains("stalled"));
        // Dropping the pending request, including on DPMS sleep, clears
        // the deadline. An idle desktop can wait for hours.
        assert_eq!(retry.delay(deadline, false), Ok(EVENT_WAIT));
        let next = deadline + Duration::from_secs(28_800);
        assert_eq!(retry.delay(next, false), Ok(EVENT_WAIT));
        assert_eq!(retry.delay(next, true), Ok(Duration::from_millis(1)));
    }

    #[test]
    fn failed_copy_or_expired_ack_never_publishes_the_reserved_slot() {
        let pool = test_pool(16, 9);
        let w = worker();
        let stats = SharedCopyStats {
            bytes: 16 * 9 * 4,
            ..SharedCopyStats::default()
        };
        let publish = |copy, ack| -> Result<(), String> {
            let mut reservation = pool.acquire()?;
            reservation.pixels_mut().fill(44);
            let released = ReleasedCopy::finish(copy, ack)?;
            publish_shared(
                &pool,
                reservation,
                Instant::now(),
                released,
                &w.shared,
                &w.wake,
            )
        };
        let stale = revdi::Error::CaptureIoctl(116); // Linux ESTALE on x86_64.
        assert!(publish(Ok(stats), Err(stale))
            .unwrap_err()
            .contains("release"));
        assert!(publish(Err("GPU fence failed".into()), Ok(())).is_err());
        assert!(publish(Err("GPU copy failed".into()), Err(stale)).is_err());
        assert_eq!(w.totals().2.shared_capture_copies, 0);
        assert!(w.take_direct().is_none());
        pool.reset_connection().unwrap();
        publish(Ok(stats), Ok(())).unwrap();
        assert_eq!(w.take_direct().unwrap().1.sequence, 1);
    }

    #[test]
    fn crashed_capture_owner_drops_the_writer_and_reports_failure_on_join() {
        let pool = test_pool(16, 9);
        let mut w = worker();
        let writer = pool.acquire().unwrap();
        w.thread = Some(thread::spawn(move || {
            let _reservation = writer;
            panic!("simulated capture owner failure")
        }));
        assert_eq!(w.stop().unwrap_err(), "capture thread panicked");
        assert!(w.take_direct().is_none());
        pool.reset_connection().unwrap();
        w.stop().unwrap();
    }

    #[test]
    #[cfg_attr(
        debug_assertions,
        ignore = "accelerated capture count, run in release mode"
    )]
    fn shared_pool_stays_bounded_over_eight_hours_of_simulated_captures() {
        // Exercise slot ownership and counters without waiting eight hours
        // or touching the dock. This does not exercise the device drivers.
        const COUNT: u64 = 8 * 60 * 60 * 60;
        let w = worker();
        let pool = test_pool(1920, 1080);
        let bytes = (pool.width() * pool.height() * 4) as u64;
        let mut retained = [None, None];
        for index in 1..=COUNT {
            let stats = SharedCopyStats {
                bytes,
                imports: u64::from(index == 1),
                ..SharedCopyStats::default()
            };
            publish_shared(
                &pool,
                pool.acquire().unwrap(),
                Instant::now(),
                ReleasedCopy::finish(Ok(stats), Ok(())).unwrap(),
                &w.shared,
                &w.wake,
            )
            .unwrap();
            if index % 3 == 0 {
                let (frame, stats) = w.take_direct().unwrap();
                assert_eq!(stats.sequence, index);
                retained[(index % 2) as usize] = Some(frame);
            }
        }
        let (captures, superseded, diagnostics) = w.totals();
        assert_eq!((captures, superseded), (COUNT, COUNT - COUNT / 3));
        assert_eq!(diagnostics.shared_capture_bytes, COUNT * bytes);
        assert_eq!(diagnostics.shared_capture_imports, 1);
        assert_eq!(diagnostics.repair_bytes, 0);
        assert_eq!(diagnostics.pool_exhaustions, 0);
        assert_eq!(diagnostics.pool_peak_leases, CAPTURE_SLOTS as u64);
        drop(retained);
        pool.reset_connection().unwrap();
    }

    #[test]
    fn both_owners_can_stop_before_a_blocked_lease_finishes() {
        let mut first = worker();
        let mut neighbour = worker();
        let (unblock, blocked) = std::sync::mpsc::sync_channel(1);
        let (done, witness) = std::sync::mpsc::sync_channel(1);
        let stopping = neighbour.stopping.clone();
        let wake = neighbour.wake.clone();
        first.thread = Some(thread::spawn(move || {
            blocked.recv_timeout(Duration::from_secs(3)).unwrap();
            Err("lease expired".into())
        }));
        neighbour.thread = Some(thread::spawn(move || {
            wake.reader.set_nonblocking(false).unwrap();
            wake.reader
                .set_read_timeout(Some(Duration::from_secs(2)))
                .unwrap();
            wake.reader.recv(&mut [0]).unwrap();
            assert!(stopping.load(Ordering::Acquire));
            done.send(()).unwrap();
            Ok(())
        }));
        first.request_stop();
        neighbour.request_stop();
        witness.recv_timeout(Duration::from_secs(2)).unwrap();
        assert!(!first.thread.as_ref().unwrap().is_finished());
        unblock.send(()).unwrap();
        assert_eq!(first.stop().unwrap_err(), "lease expired");
        neighbour.stop().unwrap();
    }

    #[test]
    fn shared_snapshots_wake_the_scheduler_without_cpu_repairs_or_stale_frames() {
        let pool = test_pool(16, 9);
        let mut w = worker();
        let (tx, rx) = std::sync::mpsc::sync_channel(1);
        Arc::get_mut(&mut w.wake).unwrap().scheduler = Some(tx);
        let stats = SharedCopyStats {
            bytes: 16 * 9 * 4,
            elapsed: Duration::from_micros(50),
            imports: 1,
            // Even an equality result cannot replace a first or wake frame.
            same_background: true,
        };
        let publish = |started, stats| {
            publish_shared(
                &pool,
                pool.acquire().unwrap(),
                started,
                ReleasedCopy(stats),
                &w.shared,
                &w.wake,
            )
        };
        assert!(publish(
            Instant::now(),
            SharedCopyStats {
                bytes: stats.bytes - 4,
                ..stats
            }
        )
        .is_err());
        assert!(rx.try_recv().is_err());
        assert!(w.take_direct().is_none());
        publish(Instant::now(), stats).unwrap();
        rx.try_recv().unwrap();
        let (_, first) = w.take_direct().unwrap();
        assert_eq!(first.damage_pixels, 16 * 9);
        assert_eq!(first.sequence, 1);

        let before = Instant::now();
        w.require_new_image();
        publish(before, stats).unwrap();
        assert!(w.take_direct().is_none());
        assert!(rx.try_recv().is_err());
        publish_events(&w.shared, &w.wake, vec![DeviceEvent::Dpms(3)]).unwrap();
        publish(Instant::now(), stats).unwrap();
        assert!(w.pending_at().is_none());
        publish_events(&w.shared, &w.wake, vec![DeviceEvent::Dpms(0)]).unwrap();
        publish(
            Instant::now(),
            SharedCopyStats {
                imports: 0,
                ..stats
            },
        )
        .unwrap();
        assert!(w.take_direct().is_none());
        assert_eq!(w.events().len(), 2);
        assert_eq!(w.take_direct().unwrap().1.sequence, 2);
        let (captures, superseded, diag) = w.totals();
        assert_eq!((captures, superseded), (2, 0));
        assert_eq!(diag.shared_capture_copies, 4);
        assert_eq!(diag.shared_capture_imports, 3);
        assert_eq!(diag.shared_capture_bytes, 4 * stats.bytes);
        assert_eq!(diag.shared_capture_time, 4 * stats.elapsed);
        assert_eq!(diag.snapshot_bytes, 0);
        assert_eq!(diag.repair_bytes, 0);
        assert_eq!(pool.stats().repair_bytes, 0);
    }

    #[test]
    fn duplicate_shared_copies_keep_the_queue_and_leave_a_slot_for_the_next_grab() {
        let pool = test_pool(16, 9);
        let mut w = worker();
        let (tx, rx) = std::sync::mpsc::sync_channel(1);
        Arc::get_mut(&mut w.wake).unwrap().scheduler = Some(tx);
        let publish = |colour, same_background| {
            let mut writer = pool.acquire().unwrap();
            writer.pixels_mut()[..16 * 9 * 4].fill(colour);
            publish_shared(
                &pool,
                writer,
                Instant::now(),
                ReleasedCopy(SharedCopyStats {
                    bytes: 16 * 9 * 4,
                    elapsed: Duration::from_micros(50),
                    imports: 1,
                    same_background,
                }),
                &w.shared,
                &w.wake,
            )
            .unwrap();
        };
        // The presenter is comparing two frames while a third is queued.
        publish(11, false);
        rx.try_recv().unwrap();
        let previous = w.take_direct().unwrap();
        publish(22, false);
        rx.try_recv().unwrap();
        let current = w.take_direct().unwrap();
        publish(33, false);
        rx.try_recv().unwrap();
        let queued = w.pending_at().unwrap();
        for _ in 0..8 {
            publish(33, true);
        }
        assert_eq!(w.pending_at(), Some(queued));
        assert!(rx.try_recv().is_err());
        let (retained, capture) = w.take_direct().unwrap();
        assert_eq!(capture.sequence, 3);
        drop((previous, current));

        // A cursor has its own wake and can use the retained background.
        let cursor = DeviceEvent::CursorMove(evdi::safe::CursorPosition { x: 12, y: 7 });
        publish_events(&w.shared, &w.wake, vec![cursor.clone()]).unwrap();
        rx.try_recv().unwrap();
        publish(33, true);
        assert!(rx.try_recv().is_err());
        assert_eq!(w.events(), [cursor]);
        assert!(w.take_direct().is_none());
        publish(44, false);
        rx.try_recv().unwrap();
        let (changed, capture) = w.take_direct().unwrap();
        assert_eq!(capture.sequence, 13);
        assert_eq!((retained.pixels()[0], changed.pixels()[0]), (33, 44));
        drop((retained, changed));

        let (captures, superseded, diag) = w.totals();
        assert_eq!((captures, superseded), (13, 0));
        assert_eq!((diag.shared_capture_duplicates, diag.unchanged), (9, 9));
        assert_eq!(diag.shared_capture_copies, 13);
        assert_eq!(diag.shared_capture_bytes, 13 * 16 * 9 * 4);
        assert_eq!(diag.shared_capture_imports, 13);
        assert_eq!(diag.shared_capture_time, Duration::from_micros(13 * 50));
        assert_eq!((diag.repair_bytes, diag.pool_exhaustions), (0, 0));
        pool.reset_connection().unwrap();
    }

    #[test]
    fn equal_shared_backgrounds_still_publish_across_modesets_lock_and_unlock() {
        let pool = test_pool(16, 9);
        let mut w = worker();
        let (tx, _) = std::sync::mpsc::sync_channel(1);
        Arc::get_mut(&mut w.wake).unwrap().scheduler = Some(tx);
        let publish = || {
            publish_shared(
                &pool,
                pool.acquire().unwrap(),
                Instant::now(),
                ReleasedCopy(SharedCopyStats {
                    bytes: 16 * 9 * 4,
                    same_background: true,
                    ..SharedCopyStats::default()
                }),
                &w.shared,
                &w.wake,
            )
            .unwrap();
        };
        let mode = DeviceEvent::Mode(revdi::Mode {
            width: 1920,
            height: 1080,
            refresh_hz: 60,
            bits_per_pixel: 32,
            pixel_format: u32::from_le_bytes(*b"XR24"),
        });
        publish();
        assert_eq!(w.take_direct().unwrap().1.sequence, 1);
        publish_events(&w.shared, &w.wake, vec![mode.clone()]).unwrap();
        assert_eq!(w.events(), [mode.clone()]);
        publish();
        assert_eq!(w.take_direct().unwrap().1.sequence, 2);
        publish_events(&w.shared, &w.wake, vec![mode.clone()]).unwrap();
        publish();
        publish();
        assert_eq!(w.events(), [mode]);
        assert_eq!(w.take_direct().unwrap().1.sequence, 4);

        w.require_new_lock_image();
        publish(); // Drain the possible pre-lock update.
        assert!(w.take_direct().is_none());
        publish();
        assert_eq!(w.take_direct().unwrap().1.sequence, 5);
        w.require_new_image();
        publish();
        assert_eq!(w.take_direct().unwrap().1.sequence, 6);
        publish();
        assert!(w.take_direct().is_none());
        let (captures, superseded, diag) = w.totals();
        assert_eq!((captures, superseded), (7, 1));
        assert_eq!(diag.shared_capture_copies, 8);
        assert_eq!((diag.shared_capture_duplicates, diag.unchanged), (1, 1));
    }

    #[test]
    fn shared_lock_discards_pending_and_racing_flips_across_sleep_and_slot_reuse() {
        let pool = test_pool(16, 9);
        let mut w = worker();
        let (tx, _) = std::sync::mpsc::sync_channel(1);
        Arc::get_mut(&mut w.wake).unwrap().scheduler = Some(tx);
        let publish = |started, colour| {
            let mut writer = pool.acquire().unwrap();
            writer.pixels_mut()[..16 * 9 * 4].fill(colour);
            publish_shared(
                &pool,
                writer,
                started,
                ReleasedCopy(SharedCopyStats {
                    bytes: 16 * 9 * 4,
                    ..SharedCopyStats::default()
                }),
                &w.shared,
                &w.wake,
            )
            .unwrap();
        };
        let visible = |colour| {
            let (frame, _) = w.take_direct().unwrap();
            assert!(frame.pixels()[..16 * 9 * 4].iter().all(|&p| p == colour));
            assert!(frame.pixels()[16 * 9 * 4..].iter().all(|&p| p == 0));
        };
        for cycle in 0..10 {
            publish(Instant::now(), 11); // Queued desktop.
            let racing = Instant::now();
            w.require_new_lock_image();
            assert!(w.pending_at().is_none());
            publish(racing, 22);
            assert!(w.pending_at().is_none());
            if cycle % 2 == 0 {
                publish_events(&w.shared, &w.wake, vec![DeviceEvent::Dpms(3)]).unwrap();
                publish(Instant::now(), 33);
                publish_events(&w.shared, &w.wake, vec![DeviceEvent::Dpms(0)]).unwrap();
                assert_eq!(w.events().len(), 2);
            }
            publish(Instant::now(), 44); // Acknowledges a possible pre-lock update.
            assert!(w.pending_at().is_none());
            publish(Instant::now(), 55);
            visible(55);

            let racing = Instant::now();
            if cycle % 2 == 1 {
                // An immediate unlock can supersede the lock before its first flip.
                w.require_new_lock_image();
            }
            w.require_new_image();
            publish(racing, 66);
            assert!(w.pending_at().is_none());
            publish(Instant::now(), 77);
            visible(77);
        }
        assert_eq!(pool.stats().repair_bytes, 0);
        assert_eq!(pool.stats().exhaustions, 0);
        pool.reset_connection().unwrap();
    }

    #[test]
    fn coalesced_dpms_events_cannot_publish_a_copy_started_before_sleep() {
        let mut w = worker();
        let (tx, _) = std::sync::mpsc::sync_channel(1);
        Arc::get_mut(&mut w.wake).unwrap().scheduler = Some(tx);
        let racing = Instant::now();
        publish_events(
            &w.shared,
            &w.wake,
            vec![DeviceEvent::Dpms(3), DeviceEvent::Dpms(0)],
        )
        .unwrap();
        let state = lock(&w.shared);
        assert!(!state.asleep);
        assert!(!state.accepts_grab(racing));
        assert!(state.accepts_grab(Instant::now() + Duration::from_millis(1)));
    }

    #[test]
    fn replies_wake_an_idle_owner_without_waiting_for_a_frame() {
        let w = worker();
        let request = evdi::safe::DdcciRequest {
            received_at: Instant::now(),
            address: 0x37,
            flags: 1,
            buffer: vec![0],
        };
        publish_events(
            &w.shared,
            &w.wake,
            vec![DeviceEvent::Ddcci(request.clone())],
        )
        .unwrap();
        w.ddcci(request, |_, _, _| Ok(Some(vec![7]))).unwrap();
        assert_eq!(w.wake.reader.recv(&mut [0]).unwrap(), 1);
        assert_eq!(take_response(&w.shared).unwrap().1, Some(vec![7]));
        assert_eq!(take_response(&w.shared), None);
    }

    #[test]
    fn monitor_failure_is_local_and_old_replies_never_complete_the_next_request() {
        let w = worker();
        let request = |at| evdi::safe::DdcciRequest {
            received_at: at,
            address: 0x37,
            flags: 1,
            buffer: vec![0],
        };
        let expired = request(Instant::now() - DDC_BUDGET);
        let submit = |q| publish_events(&w.shared, &w.wake, vec![DeviceEvent::Ddcci(q)]).unwrap();
        submit(expired.clone());
        w.ddcci(expired, |_, _, _| panic!("late transaction forwarded"))
            .unwrap();
        let first = request(Instant::now());
        let second = request(first.received_at + Duration::from_nanos(1));
        submit(first.clone());
        w.ddcci(first, |_, _, _| {
            submit(second.clone());
            Ok(Some(vec![1]))
        })
        .unwrap();
        assert_eq!(take_response(&w.shared), None);
        w.ddcci(second, |_, _, _| Ok(None)).unwrap();
        assert_eq!(take_response(&w.shared).unwrap().1, None);
        let third = request(Instant::now());
        submit(third.clone());
        assert_eq!(
            w.ddcci(third, |_, _, _| Err("USB disconnected".into()))
                .unwrap_err(),
            "USB disconnected"
        );
    }

    #[test]
    fn busy_capture_keeps_the_write_length_and_discards_a_queued_stale_reply() {
        let w = worker();
        let mut request = evdi::safe::DdcciRequest {
            received_at: Instant::now(),
            address: 0x37,
            flags: 0,
            buffer: vec![3, 1, 4],
        };
        let submit = |q| publish_events(&w.shared, &w.wake, vec![DeviceEvent::Ddcci(q)]).unwrap();
        submit(request.clone());
        w.ddcci(request.clone(), |_, _, _| Ok(Some(vec![])))
            .unwrap();
        request.received_at += Duration::from_nanos(1);
        submit(request.clone());
        assert!(take_response(&w.shared).is_none());
        w.ddcci(request.clone(), |_, _, _| Ok(Some(vec![])))
            .unwrap();
        let (started, payload) = take_response(&w.shared).unwrap();
        assert_eq!(payload, Some(request.buffer));
        assert!(started.elapsed() < DDC_BUDGET);
        assert_eq!(w.totals().2.ddcci_requests, 2);
    }

    #[test]
    fn lock_rejects_a_racing_grab_but_keeps_pointer_and_power_events() {
        use evdi::safe::CursorPosition;
        let mut state = Mailbox::new();
        let now = Instant::now();
        let later = now + Duration::from_millis(1);
        state.events = vec![
            DeviceEvent::CursorMove(CursorPosition { x: 83, y: 16 }),
            DeviceEvent::Dpms(0),
        ];
        assert!(state.accepts_grab(now));
        state.discard_before(now);
        assert!(!state.accepts_grab(now));
        assert!(state.fresh_required);
        assert_eq!(
            state.events,
            [
                DeviceEvent::CursorMove(CursorPosition { x: 83, y: 16 }),
                DeviceEvent::Dpms(0),
            ]
        );
        assert!(state.accepts_grab(later));
        state.fresh_required = false;
        state.discard_before(later);
        assert!(!state.accepts_grab(later));
        assert!(state.fresh_required);
        state.asleep = true;
        assert!(!state.accepts_grab(later + Duration::from_secs(1)));
    }

    #[test]
    fn both_heads_wake_one_scheduler_and_cursor_motion_does_not_block_video() {
        use evdi::safe::CursorPosition;
        let (tx, rx) = std::sync::mpsc::sync_channel(1);
        let mut pair = [worker(), worker()];
        let position = |x| DeviceEvent::CursorMove(CursorPosition { x, y: 47 });
        for w in &mut pair {
            Arc::get_mut(&mut w.wake).unwrap().scheduler = Some(tx.clone());
            for x in 0..1000 {
                publish_events(&w.shared, &w.wake, vec![position(x)]).unwrap();
            }
            assert!(!w.has_pending_modeset());
        }
        rx.try_recv().unwrap();
        assert!(rx.try_recv().is_err());
        for w in &pair {
            publish_events(&w.shared, &w.wake, vec![DeviceEvent::Dpms(3), position(7)]).unwrap();
            rx.try_recv().unwrap();
            assert!(w.has_pending_modeset());
            assert!(lock(&w.shared).asleep);
            assert_eq!(
                w.events(),
                [position(999), DeviceEvent::Dpms(3), position(7)]
            );
            publish_events(&w.shared, &w.wake, vec![DeviceEvent::Dpms(0)]).unwrap();
            rx.try_recv().unwrap();
            assert!(!lock(&w.shared).asleep);
            assert!(lock(&w.shared).fresh_required);
            assert_eq!(w.events(), [DeviceEvent::Dpms(0)]);
            assert!(!w.has_pending_modeset());
        }
    }

    #[test]
    fn duplicate_captures_are_exactly_filtered_and_a_last_pixel_change_is_not() {
        let worker = worker();
        let mut producer = vec![7; 1920 * 1088 * 3];
        let mut consumer = Vec::new();
        for index in 0..5 {
            producer.resize(consumer.len().max(1920 * 1088 * 3), 7);
            producer.fill(7);
            if index >= 3 {
                producer[1920 * 1080 * 3 - 1] = 8;
            }
            lock(&worker.shared).publish(
                &mut producer,
                CaptureStats {
                    captured: true,
                    ..Default::default()
                },
            );
            let capture = worker.take(&mut consumer).unwrap();
            assert!(capture.captured);
            assert_eq!(capture.sequence, index + 1);
            assert_eq!(capture.content_changed, index == 0 || index == 3);
        }
        assert_eq!(worker.totals().2.unchanged, 3);
        assert_eq!(consumer[1920 * 1080 * 3 - 1], 8);
    }

    #[test]
    fn duplicate_filter_preserves_first_black_image_and_retransmit_debt() {
        use crate::{
            kvino,
            scanout::{CpuStripEncoder, HeadScanout},
        };
        let worker = worker();
        let mut consumer = vec![0; 64 * 16 * 3];
        let mut producer = consumer.clone();
        let dock = kvino::DockProfile::for_family(kvino::Family::Ella)
            .unwrap()
            .steady();
        let mut scanout = HeadScanout::new(dock);
        let mut presented = 0;
        for index in 0..10 {
            producer.resize(consumer.len(), 0);
            producer.fill(0);
            if index > 0 {
                producer[0] = 255;
            }
            lock(&worker.shared).publish(
                &mut producer,
                CaptureStats {
                    captured: true,
                    ..Default::default()
                },
            );
            let capture = worker.take(&mut consumer).unwrap();
            if index == 0 {
                assert!(!capture.content_changed);
            }
            if capture.content_changed || scanout.owes_retransmission() {
                let plan = if capture.content_changed {
                    scanout.plan(64, 16, &consumer)
                } else {
                    scanout.plan_unchanged(64, 16, &consumer)
                };
                assert!(scanout
                    .encode_with(&plan, &consumer, 0, &mut CpuStripEncoder)
                    .unwrap()
                    .is_some());
                scanout.presented(&plan);
                presented += 1;
            }
        }
        assert_eq!(presented, 1 + usize::from(dock.damage_frames()));
        assert!(!scanout.owes_retransmission());
    }

    #[test]
    fn settled_idle_ignores_an_expired_frame_timer_and_waits_for_maintenance() {
        let worker = worker();
        let now = Instant::now();
        worker.wait(now, now + Duration::from_millis(25), false);
        assert!(now.elapsed() >= Duration::from_millis(25));
    }

    #[test]
    fn pending_image_waits_for_its_frame_deadline_but_retransmits_are_not_stranded() {
        let worker = worker();
        let mut pixels = vec![1; 24];
        lock(&worker.shared).publish(&mut pixels, CaptureStats::default());
        let now = Instant::now();
        worker.wait(
            now + Duration::from_millis(20),
            now + Duration::from_secs(2),
            false,
        );
        assert!(now.elapsed() >= Duration::from_millis(20));
        worker.take(&mut pixels).unwrap();
        // No new capture is needed to wake when the current image still owes a repeat.
        worker.wait(
            Instant::now(),
            Instant::now() + Duration::from_secs(2),
            true,
        );
    }

    #[test]
    fn arriving_frames_controls_and_failure_wake_the_consumer() {
        use std::sync::mpsc;
        for kind in 0..4 {
            let worker = worker();
            let shared = Arc::clone(&worker.shared);
            let wake = Arc::clone(&worker.wake);
            let (started, start) = mpsc::channel();
            let (completed, done) = mpsc::channel();
            let waiter = thread::spawn(move || {
                started.send(()).unwrap();
                worker.wait(
                    Instant::now(),
                    Instant::now() + Duration::from_secs(5),
                    false,
                );
                completed.send(()).unwrap();
            });
            start.recv_timeout(Duration::from_secs(1)).unwrap();
            {
                let mut state = lock(&shared);
                match kind {
                    0 => state.publish(&mut vec![1; 24], CaptureStats::default()),
                    1 => state.events.push(DeviceEvent::Dpms(0)),
                    2 => state.error = Some("capture failed".into()),
                    _ => state.finished = true,
                }
                wake.notify_one();
            }
            // Also covers notification before the consumer entered wait: the predicate
            // must notice it without waiting for a second notification or a frame timer.
            done.recv_timeout(Duration::from_secs(1)).unwrap();
            waiter.join().unwrap();
        }
    }

    #[test]
    fn slow_consumer_receives_latest_frame_without_blocking_producer_or_mutating_its_image() {
        let shared = Arc::new(Mutex::new(Mailbox::new()));
        let mut producer = vec![7; 24];
        lock(&shared).publish(
            &mut producer,
            CaptureStats {
                captured: true,
                ..Default::default()
            },
        );
        let mut consumer = vec![0; 24];
        assert_eq!(take_surface(&shared, &mut consumer).unwrap().sequence, 1);
        let worker = Arc::clone(&shared);
        thread::spawn(move || {
            for i in 2..=1000 {
                producer.resize(24, 0);
                producer.fill((i % 251) as u8);
                lock(&worker).publish(
                    &mut producer,
                    CaptureStats {
                        captured: true,
                        ..Default::default()
                    },
                );
            }
        })
        .join()
        .unwrap();
        // While the encoder held this buffer, capture completed 999 more updates independently.
        assert_eq!(consumer, vec![7; 24]);
        {
            let state = lock(&shared);
            assert_eq!((state.captures, state.superseded), (1000, 998));
        }
        assert_eq!(take_surface(&shared, &mut consumer).unwrap().sequence, 1000);
        assert_eq!(consumer, vec![(1000 % 251) as u8; 24]);
        assert!(take_surface(&shared, &mut consumer).is_none());
    }

    #[test]
    fn alternating_capture_and_encoding_reuses_three_owned_buffers() {
        let state = Mutex::new(Mailbox::new());
        let mut producer = vec![1; 24];
        let mut consumer = vec![2; 24];
        let mut pointers = std::collections::HashSet::new();
        for _ in 0..100 {
            producer.resize(24, 0);
            pointers.insert(producer.as_ptr() as usize);
            pointers.insert(consumer.as_ptr() as usize);
            lock(&state).publish(&mut producer, CaptureStats::default());
            take_surface(&state, &mut consumer).unwrap();
        }
        assert_eq!(pointers.len(), 3);
    }

    #[test]
    fn idle_capture_progress_is_healthy_but_stalls_and_errors_are_not() {
        let mut state = Mailbox::new();
        let now = state.progress;
        assert!(state.check(now + Duration::from_secs(2)).is_ok());
        assert!(state
            .check(now + Duration::from_secs(4))
            .unwrap_err()
            .contains("no progress"));
        state.progress = now + Duration::from_secs(4);
        assert!(state.check(state.progress).is_ok());
        state.error = Some("GRABPIX failed".into());
        assert!(state
            .check(state.progress)
            .unwrap_err()
            .contains("GRABPIX failed"));
    }

    #[test]
    fn stopping_joins_the_owner_thread_and_propagates_its_failure() {
        let shared = Arc::new(Mutex::new(Mailbox::new()));
        let stopping = Arc::new(AtomicBool::new(false));
        let released = Arc::new(AtomicBool::new(false));
        let stop = Arc::clone(&stopping);
        let release = Arc::clone(&released);
        let owner = thread::spawn(move || {
            while !stop.load(Ordering::Acquire) {
                thread::yield_now();
            }
            release.store(true, Ordering::Release);
            Err("device teardown failed".to_string())
        });
        let mut worker = CaptureWorker {
            shared,
            wake: Arc::new(Wake::new(None).unwrap()),
            stopping,
            thread: Some(owner),
        };
        assert_eq!(worker.stop().unwrap_err(), "device teardown failed");
        assert!(released.load(Ordering::Acquire));
        assert!(worker.thread.is_none());
        assert!(worker.stop().is_ok());
    }
}
