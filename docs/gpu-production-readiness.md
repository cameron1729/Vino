# Getting Vino ready for daily use

The October 2026 prototype was the baseline for the 23 December review.
As of 28 December 2026, the [managed service](gpu-daily.md) has driven
both monitors in KDE. A full working day, cold boot and recovery across
session changes still need verification with the installed service.

The target is one Ella `17e9:4307` dock, a Radeon 780M and KDE/X11 on
Ubuntu with a 7.0.0 series generic kernel. The Dell P2417H and BenQ GL2460
both run at 1920×1080, 60 Hz SDR with the laptop panel active. The service
should recover without terminal access and return the dock to
DisplayLinkManager on demand. Other hardware, closed-lid operation and
Wayland need separate qualification.

## What works today

- The [supervised trial](../tools/gpu/live-trial.py) supports stock EVDI
  1.15.1. Direct capture copies pixels into GPU-readable storage on the CPU.
  The Radeon can compare strips and encode only the changes. The worker
  verifies the dock and physical monitor identity before sending images.
- In a [single-output trial](gpu-native-revisions.md) with 128-row copy
  batching the worker averaged 11.99% of one core. Capture and change
  detection accounted for 41% and 37% of sampled worker CPU. A
  [matched comparison](gpu-live-direct-comparison-results.md) found lower
  driver CPU for an earlier Vino build on one display with batching enabled.
  Power results were mixed.
- The managed service uses [shared capture](gpu-shared-capture.md) and
  requires a verified ABI 2 EVDI module. The Radeon handles the framebuffer
  copy, comparison and encoding. Two-screen CPU, heat and fan improvements
  over the official driver remain unverified.

## Where two screens will compete

Ella carries **both displays and control messages over one USB OUT endpoint**.
The [session](../revdi/chimera/src/session.rs) already opens both streams
and tracks their state separately. In the October prototype, the
presentation loop planned, encoded, assembled packets and waited for USB
completion in sequence while capture ran independently. The table shows elapsed time on the Dell.

| October input | Changed updates | Repeat-only updates | Repeat-only share of bytes | Plan and encode, ms/s | USB stage, ms/s |
|---|---:|---:|---:|---:|---:|
| Scrolling 1 | 599 | 377 | 38.7% | 187 | 785 |
| Scrolling 2 | 599 | 361 | 37.7% | 187 | 784 |
| Moving colours 1 | 600 | 1,196 | 66.6% | 136 | 662 |
| Moving colours 2 | 600 | 1,185 | 66.4% | 137 | 657 |
| Later manual desktop, two minutes | 3,759 | 2,489 | 17.3% | 20 | 53 |

At 20 new images per second the older scrolling build spent about **970 ms of
each second** in those two stages. Even the USB stage for updates with new
pixels took 473–480 ms/s. Duplicating that work for a second equally busy
screen would leave little time for anything else on the shared endpoint.
These are elapsed times including assembly and waits. They measure neither CPU
usage nor a physical USB limit. The later manual workload used the new packet
and comparison code and was much lighter. It cannot quantify a speed-up.

The [Ella profile](../revdi/chimera/vino/profile.rs) rotates three image
buffers. The [scanout code](../revdi/chimera/src/scanout.rs) keeps sending each
changed strip until all three buffers are current. Dropping repeats can bring
old pixels back. A fresh update can include the latest version of outstanding
strips. The scheduler can combine that work during motion and finish the
remaining repeats promptly when motion stops.

To calculate these metrics from a comparison run, filter `events.jsonl`
to frame records with positive presentations whose `monotonic_ns` falls
in the half-open measurement interval from each
`{scroll,motion}-raw-measurement.json` after converting seconds to ns.
Divide the summed `encode_ms` and `usb_ms` by measurement seconds. For the
byte share, divide summed `bytes` where `changed_strips == 0` by total bytes.
Count each logged update once. The manual trial uses the full 120.016 seconds.

## Delivery order

### 1. Recognise the desktop and make recovery dependable

[Phase 1](gpu-phase-1.md) is implemented in the trial and comparison tools.
They identify the dock, GPU, EVDI cards and monitors, reject ambiguous matches
and preserve the original desktop across switches. The worker checks the
physical monitor before connecting EVDI or activating a pattern.

Recovery restores available screens by EDID, retries late arrivals and checks
position, primary status and refresh. It reports complete, partial or failed
recovery independently of the worker result. The first dual trial restored
both screens correctly even when their connector names swapped.

### 2. Drive both screens in one supervised session

[Phase 2](gpu-phase-2.md) is implemented behind `--dual` in the supervised
GPU trial. It keeps the [dedicated Ella opener](../revdi/vino-driver/src/usb.rs)
and limits ownership to interfaces 0 and 1. Two independent capture threads
and encoders feed [one ordered writer](../revdi/chimera/src/trial/dual.rs).
It prioritises control deadlines and reconsiders both screens after each
buffer update. An uncertain transfer stops the session and triggers recovery.

The simulations passed with two producers, a slow link, partial writes and
one idle screen. All three buffers per output matched the latest image after
motion settled and video traffic stopped. If live timings show contention,
consider preparing the next image during USB transfers while keeping in-flight
buffers immutable and queues bounded.

The [first dual trial](gpu-phase-2.md#first-live-result) on stock EVDI
verified updates on both outputs and restoration. In a
[two-minute GPU comparison trial](gpu-phase-2.md#two-minute-gpu-comparison-trial)
the capture threads used 69.3% of sampled worker CPU. The launcher records fan
speed, CPU temperature and platform profile. Hold the profile constant when
comparing results.

### 3. Survive normal desktop events and failures

The [Phase 3 trial](gpu-phase-3.md) monitors each capture thread and
outstanding repaint, discards stale pixels on wake and wakes the capture
owner for timed monitor-control replies. By default, the watcher requests
handback to DisplayLinkManager on logout, suspend or lock. Connected lock and suspend
tests use separate options. The results below cover supervised trials on
stock EVDI. The installed service needs its own checks.

- [Dell cable removal](gpu-phase-3.md#dell-cable-result) and reconnection
  restored the original layout. The BenQ continued receiving updates with
  a brief power transition during KDE's layout change. Both monitors also
  passed [display sleep and wake](gpu-phase-3.md#display-sleep-and-wake).
- [Lock handover](gpu-phase-3.md#second-live-result) started DisplayLinkManager
  937 ms after KDE confirmed the lock and lost both signals for about 4.6 s.
  The [connected lock cycle](gpu-phase-3.md#connected-lock-cycle-result)
  kept both monitors attached and hid the desktop until the lock screen was
  ready. No stale desktop was visible. The [two-lock trial](gpu-phase-3.md#two-lock-result)
  verified refresh on all four transitions, a password prompt after automatic
  lock and restoration of the original timeout. The
  [themed pointer](gpu-phase-3.md#themed-lock-pointer) passed a manual lock trial.
- [Laptop suspend and resume](gpu-phase-3.md#verified-suspend-and-resume)
  kept both monitors registered with KDE and reopened the dock on wake.
  After fixes for [sleep pipe repair](gpu-phase-3.md#wake-timing-and-automatic-pipe-repair)
  and [late USB replies](gpu-phase-3.md#idle-usb-replies-after-wake), wake
  records matched, both pipes were healthy and the original layout returned.
- A [whole-dock reconnect](gpu-phase-3.md#physical-dock-result) on the same
  port restarted the worker once. It verified both monitors 2.98 s after USB
  interfaces settled and drove them for another 20 s before handback.
- [Simulated GPU and worker failures](gpu-phase-3.md#gpu-worker-failures)
  triggered one recovery each. On hardware, an
  [injected encoding error](gpu-phase-3.md#live-encoding-error-result)
  recovered in 4.063 s. A [stalled worker](gpu-phase-3.md#live-watchdog-result)
  required a forced stop and recovered within 10.133 s. Neither triggered
  automatic restarts. Actual GPU device loss remains unverified.

Remaining checks include logout, monitor control under load and at idle,
audio and Ethernet continuity, control timeouts, capture stalls and USB
errors. A local fault should leave the other screen working where possible.
A failed session should release the dock and restore the official driver
once, with bounded retries.

### 4. Package it for a working day

The [daily service](gpu-daily.md) runs an unprivileged worker with
restricted device access. A privileged supervisor handles acquisition,
handover and recovery. Setup enables continuous sessions and
[boot integration](gpu-daily-module.md) for SDDM and the KDE/X11 desktop.
DisplayLinkManager remains available for fallback.

Nine simulated systemd cases passed. The [first managed takeover](gpu-daily.md#first-managed-start)
used the temporary ABI 2 module. A [capture regression](gpu-daily.md#capture-timing-regression)
caused visible stutter even with no GPU errors. Keeping the recurring
EVDI operations in one process [reduced capture times](gpu-daily.md#installed-correction)
to about 1.1 ms per monitor.

Verify seat changes, login and logout, fallback and cold boot with the
dock attached. Test login without the dock, first connection, kernel
upgrades and missing dependencies. Worker logs are capped at 32 MiB.
Track resident memory, file descriptors, GPU allocations and cursor
buffer handles through repeated cursor changes. EVDI can reuse handles
in queued events and the client retains them until close. Check that
usage levels off.

**Proposed daily-use gate.** Build the live feature, shaders and separate EVDI
library tests in CI. Exercise the recovery suite there. On the target laptop, pass
an eight-hour working day and repeated lock, sleep, reconnect and rollback
cycles without manual repair, stale images, persistent resource growth or
loss of dock peripherals. Collect per-screen changed updates, long gaps and age
from capture completion to USB completion under load. A 60 Hz mode alone
cannot establish smooth movement. Make one matched comparison against the
official driver on the same two-screen workload. Record the EVDI version
and distinguish stock and ABI 2 results. Aim for comparable visual quality
and responsiveness with lower display-stack CPU. Assess power, temperature
and fan behaviour separately.

### 5. Move desktop capture to the Radeon

The [dual trial](gpu-phase-2.md#reducing-cpu-work-on-two-screens) defaults
to GPU comparison on stock EVDI. [Private replays](gpu-shared-capture.md#historical-private-memory-results-from-october-2026)
showed the largest CPU saving on small changes and little benefit on
scrolling. CPU comparison and row batching are independent options.

[Shared capture ABI 2](gpu-shared-capture.md) uses the original AMDGPU
allocation on both screens. The [dual desktop trial](gpu-shared-capture.md#dual-desktop-result)
verified GPU copy, comparison and encoding on both outputs and automatic
restoration. Capture threads used 0.24 CPU ms per capture compared with
2.52 ms in an earlier direct trial on stock EVDI. Power profiles and
desktop activity differed, so these figures cannot establish savings
for the whole driver.

Before extending support, check compositor ordering, stalled-client
recovery, mode changes, process exit and GPU reset. Measure supervisor
and worker CPU together.
