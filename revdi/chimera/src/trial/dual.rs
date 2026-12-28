// SPDX-License-Identifier: GPL-2.0-or-later

//! Two native capture workers, one ordered Ella writer. Only a completed
//! presentation consumes a ring slot. The next slot can use newer pixels.

use super::*;
use std::sync::mpsc;
use std::sync::OnceLock;

pub enum SessionEvent {
    Stop,
    Suspend,
    Locking {
        guard: Arc<OnceLock<Instant>>,
    },
    Refresh {
        locked: bool,
        resumed: bool,
        guard: Arc<OnceLock<Instant>>,
    },
}

/// Resolve both physical EDIDs before exposing either output to X11.
pub trait DualObserver: Observer {
    /// True only for a fresh daily connection opened while KDE is locked.
    fn initially_locked(&self) -> bool {
        false
    }
    /// Only the supervised two-cycle check may wait for a long KDE idle timeout.
    fn repeat_lock(&self) -> bool {
        false
    }
    fn pair(&mut self, edids: [&[u8]; 2]) -> Result<[i32; 2], String>;
    fn check_card(&self, index: i32) -> Result<(), String>;
    fn arm_session(
        &self,
        wake: mpsc::SyncSender<()>,
    ) -> Result<Arc<std::sync::OnceLock<Instant>>, String>;
    fn session_event(&mut self) -> Result<Option<SessionEvent>, String>;
    fn outputs_blanked(&mut self, active: [bool; 2]) -> Result<(), String>;
    fn output_event(&mut self, _head: u8, _event: &str) -> Result<(), String> {
        Ok(())
    }
    fn head_frame(
        &mut self,
        head: u8,
        capture: CaptureStats,
        stats: PresentStats,
    ) -> Result<(), String>;
    fn head_totals(
        &mut self,
        head: u8,
        captures: u64,
        superseded: u64,
        diagnostics: CaptureDiagnostics,
    );
}

/// Build a separate, cursor-free image before taking over the dock. Centre
/// the ink in the visible 1080 rows, leaving the codec's padding black.
fn lock_picture(mask: &[u8]) -> Result<Vec<u8>, String> {
    const SIDE: usize = 256;
    if mask.len() != SIDE * SIDE || !mask.iter().any(|&a| a != 0) {
        return Err("expected a non-empty 256x256 lock glyph".into());
    }
    let mut rgb = vec![0; 1920 * 1088 * 3];
    for (y, row) in mask.chunks_exact(SIDE).enumerate() {
        let start = ((y + (1080 - SIDE) / 2) * 1920 + (1920 - SIDE) / 2) * 3;
        for (pixel, &alpha) in rgb[start..].chunks_exact_mut(3).zip(row) {
            for (channel, ink) in pixel.iter_mut().zip([216u16, 80, 59]) {
                *channel = ((ink * u16::from(alpha) + 127) / 255) as u8;
            }
        }
    }
    Ok(rgb)
}

/// A blanking marker hides both pictures without changing the mode or
/// closing the EVDI connections. Only the locker can end the wait. Each
/// new comparison domain owes every strip to all three rotating slots.
#[derive(Default, Debug, PartialEq, Eq)]
enum LockCycle {
    #[default]
    Desktop,
    Waiting(Instant),
    Repainting {
        locked: bool,
        deadline: Instant,
    },
    Locked,
    Suspended(Instant),
}

impl LockCycle {
    fn initial(locked: bool) -> Self {
        if locked {
            Self::Locked
        } else {
            Self::Desktop
        }
    }

    /// The watcher starts before Vulkan. A lock or unlock can finish before
    /// either EVDI connection exists. Its first image will already be fresh.
    /// Keep the revoked guard until KDE confirms any outstanding warning.
    fn before_activation(
        &mut self,
        event: SessionEvent,
        guard: &mut Arc<OnceLock<Instant>>,
        daily: bool,
    ) -> Result<(), String> {
        match event {
            SessionEvent::Locking { .. } if daily => self.begin(Instant::now()),
            SessionEvent::Refresh {
                locked,
                resumed: false,
                guard: next,
            } if daily => {
                self.repaint(Instant::now(), locked)?;
                *self = Self::initial(locked);
                *guard = next;
                Ok(())
            }
            _ => Err("session ended before dock activation".into()),
        }
    }

    fn check_outputs(
        &self,
        now: Instant,
        mut delivered: [u32; 2],
        asleep: [bool; 2],
    ) -> Result<Option<bool>, String> {
        // A powered-down head cannot show a desktop. Its next activation
        // always starts with a black carrier, empty baseline and a keyframe.
        for (n, off) in delivered.iter_mut().zip(asleep) {
            if off {
                *n = 3;
            }
        }
        self.check(now, delivered)
    }

    fn begin(&mut self, now: Instant) -> Result<(), String> {
        if !matches!(self, Self::Desktop | Self::Repainting { locked: false, .. }) {
            return Err("unexpected second lock warning".into());
        }
        *self = Self::Waiting(now + Duration::from_secs(4));
        Ok(())
    }

    fn repaint(&mut self, now: Instant, locked: bool) -> Result<(), String> {
        self.check(now, [0, 0])?;
        if !matches!(
            (&*self, locked),
            (Self::Waiting(_), true)
                | (Self::Locked | Self::Repainting { locked: true, .. }, false)
        ) {
            return Err("unexpected KDE lock transition".into());
        }
        *self = Self::Repainting {
            locked,
            deadline: now + Duration::from_secs(4),
        };
        Ok(())
    }

    fn waiting(&self) -> bool {
        matches!(self, Self::Waiting(_))
    }

    fn resume(&mut self, now: Instant) -> Result<(), String> {
        self.check(now, [0, 0])?;
        if !matches!(self, Self::Suspended(_)) {
            return Err("resume without a parked dock".into());
        }
        *self = Self::Repainting {
            locked: true,
            deadline: now + Duration::from_secs(8),
        };
        Ok(())
    }

    fn check(&self, now: Instant, delivered: [u32; 2]) -> Result<Option<bool>, String> {
        match self {
            Self::Suspended(deadline) if now >= *deadline => {
                Err("no confirmed laptop resume".into())
            }
            Self::Waiting(deadline) if now >= *deadline => {
                Err("KDE did not confirm the lock".into())
            }
            Self::Repainting { deadline, .. } if now >= *deadline => {
                Err("both monitors did not receive fresh pictures after the lock transition".into())
            }
            Self::Repainting { locked, .. } if delivered.into_iter().all(|n| n >= 3) => {
                Ok(Some(*locked))
            }
            _ => Ok(None),
        }
    }
}

/// Count completed repaints, never just locker notifications. A quick
/// unlock or relock can legitimately supersede an unfinished repaint in
/// normal use, but it cannot verify that both screens received that image.
#[derive(Debug, PartialEq, Eq)]
enum LockTrial {
    Standard,
    First,
    Second,
    Finishing(Instant),
}

impl LockTrial {
    fn begin(&self, cycle: &mut LockCycle, now: Instant) -> Result<(), String> {
        if matches!(self, Self::Finishing(_)) {
            return Err("unexpected third screen lock".into());
        }
        if *self != Self::Standard && *cycle != LockCycle::Desktop {
            return Err("relock before both desktops were refreshed".into());
        }
        cycle.begin(now)
    }

    fn refresh(&self, cycle: &mut LockCycle, now: Instant, locked: bool) -> Result<(), String> {
        if *self != Self::Standard && !locked && *cycle != LockCycle::Locked {
            return Err("unlock before both lock screens were refreshed".into());
        }
        cycle.repaint(now, locked)
    }

    fn desktop_displayed(&mut self, now: Instant) {
        *self = match self {
            Self::First => Self::Second,
            Self::Second => Self::Finishing(now + Duration::from_secs(5)),
            _ => return,
        };
    }

    fn finished(&self, now: Instant, expired: bool) -> Result<bool, String> {
        match self {
            Self::First | Self::Second if expired => {
                Err("time limit reached before two complete screen locks and unlocks".into())
            }
            Self::Finishing(stop) => Ok(expired || now >= *stop),
            _ => Ok(expired),
        }
    }
}

/// Only the daily launcher can select an open-ended run. It retains the
/// same setup, lease, session, transfer and heartbeat deadlines.
fn duration_expired(elapsed: Duration, limit: Duration) -> bool {
    !limit.is_zero() && elapsed >= limit
}

struct Pace {
    due: Instant,
    last: Option<Instant>,
    waiting: Option<Instant>,
    first_frame_due: Option<Instant>,
    waking: bool,
    repaint_since: Option<Instant>,
    delivered: u32,
}

impl Pace {
    fn new(now: Instant) -> Self {
        Self {
            due: now,
            last: None,
            waiting: None,
            first_frame_due: None,
            waking: false,
            repaint_since: None,
            delivered: 0,
        }
    }

    fn update(&mut self, now: Instant, pending: Option<Instant>, repaint: bool) {
        // Preserve the oldest outstanding request even if capture supersedes
        // its pixels. Repeats are eligible on the next tick just like damage.
        if pending.is_none() && !repaint {
            self.waiting = None;
        } else if self.waiting.is_none() {
            self.waiting = Some(pending.unwrap_or(now));
        }
    }

    fn served(&mut self, now: Instant, interval: Duration, presentations: u32) {
        self.last = Some(now);
        self.due = advance_frame_deadline(self.due, now, interval);
        self.waiting = None;
        self.delivered = self.delivered.saturating_add(presentations);
        if presentations > 0 {
            self.first_frame_due = None;
            self.repaint_since = None;
        }
    }

    fn activate(now: Instant, running: bool, waking: bool) -> Self {
        let mut clock = Self::new(now);
        if running {
            clock.first_frame_due = Some(now + Duration::from_secs(3));
            clock.waking = waking;
        }
        clock
    }

    // A wake is complete only after all three rotating dock buffers have
    // received new pixels. A cursor-only update cannot supply the first one.
    fn wake_presentation(
        &mut self,
        captured: bool,
        presentations: u32,
    ) -> Result<Option<&'static str>, String> {
        if !self.waking || presentations == 0 {
            return Ok(None);
        }
        if self.delivered == 0 && !captured {
            return Err("wake attempted without a fresh capture".into());
        }
        if self.delivered.saturating_add(presentations) >= 3 {
            self.waking = false;
            return Ok(Some("wake-repainted"));
        }
        Ok((self.delivered == 0).then_some("wake-first-frame"))
    }

    fn check_progress(&mut self, now: Instant, owes: bool) -> Result<(), String> {
        const LIMIT: Duration = Duration::from_secs(3);
        if self.first_frame_due.is_some_and(|due| now >= due) {
            return Err("no fresh image after wake".into());
        }
        if !owes {
            self.repaint_since = None;
        } else if now.saturating_duration_since(*self.repaint_since.get_or_insert(now)) >= LIMIT {
            return Err("pending repaint stalled".into());
        }
        // A new capture can replace an unsent one. Preserve the original
        // deadline until the scheduler actually services that output.
        if self
            .waiting
            .is_some_and(|t| now.saturating_duration_since(t) >= LIMIT)
        {
            return Err("pending image was never serviced".into());
        }
        Ok(())
    }
}

#[derive(Debug, PartialEq, Eq)]
enum Next {
    Control,
    Video(usize),
    Wait(Instant),
}

fn schedule(pace: &[Pace; 2], now: Instant, control: Instant) -> Next {
    if now >= control {
        return Next::Control;
    }
    let mut wake = control;
    let mut best = None;
    for (i, output) in pace.iter().enumerate() {
        let Some(since) = output.waiting else {
            continue;
        };
        if output.due > now {
            wake = wake.min(output.due);
            continue;
        }
        // An output waiting since before the other's last turn must go
        // next. This also bounds the delay of repeats on a quiet screen.
        let priority = (since.min(output.due), output.last, i);
        best = Some(best.map_or(priority, |old| priority.min(old)));
    }
    best.map_or(Next::Wait(wake), |(_, _, i)| Next::Video(i))
}

#[derive(Default)]
struct Power {
    mode: bool,
    asleep: bool,
    active: bool,
    previously_active: bool,
    reopening: bool,
}

impl Power {
    fn transition(&mut self, event: DeviceEvent) -> Result<Option<bool>, String> {
        match event {
            DeviceEvent::Mode(mode) => {
                revdi::validate_trial_mode(mode)?;
                self.mode = true;
            }
            DeviceEvent::Dpms(value) => self.asleep = value != 0,
            _ => return Ok(None),
        }
        let wanted = self.mode && !self.asleep;
        if self.reopening || self.active == wanted {
            return Ok(None);
        }
        self.previously_active |= self.active;
        self.active = wanted;
        Ok(Some(wanted))
    }

    // Consume all DPMS changes queued during sleep before training the
    // replacement USB stream. EVDI may have kept the same mode throughout.
    fn reopen_if_awake(&mut self) -> bool {
        if !self.reopening || self.asleep || !self.mode {
            return false;
        }
        self.reopening = false;
        self.active = true;
        true
    }
}

// Ella's presence bit is unreliable even with two connected monitors.
// A notice starts a bounded EDID check. Only one request may be outstanding
// and neither an empty poll nor a reply for the other screen is a disconnect.
#[derive(Default)]
struct Topology {
    due: [Option<Instant>; 2],
    misses: [u8; 2],
    pending: Option<(usize, Instant)>,
    last: usize,
    confirmed: [bool; 2],
    wake_until: [Option<Instant>; 2],
}

#[derive(Debug, PartialEq, Eq)]
enum Change {
    Keep,
    Remove,
    Restore,
}

impl Change {
    // The service may legitimately lose a downstream cable. It must
    // still blank and stop both outputs, and a failed blank or teardown
    // remains an error. Timed trials require both displays throughout.
    fn ends_service(&self, limit: Duration) -> bool {
        *self == Self::Remove && limit.is_zero()
    }
}

impl Topology {
    fn woke(&mut self, i: usize, now: Instant) {
        // A sleeping sink can take longer to answer a fresh EDID query
        // than it takes to accept video. Forget any pre-sleep misses.
        self.wake_until[i] = Some(now + Duration::from_secs(4));
        self.misses[i] = 0;
        self.confirmed[i] = false;
        self.due[i] = Some(now + Duration::from_millis(200));
    }

    fn notice(&mut self, now: Instant) {
        // Only confirmation during this investigation distinguishes a
        // silent connector from a dock that no longer answers either probe.
        if self.pending.is_none() && self.misses.iter().all(|&n| n == 0) {
            self.confirmed = [false; 2];
        }
        for due in &mut self.due {
            let when = now + Duration::from_millis(200);
            *due = Some(due.map_or(when, |old| when.min(old)));
        }
    }

    fn next(&mut self, now: Instant, asleep: [bool; 2]) -> Option<usize> {
        if self.pending.is_some() {
            return None;
        }
        for i in [1 - self.last, self.last] {
            if !asleep[i] && self.due[i].is_some_and(|t| now >= t) {
                self.due[i] = None;
                self.last = i;
                self.pending = Some((i, now + Duration::from_millis(250)));
                return Some(i);
            }
        }
        None
    }

    fn result(
        &mut self,
        now: Instant,
        expected: &[u8],
        actual: Option<&[u8]>,
        online: bool,
        asleep: bool,
    ) -> Result<Change, String> {
        let (i, _) = self.pending.take().ok_or("unexpected monitor reply")?;
        if asleep {
            self.misses[i] = 0;
            self.due[i] = Some(now);
            return Ok(Change::Keep);
        }
        if let Some(edid) = actual {
            if edid != expected {
                return Err(format!(
                    "head {i}: physical monitor changed, restoring the official driver"
                ));
            }
            self.misses[i] = 0;
            self.confirmed[i] = true;
            self.wake_until[i] = None;
            return Ok(if online {
                Change::Keep
            } else {
                Change::Restore
            });
        }
        if self.wake_until[i].is_some_and(|until| now < until) {
            self.due[i] = Some(now + Duration::from_millis(400));
            return Ok(Change::Keep);
        }
        self.misses[i] = self.misses[i].saturating_add(1);
        if online && self.misses[i] < 3 {
            self.due[i] = Some(now + Duration::from_millis(200));
            return Ok(Change::Keep);
        }
        if online && !self.confirmed[i] && !self.confirmed[1 - i] {
            return Err("cannot verify either monitor after a downstream change".into());
        }
        self.due[i] = Some(now + Duration::from_secs(2));
        Ok(if online { Change::Remove } else { Change::Keep })
    }
}

struct Output {
    head: u8,
    daily: bool,
    card: CaptureWorker,
    power: Power,
    image: DirectImage,
    cursor: CursorPlane,
    cursor_events: u64,
}

impl Output {
    fn report(&self, observer: &mut impl DualObserver) {
        let (captures, superseded, diagnostics) = self.card.totals();
        observer.head_totals(self.head, captures, superseded, diagnostics);
    }

    fn controls(
        &mut self,
        session: &mut ControlSession,
        pace: &mut Pace,
        running: bool,
        cycle: &LockCycle,
        topology: &mut Topology,
        observer: &mut impl DualObserver,
    ) -> Result<(), String> {
        self.card.check()?;
        for event in self.card.events() {
            match event {
                DeviceEvent::Ddcci(request) => {
                    self.card.ddcci(request, |address, flags, bytes| {
                        session.try_ddcci(self.head, address, flags, bytes)
                    })?;
                }
                DeviceEvent::CursorSet(image) => {
                    self.cursor.set_image(image)?;
                    self.cursor_events += 1;
                }
                DeviceEvent::CursorMove(position) => {
                    self.cursor.move_to(position.x, position.y);
                    self.cursor_events += 1;
                }
                event => match self.power.transition(event)? {
                    Some(_) if !self.daily && *cycle != LockCycle::Desktop => {
                        return Err("display power changed during the screen lock check".into());
                    }
                    Some(true) => {
                        if !session.activate_mode(self.head, 1920, 1080, 60)? {
                            return Err("Ella deferred a per-output mode".into());
                        }
                        let now = Instant::now();
                        *pace = Pace::activate(now, running, self.power.previously_active);
                        if pace.waking {
                            topology.woke(usize::from(self.head), now);
                        }
                        observer.output_event(self.head, "enabled")?;
                    }
                    Some(false) => {
                        session.deactivate_mode(self.head, 1920, 1080)?;
                        self.image = DirectImage::new(session.profile());
                        *pace = Pace::new(Instant::now());
                        observer.output_event(self.head, "blanked")?;
                    }
                    None => {}
                },
            }
        }
        if self.power.reopen_if_awake() {
            if !session.activate_mode(self.head, 1920, 1080, 60)? {
                return Err("Ella deferred the resumed mode".into());
            }
            *pace = Pace::activate(Instant::now(), true, false);
            observer.output_event(self.head, "resume-enabled")?;
        }
        Ok(())
    }
}

/// Each encoder must own its own registered pool for the whole trial.
pub fn run_dual<E: StripEncoder>(
    config: &Config,
    encoders: &mut [E; 2],
    pools: [Arc<CapturePool>; 2],
    glyph_mask: Option<&[u8]>,
    lock_pointer: Option<crate::surface::CursorBitmap>,
    observer: &mut impl DualObserver,
) -> Result<(), String>
where
    E::Error: core::fmt::Display,
{
    run_dual_inner(
        config,
        encoders,
        pools,
        None,
        glyph_mask,
        lock_pointer,
        observer,
    )
}

struct SharedSources {
    copiers: [Box<dyn SharedCaptureCopy>; 2],
    daily: bool,
}

/// Both heads must use GPU snapshots of leased framebuffers. This trial
/// ends on a session or monitor change and never switches to CPU grabs.
pub fn run_dual_shared<E: StripEncoder>(
    config: &Config,
    encoders: &mut [E; 2],
    pools: [Arc<CapturePool>; 2],
    copiers: [Box<dyn SharedCaptureCopy>; 2],
    observer: &mut impl DualObserver,
) -> Result<(), String>
where
    E::Error: core::fmt::Display,
{
    let sources = SharedSources {
        copiers,
        daily: false,
    };
    run_dual_inner(config, encoders, pools, Some(sources), None, None, observer)
}

/// Run a supervised working session. A zero duration means no runtime
/// limit. A positive duration permits up to eight hours for a timed check.
/// The caller verifies the session and inherited devices before entry.
/// KDE locks keep the connection and cover both outputs. Suspend and
/// session changes close the worker before a new session acquires the dock.
pub fn run_dual_daily<E: StripEncoder>(
    config: &Config,
    encoders: &mut [E; 2],
    pools: [Arc<CapturePool>; 2],
    copiers: [Box<dyn SharedCaptureCopy>; 2],
    lock_pointer: Option<crate::surface::CursorBitmap>,
    observer: &mut impl DualObserver,
) -> Result<(), String>
where
    E::Error: core::fmt::Display,
{
    let sources = SharedSources {
        copiers,
        daily: true,
    };
    run_dual_inner(
        config,
        encoders,
        pools,
        Some(sources),
        None,
        lock_pointer,
        observer,
    )
}

fn prepare_sources(
    config: &Config,
    pools: &[Arc<CapturePool>; 2],
    sources: Option<&SharedSources>,
    repeat_lock: bool,
) -> Result<(), String> {
    if config.head != 0
        || config.card < 0
        || config.source != Source::Desktop
        || config.cursor != CursorMode::Client
        || !(1..=60).contains(&config.fps)
        || (config.duration.is_zero() && !sources.is_some_and(|s| s.daily))
        || pools[0].id() == pools[1].id()
        || pools
            .iter()
            .any(|pool| (pool.width(), pool.height(), pool.stride()) != (1920, 1080, 1920 * 4))
    {
        return Err(
            "dual trial requires separate 1920x1080 desktop pools and client cursors".into(),
        );
    }
    match (config.capture, sources) {
        (CaptureMode::Direct, None) => {
            let limit = if repeat_lock { 1200 } else { 900 };
            if config.duration > Duration::from_secs(limit) {
                return Err(format!("dual trial duration exceeds {limit} seconds"));
            }
            Ok(())
        }
        (CaptureMode::Shared, Some(sources)) => {
            if repeat_lock || config.comparison != ComparisonMode::Gpu {
                return Err(
                    "dual shared capture requires GPU comparison without lock cycles".into(),
                );
            }
            if sources.daily {
                if !config.duration.is_zero()
                    && !(Duration::from_secs(1)..=Duration::from_secs(8 * 60 * 60))
                        .contains(&config.duration)
                {
                    return Err("daily capture requires 0 or 1 to 28800 seconds".into());
                }
            } else if config.duration > Duration::from_secs(120) {
                return Err("dual shared capture trials permit at most 120 seconds".into());
            }
            for (i, copier) in sources.copiers.iter().enumerate() {
                CaptureWorker::prepare_shared(&pools[i], copier.as_ref())
                    .map_err(|e| format!("head {i}: {e}"))?;
            }
            Ok(())
        }
        _ => Err("dual capture mode does not match the supplied GPU copiers".into()),
    }
}

fn run_dual_inner<E: StripEncoder>(
    config: &Config,
    encoders: &mut [E; 2],
    pools: [Arc<CapturePool>; 2],
    sources: Option<SharedSources>,
    glyph_mask: Option<&[u8]>,
    lock_pointer: Option<crate::surface::CursorBitmap>,
    observer: &mut impl DualObserver,
) -> Result<(), String>
where
    E::Error: core::fmt::Display,
{
    let repeat_lock = observer.repeat_lock();
    prepare_sources(config, &pools, sources.as_ref(), repeat_lock)?;
    let shared = sources.is_some();
    let daily = sources.as_ref().is_some_and(|s| s.daily);
    let mut initial = LockCycle::initial(daily && observer.initially_locked());
    let mut copiers = sources.map(|s| s.copiers.map(Some));
    let glyph = glyph_mask.map(lock_picture).transpose()?;
    // Both monitors and all lock cycles share the same immutable arrow.
    // EVDI supplies the top-left, so keep the full canvas at that position.
    let arrow = Arc::new(lock_pointer.unwrap_or_else(CursorPlane::fallback_arrow));
    let (tx, rx) = mpsc::sync_channel(1);
    let mut session_end = observer.arm_session(tx.clone())?;
    while let Some(event) = observer.session_event()? {
        initial.before_activation(event, &mut session_end, daily)?;
    }
    let initially_locked = initial == LockCycle::Locked;
    observer.phase("engaging")?;
    let mut session = ControlSession::engage_ella_at(&config.dock)?;
    session.interleave_ella_outputs(session_end)?;
    if initial.waiting() {
        session.cover_daily(true)?;
    }
    observer.phase("reading_edid")?;
    let first = session.fetch_edid(0).map_err(|e| format!("head 0: {e}"))?;
    let second = session.fetch_edid(1).map_err(|e| format!("head 1: {e}"))?;
    let cards = observer.pair([&first, &second])?;
    if cards[0] == cards[1] || !cards.contains(&config.card) {
        return Err("expected two distinct selected EVDI cards".into());
    }
    let edids = [first, second];
    let profile = session.profile();
    let mut start = |i: usize, observer: &dyn DualObserver| -> Result<Output, String> {
        let head = i as u8;
        let card = cards[i];
        observer.check_card(card)?;
        let worker = match &mut copiers {
            Some(pair) => CaptureWorker::start_shared(
                card,
                config.cursor,
                edids[i].clone(),
                pools[i].clone(),
                pair[i].take().ok_or("shared capture cannot reconnect")?,
                Some(tx.clone()),
            ),
            None => {
                pools[i].reset_connection()?;
                CaptureWorker::start_direct(
                    card,
                    config.cursor,
                    edids[i].clone(),
                    pools[i].clone(),
                    Some(tx.clone()),
                )
            }
        }
        .map_err(|e| format!("head {head}, card {card}: {e}"))?;
        let mut cursor = CursorPlane::default();
        if initially_locked {
            cursor.set_locked(true, &arrow);
        }
        Ok(Output {
            head,
            daily,
            card: worker,
            power: Power::default(),
            image: DirectImage::new(profile),
            cursor,
            cursor_events: 0,
        })
    };
    let mut outputs = [Some(start(0, observer)?), Some(start(1, observer)?)];
    let mut topology = Topology::default();
    let mut reconnecting = [None; 2];
    let mut connection = Some(session);
    let work = (|| -> Result<(), String> {
        observer.phase("waiting_for_mode")?;
        let interval = Duration::from_secs_f64(1.0 / f64::from(config.fps));
        let keepalive = Duration::from_millis(profile.status_period_ms().max(1) as u64);
        let startup = Instant::now();
        let mut next_control = startup + keepalive;
        let mut pace = std::array::from_fn(|_| Pace::new(startup));
        let mut ready = None;
        let mut verify_reconnection = false;
        let mut cycle = initial;
        let mut lock_trial = if repeat_lock {
            LockTrial::First
        } else {
            LockTrial::Standard
        };
        let mut hidden = cycle.waiting();
        while !observer.stopping() {
            if let Some(event) = observer.session_event()? {
                match event {
                    SessionEvent::Stop => break,
                    _ if shared && !daily => {
                        return Err("session changed during dual shared capture".into())
                    }
                    SessionEvent::Suspend if daily => {
                        return Err("daily suspend requires a fresh worker and USB handle".into());
                    }
                    SessionEvent::Suspend => {
                        if ready.is_none() || outputs.iter().any(Option::is_none) {
                            return Err("suspend requires two connected screens".into());
                        }
                        let session = connection.as_mut().ok_or("duplicate laptop suspend")?;
                        observer.phase("suspending")?;
                        if !hidden && outputs.iter().flatten().all(|o| o.power.active) {
                            session.cover_desktop(true)?;
                        }
                        session.blank_dual()?;
                        // Keep both EVDI connections. No USB handle, transfer or
                        // previous dock session may cross a laptop suspend.
                        drop(connection.take());
                        cycle = LockCycle::Suspended(Instant::now() + RESUME_SIGNAL_TIMEOUT);
                        observer.phase("suspend_ready")?;
                    }
                    SessionEvent::Locking { guard } => {
                        if !daily && ready.is_none() {
                            return Err("lock before dual readiness".into());
                        }
                        let session = connection.as_mut().ok_or("lock while dock parked")?;
                        if daily {
                            session.cover_daily(true)?;
                        } else {
                            session.cover_desktop(true)?;
                        }
                        hidden = true;
                        lock_trial.begin(&mut cycle, Instant::now())?;
                        pace = std::array::from_fn(|_| Pace::new(Instant::now()));
                        observer.phase("lock_hidden")?;
                        if glyph.is_some() {
                            // The desktop guard is permanently closed. This guard
                            // expires on KDE confirmation or any session change.
                            session.resume_video(guard);
                        }
                    }
                    SessionEvent::Refresh {
                        locked,
                        resumed,
                        guard,
                    } => {
                        if resumed {
                            if !locked || connection.is_some() {
                                return Err("unexpected laptop resume".into());
                            }
                            cycle.resume(Instant::now())?;
                            observer.phase("resuming")?;
                            if guard.get().is_some() {
                                return Err(
                                    "session changed while checking the resumed dock".into()
                                );
                            }
                            let mut fresh = ControlSession::engage_ella_at(&config.dock)?;
                            fresh.interleave_ella_outputs(guard.clone())?;
                            for (i, expected) in edids.iter().enumerate() {
                                let returned = fresh
                                    .fetch_edid(i as u8)
                                    .map_err(|e| format!("head {i} after resume: {e}"))?;
                                if returned != *expected {
                                    return Err(format!("head {i}: monitor changed during sleep"));
                                }
                                observer.output_event(i as u8, "resume-verified")?;
                            }
                            connection = Some(fresh);
                            topology = Topology::default();
                            reconnecting = [None; 2];
                            verify_reconnection = false;
                            next_control = Instant::now() + keepalive;
                            // Cold activation starts blank and releases each head
                            // after its black carrier and fresh lock pictures.
                            hidden = false;
                        } else {
                            // A visible glyph has already replaced every desktop slot.
                            // Otherwise the initial blank stays in place through repaint.
                            lock_trial.refresh(&mut cycle, Instant::now(), locked)?;
                        }
                        let session = connection.as_mut().ok_or("refresh while dock parked")?;
                        for (i, output) in outputs.iter_mut().enumerate() {
                            let output =
                                output.as_mut().ok_or("monitor lost during screen lock")?;
                            // A shared acquisition can still hold pre-lock damage
                            // in the driver even after the userspace queue drains.
                            if daily && locked {
                                output.card.require_new_lock_image();
                            } else {
                                output.card.require_new_image();
                            }
                            output.image = DirectImage::new(profile);
                            output.cursor.set_locked(locked, &arrow);
                            output.cursor_events = 0;
                            if !output.power.active && daily {
                                pace[i] = Pace::new(Instant::now());
                            } else if resumed {
                                output.power.active = false;
                                output.power.reopening = true;
                                pace[i] = Pace::new(Instant::now());
                            } else {
                                pace[i] = Pace::activate(Instant::now(), true, false);
                            }
                        }
                        session.resume_video(guard);
                        observer.phase(if locked {
                            "lock_refresh"
                        } else {
                            "unlock_refresh"
                        })?;
                    }
                }
                continue;
            }
            let Some(session) = connection.as_mut() else {
                cycle.check(Instant::now(), [0, 0])?;
                let _ = rx.recv_timeout(Duration::from_millis(50));
                continue;
            };
            if let Some(started) = ready {
                let now = Instant::now();
                if lock_trial.finished(
                    now,
                    duration_expired(now.duration_since(started), config.duration),
                )? {
                    break;
                }
            }
            if ready.is_none() && startup.elapsed() > Duration::from_secs(25) {
                return Err(
                    "both screens did not fill their three buffers before the startup deadline"
                        .into(),
                );
            }
            for (i, (output, clock)) in outputs.iter_mut().zip(&mut pace).enumerate() {
                let Some(output) = output else { continue };
                output
                    .controls(
                        session,
                        clock,
                        ready.is_some(),
                        &cycle,
                        &mut topology,
                        observer,
                    )
                    .map_err(|e| format!("head {}: {e}", output.head))?;
                if let Some(due) = reconnecting[i] {
                    if clock.delivered >= 3 {
                        reconnecting[i] = None;
                        observer.output_event(output.head, "repainted")?;
                        verify_reconnection = true;
                    } else if output.power.asleep {
                        reconnecting[i] = Some(Instant::now() + Duration::from_secs(5));
                    } else if Instant::now() >= due {
                        return Err(format!("head {i}: no new image after reconnect"));
                    }
                }
                output.report(observer);
                if cycle.waiting() {
                    // Ignore capture and cursor activity until the locker confirms.
                    clock.update(
                        Instant::now(),
                        None,
                        glyph.is_some() && hidden && clock.delivered < 3,
                    );
                } else if output.power.active {
                    let repaint = output.image.frame.is_some()
                        && (output.cursor.is_changed() || session.owes_repaint(output.head));
                    clock.update(Instant::now(), output.card.pending_at(), repaint);
                    if ready.is_some() {
                        clock
                            .check_progress(Instant::now(), session.owes_repaint(output.head))
                            .map_err(|e| format!("head {}: {e}", output.head))?;
                    }
                }
            }
            session.drain_pending_replies()?;
            let delivered = pace.each_ref().map(|p| p.delivered);
            let asleep = std::array::from_fn(|i| {
                daily && outputs[i].as_ref().is_some_and(|o| o.power.asleep)
            });
            if let Some(locked) = cycle.check_outputs(Instant::now(), delivered, asleep)? {
                if !session.video_interrupted()
                    && (!hidden
                        || if daily {
                            session.cover_daily(false)?
                        } else {
                            session.cover_desktop(false)?
                        })
                {
                    hidden = false;
                    cycle = if locked {
                        LockCycle::Locked
                    } else {
                        LockCycle::Desktop
                    };
                    observer.phase(if locked {
                        "lock_displayed"
                    } else {
                        "unlock_displayed"
                    })?;
                    if !locked {
                        lock_trial.desktop_displayed(Instant::now());
                    }
                }
                continue;
            }
            if cycle.waiting() && hidden && glyph.is_some() && delivered == [3, 3] {
                if session.owes_repaint(0) || session.owes_repaint(1) {
                    return Err("incomplete lock glyph repaint".into());
                }
                if session.cover_desktop(false)? {
                    hidden = false;
                    observer.phase("lock_glyph")?;
                }
            }
            if ready.is_none() && pace.iter().all(|clock| clock.delivered >= 3) {
                observer.phase("running")?;
                ready = Some(Instant::now());
            }
            if verify_reconnection
                && reconnecting.iter().all(Option::is_none)
                && outputs
                    .iter()
                    .all(|o| o.as_ref().is_some_and(|output| output.power.active))
                && pace.iter().all(|clock| clock.delivered >= 3)
            {
                observer.phase("reconnected")?;
                verify_reconnection = false;
            }
            observer.progress(ready.is_some())?;
            let now = Instant::now();
            if ready.is_some() {
                if session.downstream_changed() {
                    topology.notice(now);
                    observer.phase("downstream_changed")?;
                }
                let asleep =
                    std::array::from_fn(|i| outputs[i].as_ref().is_some_and(|o| o.power.asleep));
                if let Some((i, deadline)) = topology.pending {
                    let reply = session.monitor_identity(now >= deadline);
                    if reply.is_some() || now >= deadline {
                        observer.output_event(
                            i as u8,
                            match reply.as_deref() {
                                Some(actual) if actual == edids[i] => "identity-confirmed",
                                Some(_) => "identity-changed",
                                None => "identity-timeout",
                            },
                        )?;
                        match topology.result(
                            now,
                            &edids[i],
                            reply.as_deref(),
                            outputs[i].is_some(),
                            asleep[i],
                        )? {
                            Change::Keep => {}
                            change if change.ends_service(config.duration) => {
                                observer.output_event(i as u8, "disconnected")?;
                                break;
                            }
                            _ if shared => {
                                return Err(format!(
                                    "head {i} disconnected during dual shared capture"
                                ));
                            }
                            Change::Remove => {
                                if cycle != LockCycle::Desktop {
                                    return Err(
                                        "monitor removed during the screen lock check".into()
                                    );
                                }
                                let mut output =
                                    outputs[i].take().ok_or("missing capture owner")?;
                                if output.power.active {
                                    session.deactivate_mode(i as u8, 1920, 1080)?;
                                }
                                output.card.stop()?;
                                output.report(observer);
                                pace[i] = Pace::new(now);
                                reconnecting[i] = None;
                                observer.output_event(i as u8, "removed")?;
                                if outputs.iter().all(Option::is_none) {
                                    return Err("both downstream monitors are absent".into());
                                }
                                continue;
                            }
                            Change::Restore => {
                                outputs[i] = Some(start(i, observer)?);
                                observer.output_event(i as u8, "reconnected")?;
                                if outputs.iter().all(Option::is_some) {
                                    observer.phase("reconnecting")?;
                                }
                                reconnecting[i] = Some(Instant::now() + Duration::from_secs(5));
                                continue;
                            }
                        }
                    }
                }
                if now < next_control {
                    if let Some(i) = topology.next(now, asleep) {
                        session.request_monitor_identity(i as u8)?;
                        continue;
                    }
                }
            }
            match schedule(&pace, now, next_control) {
                Next::Control => {
                    session.keepalive_poll()?;
                    next_control = Instant::now() + keepalive;
                }
                Next::Video(i) => {
                    if session.video_interrupted() {
                        continue;
                    }
                    if observer.stopping() {
                        break;
                    }
                    if cycle.waiting() {
                        let rgb = glyph.as_deref().ok_or("unexpected video while locking")?;
                        let stats = if pace[i].delivered == 0 {
                            session.present_rgb_with_encoder(
                                i as u8,
                                1920,
                                1088,
                                rgb,
                                &mut encoders[i],
                            )?
                        } else {
                            session.present_unchanged_rgb_with_encoder(
                                i as u8,
                                1920,
                                1088,
                                rgb,
                                &mut encoders[i],
                            )?
                        };
                        pace[i].served(now, interval, stats.presentations);
                        if stats.presentations == 1 {
                            observer.output_event(i as u8, "lock-glyph")?;
                        }
                        continue;
                    }
                    let output = outputs[i]
                        .as_mut()
                        .ok_or("scheduled a disconnected output")?;
                    if output.card.has_pending_modeset() {
                        continue;
                    }
                    let sent = output
                        .image
                        .present(
                            output.head,
                            &output.card,
                            &mut output.cursor,
                            config.comparison,
                            &mut encoders[i],
                            session,
                        )
                        .map_err(|e| format!("head {}: {e}", output.head))?;
                    let presentations = sent.as_ref().map_or(0, |(_, s)| s.presentations);
                    if matches!(cycle, LockCycle::Repainting { .. })
                        && pace[i].delivered == 0
                        && presentations > 0
                        && !sent
                            .as_ref()
                            .is_some_and(|(c, s)| c.captured && s.changed_strips == 30 * 68)
                    {
                        return Err(format!(
                            "head {i}: incomplete first image after lock transition"
                        ));
                    }
                    let wake = pace[i].wake_presentation(
                        sent.as_ref().is_some_and(|(capture, _)| capture.captured),
                        presentations,
                    )?;
                    pace[i].served(now, interval, presentations);
                    if let Some((mut capture, stats)) = sent {
                        capture.cursor_events = std::mem::take(&mut output.cursor_events);
                        observer.head_frame(output.head, capture, stats)?;
                        if let Some(event) = wake {
                            observer.output_event(output.head, event)?;
                        }
                    }
                }
                Next::Wait(deadline) => {
                    let wait = deadline
                        .saturating_duration_since(now)
                        .min(Duration::from_millis(50));
                    if matches!(
                        rx.recv_timeout(wait),
                        Err(mpsc::RecvTimeoutError::Disconnected)
                    ) {
                        return Err("capture workers stopped".into());
                    }
                }
            }
        }
        Ok(())
    })();
    // Blank both outputs before joining either capture owner. A stalled
    // owner must not keep the neighbouring screen displaying old content.
    let blank = match connection.as_mut() {
        Some(session) => session
            .blank_dual()
            .and_then(|active| observer.outputs_blanked(active)),
        None => Err("trial ended with the dock parked".into()),
    };
    // Take the final health sample while /proc still has both owners.
    let mut cleanup = work.and(blank).and(observer.phase("stopping"));
    // An owner blocked in a GPU wait or lease release may need the
    // external watchdog. Stop its neighbour before waiting for either.
    for output in outputs.iter().flatten() {
        output.card.request_stop();
    }
    for output in outputs.iter_mut().flatten() {
        cleanup = cleanup.and(output.card.stop());
        output.report(observer);
    }
    cleanup
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::kvino::{DockProfile, Family};
    use crate::scanout::{HeadScanout, Plan};

    fn ella() -> DockProfile {
        DockProfile::for_family(Family::Ella).unwrap().steady()
    }

    #[test]
    fn shared_preflight_rejects_crossed_busy_or_missing_sources_before_opening_the_dock() {
        use crate::capture_pool::WriteLease;
        use crate::shared_capture::{SharedCopyStats, SharedFramebuffer};
        use crate::trial_capture::test_pool;

        struct Copier(u64);
        impl SharedCaptureCopy for Copier {
            fn pool_id(&self) -> u64 {
                self.0
            }

            fn copy_frame(
                &mut self,
                _: SharedFramebuffer<'_>,
                _: &mut WriteLease,
            ) -> Result<SharedCopyStats, String> {
                panic!("preflight cannot copy a frame")
            }
        }
        let mut config = Config {
            dock: String::new(),
            head: 0,
            card: 1,
            source: Source::Desktop,
            cursor: CursorMode::Client,
            capture: CaptureMode::Shared,
            comparison: ComparisonMode::Gpu,
            duration: Duration::from_secs(30),
            fps: 60,
        };
        let pools = [test_pool(1920, 1080), test_pool(1920, 1080)];
        let mut pair = SharedSources {
            copiers: pools
                .each_ref()
                .map(|p| Box::new(Copier(p.id())) as Box<dyn SharedCaptureCopy>),
            daily: false,
        };
        prepare_sources(&config, &pools, Some(&pair), false).unwrap();
        assert!(prepare_sources(&config, &pools, None, false).is_err());
        assert!(prepare_sources(&config, &pools, Some(&pair), true).is_err());
        pair.copiers.swap(0, 1);
        assert!(prepare_sources(&config, &pools, Some(&pair), false).is_err());
        pair.copiers.swap(0, 1);
        let busy = pools[1].acquire().unwrap();
        assert!(prepare_sources(&config, &pools, Some(&pair), false).is_err());
        drop(busy);
        config.duration = Duration::from_secs(121);
        assert!(prepare_sources(&config, &pools, Some(&pair), false).is_err());
        config.duration = Duration::ZERO;
        assert!(prepare_sources(&config, &pools, Some(&pair), false).is_err());
        pair.daily = true;
        for seconds in [0, 1, 120, 121, 1201, 28_800] {
            config.duration = Duration::from_secs(seconds);
            prepare_sources(&config, &pools, Some(&pair), false).unwrap();
        }
        for duration in [
            Duration::from_millis(999),
            Duration::from_secs(28_800) + Duration::from_nanos(1),
        ] {
            config.duration = duration;
            assert!(prepare_sources(&config, &pools, Some(&pair), false).is_err());
        }
        config.duration = Duration::from_secs(120);
        assert!(prepare_sources(&config, &pools, Some(&pair), true).is_err());
        config.comparison = ComparisonMode::Cpu;
        assert!(prepare_sources(&config, &pools, Some(&pair), false).is_err());
        pair.daily = false;
        assert!(prepare_sources(&config, &pools, Some(&pair), false).is_err());
        config.capture = CaptureMode::Direct;
        assert!(prepare_sources(&config, &pools, Some(&pair), false).is_err());
        config.duration = Duration::ZERO;
        assert!(prepare_sources(&config, &pools, None, false).is_err());
        assert!(prepare_sources(&config, &pools, None, true).is_err());
        config.duration = Duration::from_secs(1201);
        assert!(prepare_sources(&config, &pools, None, true).is_err());
        config.duration = Duration::from_secs(1200);
        assert!(prepare_sources(&config, &pools, None, false).is_err());
        prepare_sources(&config, &pools, None, true).unwrap();
        config.duration = Duration::from_secs(900);
        prepare_sources(&config, &pools, None, false).unwrap();
        let duplicate = [pools[0].clone(), pools[0].clone()];
        assert!(prepare_sources(&config, &duplicate, None, false).is_err());
        let wrong_size = [pools[0].clone(), test_pool(16, 9)];
        assert!(prepare_sources(&config, &wrong_size, None, false).is_err());
    }

    #[test]
    fn open_ended_daily_run_keeps_cadence_and_stall_checks_beyond_eight_hours() {
        let start = Instant::now();
        let eight_hours = Duration::from_secs(8 * 3600);
        let interval = Duration::from_nanos(16_666_667);
        let mut clock = Pace::new(start);
        let mut stalled = Pace::new(start);
        stalled.update(start, Some(start), false);
        for elapsed in [eight_hours, Duration::from_secs(900 * 86_400)] {
            let now = start + elapsed;
            assert!(duration_expired(elapsed, eight_hours));
            assert!(!duration_expired(elapsed, Duration::ZERO));
            assert!(stalled.check_progress(now, false).is_err());
            clock.delivered = u32::MAX;
            clock.served(now, interval, 1);
            assert_eq!(clock.delivered, u32::MAX);
            assert!(clock.due > now && clock.due <= now + interval);
            clock.check_progress(now, false).unwrap();
        }
        assert!(!duration_expired(Duration::MAX, Duration::ZERO));
        assert!(!Change::Keep.ends_service(Duration::ZERO));
        assert!(!Change::Restore.ends_service(Duration::ZERO));
        assert!(!Change::Remove.ends_service(eight_hours));
        assert!(Change::Remove.ends_service(Duration::ZERO));
    }

    #[test]
    fn resume_requires_a_parked_dock_then_both_fresh_rings_before_unlock() {
        let now = Instant::now();
        let mut cycle = LockCycle::default();
        assert!(cycle.resume(now).is_err());
        cycle = LockCycle::Suspended(now + RESUME_SIGNAL_TIMEOUT);
        assert!(cycle.repaint(now, false).is_err());
        assert!(cycle.repaint(now, true).is_err());
        assert!(cycle.check(now + RESUME_SIGNAL_TIMEOUT, [3, 3]).is_err());
        assert!(cycle.resume(now + RESUME_SIGNAL_TIMEOUT).is_err());
        let now = now + Duration::from_secs(11);
        cycle.resume(now).unwrap();
        assert!(cycle.resume(now).is_err());
        assert_eq!(cycle.check(now, [3, 2]), Ok(None));
        assert_eq!(cycle.check(now, [3, 3]), Ok(Some(true)));
        assert!(cycle.check(now + Duration::from_secs(10), [0, 0]).is_err());
    }

    #[test]
    fn reconnect_on_resume_honours_the_last_power_event_even_without_a_modeset() {
        let mut power = Power {
            mode: true,
            reopening: true,
            ..Power::default()
        };
        assert_eq!(power.transition(DeviceEvent::Dpms(3)), Ok(None));
        assert!(!power.reopen_if_awake());
        assert_eq!(power.transition(DeviceEvent::Dpms(0)), Ok(None));
        assert!(power.reopen_if_awake());
        assert!(!power.reopen_if_awake());
        assert!(power.active);
        assert_eq!(power.transition(DeviceEvent::Dpms(3)), Ok(Some(false)));
        let mut unchanged = Power {
            mode: true,
            reopening: true,
            ..Power::default()
        };
        assert!(unchanged.reopen_if_awake());
    }

    #[test]
    fn lock_picture_is_centred_on_black_without_a_desktop_or_cursor() {
        let mut mask = vec![0; 256 * 256];
        assert!(lock_picture(&mask).is_err());
        mask[128 * 256 + 128] = 255;
        assert!(lock_picture(&mask[1..]).is_err());
        let rgb = lock_picture(&mask).unwrap();
        assert_eq!(rgb.len(), 1920 * 1088 * 3);
        let centre = (540 * 1920 + 960) * 3;
        assert_eq!(&rgb[centre..centre + 3], &[216, 80, 59]);
        assert_eq!(rgb.iter().filter(|&&v| v != 0).count(), 3);
    }

    #[test]
    fn each_glyph_copy_replaces_one_slot_and_never_counts_as_a_lock_frame() {
        let mut mask = vec![0; 256 * 256];
        mask[0] = 255;
        let rgb = lock_picture(&mask).unwrap();
        let mut head = HeadScanout::new(ella());
        let now = Instant::now();
        let mut cycle = LockCycle::default();
        cycle.begin(now).unwrap();
        let first = head.plan(1920, 1088, &rgb);
        assert_eq!(first, Plan::Keyframe);
        assert_eq!(head.content_changes().0, 30 * 68);
        head.presented_slot(&first);
        for _ in 1..3 {
            assert!(head.owes_retransmission());
            let copy = head.plan_unchanged(1920, 1088, &rgb);
            head.presented_slot(&copy);
        }
        assert!(!head.owes_retransmission());
        assert_eq!(cycle.check(now, [3, 3]), Ok(None));
        cycle.repaint(now, true).unwrap();
        assert_eq!(cycle.check(now, [0, 0]), Ok(None));
        head.owe_keyframe();
        assert_eq!(head.plan(1920, 1088, &rgb), Plan::Keyframe);
    }

    #[test]
    fn daily_start_tracks_kde_during_gpu_initialisation_and_rejects_session_changes() {
        let mut cycle = LockCycle::Locked;
        let mut guard = Arc::new(OnceLock::from(Instant::now()));
        let fresh = Arc::new(OnceLock::new());
        let unlock = || SessionEvent::Refresh {
            locked: false,
            resumed: false,
            guard: fresh.clone(),
        };
        assert!(cycle
            .before_activation(unlock(), &mut guard, false)
            .is_err());
        cycle.before_activation(unlock(), &mut guard, true).unwrap();
        assert!(Arc::ptr_eq(&guard, &fresh));
        assert_eq!(cycle, LockCycle::Desktop);
        assert!(cycle.before_activation(unlock(), &mut guard, true).is_err());
        guard.set(Instant::now()).unwrap();
        cycle
            .before_activation(
                SessionEvent::Locking {
                    guard: Arc::default(),
                },
                &mut guard,
                true,
            )
            .unwrap();
        assert!(cycle.waiting() && guard.get().is_some());
        let lock = |resumed| SessionEvent::Refresh {
            locked: true,
            resumed,
            guard: Arc::default(),
        };
        for event in [SessionEvent::Stop, SessionEvent::Suspend, lock(true)] {
            assert!(cycle.before_activation(event, &mut guard, true).is_err());
            assert!(guard.get().is_some());
        }
        cycle
            .before_activation(lock(false), &mut guard, true)
            .unwrap();
        assert_eq!(cycle, LockCycle::Locked);
        assert!(guard.get().is_none());
    }

    #[test]
    fn a_daily_worker_started_locked_handles_repeated_locks_and_sleeping_heads() {
        let mut now = Instant::now();
        let mut cycle = LockCycle::initial(true);
        let mut trial = LockTrial::Standard;
        assert_eq!(cycle, LockCycle::Locked);
        assert!(trial.begin(&mut cycle, now).is_err());
        for _ in 0..128 {
            trial.refresh(&mut cycle, now, false).unwrap();
            assert_eq!(
                cycle.check_outputs(now, [0, 0], [true, true]),
                Ok(Some(false))
            );
            cycle = LockCycle::initial(false);
            trial.desktop_displayed(now);
            trial.begin(&mut cycle, now).unwrap();
            assert_eq!(cycle.check_outputs(now, [0, 0], [true, true]), Ok(None));
            trial.refresh(&mut cycle, now, true).unwrap();
            assert_eq!(cycle.check_outputs(now, [2, 0], [false, true]), Ok(None));
            assert_eq!(cycle.check_outputs(now, [3, 0], [false, false]), Ok(None));
            assert_eq!(
                cycle.check_outputs(now, [3, 0], [false, true]),
                Ok(Some(true))
            );
            cycle = LockCycle::Locked;
            now += Duration::from_secs(900);
            assert_eq!(trial.finished(now, false), Ok(false));
        }
    }

    #[test]
    fn lock_requires_confirmation_and_three_fresh_slots_on_each_head() {
        let now = Instant::now();
        let mut cycle = LockCycle::default();
        assert!(cycle.repaint(now, true).is_err());
        cycle.begin(now).unwrap();
        assert!(cycle.waiting());
        assert_eq!(cycle.check(now, [100, 100]), Ok(None));
        assert!(cycle.repaint(now, false).is_err());
        cycle.repaint(now, true).unwrap();
        assert!(!cycle.waiting());
        for counts in [[0, 0], [5, 2], [1, 8]] {
            assert_eq!(cycle.check(now, counts), Ok(None));
        }
        assert_eq!(cycle.check(now, [3, 3]), Ok(Some(true)));
        cycle = LockCycle::Locked;
        cycle.repaint(now, false).unwrap();
        assert_eq!(cycle.check(now, [3, 0]), Ok(None));
        assert_eq!(cycle.check(now, [4, 3]), Ok(Some(false)));
    }

    #[test]
    fn repeated_trial_requires_both_fresh_rings_four_times_before_a_short_handback() {
        let mut now = Instant::now();
        let mut trial = LockTrial::First;
        let mut cycle = LockCycle::Desktop;
        for round in 0..2 {
            assert_eq!(trial.finished(now, false), Ok(false));
            assert!(trial.finished(now, true).is_err());
            trial.begin(&mut cycle, now).unwrap();
            assert_eq!(cycle.check(now, [100, 100]), Ok(None));
            trial.refresh(&mut cycle, now, true).unwrap();
            assert_eq!(cycle.check(now, [3, 2]), Ok(None));
            assert!(trial.refresh(&mut cycle, now, false).is_err());
            assert_eq!(cycle.check(now, [3, 3]), Ok(Some(true)));
            cycle = LockCycle::Locked;
            trial.refresh(&mut cycle, now, false).unwrap();
            assert_eq!(cycle.check(now, [2, 5]), Ok(None));
            assert!(trial.begin(&mut cycle, now).is_err());
            assert_eq!(cycle.check(now, [3, 5]), Ok(Some(false)));
            cycle = LockCycle::Desktop;
            trial.desktop_displayed(now);
            if round == 0 {
                now += Duration::from_secs(900);
                assert_eq!(trial, LockTrial::Second);
            }
        }
        assert!(trial.begin(&mut cycle, now).is_err());
        assert_eq!(
            trial.finished(now + Duration::from_millis(4999), false),
            Ok(false)
        );
        assert_eq!(
            trial.finished(now + Duration::from_secs(5), false),
            Ok(true)
        );
        assert_eq!(trial.finished(now, true), Ok(true));
    }

    #[test]
    fn ordinary_cycle_can_supersede_an_unfinished_repaint_without_arming_a_timer() {
        let now = Instant::now();
        let mut trial = LockTrial::Standard;
        let mut cycle = LockCycle::Desktop;
        trial.begin(&mut cycle, now).unwrap();
        trial.refresh(&mut cycle, now, true).unwrap();
        trial.refresh(&mut cycle, now, false).unwrap();
        trial.begin(&mut cycle, now).unwrap();
        for _ in 0..2 {
            trial.desktop_displayed(now);
        }
        assert_eq!(
            trial.finished(now + Duration::from_secs(10), false),
            Ok(false)
        );
        assert_eq!(trial.finished(now, true), Ok(true));
    }

    #[test]
    fn cancelled_lock_late_activation_and_stalled_repaint_fail_closed() {
        let now = Instant::now();
        let late = now + Duration::from_secs(4);
        let mut cycle = LockCycle::default();
        cycle.begin(now).unwrap();
        assert!(cycle.check(late, [3, 3]).is_err());
        assert!(cycle.repaint(late, true).is_err());
        cycle.repaint(now, true).unwrap();
        assert!(cycle.check(late, [3, 2]).is_err());
        // A quick unlock replaces the unfinished lock repaint.
        cycle.repaint(now, false).unwrap();
        assert!(cycle.check(late, [0, 0]).is_err());
        cycle.begin(now).unwrap();
        assert!(cycle.waiting());
    }

    #[test]
    fn control_preempts_video_and_a_silent_output_costs_no_ticks() {
        let now = Instant::now();
        let next = now + Duration::from_secs(2);
        let mut pace = std::array::from_fn(|_| Pace::new(now));
        assert_eq!(schedule(&pace, now, next), Next::Wait(next));
        pace[1].update(now, Some(now), false);
        assert_eq!(schedule(&pace, now, now), Next::Control);
        assert_eq!(schedule(&pace, now, next), Next::Video(1));
        let tick = Duration::from_millis(16);
        pace[1].served(now, tick, 1);
        pace[1].update(now, None, true);
        assert_eq!(schedule(&pace, now, next), Next::Wait(now + tick));
        pace[0].update(now, Some(now), false);
        assert_eq!(schedule(&pace, now + tick, next), Next::Video(0));
        pace[0].served(now + tick, tick, 1);
        assert_eq!(schedule(&pace, now + tick, next), Next::Video(1));
    }

    #[test]
    fn notices_debounce_each_head_and_require_the_original_edid_on_return() {
        let start = Instant::now();
        let mut state = Topology::default();
        state.notice(start);
        state.notice(start + Duration::from_millis(20));
        assert_eq!(state.next(start, [false; 2]), None);
        let mut now = start + Duration::from_millis(200);
        assert_eq!(state.next(now, [false; 2]), Some(1));
        assert_eq!(state.next(now, [false; 2]), None);
        assert_eq!(
            state.result(now, &[1], Some(&[1]), true, false),
            Ok(Change::Keep)
        );
        for status in [Change::Keep, Change::Keep, Change::Remove] {
            assert_eq!(state.next(now, [false; 2]), Some(0));
            now += Duration::from_millis(250);
            assert_eq!(state.result(now, &[0], None, true, false), Ok(status));
            now += Duration::from_millis(200);
        }
        assert_eq!(state.next(now, [false; 2]), None);
        now += Duration::from_secs(2);
        assert_eq!(state.next(now, [false; 2]), Some(0));
        assert!(state.result(now, &[0], Some(&[1]), false, false).is_err());
        state.notice(now);
        now += Duration::from_secs(1);
        assert_eq!(state.next(now, [false, true]), Some(0));
        assert_eq!(
            state.result(now, &[0], Some(&[0]), false, false),
            Ok(Change::Restore)
        );
    }

    #[test]
    fn both_probes_going_silent_cannot_be_mistaken_for_one_cable() {
        let mut now = Instant::now();
        let mut state = Topology::default();
        state.notice(now);
        now += Duration::from_secs(1);
        for _ in 0..2 {
            state.next(now, [false; 2]).unwrap();
            assert_eq!(
                state.result(now, &[1], Some(&[1]), true, false),
                Ok(Change::Keep)
            );
        }
        state.notice(now);
        for attempt in 0..5 {
            now += Duration::from_secs(1);
            state.next(now, [false; 2]).unwrap();
            let change = state.result(now, &[1], None, true, false);
            if attempt == 4 {
                assert!(change.is_err());
            } else {
                assert_eq!(change, Ok(Change::Keep));
            }
        }
    }

    #[test]
    fn a_sleeping_monitor_is_not_disconnected_on_silence() {
        let mut state = Topology::default();
        let now = Instant::now();
        state.notice(now);
        let later = now + Duration::from_secs(1);
        assert_eq!(state.next(later, [true; 2]), None);
        assert_eq!(state.next(later, [false, true]), Some(0));
        assert_eq!(
            state.result(later, &[0], None, true, true),
            Ok(Change::Keep)
        );
        assert_eq!(state.misses, [0; 2]);
        assert_eq!(state.next(later, [true; 2]), None);
        assert_eq!(state.next(later, [true, false]), Some(1));
    }

    #[test]
    fn idle_is_healthy_but_other_head_activity_cannot_hide_stalled_work() {
        let t = Instant::now();
        let limit = t + Duration::from_secs(3);
        let tick = Duration::from_millis(17);
        let mut idle = Pace::new(t);
        idle.check_progress(limit, false).unwrap();
        let mut busy = Pace::new(t);
        busy.update(t, Some(t), false);
        busy.update(limit, Some(limit), false);
        idle.served(limit, tick, 1);
        assert!(busy.check_progress(limit, false).is_err());
        busy.served(limit, tick, 0);
        busy.check_progress(limit, true).unwrap();
        busy.served(limit + tick, tick, 0);
        assert!(busy
            .check_progress(limit + Duration::from_secs(3), true)
            .is_err());
        busy.served(limit + tick, tick, 1);
        busy.check_progress(limit + Duration::from_secs(3), true)
            .unwrap();
        idle.first_frame_due = Some(limit);
        assert!(idle.check_progress(limit, false).is_err());
        idle.served(limit, tick, 1);
        idle.check_progress(limit, false).unwrap();
    }

    #[test]
    fn waking_sinks_have_time_to_answer_without_hiding_a_replacement() {
        let now = Instant::now();
        let mut topology = Topology::default();
        topology.misses = [2, 2];
        for i in 0..2 {
            topology.woke(i, now);
        }
        for n in 1..=3 {
            let at = now + Duration::from_secs(n);
            for _ in 0..2 {
                topology.next(at, [false; 2]).unwrap();
                assert_eq!(
                    topology.result(at, &[1], None, true, false),
                    Ok(Change::Keep)
                );
            }
        }
        assert_eq!(topology.misses, [0; 2]);
        let at = now + Duration::from_millis(3500);
        topology.next(at, [false; 2]).unwrap();
        assert!(topology.result(at, &[1], Some(&[2]), true, false).is_err());
        let at = now + Duration::from_secs(5);
        let i = topology.next(at, [false; 2]).unwrap();
        assert_eq!(
            topology.result(at, &[1], None, true, false),
            Ok(Change::Keep)
        );
        assert_eq!(topology.misses[i], 1);
    }

    #[test]
    fn each_wake_needs_a_fresh_capture_and_three_real_presentations() {
        let now = Instant::now();
        let mut cold = Pace::activate(now, true, false);
        assert_eq!(cold.wake_presentation(true, 1), Ok(None));
        let mut clocks = [
            Pace::activate(now, true, true),
            Pace::activate(now, true, true),
        ];
        let interval = Duration::from_millis(17);
        for clock in &mut clocks {
            assert!(clock.wake_presentation(false, 1).is_err());
            assert_eq!(clock.wake_presentation(true, 0), Ok(None));
            clock.served(now, interval, 0);
            assert!(clock
                .check_progress(now + Duration::from_secs(3), false)
                .is_err());
            assert_eq!(
                clock.wake_presentation(true, 1),
                Ok(Some("wake-first-frame"))
            );
            clock.served(now, interval, 1);
            assert_eq!(clock.wake_presentation(false, 1), Ok(None));
            clock.served(now + interval, interval, 1);
            assert_eq!(
                clock.wake_presentation(false, 1),
                Ok(Some("wake-repainted"))
            );
            clock.served(now + interval * 2, interval, 1);
            assert_eq!(clock.wake_presentation(true, 1), Ok(None));
        }
    }

    #[test]
    fn power_and_mode_are_independent_and_duplicate_notifications_are_free() {
        let mut outputs = [Power::default(), Power::default()];
        let mut mode = revdi::Mode {
            width: 1920,
            height: 1080,
            bits_per_pixel: 32,
            pixel_format: u32::from_le_bytes(*b"XR24"),
            refresh_hz: 60,
        };
        for head in &mut outputs {
            assert_eq!(head.transition(DeviceEvent::Dpms(0)), Ok(None));
            assert_eq!(head.transition(DeviceEvent::Mode(mode)), Ok(Some(true)));
            assert_eq!(head.transition(DeviceEvent::Mode(mode)), Ok(None));
        }
        assert_eq!(outputs[0].transition(DeviceEvent::Dpms(3)), Ok(Some(false)));
        assert_eq!(outputs[0].transition(DeviceEvent::Mode(mode)), Ok(None));
        assert!(outputs[1].active);
        assert_eq!(outputs[0].transition(DeviceEvent::Dpms(0)), Ok(Some(true)));
        assert!(outputs[0].previously_active);
        assert!(!outputs[1].previously_active);
        for value in [1, 2, 3] {
            for head in &mut outputs {
                assert_eq!(head.transition(DeviceEvent::Dpms(value)), Ok(Some(false)));
                assert_eq!(head.transition(DeviceEvent::Dpms(value)), Ok(None));
                assert_eq!(head.transition(DeviceEvent::Mode(mode)), Ok(None));
            }
            for head in outputs.iter_mut().rev() {
                assert_eq!(head.transition(DeviceEvent::Dpms(0)), Ok(Some(true)));
                assert_eq!(head.transition(DeviceEvent::Dpms(0)), Ok(None));
                assert!(head.previously_active);
            }
        }
        mode.width = 1280;
        assert!(outputs[1].transition(DeviceEvent::Mode(mode)).is_err());
    }

    // Each tile is a solid byte value. The simulated receiver applies only
    // the coordinates selected by the real native planner to one ring slot.
    const TILES: usize = 8;
    const WIDTH: usize = 64 * TILES;
    fn surface(bytes: &[u8], head: usize, slot: u32) -> NativeSurface<'_> {
        NativeSurface::new(
            bytes,
            WIDTH,
            16,
            16,
            WIDTH * 4,
            NativeAllocationId {
                pool: head as u64,
                slot,
            },
            None,
        )
        .unwrap()
    }

    #[test]
    fn a_static_desktop_still_repaints_every_slot_after_sleep() {
        let profile = ella();
        let tick = Duration::from_millis(16);
        let mut now = Instant::now();
        for head in 0..2 {
            let pixels = vec![head as u8; WIDTH * 16 * 4];
            let mut scanout = HeadScanout::new(profile);
            for waking in [false, true] {
                // Keep the same pixels and scanout ledger. Only the capture
                // history and delivery clock are new when the output wakes.
                let mut changes = NativeChanges::new(profile);
                changes.update(None, surface(&pixels, head, 0)).unwrap();
                scanout.owe_keyframe();
                let mut pace = Pace::activate(now, true, waking);
                for slot in 0..3 {
                    let plan = scanout
                        .plan_native_revisions(surface(&pixels, head, 0), &changes)
                        .unwrap();
                    let clips = match &plan {
                        Plan::Keyframe => None,
                        Plan::Damage(rects) => Some(rects.as_slice()),
                        Plan::Idle => panic!("missed a rotating buffer"),
                    };
                    let strips = crate::kvino::strip_coords(profile, WIDTH, 16, clips).unwrap();
                    assert_eq!(strips.len(), TILES);
                    if slot == 0 {
                        assert_eq!(scanout.content_changes().0, TILES);
                    }
                    scanout.presented_slot(&plan);
                    let expected = match (waking, slot) {
                        (true, 0) => Some("wake-first-frame"),
                        (true, 2) => Some("wake-repainted"),
                        _ => None,
                    };
                    assert_eq!(pace.wake_presentation(slot == 0, 1), Ok(expected));
                    pace.served(now, tick, 1);
                    now += tick;
                }
                assert!(!scanout.owes_retransmission());
            }
        }
    }

    #[test]
    fn overloaded_pair_coalesces_damage_and_converges_all_six_buffers_then_stops() {
        let profile = ella();
        let mut now = Instant::now();
        let begin = now;
        let tick = Duration::from_millis(16);
        let mut control = now + Duration::from_millis(75);
        let mut pace = std::array::from_fn(|_| Pace::new(now));
        let mut scanout = [HeadScanout::new(profile), HeadScanout::new(profile)];
        let mut changes = [NativeChanges::new(profile), NativeChanges::new(profile)];
        let mut source = [[0u8; TILES]; 2];
        let mut rings = [[[255; TILES]; 3]; 2];
        let mut previous: [Option<Vec<u8>>; 2] = [None, None];
        let mut pending = [None, None];
        let mut produced = [0, 0];
        let mut superseded = [0, 0];
        let mut polls = 0;
        let mut stopped = false;
        for _ in 0..100 {
            for i in 0..2 {
                // The second monitor goes quiet while its neighbour stays busy.
                while produced[i] < [90, 28][i] && begin + tick * produced[i] <= now {
                    let n = produced[i];
                    source[i][n as usize % TILES] = (i as u8 + 1) * 100 + n as u8;
                    if pending[i].replace(begin + tick * n).is_some() {
                        superseded[i] += 1;
                    }
                    produced[i] += 1;
                }
                pace[i].update(
                    now,
                    pending[i],
                    previous[i].is_some() && scanout[i].owes_retransmission(),
                );
            }
            let i = match schedule(&pace, now, control) {
                Next::Control => {
                    polls += 1;
                    control = now + Duration::from_millis(75);
                    continue;
                }
                Next::Wait(until) => {
                    if pending == [None, None]
                        && produced == [90, 28]
                        && !scanout.iter().any(HeadScanout::owes_retransmission)
                    {
                        assert_eq!(until, control);
                        stopped = true;
                        break;
                    }
                    now = until;
                    continue;
                }
                Next::Video(i) => i,
            };
            if let Some(last) = pace[i].last {
                assert!(now - last <= Duration::from_millis(48), "starved head {i}");
            }
            if i == 1 {
                assert!(
                    now - begin < Duration::from_millis(620),
                    "idle screen kept sending"
                );
            }
            if pending[i].take().is_some() {
                let mut pixels = vec![0; WIDTH * 16 * 4];
                for (p, pixel) in pixels.as_chunks_mut::<4>().0.iter_mut().enumerate() {
                    pixel.fill(source[i][p % WIDTH / 64]);
                }
                changes[i]
                    .update(
                        previous[i].as_ref().map(|p| surface(p, i, 0)),
                        surface(&pixels, i, 1),
                    )
                    .unwrap();
                previous[i] = Some(pixels);
            }
            let plan = scanout[i]
                .plan_native_revisions(surface(previous[i].as_ref().unwrap(), i, 1), &changes[i])
                .unwrap();
            let clips = match &plan {
                Plan::Idle => panic!("unnecessary video turn"),
                Plan::Keyframe => None,
                Plan::Damage(rects) => Some(rects.as_slice()),
            };
            let slot = (pace[i].delivered as usize + 1) % 3;
            for (x, _) in crate::kvino::strip_coords(profile, WIDTH, 16, clips).unwrap() {
                rings[i][slot][x / 64] = source[i][x / 64];
            }
            scanout[i].presented_slot(&plan);
            pace[i].served(now, tick, 1);
            // A single write takes longer than one producer period.
            now += Duration::from_millis(23);
        }
        assert!(stopped && polls > 10 && superseded.iter().all(|n| *n > 0));
        for i in 0..2 {
            assert_eq!(rings[i], [source[i]; 3]);
            assert_eq!(
                scanout[i]
                    .plan_native_revisions(
                        surface(previous[i].as_ref().unwrap(), i, 1),
                        &changes[i]
                    )
                    .unwrap(),
                Plan::Idle
            );
        }
    }

    #[test]
    fn fragmented_damage_forces_full_encoding_without_permanent_repeats() {
        let mut ledger = HeadScanout::new(ella());
        let mut pixels = vec![0; 1920 * 1088 * 3];
        let first = ledger.plan(1920, 1088, &pixels);
        ledger.presented(&first);
        for row in 0..68 {
            for x in (row % 2..30).step_by(2) {
                pixels[(row * 16 * 1920 + x * 64) * 3] = 1;
            }
        }
        for _ in 0..3 {
            let plan = ledger.plan(1920, 1088, &pixels);
            assert_eq!(plan, Plan::Keyframe);
            ledger.presented_slot(&plan);
        }
        assert_eq!(ledger.plan(1920, 1088, &pixels), Plan::Idle);
    }
}
