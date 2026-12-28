# Phase 2 — Both dock monitors in one GPU trial

The supervised worker uses `--dual` to drive two displays over a single
Ella USB connection. Single-output trials and comparisons remain available.
This guide covers direct capture with stock EVDI. The
[managed service](gpu-daily.md) uses a separate
[shared capture path](gpu-shared-capture.md).

## Check the desktop

Start with DisplayLinkManager active on KDE/X11, the laptop panel open and
two external monitors at 1920×1080 and 60 Hz with distinct EDIDs. Use the
installed EVDI module. These checks require no module switch or sign-out.
Build from the repository root and check selection without taking over.

```bash
RUSTFLAGS='-C target-cpu=native' cargo build --manifest-path revdi/Cargo.toml -p vino-gpu-encoder --features live --release --locked --bin vino-gpu-live
python3 tools/gpu/live-trial.py preflight --dual --validation
python3 tools/gpu/live-trial.py preflight --dual --comparison cpu --validation
```

## First physical check

Save work and run the following from a terminal on the laptop panel.
The external screens may briefly go blank when ownership changes.
Ctrl+C requests early recovery.

```bash
sudo --preserve-env=DISPLAY,XAUTHORITY python3 tools/gpu/live-trial.py run --dual --validation
```

1. Check the saved layout. The 60-second timer starts after three
   submissions to each screen and X11 confirmation of the layout.
2. Play a video on one screen, move a window across the join, select
   text and stop moving. Check for stalls, missing cursors, trails,
   incorrect colours or stale pixels.
3. After handback, verify the original layout, refresh rates and peripherals.
   Check `recovery.json` for `service_result` of `success`, `restored` of
   `true` and no errors. Check `events.jsonl` for monitor mapping, per-head
   frame and GPU totals and the exit reason. Keep raw logs private because
   they include monitor identifiers.

## How it works

- The [launcher](../tools/gpu/live-trial.py) checks both EVDI cards are
  free. The worker matches both physical EDIDs before connecting either
  card. A layout check after the first frames avoids blocking on a page
  flip. [Phase 1 recovery](gpu-phase-1.md) handles handback.
- Each screen has a [capture thread](../revdi/chimera/src/trial_capture.rs),
  four leased buffers, cursor, strip revisions and a
  [Vulkan encoder](../revdi/gpu-encoder/src/live.rs) on the same Radeon.
  A new capture can replace one pending image and wake the shared writer.
- The [scheduler](../revdi/chimera/src/trial/dual.rs) checks control
  deadlines first and sends at most one buffer update per screen per turn.
  The streams share an ordered writer on Ella interfaces 0 and 1.
  The default limit of 60 updates per second per head includes repeats.
  USB submissions cannot establish physical frame rate.
- [Scanout](../revdi/chimera/src/scanout.rs) tracks strips owed across
  three buffers per screen. Newer pixels can replace repeats. A failed
  write leaves the sequence uncommitted, marks a full repaint due and
  ends the session.

### Reducing CPU work on two screens

GPU comparison is the dual default. It checks changed strips on the
Radeon while retaining a CPU path for cursor-only updates. Use
`--comparison cpu` for the original baseline. Stock EVDI still copies
desktop pixels on the CPU in both cases.

`--dual --evdi-copy-rows 128` requires the separate
[copy-only EVDI module](gpu-evdi-copy-investigation.md#first-hardware-result).
Switching to it signs out the desktop. The launcher checks the module and
disabled batching before takeover, then resets batching during recovery.
It refuses the shared capture module. Only the single-screen batching
path has been tested live.

The launcher samples AMD Tctl, individual fan tachometers and the platform
profile in `thermals.json`. Use `monotonic_s` and `monotonic_ns` in
`events.jsonl` to isolate the worker interval from takeover and recovery.
Zero RPM is valid. Unavailable readings are null or absent.

## First live result

The one-minute trial on 24 December 2026 used EVDI 1.15.1, direct capture,
CPU strip comparison, separate cursor events and two Radeon 780M Vulkan
encoders. Both displays ran at 1920×1080 and 60 Hz.

| Output | Captures | GPU dispatches | USB submissions including repeats | Vulkan errors |
|---|---:|---:|---:|---:|
| Dell P2417H, head 0 | 1,962 | 1,343 | 2,428 | 0 |
| BenQ GL2460, head 1 | 1,964 | 1,105 | 1,374 | 0 |

The X11 connector names swapped during handback. EDID matching restored
the BenQ at +0+0, Dell at +1920+0 and primary laptop panel at +960+1080,
all at 60 Hz. Both peripheral drivers were bound afterwards. Neither
capture pool ran out of buffers.

### CPU and fan

The worker used 13.35 CPU seconds over 62.67 seconds including startup
and shutdown. Between the first and last health samples, the capture
threads accounted for 8.30 of 12.64 CPU seconds, including 8.16 seconds
in the kernel. During one 18.3-second interval, each thread published
285 frames. The Dell received 683 submissions including repeats. The BenQ
received none, yet its capture thread used 0.60 CPU seconds.

All 2,702 submitted updates with a fresh capture reported full-screen
damage. Under DisplayLinkManager a separate check found full-screen
rectangles in all 185 readable changes to `FB_DAMAGE_CLIPS`. An unchanged
framebuffer ID can still contain new pixels. Stock EVDI can defer a flip
acknowledgement until the grab completes, so skipping grabs risks stalling X11.

The AMD sensor averaged 20.53 W over 60 samples in Performance mode.
This run lacked CPU temperature and fan readings during the worker interval.

## Two-minute GPU comparison trial

The second trial on 24 December used
`--dual --comparison gpu --duration 120 --validation`, direct capture,
client cursors, stock EVDI and Power Saver. The Dell and BenQ recorded
5,372 and 5,535 GPU comparisons and 3,159 and 4,034 direct encoding
dispatches respectively. Neither reported Vulkan errors or pool exhaustion.

| Observation | First minute | Second minute |
|---|---:|---:|
| Mean CPU temperature (Tctl) | 49.7 °C | 51.7 °C |
| Fan range (both readings) | 1,986–1,992 RPM | 1,985–1,990 RPM |
| Vino CPU, % of one logical core | 30.4% | 42.0% |
| Capture threads, % of one logical core | 21.3% | 28.8% |
| Mean AMD device activity | 14.3% | 19.7% |
| Mean AMD device power | 8.87 W | 9.94 W |

The intervals approximate the 120 seconds before the stopping event.
CPU deltas use the nearest health samples. Over 11,936 grabs, capture
used 30.12 of 43.44 worker CPU seconds. The kernel accounted for 29.69
of those 30.12 seconds. During a 59.24-second interval the Dell used
8.61 capture CPU seconds to send 79.9 MB and the BenQ used 8.44 to send
1,725.4 MB. Each had 3,385 captures. The differing workloads and power
profiles prevent attributing a power or cooling difference to comparison
alone. Recovery verified DisplayLinkManager, the original desktop and
peripheral bindings.

## Evidence and limits

A slow-link simulation supplied frames every 16 ms with 23 ms writes.
Both heads received updates, the quiet output stopped sending and all
six buffers converged. Private Radeon checks compared 32 encoded strips
and six sets of 2,040 change flags with the CPU reference. Both encoders
rejected frames from the other pool. See [Phase 3](gpu-phase-3.md) for
hotplug, suspend and failure recovery.
