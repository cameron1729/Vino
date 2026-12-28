# GPU comparison and shared framebuffer capture

The dual launcher uses the Radeon for strip comparison and encoding by
default. Stock EVDI copies pixels on the CPU. Experimental shared capture
moves that copy to Vulkan. The [first live trial](#dual-desktop-result)
passed on both monitors with the temporary ABI 2 module on 28 December 2026.

| Supervised trial | Copy into Vino | Strip comparison | Encoding |
|---|---|---|---|
| `--dual` | CPU via EVDI | GPU | GPU |
| `--dual --comparison cpu` | CPU via EVDI | CPU | GPU |
| `--dual --capture shared --validation` | GPU via ABI 2 | GPU | GPU |

The [managed daily service](gpu-daily.md) uses shared GPU capture with
an unprivileged worker and a privileged supervisor. Preflight and timed
checks enable Vulkan validation and timestamp queries. The default
continuous session omits both. The daily worker can stay connected through KDE
lock cycles and start on an already locked desktop. The shared trial
launcher stays capped at two minutes.
Single-display direct and copied trials keep their existing defaults.
Single-display shared capture requires the same checks as dual shared capture.

## Dual desktop result

The Radeon 780M copied all 6,499 full frames in the one-minute desktop trial.
The Dell and BenQ recorded 3,249 and 3,250 GPU copies respectively. Each
imported one framebuffer. Both used GPU comparison and native encoding, with
zero CPU repairs, pixel uploads, pool exhaustions or Vulkan validation errors.
The worker exited successfully and DisplayLinkManager resumed with the saved
three-screen layout. The temporary EVDI module remained loaded.

The [trial counters](results/gpu-capture-20261228/dual-live.json) show
**90.5% less capture-thread CPU time per capture** than in the earlier
[direct trial](gpu-phase-2.md#two-minute-gpu-comparison-trial). Both runs
used Vino with GPU comparison, GPU encoding, client cursors and validation.

| Between first and last health samples | Direct, 24 Dec | Shared, 28 Dec |
|---|---:|---:|
| Time observed | 119.84 s | 60.27 s |
| Captures on both screens | 11,936 | 6,456 |
| Capture CPU time, user + kernel | 0.43 + 29.69 s | 0.98 + 0.57 s |
| CPU time per capture | 2.52 ms | 0.24 ms |
| Capture threads, % of one logical core | 25.13% | 2.57% |
| Whole Vino worker, % of one logical core | 36.25% | 9.41% |
| USB traffic | 24.43 MB/s | 12.48 MB/s |

Capture CPU time sums both capture threads. The health interval excludes
startup and shutdown, so it covers fewer copies than the final counters.
The two manual workloads differed. USB traffic was roughly half as high
in the shared run, so the change in whole-worker CPU cannot be attributed
to the copy path alone.

The earlier run used Power Saver. This run used Performance and started at
77.25 °C with the fan already at 3,781 RPM. The final readings were 74.75 °C
and 3,778 RPM. These samples include handover and recovery. They cannot
establish a change in heat, fan noise or power caused by Vino.

## Dual copy measurement

On the Radeon 780M the GPU path cut **calling-thread CPU time per full copy
by 90%** across [three paired runs](results/gpu-capture-20261228/dual-private.json).
Each run used two concurrent 1920×1080 capture threads, each with eight warmups
and 64 measured pairs. Each pair copied the same 8,294,400 bytes in alternating
order into the same pool. A separate GPU producer supplied fresh content.

| Mean per full copy | Calling thread CPU | Elapsed |
|---|---:|---:|
| CPU memory copy alone | 1.006 ms | 1.005 ms |
| CPU copy including DMA-buf access synchronisation | 1.014 ms | 1.016 ms |
| Vulkan copy including fence export and wait | 0.101 ms | 0.563 ms |

Timing excludes producer work, initial imports, pixel checks, pool management,
EVDI, Xorg, other driver threads and USB. The CPU reference copies a mapped
private allocation. The earlier [live capture profile](gpu-phase-2.md#two-minute-gpu-comparison-trial)
includes other work in the kernel. These figures do not establish a percentage
saving for the whole driver, laptop power, heat or fan speed.

Every measured frame matched every visible byte and retained zero codec
padding. The separate validation pass checked small updates, scrolling and
motion, including eight GPU comparisons and ten three-strip Ella encode
batches against CPU references per run. No Vulkan validation errors occurred.

Reproduce the test without changing drivers or displays from the Vino root.

```bash
RUSTFLAGS='-C target-cpu=native' cargo test --manifest-path revdi/Cargo.toml -p vino-gpu-encoder --features live --release --locked --offline --lib dual_shared_benchmark -- --ignored --nocapture
```

## GPU comparison

The comparison shader reads the previous and current immutable native capture
slots. One workgroup compares each 64×16 strip and returns one changed/not-changed
word. Logical RGB includes the corresponding immutable cursor snapshot. Unused X
bytes, stride padding and invisible codec rows retain the CPU comparator's
semantics. Desktop pixels are neither converted to RGB888 nor uploaded into a
second encoder input allocation.

The CPU applies the returned flags to the existing revision tracker. The tracker
continues to describe the last consumed logical input, while scanout separately
tracks successful delivery, retransmission debt and cached encoded bodies. A
failed comparison does not advance revisions. Missing baselines and resets still
establish a full keyframe.

For cursor-only updates the CPU compares just the old and new cursor
footprints because the background allocation is unchanged. This skips GPU
comparison. Both native leases remain alive until comparison finishes.
The previous lease is released before encoding and USB transmission.

## Shared framebuffer capture

The existing direct path eliminates a userspace snapshot and RGB conversion, but
EVDI still copies the desktop into a mapped capture slot. Shared capture instead
leases the compositor's framebuffer and imports its DMA-buf into Vulkan. A GPU
buffer transfer copies the visible rows into the same four-slot capture pool.

This still transfers desktop pixels. It moves that transfer from the CPU to the
GPU and preserves an owned, immutable destination for comparison and encoding.
There is no CPU desktop copy or RGB conversion in the shared copier. Cursor
texture uploads remain separate and are counted separately.

Each display has an independent capture thread, command pool and fence.
The thread shares its encoder's Vulkan queue and releases the queue mutex
before waiting. The copy targets an exclusively leased buffer. A barrier
makes its contents visible to comparison and encoding. Full frames skip
per-row repair tracking. Partial updates on the stock path retain it.

### Unchanged desktop captures

The managed desktop uses a Vulkan compute pass to copy XRGB pixels and
compare visible RGB with the most recent completed capture on that
display. A four-byte flag records any difference. The shader ignores
row padding and the X byte, and compares the background underneath the
cursor as well. Private tests cover both 7,680 and 8,192 byte input
pitches, changes to a single bit at either end of the image and a return
to identical frames. Timed managed sessions run this path with validation.
The ordinary trial launcher keeps the separate copy and comparison.

Only an acknowledged, identical copy with a valid queued or consumed
baseline may skip publication. The existing baseline stays pinned.
Changing the cursor and repaying any outstanding dock buffer updates
still schedule video independently. A lock, unlock, power transition
or modeset requires a fresh image. A changing background reverts to
ordinary copies for seven frames before trying the combined pass again.
These frames all follow the usual comparison and presentation path.
There is no change to the refresh limit or lease acknowledgement timing
rules. The private probe checks both transfer and compute dependencies
on AMDGPU before accepting desktop buffers.

Each destination slot can reuse its transfer command after the fence
completes. The combined pass also checks both destination and baseline
buffer identities. Evicting an import invalidates recordings referencing
it. See the [private measurements](gpu-daily.md#continuous-desktop-efficiency).

### ABI 2 and synchronisation

Only the privileged connected painter can acquire the original AMDGPU
DMA-buf, a sync file for earlier writers and an acknowledgement token.
For managed sessions the supervisor acquires on the same open DRM file as
the worker and passes the two descriptors over a private socket. After
the GPU completes its copy, the worker asks the supervisor to issue RELEASE.
The kernel privilege checks are unchanged. The descriptor can be writable.
Keep it private to the worker. The worker reads the source using either
a transfer or a compute shader. Each head retains up to eight
imports and their files, so a recycled inode cannot reuse a stale import.
The kernel and worker check linear single-plane XRGB8888 at 1920×1080,
zero offset, 7,680–8,192 byte pitch and bounded allocation padding. Both
active EVDI primary planes reported a 7,680 byte pitch, zero offset and
linear XR24 in a read-only check. The worker checks exporter flags and size
on import. Producer behaviour still depends on implicit synchronisation.

The worker checks the integrated RADV device and inspects each new buffer's
creation flags through a separate DRM file. It refuses explicit synchronisation,
ambiguous devices and unsupported allocations. On each queue a private copy
must expose a pending fence to a subsequent writer, complete and return the
correct bytes. Failure aborts preflight. See the
[queue check](../revdi/gpu-encoder/src/gpu/shared_capture/sync_probe.rs)
and AMDGPU's [dependency selection](https://github.com/torvalds/linux/blob/v7.0/drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c#L1155-L1167)
and [fence publication](https://github.com/torvalds/linux/blob/v7.0/drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c#L1266-L1282).
Both clients must honour implicit synchronisation on that reservation.
CPU writers and producers that bypass the reservation are unsupported.
The probe cannot establish how Xorg writes the real buffer.

On each capture Vino waits for the producer, copies the visible rows, waits
for Vulkan completion and releases the token before publishing the snapshot.
If release fails, Vino discards the image. Expiry acknowledges the pending
flip after one second. A retained file no longer holds a software fence
on the desktop. A GPU hang still depends on graphics driver recovery.
The [VT notifier is atomic](https://codebrowser.dev/linux/linux/drivers/tty/vt/vt.c.html#250),
so it invalidates the image immediately and leaves acknowledgement to release,
a modeset or the timer.

### Module switch and desktop recovery

The ABI 2 switch completed without fallback. The Dell and BenQ exchanged
connector names after login. Their EDIDs, positions, modes and refresh rates
still matched the saved layout. The worker verified the Radeon synchronisation
probe on both queues and passed dual shared preflight.

If Plasma shows black wallpaper on all three displays after a switch, check
the Activity Manager journal in the logged-in user's terminal. During the
first switch X11 authorisation failed, leaving Plasma with three screens and
zero desktops. Starting the failed service after login restored the desktops
and panel.

```bash
journalctl --user -b -u plasma-kactivitymanagerd.service -n 20
systemctl --user start plasma-kactivitymanagerd.service
```

### First ABI 2 dock trial

The [isolated build](results/gpu-capture-20261228/kernel-build-report.json)
passed 69 host checks with simulated kernel primitives under ASan and UBSan.
The candidate matched the companion module sources and passed read-only
preflight on `7.0.0-44-generic`. The installed source version was
`12258322BFFCAAE41410871`. Stock dual preflight accepted GPU comparison and
the CPU override. Both shared modes refused the stock module before takeover.

**The temporary module switch signs out the desktop.** Save work first,
keep the lid open and use the laptop terminal. Start from a working SDDM
and KDE/X11 setup on stock EVDI with DisplayLinkManager driving both
monitors. Build the [live worker](gpu-live-first-target.md#build-and-preflight).
Use unpatched EVDI 1.15.1 sources, the running kernel's headers and GCC 13.
Rebuild after kernel or source changes. The worker rejects ABI 1.

1. From the Vino root, prepare an isolated build in a new directory and
   check the current setup. The default source is `/usr/src/evdi-1.15.1`.
   These commands do not install or load a module.

   ```bash
   python3 tools/gpu/prepare-evdi-shared.py --output gpu-artifacts/evdi-shared
   python3 tools/gpu/evdi-module-trial.py preflight --build gpu-artifacts/evdi-shared
   ```

2. When ready to sign out, switch to the temporary module.

   ```bash
   sudo --preserve-env=DISPLAY,XAUTHORITY python3 tools/gpu/evdi-module-trial.py switch --build gpu-artifacts/evdi-shared
   ```

3. After logging back in, return to the Vino root. Check that both normal
   desktops work. Expect phase `complete`, ABI `2`, batching `0`, active
   services and loaded source version `325B3E6F728B1837DC1F897`.

   ```bash
   python3 tools/gpu/evdi-module-trial.py status
   python3 tools/gpu/live-trial.py preflight --dual --capture shared --validation
   ```

4. With successful preflight, try a one-minute desktop session. Move a window
   and scroll on both outputs. Use non-sensitive content. Avoid lock, sleep
   and cable changes. Ctrl+C requests recovery early.

   ```bash
   sudo --preserve-env=DISPLAY,XAUTHORITY python3 tools/gpu/live-trial.py run --dual --capture shared --validation
   ```

The launcher checks each output for GPU copies and native encoding, comparison
activity when needed, zero desktop uploads, zero CPU repairs and zero validation
errors. Inspect `events.jsonl` for per-head totals and check both desktops after
restoration. A short trial cannot establish all-day reliability.

The trial restores DisplayLinkManager and the layout. The temporary EVDI module
remains loaded. Reboot to load the installed version or save work and use
`sudo --preserve-env=DISPLAY,XAUTHORITY python3 tools/gpu/evdi-module-trial.py restore`,
which also signs out. The module helper's `restore-layout` action can recover
saved positions after login.

## Historical private-memory results from October 2026

The Radeon 780M replay compared copied capture, the older direct/hash path, CPU
native revisions and GPU native revisions. Each sample used eight warmup frames
and 32 measured frames, with three rounds and reversed path order in the middle
round. The table shows mean process CPU milliseconds per frame for the two
revision paths.

| Input | CPU comparison | GPU comparison | Replay CPU reduction |
|---|---:|---:|---:|
| Repeated identical captures | 0.871 | 0.779 | 10.6% |
| Small changing region | 0.505 | 0.090 | 82.2% |
| Scrolling | 3.238 | 3.156 | 2.5% |
| Moving colours | 1.890 | 1.781 | 5.8% |
| Full-screen noise | 4.294 | 4.374 | −1.9% |
| Cursor movement with repeated captures | 1.384 | 0.889 | 35.7% |
| Cursor movement without captures | 0.0247 | 0.0239 | Approximately unchanged |

The totals include simulated capture writes, comparison, planning, GPU encoding
and framing. They exclude EVDI kernel work, the compositor, USB transport and the
physical display. Identical captures are not a quiescent desktop with no capture
events. The replay cannot quantify whole-driver CPU, power or temperature changes.

The benefit depends on the input. The CPU can stop reading a strip after finding
its first difference, which makes broadly changing images cheap to compare. GPU
comparison saves considerably more CPU when most pixels remain unchanged. It
also adds submission and waiting time. Mean elapsed time increased from 0.872 to
1.168 ms for identical captures and from 5.295 to 5.589 ms for scrolling. Small
updates improved from 0.640 to 0.478 ms. These measurements support retaining an
explicit choice while the live behaviour is evaluated.

All 78 samples matched framed output fingerprints, output byte counts and encoded
strip counts. The native paths recorded zero desktop upload and snapshot bytes.
The cursor-only GPU path recorded zero GPU comparison dispatches.

Raw [replay results](results/gpu-shared-capture-20261021/gpu-comparison-replay.json)
and the [summary](results/gpu-shared-capture-20261021/gpu-comparison-summary.json)
retain per-stage times and comparison dispatch counts.

### DMA-buf copy checks

The private DMA-buf test exports Vulkan allocations, imports them through the
shared copier and checks every visible byte against the source. It exercises a
padded 128×33 image with a nonzero source offset and different source/destination
pitches, plus packed 1920×1080 input. Destination row padding and invisible rows
must remain zero.

The test completed **24 copies**, reused **two imports**, compared GPU encoding
against the CPU codec twice, and checked **22 GPU comparisons** against CPU pixel
comparison after copying. Vulkan validation reported **zero errors**. This checks
the transfer-to-comparison/encoding barriers as well as copy contents.

In a follow-up test with a GPU producer, four distinct GPU fills
release the exported allocation to the FOREIGN queue family before the shared
copier acquires it. Repeated copies through the cached import observed every new
pattern exactly and preserved codec padding. The expanded test completed **28
copies**, including these **four GPU-produced captures**, with zero validation
errors. Its [GPU-producer report](results/gpu-shared-capture-20261021/private-dma-gpu-producer-validation.json)
checks GPU cache visibility across that ownership boundary. The producer's Vulkan
fence was already complete before each copy, so this does not test the kernel's
compositor lease or sync-file wait.

Without validation, the 1080p transfer averaged **0.062 CPU ms** and **0.532 elapsed
ms** across ten measured copies after two warmups. Timing includes cached import
lookup, command recording, submission and completion waiting. It excludes fixture
generation, byte checking, EVDI ioctls and compositor lease coordination. It is
not a matched comparison with the live EVDI CPU copy.

The [validation report](results/gpu-shared-capture-20261021/private-dma-copy-validation.json)
and [performance report](results/gpu-shared-capture-20261021/private-dma-copy-performance.json)
record the device, validation setting, case counts and timings. These tests use
private allocations and cannot establish the correctness of the compositor's
lease, proxy or recovery behaviour.

## Archived ABI 1 validation and build

The October [validation summary](results/gpu-shared-capture-20261021/validation.json)
covers 83 Chimera tests, five native-revision integration checks, 16 EVDI
client tests, seven GPU library checks, two worker argument checks and
132 Python tests. The GPU also matched 71 independent scalar pixel comparisons.

The [build report](results/gpu-shared-capture-20261021/kernel-build-report.json)
records the original and candidate modules and 47 host fault-injection and
lifetime checks under ASan and UBSan. Both modules built in isolation.
Direct preflight passed on the original module and shared capture refused
it before takeover. These tests never loaded the ABI 1 candidate. The
[dual desktop trial](#dual-desktop-result) used ABI 2.

The [build manifest](results/gpu-shared-capture-20261021/build-manifest.json)
preserves the binary and source fingerprints. See [results provenance](results/README.md)
for the published files and omitted machine identifiers.
