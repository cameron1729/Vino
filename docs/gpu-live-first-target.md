## First target

The supervised `vino-gpu-live` trial drives one Ella output at 1920×1080 SDR
with a 60 Hz link. It can generate a test pattern or capture a KDE/X11
desktop through EVDI. The desktop path caps updates at 60 per second.
Independent capture replaces one pending snapshot with the newest image.
Encoding and USB share a single frame in flight. A GPU error ends the trial
and triggers recovery.

See [Phase 1](gpu-phase-1.md) for supervision and [Phase 2](gpu-phase-2.md#first-live-result)
for the dual-display trial. The [managed service](gpu-daily.md) has a separate
installation procedure. These timed trials keep DisplayLink installed for
recovery and leave the kernel module and firmware in place.

### Previous live validation

The original test system used a Radeon 780M, EVDI 1.15.1, Ella `17e9:4307`
and a Dell monitor on head 0. Offline GPU verification covered 160 surfaces,
16,520 strips and 64 framed heads with zero Vulkan validation errors.

**Monitor activation.** The dock accepted the 1080p mode and EDID queries
while blanking remained enabled. Ella needs the carrier and two successful
picture presentations before releasing blanking and reasserting power
state 0. The corrected sequence omits unsupported post-carrier commits and
uses periodic status checks. Both pattern trials produced an image and
restored the displays without USB errors.

| Encoder | Duration | Update cap | Batches | Presentations |
|---|---:|---:|---:|---:|
| CPU | 10 s | 1/s | 11 | 13 |
| Vulkan | 60 s | 10/s | 595 | 597 |

The Vulkan trial recorded 1,190 GPU dispatches, 29,076 encoded strips and
zero validation errors. A stable sort using cached Ella band keys reduced
offline packing time for 2,040 strips from 6.56 to 0.44 ms with identical
wire bytes. The packing test excludes capture and USB.

**Window movement.** X11 geometry traces exposed a delay when the pointer
and window were both on the external display. During one such drag the
median capture, encode and USB time was only 4.91 ms, but some X11 pointer
queries took over half a second. EVDI can defer flip completion until
`GRABPIX`. Giving capture its own thread decoupled those acknowledgements
from the output timer and GPU and USB work.

| Capture | Pointer | Drag duration | Geometry changes | Updates with ≥128 changed strips | Median update interval |
|---|---|---:|---:|---:|---:|
| Original | Laptop | 5.87 s | 594 | 330 | 16.80 ms |
| Original | Dell | 2.81 s | 5 | 6 | — |
| Independent | Dell | 1.22 s | 86 | 46 | 16.65 ms |

**CPU use while waiting.** Truncating a positive fractional-millisecond
timeout caused repeated `poll(0)` calls until the capture deadline.
Rounding positive waits up preserved immediate wake-up for incoming events.
In an [empty-socket test](gpu-capture-wait-results.json) that cut polling
from over two million calls to 971 per two seconds and CPU use from
47.5% to 0.5% of one core.

| Desktop trial | Worker CPU, % of one core | USB MB/s | Batches/s |
|---|---:|---:|---:|
| Before rounding, 15 minutes | 72.6 | 18.77 | 55.9 |
| After rounding, 3 minutes | 38.4 | 18.76 | 57.2 |

Both runs enabled validation and restored the desktop. The longer run
submitted 50,408 batches from 63,239 captures and replaced 16,551 pending
images. These workloads differed and neither measured monitor presentation
or energy use. See the [live comparison](gpu-live-comparison-results.md)
and [idle measurements](gpu-idle-results.md) for later tests.

## Build and preflight

From the project root, build the release worker and run the read-only checks
for the default copied path and the optional direct path.

```bash
RUSTFLAGS='-C target-cpu=native' cargo build --manifest-path revdi/Cargo.toml -p vino-gpu-encoder --features live --release --locked
python3 tools/gpu/live-trial.py preflight --encoder gpu --source desktop --validation
python3 tools/gpu/live-trial.py preflight --encoder gpu --source desktop --capture direct --cursor client --validation
```

Preflight matches complete monitor EDIDs to the active X11 session and DRM
devices, checks the unmasked DisplayLink service and selects one Ella dock, an
existing EVDI card and the integrated Radeon. It checks Vulkan initialisation
without claiming USB or connecting EVDI. Use `--dock`, `--card` and `--device`
for explicit selections. Single-screen direct capture requires head 0 and
client cursor events.

The worker checks the Vulkan UUID, dock instance and available EVDI card
again. It checks the physical connector's EDID before activating a pattern or
connecting EVDI.

The `live` feature is opt-in. The `vino-gpu` benchmarks and verification
commands still operate offline.

## Controlled hardware tests

Save your work and use non-sensitive content. Both dock displays may go blank
while ownership changes. The laptop panel remains primary. By default, pattern
trials last one minute at 10 updates/second and the desktop trial lasts 15
minutes at up to 60 updates/second. Check the picture visually because a USB
submission timestamp cannot prove monitor presentation.

1. Run the CPU pattern and verify coloured bars, a black-and-white
   checkerboard and a moving orange block on one external monitor, followed by
   restoration of both original displays.
    ```bash
    sudo --preserve-env=DISPLAY,XAUTHORITY python3 tools/gpu/live-trial.py run --encoder cpu --source pattern
    ```
2. After the CPU trial succeeds, run the same pattern through Vulkan and
   verify matching colours, geometry, motion and restoration.
    ```bash
    sudo --preserve-env=DISPLAY,XAUTHORITY python3 tools/gpu/live-trial.py run --encoder gpu --source pattern --validation
    ```
3. After both patterns succeed, run the captured desktop and verify readable
   text, a visible cursor, selection, scrolling, window movement and a stable
   image when idle.
    ```bash
    sudo --preserve-env=DISPLAY,XAUTHORITY python3 tools/gpu/live-trial.py run --encoder gpu --source desktop --validation
    ```
4. Repeat a successful pattern trial, interrupt it with Ctrl-C and verify both
   displays return to their original arrangement.
5. Across at least three takeovers, verify dock audio/network bindings remain
   unchanged and each trial reports successful restoration.

The runner prints the path to its `/var/tmp/vino-live-*` log directory. Save
`events.jsonl` and `recovery.json` with your visual observations. Keep raw
logs private as they can contain display identifiers and session metadata.

`frames_submitted` counts successful frame batches, while `presentations`
counts the copies required for the dock's buffers. Encoding timing includes
planning and framing. USB timing includes submission framing and transfer
completion. Health records report process CPU seconds, cumulative submitted
bytes, all completed captures and `superseded_captures` replaced before
encoding. GPU totals include actual dispatch and strip counts, proving which
backend ran.

With the optional `--cursor client`, cursor-only movement can submit a frame
without capturing the desktop, provided X11 supplies a separate cursor plane.
Frame records distinguish `captured`, `cursor_events`, `damage_rects`,
`damage_pixels` and `cursor_composite_ms`. Damage pixels sum rectangle areas
and can count overlaps twice. Health records total captures and cursor events
separately. Neither capture counts nor successful USB submissions establish
visible window FPS. The single-screen copied path defaults to `--cursor evdi`.
In the original X11 trial, enabling client cursor events succeeded but none
arrived, and the DRM cursor planes were inactive.

For a compositor comparison, add `--no-compositor` to a short desktop trial.
This requires KWin X11 and temporarily suspends compositing, so effects and
transparency change on the laptop too. Recovery resumes compositing only if it
was active before the trial. It records the restoration obligation before
suspension, checks the resulting state, and continues display recovery even if
compositor restoration fails.

For movement diagnosis, add `--trace-motion` to a short desktop trial and
**verify** the difference between dragging wholly on the Dell and moving most
of the same window onto it while the pointer remains on the laptop.
`motion.jsonl` records X11 geometry-event receipt times and pointer positions
without window titles or pixel contents. The trace starts before the worker
connects EVDI, runs as the desktop account within the trial service's cgroup,
and stops with the trial before recovery. A `start` event confirms the X11
subscription. The trace logs pointer query duration because the diagnostic
itself can affect scheduling. Geometry events measure requests processed by
X11. Compositor rendering and monitor presentation occur later.

Frame records include `changed_strips`, strip-aligned `changed_bounds`, and
`monotonic_ns` at log emission after processing. These changes compare against
the last successful presentation and exclude retransmit-only work. They do not
classify cursor versus window pixels. `capture_sequence` identifies the
selected snapshot and `capture_age_ms` is its age when the encoder took it.
`capture_ms` measures that snapshot's capture and conversion on the worker,
including any wait for readiness. It overlaps other work and must not be added
to encoding/USB time as a sequential frame budget. The trace itself is
diagnostic and does not change capture pacing, encoding or the wire format.

Acceptance requires the automated checks, the 15-minute desktop test and
repeated restoration.

## Ownership and recovery

The Ella driver claims interface 0 for display transport and interface 1 for
runtime control. It never detaches kernel drivers, changes USB configuration,
claims the audio status endpoint on interface 2, resets the composite device
or uploads firmware. Audio interfaces 2–4 and Ethernet interfaces 5–6 retain
their original drivers.

The trial links the Rust EVDI client privately. Its capture thread opens an
existing selected card, selects its cursor policy before connecting, and
validates 32-bit XRGB/ARGB8888 capture before conversion. In copied mode, only
owned RGB buffers and events cross threads. The capture thread keeps the EVDI
handle.

The optional separate cursor path validates cursor bitmaps and restores a
clean desktop image before each composition so moved or hidden cursors leave
no trails. EVDI cursor coordinates already identify the bitmap's top-left. The
client does not subtract the hotspot again. In that mode the trial also stops
if the library cannot enable or map separate cursor events. Capture ioctl
failures propagate. The client waits for an outstanding reply after a timeout
to avoid issuing duplicate requests. A stopped or unresponsive capture thread
fails the trial, and external supervision still bounds a stuck ioctl during
shutdown.

Before stopping DisplayLink, the runner stages the worker and helpers in a
root-owned directory under `/var/tmp` and arms recovery in a transient systemd
unit. It keeps the original session and layout separate from trial progress.
It masks the service at runtime and checks that the previous owner has
released the dock and EVDI card.

The service allows 30 seconds for startup and requires progress from the main
loop every five seconds after readiness. A stuck worker gets a two-second
grace period. The runtime limit remains effective if the launching terminal
disappears. The `ExecStopPost` hook starts independent recovery with a
45-second limit, including when startup fails.

Recovery removes only the trial's mask, checks the service, USB and
peripherals, and restores matching displays as they return. It leaves a
replacement X11 session alone. `recovery.json` records `service_result`
separately from `recovery`. Only `complete` sets `restored` to true. Check
`missing` for outstanding displays, dock or session and `errors` for failed
checks.

Ctrl-C requests supervised shutdown. If the launching terminal is gone,
`systemctl list-units 'vino-trial-*'` identifies the running trial. Stopping
that exact unit invokes the same recovery. The runner never uses `remove_all`,
unloads EVDI or reauthorises the whole dock.

## Automated checks

```bash
RUSTFLAGS='-C target-cpu=native' cargo test --manifest-path revdi/Cargo.toml -p vino-gpu-encoder -p vino-chimera -p vino-driver --features vino-gpu-encoder/live --release --locked
RUSTFLAGS='-C target-cpu=native' cargo test --manifest-path revdi/library/Cargo.toml --release
RUSTFLAGS='-C target-cpu=native' cargo clippy --manifest-path revdi/Cargo.toml -p vino-gpu-encoder --features live --all-targets --no-deps --release --locked -- -D warnings
python3 -m unittest discover -s tools/gpu -p 'test_*.py' -q
python3 tools/gpu/live-trial.py self-test
python3 tools/gpu/compare-live.py self-test
revdi/target/release/vino-gpu verify
```

The supervision self-test needs a running user systemd manager. It starts
disposable mock processes, never accesses display devices, and never stops
DisplayLink.
