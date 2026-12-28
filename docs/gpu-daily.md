# Vino as the preferred dock driver

This experimental service targets one Ella `17e9:4307` dock, a Radeon 780M,
two 1080p60 monitors and the open laptop panel. It supports SDDM and one
registered KDE/X11 account. Vino drives the dock over USB and uses shared
GPU capture, GPU strip comparison and Vulkan encoding. It has **no session
time limit**.

The [installed service](#installed-correction) drove both monitors with a
temporary ABI 2 module. Cold boot with the persistent module, session
transitions and all-day stability still need hardware verification.

## Install and start

Setup runs as root, stages a patched kernel module and enables automatic
startup. Review the [kernel requirements](gpu-daily-module.md#boot-and-updates),
[privileges](#privileges-and-recovery) and [rollback](#stop-and-recover)
before installing. Use a trusted checkout.

With both monitors working on DisplayLink, unlock KDE and check the
[build dependencies](gpu-encoder.md#build). From the repository root,
build the worker and check setup as the desktop user.

```bash
RUSTFLAGS='-C target-cpu=native' cargo build --manifest-path revdi/Cargo.toml -p vino-gpu-encoder --features live --release --locked --bin vino-gpu-live
/usr/bin/python3 -I -S -B tools/gpu/install_daily.py setup --dry-run
```

If the checks pass, save your work, keep the lid open and run setup from
a terminal on the laptop panel.

```bash
sudo /usr/bin/python3 -I -S -B tools/gpu/install_daily.py setup
```

Setup learns the monitor identities, layout and Radeon identity once from
the working desktop. It installs a frozen copy in `/opt/vino-daily`, the
`/usr/bin/vino` launcher, two systemd services, a timer and a condition
on `displaylink-driver.service`. It checks the desktop as the logged-in user
and stages [the private EVDI module](gpu-daily-module.md) for supported boots
and kernel updates. Keep the vendor installation for recovery. Both drivers
use whichever EVDI module is loaded.

- With the verified temporary or persistent ABI 2 module already loaded,
  the two external monitors may briefly go dark. Wait for **Both screens
  ready** and **Setup complete**. The command exits and Vino keeps running.
- With the verified vendor module loaded, setup says **after reboot** and
  leaves the desktop on DisplayLink. Vino checks GPU capture and starts
  automatically at the next supported boot when SDDM becomes available.

Setup never unloads EVDI, signs out or reboots the laptop. A failed setup
can leave the inactive userspace package installed. Check status and fix the reported error before
retrying. A repeated setup can reuse the same verified private module.

## Everyday behaviour

- **Boot and plug-in.** A [systemd condition](../tools/gpu/daily_gate.py)
  reserves the registered Ella dock for Vino when the verified EVDI build
  is loaded. The vendor's existing USB rule can request its service, but
  the condition skips DisplayLinkManager. For an unsupported dock or kernel,
  the original service remains available.
- **Login and logout.** A worker runs under the SDDM account for the login
  screen. It stops when the login changes. A fresh worker runs under the KDE
  account with its own permissions. Expect a brief interruption at that boundary.
- **Lock and unlock.** The same KDE worker stays connected, blanks both
  outputs during the transition and refreshes from the new desktop state.
  Vino leaves the KDE lock and power settings alone.
- **Suspend and unplug.** Vino releases the devices and waits for the next
  eligible session, including an already locked KDE desktop after wake.
  The timer checks about every three seconds. Vino reopens free EVDI cards,
  verifies both physical monitors and restores the saved layout itself.
- **Failure.** A worker failure or hang triggers independent recovery after
  the devices are released. A stable graphical login that cannot be verified
  gets 30 seconds to settle before fallback. An absent dock, a text console
  or a known powered-off desktop does not start this countdown.
  DisplayLink stays in charge after fallback until a manual
  `sudo /usr/bin/vino enable` or the next boot. A pending recovery blocks a
  new takeover.

## Stop and recover

To stop early, cancel automatic startup and retry an outstanding handback,
run this from the laptop.

```bash
sudo /usr/bin/vino disable
```

If startup fails or either screen does not return, check the saved outcome
and journal. Leave any existing service mask in place for the recovery
helper to check. It only removes masks created by this run.

```bash
/usr/bin/vino status
journalctl -b -u vino-daily.service -u vino-auto.service -n 60 --no-pager
```

`vino status` shows both services, automatic opt-in, fallback, module status
and the latest session directory for the current boot. Login screen logs
stay private to SDDM and root. The temporary module and
the installed boot image have separate activation checks. An outstanding
session record is normal while running and prevents overlapping takeovers
during recovery.

## Re-enable, update or remove

After disabling it, run `sudo /usr/bin/vino enable` with the original dock
attached to start continuous operation and restore automatic startup.
For a single manual session with automatic startup disabled, use
`sudo /usr/bin/vino start`. An optional `--duration 120` ends that session
after two minutes. Time limits apply only to explicitly timed checks.

To update after source changes, disable Vino and repeat the
[build and setup steps](#install-and-start). A different boot helper or
EVDI patch requires separate module rollback first.

Disabling Vino restores the DisplayLink userspace driver. The boot module
remains installed. For full removal run the commands below and reboot at a
convenient time. The [module rollback instructions](gpu-daily-module.md#return-to-stock)
also describe how to request one stock boot. Diagnostic records are retained.

```bash
sudo /usr/bin/vino disable
sudo /usr/bin/python3 -I -S -B /opt/vino-evdi/daily_module.py uninstall
sudo /usr/bin/python3 -I -S -B /opt/vino-daily/install_daily.py uninstall
```

## What to verify

```bash
/usr/bin/vino report
```

The report summarises the latest session. Check the unprivileged worker,
per-monitor capture and encoder counters, validation errors, stale frame
ages, CPU for both worker and supervisor, thermal readings, memory and
descriptor trends. Per monitor, `mean_grab_ms` covers the successful capture
iteration including `mean_gpu_copy_ms`. After 60 copies, a mean grab longer
than one 60 Hz refresh raises `mean_grab_over_refresh`. This is a diagnostic
flag only. Frame age at encoder pickup starts after capture and cannot measure physical
monitor latency. The AMD sensor includes other device activity. A missing
sample is unknown. Review worker errors and the final handback separately.

In the [continuous desktop update](#continuous-desktop-efficiency),
`shared_capture_duplicates` counts copies for which the GPU proved that
visible background pixels were unchanged and the presenter could skip
processing the frame. These are included in `unchanged_captures`. Older
workers did not log the separate duplicate counter. Check
`validation_enabled` and `gpu_timestamps` before interpreting diagnostic
values. Disabled validation yields `validation_source: "disabled"` and a
null error count. An absent timestamp measurement is also null.

Logs under `/var/lib/vino-daily/run-*/` include display identifiers and
session metadata. Keep raw logs private. Each worker journal has a 32 MiB
cap, health samples are about ten seconds apart and routine frames are
omitted. The worker retains initial and recent samples across journal
rotation. Before each start, the supervisor keeps the eight most recent
recognised handbacks, leaving failed, unfinished or unfamiliar runs alone.

The eight-hour report field is a milestone only. Check the observed
interval, both outputs, resource trends and visual experience. Let normal
locking policy apply. A short session is still useful
evidence for the handback path. Verify real failures separately, with work
saved and a working laptop panel. Check peripherals, replug, suspend, a
planned cold boot and a kernel update before considering the service proven.

## Privileges and recovery

The [supervisor](../tools/gpu/daily.py) runs as root. Its
[broker](../tools/gpu/daily_broker.py) owns the recurring EVDI ioctls on
each card. Protocol 2 accepts only update requests, acquisition of a frame,
release of a non-zero token and cursor mapping offsets for bounded handles.
The worker receives events, reads the cursor bitmap and requests release
only after the GPU finishes its copy. A failed release invalidates the copy.
The supervisor opens only the selected EVDI files and one verified Ella USB file.
The USB interface mask permits claims on interfaces 0 and 1. Vendor device
requests still require a trusted worker. The selected session account receives those
handles and two private request sockets, without supplementary groups or
effective capabilities. The worker requires NoNewPrivileges, protects its
inherited handles from helper processes and checks hardware identity again.
The original DMA-buf can be writable. Only the trusted worker should handle
that buffer, and it uses it as a GPU copy source. The worker still has the
desktop user's access to their own session.

Systemd supervises the broker, which forwards only readiness and heartbeat
messages from the worker PID. The original state and recovery inputs stay
root-owned. Normal stop gives the worker three seconds to release the dock.
Systemd kills residual processes before running independent recovery. The
service honours the existing hardware lock. A takeover from a running
DisplayLinkManager also installs a temporary service mask. Direct starts
from free devices rely on the systemd condition. The EVDI guard limits an outstanding flip to one
second. Actual GPU or kernel hangs may still require external recovery.

## Validation on 28 December 2026

The release worker passed the continuous-mode check on both Radeon queues
with implicit synchronisation. Setup passed a dry run on the unlocked
desktop. A separate staged watcher recognised an already locked KDE session,
reported readiness and a heartbeat, and exited on request without changing
the displays. The release suites passed 224 Rust tests, six private Radeon
checks and 568 Python tests. Nine disposable systemd user units
covered normal exit, early failure, worker death, protocol error, startup
timeout, missed heartbeat, supervisor death, manual stop and stuck stop.
The tests used a simulated handback and checked that the device and frame
handles had been released. Both installed kernels built the candidate in
private unsigned DKMS trees. The earlier trial results cover different launchers.

```bash
/usr/bin/python3 -m unittest discover -s tools/gpu -p 'test_*.py'
/usr/bin/python3 -I -S -B tools/gpu/test_daily_faults.py --systemd
```

### First managed start

The service took over both 1080p displays from DisplayLinkManager in
KDE with the temporary ABI 2 module loaded and the persistent module
staged. After 70 seconds the two Radeon encoders had submitted 2,308
and 585 frames. All 2,297 captures used shared GPU copies, with GPU
comparison and zero Vulkan validation errors. Each output recorded one
long frame age. Boot, SDDM handover, lock, suspend, replug and live
fallback remain unverified with this service.

### Capture timing regression

The pointer, window drags and a moving test window all stuttered. At
1,111 seconds the Dell averaged 28.16 ms per completed capture and the
BenQ 24.41 ms, including just 0.85 and 0.82 ms for GPU copies. The
[earlier shared trial](gpu-shared-capture.md#dual-desktop-result) averaged
0.99 and 0.97 ms in total. USB submissions could continue at 60 Hz while
the desktop image repeated.

The original service acquired each frame in the supervisor and released
it in the worker. On Linux 7.0, [DRM ioctl dispatch](https://github.com/torvalds/linux/blob/v7.0/drivers/gpu/drm/drm_ioctl.c#L754)
calls [drm_file_update_pid](https://github.com/torvalds/linux/blob/v7.0/drivers/gpu/drm/drm_file.c#L426-L454).
Changing processes on one non-master file waits for an RCU grace period.
Both directions of that switch occurred on every frame. The timed trial
used one process throughout.

On the laptop, two private clients exercised the broker with read-only
DRM version queries on Radeon render files in place of EVDI ioctls, and
anonymous files in place of live buffers. Over 40 measured iterations per
client, the old sequence took 23.47 and 23.94 ms median. Keeping all three
operations in the supervisor took 0.115 and 0.108 ms. This isolated check
excludes actual GPU copies and delivery to the monitors.

The protocol 2 build passed 226 Rust tests, including a cross-language
socket test, and 574 Python tests. All nine simulated systemd handbacks
passed with the updated request sequence. The installer checks the worker
banner to catch a stale release binary before replacing the package.

### Installed correction

After handback and installation of protocol 2, the unprivileged KDE
worker used the Radeon 780M for shared capture and comparison. Over 40
seconds each screen completed 1,715 copies. Mean capture time was 1.11 ms
on the Dell and 1.15 ms on the BenQ, including 0.90 and 0.94 ms respectively
for the GPU copy. There were 2,063 cursor events, no validation errors or
exhausted pools, and one long frame age on the BenQ. These timings measure
capture latency. They cannot establish a constant physical frame rate.

### Continuous desktop efficiency

The initial protocol 2 worker processed 2,397 identical captures on the
BenQ in 40 seconds without sending any USB frames to that screen. Each
still needed a copy, a second GPU submission for comparison and a
presentation thread wake-up. Over 1,140 seconds the whole service used
53.1 CPU seconds, about 4.7% of one core.

Continuous mode now combines the [copy and equality check](gpu-shared-capture.md#unchanged-desktop-captures)
for quiet outputs. Continuous operation omits the Vulkan development
validation layer and GPU timestamp queries. Preflight and timed checks
retain both. Each worker still checks the actual GPU queue using private
buffers. The supervisor waits for heartbeat messages alongside the capture
sockets. It checks process status at most once a second, with immediate
socket hangup handling. A simulated two-second burst of 720 requests needed
two notification reads and three process checks including startup and exit.

The private Radeon 780M test used one 1920×1080 source, eight warm-up
frames and 64 measured frames per configuration, in forward and reverse
order. Each entry is a pair of means in milliseconds per unchanged frame.
All cases in this table reuse recorded commands.

| Capture and comparison | Validation | Timestamps | Thread CPU ms | Elapsed ms |
|---|---|---|---|---|
| Separate | On | On | 0.114 / 0.104 | 0.702 / 0.654 |
| Combined | Off | Off | 0.031 / 0.033 | 0.394 / 0.407 |

A further run with variable system load measured 0.377 / 0.128 CPU ms
for separate passes with diagnostics and 0.045 / 0.046 CPU ms combined
without them. With diagnostics off on both paths that run measured
0.166 / 0.068 CPU ms for separate passes. The private test includes
fence export, copy and comparison. It excludes the controller, EVDI,
USB transport and desktop workload. It cannot establish a reduction
in laptop watts, fan speed or total CPU compared with DisplayLink.

Reproduce the private test from the repository root with the following
command. It uses no monitor or USB device.

```bash
RUSTFLAGS='-C target-cpu=native' CARGO_BUILD_JOBS=1 nice -n 15 cargo test --manifest-path revdi/Cargo.toml -p vino-gpu-encoder --features live --release --locked --offline --lib quiet_desktop_cost -- --ignored --nocapture
```

The release passed 231 Rust tests, eight additional private Radeon tests,
578 Python tests and nine simulated systemd handbacks. Both pipelines
passed validated read-only preflight. The package check verified 22 files.

### First continuous update observations

Over the first 110 seconds both monitors received frames with validation
and timestamp queries disabled. There was no pool exhaustion, restart or
fallback. The Dell and BenQ averaged 1.35 and 1.40 ms per capture.
The BenQ skipped 1,540 of 1,782 second comparisons. Both frame ages over
50 ms occurred on the BenQ within ten seconds of readiness.

Worker and supervisor together averaged 2.46% of a core over 90.6 seconds.
The earlier build averaged 4.31% over 1,474 seconds with more activity.
For a closer comparison, four ten-second intervals with no BenQ submissions
were paired with intervals from the previous build. Within each pair, the
smaller capture, submission and USB byte rates were each at least 85% of
the larger rate. Across those pairs both builds averaged about 21 captures
and 41 submissions per second across the dock.

Worker threads used 1.82% of one core with combined comparison and 2.67%
with the previous build, about 32% less. Mean capture time was 1.47 and
1.40 ms respectively. The paired intervals exclude the supervisor because
its CPU samples are cumulative across the session. These short observations
cannot establish the effect on temperature, power consumption or fan speed.
