// SPDX-License-Identifier: GPL-2.0-or-later

//! Four bounded, owned capture destinations. Only the producer's writer may change pixels;
//! published leases remain immutable until both CPU and GPU readers have finished.

use std::sync::{
    atomic::{AtomicU64, Ordering},
    Arc, Mutex, MutexGuard,
};
use std::time::{Duration, Instant};

pub const CAPTURE_SLOTS: usize = 4;
static NEXT_POOL: AtomicU64 = AtomicU64::new(1);

/// Stable, mapped storage owned for the entire lifetime of this object.
///
/// # Safety
/// The pointer must address `len()` writable bytes and remain stable until drop.
/// Storage may be uninitialised on handoff. [`CapturePool::new`] clears the entire
/// padded frame before any pixel access. No other owner may read uninitialised bytes.
/// The allocation must not be supplied to another pool or accessed independently of this
/// pool's leases. GPU reads are allowed only while retaining the corresponding `FrameLease`.
/// Dropping the object must keep any parent GPU device alive until its allocation is released.
pub unsafe trait CaptureStorage: Send + Sync {
    fn mapped_ptr(&self) -> *mut u8;
    fn len(&self) -> usize;
    fn is_empty(&self) -> bool {
        self.len() == 0
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct CaptureRect {
    pub x1: i32,
    pub y1: i32,
    pub x2: i32,
    pub y2: i32,
}

#[derive(Clone, Copy, Debug, Default)]
pub struct PoolStats {
    pub repair_bytes: u64,
    pub repair_time: Duration,
    pub peak_leases: u64,
    pub exhaustions: u64,
}

#[derive(Clone, Copy, Default)]
struct Span {
    left: usize,
    right: usize,
}
impl Span {
    fn include(&mut self, left: usize, right: usize) {
        if left >= right {
            return;
        }
        if self.left == self.right {
            *self = Self { left, right };
        } else {
            self.left = self.left.min(left);
            self.right = self.right.max(right);
        }
    }
}

// A zero count or a whole image needs no row bookkeeping. Only intermediate
// counts use the spans. Keep their allocation for the next partial update.
#[derive(Default)]
struct Stale {
    pixels: usize,
    rows: Vec<Span>,
}

type ClippedRect = (usize, usize, usize, usize);

impl Stale {
    fn include(&mut self, damage: &[ClippedRect], width: usize, height: usize) {
        if self.pixels == width * height {
            return;
        }
        if self.pixels == 0 {
            self.rows.clear();
            self.rows.resize(height, Span::default());
        }
        for &(left, right, top, bottom) in damage {
            for span in &mut self.rows[top..bottom] {
                let before = span.right - span.left;
                span.include(left, right);
                self.pixels += span.right - span.left - before;
            }
        }
    }

    fn row(&self, y: usize, width: usize, height: usize) -> Span {
        if self.pixels == width * height {
            Span {
                left: 0,
                right: width,
            }
        } else if self.pixels == 0 {
            Span::default()
        } else {
            self.rows[y]
        }
    }
}

struct SlotState {
    readers: usize,
    writing: bool,
    stale: Stale,
}
struct State {
    slots: Vec<SlotState>,
    baseline: Option<usize>,
    writer: bool,
    stats: PoolStats,
}

pub struct CapturePool {
    id: u64,
    width: usize,
    height: usize,
    stride: usize,
    length: usize,
    storage: Vec<Arc<dyn CaptureStorage>>,
    state: Mutex<State>,
}

impl CapturePool {
    /// # Safety
    /// These allocations must not be registered in another pool or accessed independently
    /// while this pool lives. Retained allocator/GPU references may only use pixels through
    /// the corresponding read/write lease; registration alone does not grant pixel access.
    pub unsafe fn new(
        storage: Vec<Arc<dyn CaptureStorage>>,
        width: usize,
        height: usize,
        stride: usize,
    ) -> Result<Arc<Self>, String> {
        let padded = height.checked_add(15).map(|n| n / 16 * 16);
        let length = padded.and_then(|n| stride.checked_mul(n));
        if storage.len() != CAPTURE_SLOTS
            || width == 0
            || height == 0
            || width > i32::MAX as usize
            || height > i32::MAX as usize
            || width.checked_mul(4).is_none_or(|n| n > stride)
            || length.is_none()
        {
            return Err("invalid capture pool geometry or slot count".into());
        }
        let length = length.unwrap();
        let mut ranges = Vec::new();
        for item in &storage {
            let start = item.mapped_ptr() as usize;
            let end = start.checked_add(length);
            if start == 0
                || item.len() < length
                || end.is_none()
                || ranges.iter().any(|&(a, b)| start < b && a < end.unwrap())
            {
                return Err("invalid, undersized or overlapping capture storage".into());
            }
            ranges.push((start, end.unwrap()));
        }
        for item in &storage {
            // SAFETY: the unsafe storage contract transfers exclusive pixel access to this
            // pool, and checked ranges are disjoint. This also clears all codec padding.
            unsafe { std::ptr::write_bytes(item.mapped_ptr(), 0, length) };
        }
        Ok(Arc::new(Self {
            id: NEXT_POOL.fetch_add(1, Ordering::Relaxed),
            width,
            height,
            stride,
            length,
            storage,
            state: Mutex::new(State {
                slots: (0..CAPTURE_SLOTS)
                    .map(|_| SlotState {
                        readers: 0,
                        writing: false,
                        stale: Stale::default(),
                    })
                    .collect(),
                baseline: None,
                writer: false,
                stats: PoolStats::default(),
            }),
        }))
    }

    pub fn id(&self) -> u64 {
        self.id
    }
    pub fn width(&self) -> usize {
        self.width
    }
    pub fn height(&self) -> usize {
        self.height
    }
    pub fn stride(&self) -> usize {
        self.stride
    }
    pub fn stats(&self) -> PoolStats {
        self.lock().stats
    }

    /// A reopened connector reuses its Vulkan registrations but none of
    /// its old pixels. The previous capture owner must already have exited.
    #[cfg(all(feature = "live", feature = "revdi"))]
    pub(crate) fn reset_connection(&self) -> Result<(), String> {
        let mut state = self.lock();
        if state.writer || state.slots.iter().any(|s| s.readers > 0) {
            return Err("previous connector still owns capture buffers".into());
        }
        state.baseline = None;
        Ok(())
    }

    /// Registration retains storage ownership but does not grant permission to write.
    /// Only a `WriteLease` for this slot permits a synchronous EVDI grab.
    pub(crate) fn storage(&self, slot: usize) -> Arc<dyn CaptureStorage> {
        Arc::clone(&self.storage[slot])
    }

    pub fn acquire(self: &Arc<Self>) -> Result<WriteLease, String> {
        let mut state = self.lock();
        if state.writer {
            return Err("capture pool already has a pending writer".into());
        }
        let slot = (0..CAPTURE_SLOTS)
            .filter(|&i| {
                !state.slots[i].writing && state.slots[i].readers == 0 && state.baseline != Some(i)
            })
            .min_by_key(|&i| state.slots[i].stale.pixels);
        let Some(slot) = slot else {
            state.stats.exhaustions += 1;
            return Err("capture pool exhausted: too many retained frame leases".into());
        };
        state.writer = true;
        state.slots[slot].writing = true;
        // The sole writer pins the baseline and owns this slot's repair
        // metadata until publication or drop. Neither needs a second lock.
        Ok(WriteLease {
            pool: Arc::clone(self),
            slot,
            active: true,
            baseline: state.baseline,
            stale: std::mem::take(&mut state.slots[slot].stale),
            initialized: Vec::new(),
            initialized_count: 0,
        })
    }

    fn lock(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }
}

/// An immutable image. Keep this lease alive through GPU submission and fence completion.
/// Deliberately not Clone: the consumer keeps only its current and one replacement image.
pub struct FrameLease {
    pool: Arc<CapturePool>,
    slot: usize,
}
impl FrameLease {
    pub fn pixels(&self) -> &[u8] {
        // SAFETY: a reader prevents writer reservation, and all producers honor that state.
        unsafe {
            std::slice::from_raw_parts(self.pool.storage[self.slot].mapped_ptr(), self.pool.length)
        }
    }
    pub fn pool_id(&self) -> u64 {
        self.pool.id
    }
    pub fn slot_id(&self) -> u32 {
        self.slot as u32
    }
}
impl Drop for FrameLease {
    fn drop(&mut self) {
        let mut state = self.pool.lock();
        debug_assert!(state.slots[self.slot].readers > 0);
        state.slots[self.slot].readers -= 1;
    }
}

/// The sole write permission for one destination, including an outstanding EVDI request.
pub struct WriteLease {
    pool: Arc<CapturePool>,
    slot: usize,
    active: bool,
    baseline: Option<usize>,
    stale: Stale,
    initialized: Vec<u64>,
    initialized_count: usize,
}
impl WriteLease {
    /// Borrow the last complete snapshot for exact GPU comparison. An active
    /// writer pins this baseline. The returned lease also protects it if the
    /// caller drops or completes the writer before the read has finished.
    pub fn baseline_frame(&self) -> Option<FrameLease> {
        if !self.active {
            return None;
        }
        let slot = self.baseline?;
        let mut state = self.pool.lock();
        debug_assert_eq!(state.baseline, Some(slot));
        debug_assert!(!state.slots[slot].writing);
        state.slots[slot].readers += 1;
        Some(FrameLease {
            pool: Arc::clone(&self.pool),
            slot,
        })
    }

    /// Keep the pending EVDI buffer reservation, but require complete coverage
    /// after wake. A partial grab must never inherit pixels from before sleep.
    #[cfg(all(feature = "live", feature = "revdi"))]
    pub(crate) fn require_fresh_pixels(&mut self) {
        debug_assert!(self.active);
        self.pool.lock().baseline = None;
        self.baseline = None;
        self.initialized.clear();
        self.initialized_count = 0;
    }

    pub fn pool_id(&self) -> u64 {
        self.pool.id
    }

    pub fn slot_id(&self) -> u32 {
        self.slot as u32
    }

    /// Pixel access for a synchronous capture provider. No reader can observe this slot.
    pub fn pixels_mut(&mut self) -> &mut [u8] {
        assert!(self.active);
        // SAFETY: this unique writer is reserved until publication/drop, and its allocation
        // is never the current repair baseline or an active reader.
        unsafe {
            std::slice::from_raw_parts_mut(
                self.pool.storage[self.slot].mapped_ptr(),
                self.pool.length,
            )
        }
    }

    /// Repair untouched stale pixels, then publish an immutable complete frame. Initial
    /// partial grabs return None until every visible pixel has actually been captured.
    pub fn complete_grab(&mut self, damage: &[CaptureRect]) -> Result<Option<FrameLease>, String> {
        if !self.active {
            return Err("capture writer was already published".into());
        }
        let started = Instant::now();
        if damage.len() > 16 {
            return Err("capture supplied more than sixteen damage rectangles".into());
        }
        let width = self.pool.width;
        let height = self.pool.height;
        // A single covering rectangle proves full coverage, even on the
        // first grab or after wake. No bitmap, row scan or repair is needed.
        if damage
            .iter()
            .any(|r| r.x1 <= 0 && r.y1 <= 0 && r.x2 >= width as i32 && r.y2 >= height as i32)
        {
            return Ok(Some(self.publish(None, 0, started)));
        }
        let mut clipped = [(0, 0, 0, 0); 16];
        let mut count = 0;
        for rect in damage {
            let left = rect.x1.clamp(0, width as i32) as usize;
            let right = rect.x2.clamp(0, width as i32) as usize;
            let top = rect.y1.clamp(0, height as i32) as usize;
            let bottom = rect.y2.clamp(0, height as i32) as usize;
            if left < right && top < bottom {
                clipped[count] = (left, right, top, bottom);
                count += 1;
            }
        }
        if count == 0 {
            return Ok(None);
        }
        let rectangles = &mut clipped[..count];
        let Some(baseline) = self.baseline else {
            let bits = &mut self.initialized;
            bits.resize((width * height).div_ceil(64), 0);
            for &(left, right, top, bottom) in rectangles.iter() {
                for y in top..bottom {
                    for pixel in y * width + left..y * width + right {
                        let mask = 1_u64 << (pixel % 64);
                        self.initialized_count += usize::from(bits[pixel / 64] & mask == 0);
                        bits[pixel / 64] |= mask;
                    }
                }
            }
            if self.initialized_count != width * height {
                return Ok(None);
            }
            return Ok(Some(self.publish(None, 0, started)));
        };
        rectangles.sort_unstable();
        let mut repaired = 0_u64;
        if self.stale.pixels != 0 {
            let source = self.pool.storage[baseline].mapped_ptr();
            let target = self.pool.storage[self.slot].mapped_ptr();
            for y in 0..height {
                let span = self.stale.row(y, width, height);
                let mut left = span.left;
                let mut copy = |a: usize, b: usize| {
                    if a < b {
                        let offset = y * self.pool.stride + a * 4;
                        let bytes = (b - a) * 4;
                        // SAFETY: source is the immutable baseline, destination is exclusively
                        // reserved, and spans are clipped to disjoint valid allocations.
                        unsafe {
                            std::ptr::copy_nonoverlapping(
                                source.add(offset),
                                target.add(offset),
                                bytes,
                            );
                        }
                        repaired += bytes as u64;
                    }
                };
                // Rectangles are sorted by x, so subtraction needs no per-row allocation.
                for &(a, b, top, bottom) in rectangles.iter() {
                    if y < top || y >= bottom {
                        continue;
                    }
                    if a > left {
                        copy(left, a.min(span.right));
                    }
                    left = left.max(b);
                    if left >= span.right {
                        break;
                    }
                }
                copy(left, span.right);
            }
        }
        Ok(Some(self.publish(Some(rectangles), repaired, started)))
    }

    /// None means every visible pixel was supplied by the producer.
    fn publish(
        &mut self,
        partial: Option<&[ClippedRect]>,
        repaired: u64,
        started: Instant,
    ) -> FrameLease {
        let mut state = self.pool.lock();
        for (i, slot) in state.slots.iter_mut().enumerate() {
            if i == self.slot {
                slot.stale = std::mem::take(&mut self.stale);
                slot.stale.pixels = 0;
            } else if let Some(damage) = partial {
                slot.stale
                    .include(damage, self.pool.width, self.pool.height);
            } else {
                slot.stale.pixels = self.pool.width * self.pool.height;
            }
        }
        state.slots[self.slot].writing = false;
        state.slots[self.slot].readers += 1;
        state.baseline = Some(self.slot);
        state.writer = false;
        state.stats.repair_bytes += repaired;
        state.stats.repair_time += started.elapsed();
        state.stats.peak_leases = state
            .stats
            .peak_leases
            .max(state.slots.iter().map(|s| s.readers as u64).sum());
        self.active = false;
        FrameLease {
            pool: Arc::clone(&self.pool),
            slot: self.slot,
        }
    }
}
impl Drop for WriteLease {
    fn drop(&mut self) {
        if self.active {
            let mut state = self.pool.lock();
            state.slots[self.slot].writing = false;
            state.writer = false;
            // A failed/abandoned grab may have changed unreported pixels.
            self.stale.pixels = self.pool.width * self.pool.height;
            state.slots[self.slot].stale = std::mem::take(&mut self.stale);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::UnsafeCell;

    struct Ram(UnsafeCell<Box<[u8]>>);
    // SAFETY: test access is exclusively through the pool's leases.
    unsafe impl Send for Ram {}
    unsafe impl Sync for Ram {}
    unsafe impl CaptureStorage for Ram {
        fn mapped_ptr(&self) -> *mut u8 {
            unsafe { (&mut *self.0.get()).as_mut_ptr() }
        }
        fn len(&self) -> usize {
            unsafe { (&*self.0.get()).len() }
        }
    }
    fn pool() -> Arc<CapturePool> {
        // SAFETY: all allocations are created uniquely for this pool.
        unsafe {
            CapturePool::new(
                (0..4)
                    .map(|_| Arc::new(Ram(UnsafeCell::new(vec![99; 16 * 16 * 4].into()))) as _)
                    .collect(),
                16,
                9,
                64,
            )
        }
        .unwrap()
    }
    #[test]
    #[cfg(all(feature = "live", feature = "revdi"))]
    fn reconnect_waits_for_all_owners_and_discards_the_previous_baseline() {
        let pool = pool();
        let mut writer = pool.acquire().unwrap();
        assert!(pool.reset_connection().is_err());
        writer.pixels_mut().fill(77);
        let image = writer.complete_grab(&[rect(0, 0, 16, 9)]).unwrap().unwrap();
        assert!(pool.reset_connection().is_err());
        drop(image);
        pool.reset_connection().unwrap();
        let mut next = pool.acquire().unwrap();
        next.pixels_mut()[..64].fill(22);
        assert!(next.complete_grab(&[rect(0, 0, 16, 1)]).unwrap().is_none());
        next.pixels_mut()[64..64 * 9].fill(33);
        let new = next.complete_grab(&[rect(0, 1, 16, 9)]).unwrap().unwrap();
        assert!(new.pixels()[..64].iter().all(|b| *b == 22));
        assert!(new.pixels()[64..64 * 9].iter().all(|b| *b == 33));
        assert_eq!(pool.stats().repair_bytes, 0);
    }

    #[test]
    #[cfg(all(feature = "live", feature = "revdi"))]
    fn wake_cannot_repair_new_regions_from_a_pre_sleep_frame() {
        let pool = pool();
        let mut writer = pool.acquire().unwrap();
        writer.pixels_mut().fill(77);
        let old = writer.complete_grab(&[rect(0, 0, 16, 9)]).unwrap().unwrap();
        let mut next = pool.acquire().unwrap();
        let id = next.slot_id();
        next.require_fresh_pixels();
        next.pixels_mut()[..64 * 4].fill(11);
        assert!(next.complete_grab(&[rect(0, 0, 16, 4)]).unwrap().is_none());
        next.require_fresh_pixels();
        next.pixels_mut()[64 * 4..64 * 9].fill(22);
        assert!(next.complete_grab(&[rect(0, 4, 16, 9)]).unwrap().is_none());
        next.pixels_mut()[..64 * 4].fill(22);
        let new = next.complete_grab(&[rect(0, 0, 16, 4)]).unwrap().unwrap();
        assert_eq!(new.slot_id(), id);
        assert!(new.pixels()[..64 * 9].iter().all(|b| *b == 22));
        assert!(old.pixels()[..64 * 9].iter().all(|b| *b == 77));
        assert_eq!(pool.stats().repair_bytes, 0);
    }

    fn rect(x1: i32, y1: i32, x2: i32, y2: i32) -> CaptureRect {
        CaptureRect { x1, y1, x2, y2 }
    }

    #[test]
    fn comparison_baseline_tracks_only_completed_frames_and_stays_pinned() {
        let pool = pool();
        let full = [rect(0, 0, 16, 9)];
        let mut writer = pool.acquire().unwrap();
        assert!(writer.baseline_frame().is_none());
        writer.pixels_mut().fill(13);
        drop(writer.complete_grab(&full).unwrap().unwrap());
        assert!(writer.baseline_frame().is_none());
        let mut skipped = pool.acquire().unwrap();
        skipped.pixels_mut().fill(44);
        let prior = skipped.baseline_frame().unwrap();
        drop(skipped);
        let mut next = pool.acquire().unwrap();
        assert_eq!(next.baseline_frame().unwrap().slot_id(), prior.slot_id());
        next.pixels_mut().fill(59);
        drop(next.complete_grab(&full).unwrap().unwrap());
        let writer = pool.acquire().unwrap();
        assert_ne!(writer.slot_id(), prior.slot_id());
        assert_eq!(writer.baseline_frame().unwrap().pixels()[0], 59);
        assert_eq!(prior.pixels()[0], 13);
    }
    fn update(
        pool: &Arc<CapturePool>,
        truth: &mut [u8],
        damage: &[CaptureRect],
        value: u8,
    ) -> FrameLease {
        let mut write = pool.acquire().unwrap();
        for r in damage {
            for y in r.y1.clamp(0, 9)..r.y2.clamp(0, 9) {
                for x in r.x1.clamp(0, 16)..r.x2.clamp(0, 16) {
                    let offset = (y as usize * 16 + x as usize) * 4;
                    truth[offset..offset + 4].fill(value);
                    write.pixels_mut()[offset..offset + 4].fill(value);
                }
            }
        }
        let frame = write.complete_grab(damage).unwrap().unwrap();
        assert_eq!(frame.pixels(), truth);
        frame
    }

    #[test]
    fn partial_damage_matches_full_reference_and_padding_stays_black() {
        let pool = pool();
        let mut truth = vec![0; 16 * 16 * 4];
        let mut frame = update(&pool, &mut truth, &[rect(0, 0, 16, 9)], 3);
        for n in 0..250 {
            let x = n % 16;
            let y = n % 9;
            frame = update(
                &pool,
                &mut truth,
                &[rect(x, y, x + 2, y + 2), rect(2, 2, 4, 4)],
                n as u8,
            );
        }
        assert_eq!(frame.pixels(), truth);
        assert!(frame.pixels()[16 * 9 * 4..].iter().all(|&v| v == 0));
    }

    #[test]
    fn full_frames_need_neither_coverage_bitmap_nor_stale_rows() {
        let pool = pool();
        for n in 1..=32 {
            let mut writer = pool.acquire().unwrap();
            let index = writer.slot;
            assert_eq!(writer.initialized.capacity(), 0);
            writer.pixels_mut()[..64 * 9].fill(n);
            let frame = writer
                .complete_grab(&[rect(0, 0, 2, 1), rect(-1, -1, 17, 10)])
                .unwrap()
                .unwrap();
            assert_eq!(writer.initialized.capacity(), 0);
            assert!(frame.pixels()[..64 * 9].iter().all(|&b| b == n));
            assert!(frame.pixels()[64 * 9..].iter().all(|&b| b == 0));
            let state = pool.lock();
            for (i, slot) in state.slots.iter().enumerate() {
                assert_eq!(slot.stale.rows.capacity(), 0);
                assert_eq!(slot.stale.pixels, if index == i { 0 } else { 16 * 9 });
            }
        }
        assert_eq!(pool.stats().repair_bytes, 0);
    }

    #[test]
    fn returning_to_partial_damage_reuses_rows_and_repairs_abandoned_writes() {
        let pool = pool();
        let mut truth = vec![0; 16 * 16 * 4];
        let full = [rect(0, 0, 16, 9)];
        let patch = [rect(1, 3, 3, 4), rect(2, 3, 5, 4)];
        drop(update(&pool, &mut truth, &full, 1));
        drop(update(&pool, &mut truth, &patch, 2));
        // The previous baseline is now the cheapest slot. Its two
        // overlapping rectangles must count the four stale pixels once.
        let mut bad = pool.acquire().unwrap();
        assert_eq!(bad.stale.pixels, 4);
        let reused = bad.slot;
        let rows = bad.stale.rows.as_ptr();
        bad.pixels_mut()[..64 * 9].fill(99);
        drop(bad);
        let repaired = update(&pool, &mut truth, &[rect(5, 6, 6, 7)], 3);
        assert_eq!(repaired.slot_id() as usize, reused);
        assert_eq!(pool.stats().repair_bytes, ((16 * 9 - 4) + (16 * 9 - 1)) * 4);
        drop(repaired);

        // Rotate through complete frames, then start tracking partial
        // changes again. The old spans must contribute no stale pixels.
        drop(update(&pool, &mut truth, &full, 4));
        drop(update(&pool, &mut truth, &full, 5));
        drop(update(&pool, &mut truth, &[rect(7, 8, 8, 9)], 6));
        let state = pool.lock();
        let stale = &state.slots[reused].stale;
        assert_eq!(stale.pixels, 1);
        assert_eq!(stale.rows.as_ptr(), rows);
        assert_eq!(stale.rows[3].right, 0);
    }

    #[test]
    #[cfg(all(feature = "live", feature = "revdi"))]
    fn full_wake_overrides_incomplete_coverage_without_inheriting_pre_sleep_pixels() {
        let pool = pool();
        let mut truth = vec![0; 16 * 16 * 4];
        let old = update(&pool, &mut truth, &[rect(0, 0, 16, 9)], 7);
        let mut writer = pool.acquire().unwrap();
        writer.require_fresh_pixels();
        assert_eq!(writer.initialized.capacity(), 0);
        assert!(writer
            .complete_grab(&[rect(0, 0, 15, 9)])
            .unwrap()
            .is_none());
        writer.pixels_mut()[..64 * 9].fill(9);
        let new = writer.complete_grab(&[rect(0, 0, 16, 9)]).unwrap().unwrap();
        assert_eq!(pool.stats().repair_bytes, 0);
        assert_eq!(old.pixels(), truth);
        truth[..64 * 9].fill(9);
        assert_eq!(new.pixels(), truth);
        drop(update(&pool, &mut truth, &[rect(2, 2, 4, 4)], 8));
        assert_eq!(pool.stats().repair_bytes, (16 * 9 - 4) * 4);
    }

    #[test]
    fn two_retained_frames_never_block_or_change_while_producer_keeps_grabbing() {
        let pool = pool();
        let mut truth = vec![0; 16 * 16 * 4];
        let a = update(&pool, &mut truth, &[rect(0, 0, 16, 9)], 7);
        let b = update(&pool, &mut truth, &[rect(0, 0, 16, 9)], 8);
        let a_copy = a.pixels().to_vec();
        let b_copy = b.pixels().to_vec();
        let mut latest = None;
        for n in 0..1000 {
            latest = Some(update(
                &pool,
                &mut truth,
                &[rect(n % 16, n % 9, n % 16 + 1, n % 9 + 1)],
                n as u8,
            ));
        }
        assert_eq!(a.pixels(), a_copy);
        assert_eq!(b.pixels(), b_copy);
        assert_eq!(latest.unwrap().pixels(), truth);
        assert_eq!(pool.stats().exhaustions, 0);
    }

    #[test]
    fn initialization_requires_exact_coverage_including_holes() {
        let pool = pool();
        let mut write = pool.acquire().unwrap();
        write.pixels_mut()[..64 * 9].fill(11);
        assert!(write.complete_grab(&[rect(0, 0, 5, 9)]).unwrap().is_none());
        assert!(write.complete_grab(&[rect(6, 0, 16, 9)]).unwrap().is_none());
        let first = write.complete_grab(&[rect(5, 0, 6, 9)]).unwrap().unwrap();
        assert!(first.pixels()[..64 * 9].iter().all(|&v| v == 11));
        assert_eq!(pool.stats().repair_bytes, 0);
    }

    #[test]
    fn full_damage_needs_no_repair_and_abandoned_writes_are_repaired() {
        let pool = pool();
        let mut truth = vec![0; 16 * 16 * 4];
        let frame = update(&pool, &mut truth, &[rect(0, 0, 16, 9)], 3);
        drop(frame);
        let mut bad = pool.acquire().unwrap();
        bad.pixels_mut()[..64 * 9].fill(99);
        drop(bad);
        let next = update(&pool, &mut truth, &[rect(0, 0, 16, 9)], 4);
        assert_eq!(pool.stats().repair_bytes, 0);
        drop(next);
        let _last = update(&pool, &mut truth, &[rect(3, 2, 4, 3)], 8);
        assert!(pool.stats().repair_bytes > 0);
    }
}
