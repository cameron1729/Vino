# Phase 3 — Desktop events and recovery

These tests exercise the bounded [dual-display trial](gpu-phase-2.md)
on KDE/X11 with **stock EVDI**, direct capture, Radeon GPU comparison
and Vulkan validation. The [managed daily service](gpu-daily.md) uses
different capture and recovery paths. The results below cover the
December 2026 trials with the Dell P2417H and BenQ GL2460.

## Before testing

- Start with DisplayLinkManager active and follow the
  [build and preflight instructions](gpu-phase-2.md#check-the-desktop).
  Run each test separately from the repository root. The `preflight`
  commands check readiness without changing the displays.
- Save work, keep the lid open and run the commands in a terminal on the
  laptop. The external screens can go dark during takeover and handback.
  Use non-sensitive content. A disconnected dock or failed worker may
  leave the last visible image on a monitor.
- Wait for **Both screens ready** before each physical action. Ctrl+C
  requests early recovery. Check the last action in `events.jsonl` and
  the independent [recovery report](gpu-phase-1.md#recovery) in
  `recovery.json`. A failed test can still recover successfully.
  Keep raw logs private because they contain display identifiers.

Each monitor uses three rotating buffers. A full refresh starts with a
new 2,040-strip image and requires three presentations per monitor.
Timings below measure software events and dock submissions. Inspect the
panels separately for signal loss, delayed wake or stale pixels.

## First physical check

Test one video cable while leaving the dock, laptop and BenQ connected.

```bash
sudo --preserve-env=DISPLAY,XAUTHORITY python3 tools/gpu/live-trial.py run --dual --comparison gpu --duration 90 --validation
```

1. Move a window on the BenQ. Unplug only the Dell video cable.
2. Keep moving the window on the BenQ. After about ten seconds reconnect
   the Dell to the same port, even if Vino has stopped.
3. Check that the Dell returns with current content on the right and the
   BenQ remains usable on the left **before** Vino hands back the displays.
   Confirm the original layout and peripheral operation after recovery.

## Dell cable result

Times start at `dual_ready` in the 90-second trial.

| Time | Observation |
|---|---|
| 17.04 s | Ella reported a downstream change. The BenQ answered its identity check. |
| 18.43 s | After three missed Dell replies, Vino removed only the Dell. |
| 19.24–19.37 s | Vino blanked and re-enabled the BenQ while KScreen reconfigured the two remaining outputs. |
| 44.79 s | The original Dell EDID matched again. Vino reconnected the output at 44.86 s. |
| 45.47 s | The Dell had received three submissions including a fresh full frame. The subsequent X11 layout check passed. |
| 90.02 s | Vino began normal shutdown. Both encoders reported zero Vulkan validation errors. |

During the 26.43-second absence, the BenQ received 687 updates, including
572 content changes. The Dell received none. The BenQ blank and enable
events were 134 ms apart, with 161 ms between surrounding submissions.
The Dell received 732 updates after reconnect, starting with a full frame.
The same worker handled the reconnect. Recovery verified the original
three-screen layout and DisplayLinkManager.

## Display sleep and wake

X11 power management (DPMS) must be enabled with displays on. This test
blanks **all three screens**, including the laptop panel, while the
computer stays awake. The helper records a pending wake before power-off
so recovery can retry from the same active, unlocked session.

```bash
python3 tools/gpu/live-trial.py preflight --dual --sleep-wake --comparison gpu --validation
sudo --preserve-env=DISPLAY,XAUTHORITY python3 tools/gpu/live-trial.py run --dual --sleep-wake --comparison gpu --validation
```

Leave the keyboard and mouse untouched. About six seconds into the
40-second trial, the helper requests eight seconds of display sleep.
Input can wake X11 early. After automatic wake and both repaints, move
a window on each external monitor. Lock or suspend ends this test.
Check `sleep-wake.json` for the original identities and layout.

The worker recorded no new captures or video bytes over 7.11 seconds
of blanked samples. The following times start at the X11 wake request.

| Monitor | First full frame | All three buffers | Identity confirmed |
|---|---:|---:|---:|
| Dell P2417H | 626.5 ms | 711.5 ms | 756.9 ms |
| BenQ GL2460 | 612.1 ms | 700.2 ms | 809.5 ms |

Both initial images covered all 2,040 strips. The layout check passed
at 1.64 seconds. The worker sent 703 further updates to the Dell and
93 to the BenQ after wake. Both encoders passed Vulkan validation and
recovery restored all three screens at 60 Hz.

## Laptop suspend and resume

This trial accepts one manual suspend. It keeps both EVDI connections
open to preserve the layout. The launcher never initiates suspend or
changes the KDE locking policy.

```bash
python3 tools/gpu/live-trial.py preflight --dual --suspend-resume --comparison gpu --validation
sudo --preserve-env=DISPLAY,XAUTHORITY python3 tools/gpu/live-trial.py run --dual --suspend-resume --comparison gpu --validation
```

1. Choose **Sleep** in KDE after readiness. Leave everything connected.
2. After about ten seconds wake the laptop. Verify the lock screen on
   both external monitors and check that no previous desktop pixels flash.
3. Wait about ten seconds before unlocking. Check the pointer and window
   positions, then let the 90 seconds of awake time expire.

The desktop checks `CanSuspend`. The service tests whether it can obtain
a logind delay before takeover. The watcher holds its own delay until
`PrepareForSleep(true)` causes Vino to stop video, blank both outputs and
release USB. On wake the helper requires one successful kernel suspend,
the original active session with KDE locked, the same port and dock,
both EVDI cards and saved peripheral bindings. A new USB address requires
the same dock serial. Vino rechecks both EDIDs before restoring video.

In `suspend-resume.json`, `park_ms` covers blanking and USB release.
`resume_ms` covers resume notification through the lock screen refresh on
both heads. Compare the wake record with `recovery.json`. Preparation
failures before worker startup appear in `prepare-error.json`.

### First suspend launch

An early service check combined permission to initiate suspend with the
ability to delay it. That failed in `ExecStartPre` under a different
login context. The service now tests the delay directly. A denied delay
still blocks takeover.

### Physical suspend result

The first full s2idle cycle retained both EVDI connections. Visual
inspection found no previous desktop flash on wake. Window positions
survived unlock.

| Event | Worker timing |
|---|---:|
| Sleep notice to blanking and USB release | 4.1 ms |
| Resume notice to first full Dell frame | 1,879 ms |
| Resume notice to first full BenQ frame | 1,892 ms |
| Resume notice to all six lock buffers refreshed | 1,967 ms |
| Unlock notice to all six desktop buffers refreshed | 94 ms |

The original wake report was incomplete because restoring the saved
state during handback overwrote the wake record. Recovery now stores
wake measurements separately from the protected snapshot and retains
independent KDE timestamps.

### Sleep pipe repair result

The DisplayLink sleep hook can create a regular file containing a
two-byte wake message at `/tmp/PmMessagesPort_in` while DisplayLinkManager
is stopped. The supervisor checks both sleep pipes before takeover,
saves recognised messages during recovery and verifies both FIFOs after
handback. Unexpected files are left alone.

For a stale sleep pipe, the following command performs supervised
handback without a video worker. It can interrupt both dock displays.

```bash
sudo --preserve-env=DISPLAY,XAUTHORITY python3 tools/gpu/live-trial.py repair-sleep
```

The standalone repair restored both root-owned FIFOs and the original
layout. The subsequent suspend test also exercised automatic preservation
of a stale wake message.

### Wake timing and automatic pipe repair

A 9.257-second gap on resume exceeded the normal four-second watcher
timeout before logind signalled wake. While USB is released, Vino now
waits up to 20 seconds for that signal with a 25-second service watchdog.
Watcher loss still ends the trial. The worker sends no video until the
session is verified. The normal four-second heartbeat and 12-second
watchdog resume before Vino checks the locked session and reopens USB.

### Idle USB replies after wake

Out-of-order replies during a static lock screen exposed a dependency
on video submissions to dispatch libusb completions. The worker now
polls libusb without blocking while an identity request is outstanding
and its callback queue is empty. It yields on an empty poll. A regression
test covers this sequence with the existing 64-reply drain limit,
250 ms deadline and exact counter and EDID checks.

### Verified suspend and resume

The 28 December retest completed 90 seconds of awake time and one kernel
suspend. Vino released USB in 4.0 ms, refreshed all six lock buffers
within 2.014 seconds of resume and kept both heads active across a
17-second interval without video. All six desktop buffers refreshed
within 97 ms of unlock. Both reports contained the same wake record.
Recovery saved the hook message, verified both FIFOs and restored
DisplayLinkManager and all three screens. No Vulkan validation or capture
pool errors occurred. This run did not reproduce the out-of-order reply.

## Screen lock and unlock

Choose the expected ownership behaviour before testing.

| Option | Behaviour |
|---|---|
| `--lock-check` | End the Vino worker on lock and verify DisplayLinkManager takes over while KDE remains locked. |
| `--lock-cycle` | Keep both cards connected through one manual lock and unlock. |
| `--repeat-lock` | Use the same worker for two lock cycles, with manual or idle activation on the second. |

### Keep Vino connected through lock and unlock

```bash
python3 tools/gpu/live-trial.py preflight --dual --lock-cycle --comparison gpu --validation
sudo --preserve-env=DISPLAY,XAUTHORITY python3 tools/gpu/live-trial.py run --dual --lock-cycle --comparison gpu --validation
```

Lock once using the KDE shortcut after readiness. A brief black picture is
expected. Check for lost signal, stale desktop pixels and the lock screen
on each monitor. Wait about ten seconds, unlock, check the pointer and
window placement, and let the one-minute timer expire.

On a lock warning the watcher invalidates pending video. Vino blanks both
heads without changing modes and continues acknowledging EVDI updates.
After KDE confirmation it discards queued and in-flight captures, starts
a new comparison history and requires fresh pixels on both screens.
Unlock also requires a new capture and full repaint. Missing confirmation,
a stalled repaint or session loss triggers recovery.

`lock-cycle.json` checks independent KDE events, worker phases, per-head
deliveries, layout, service ownership and recovery. `hidden_ms` measures
the interval from hiding the desktop to the end of the lock refresh,
including any time spent showing the optional glyph.

### Connected lock cycle result

On 27 December the worker held both EVDI cards for the entire minute.
The monitors retained signal and no stale pixels were observed. Vino
submitted no video during the 973 ms between hiding the desktop and
KDE confirmation. Times below start at the corresponding KDE event.

| Transition | First full Dell image | First full BenQ image | Both sets of three buffers refreshed and transition complete |
|---|---:|---:|---:|
| Lock | 28.7 ms | 17.4 ms | 87.0 ms |
| Unlock | 34.1 ms | 20.3 ms | 84.4 ms |

Both encoders passed validation. DisplayLinkManager became active 1.01
seconds after worker exit. EVDI logged a double connect warning per card
during handback. Recovery verified all three screens.

### Repeated and automatic locking

Automatic locking must already be enabled. Pause video and leave
presentation mode. The short test temporarily changes the KDE 5
`[Daemon]` timeout to one minute. It preserves the password and grace
settings. Independent recovery restores the original value or removes
the override for an inherited value, including after interrupted startup.

```bash
sudo --preserve-env=DISPLAY,XAUTHORITY python3 tools/gpu/live-trial.py run --dual --repeat-lock idle --one-minute-lock --comparison gpu --validation
```

1. At **Both screens ready. STEP 1 of 2**, lock manually. Wait ten
   seconds after both lock screens appear, then unlock.
2. Leave all input untouched for one minute. Let KDE activate the second
   lock automatically. A second manual lock invalidates the idle check.
3. Wait another ten seconds before moving the pointer. Verify KDE
   requires authentication, then unlock. Check both desktops. Handback
   starts five seconds after the second refresh.

The short trial ends after 150 seconds if the sequence fails. Omitting
`--one-minute-lock` preserves existing settings and allows 20 minutes.
`--repeat-lock manual` tests two manual cycles over two minutes.
Both accept `--lock-glyph`.

Check `idle_timeout_restored_s` in `recovery.json` when the setting
changed. `repeat-lock.json` correlates activation and deactivation with
fresh frames, ownership and layout. KDE does not expose the cause of
activation, so the idle check compares X11 inactivity and time since the
first unlock with the configured timeout. An early test dismissed after
4.79 seconds without a password. The revised check requires ten seconds
of automatic activation. Only a manual check can verify authentication.

### Two-lock result

On 28 December the second lock followed 60,001 ms of X11 inactivity.
Authentication was required. The same worker refreshed all six buffers
after each transition. No Vulkan validation errors occurred. Recovery
restored the inherited 15-minute timeout, all screens and both sleep
pipes. Refresh timings start at KDE activation or deactivation.

| Cycle | KDE active | Both lock images refreshed | Both desktops refreshed |
|---|---:|---:|---:|
| Manual | 19.67 s | 99.8 ms | 81.1 ms |
| Automatic | 19.86 s | 90.3 ms | 88.3 ms |

### Themed lock pointer

A fixed lock pointer prevented application images such as drag previews
from remaining on screen but ignored the active theme. The session
helper now loads the standard `left_ptr` with libXcursor before takeover.
It never samples the active application cursor. The launcher validates
dimensions, hotspot and pixels, falling back to the built-in arrow if
the theme is unavailable. The lock report checks the worker selection.

The worker converts premultiplied pixels to straight ARGB and preserves
transparent padding. The arrow follows pointer movement while locked.
Unlock restores the latest application shape. Check tip alignment over
controls because EVDI supplies the top-left position without a separate
hotspot.

A 32×32 Breeze image with hotspot (4, 4) survived an alpha round trip,
including 191 translucent pixels. CPU and GPU encoding matched. In a
manual lock trial the worker selected that image and completed both
refreshes within 95 ms of their KDE events. No cursor movement was
recorded during lock, so tip alignment remains unverified.

### Optional lock glyph

To display a vermilion 密 on black during lock, install Fontconfig,
ImageMagick and the `HYDiShengYingXiongTi` font for the desktop account.
The launcher renders the image locally before takeover.

```bash
python3 tools/gpu/live-trial.py preflight --dual --lock-cycle --lock-glyph --comparison gpu --validation
sudo --preserve-env=DISPLAY,XAUTHORITY python3 tools/gpu/live-trial.py run --dual --lock-cycle --lock-glyph --comparison gpu --validation
```

Follow the [single lock procedure](#keep-vino-connected-through-lock-and-unlock).
The worker hides the desktop immediately and uses a separate image
without application or cursor pixels. It reveals the glyph only after all
six buffers are ready. An early KDE confirmation cancels outstanding glyph
work. Check `glyph_presentations` per head and `glyph_shown_ns` in
`lock-cycle.json`. A null timestamp means the glyph was skipped.

### Repeat the handover check

```bash
python3 tools/gpu/live-trial.py preflight --dual --lock-check --comparison gpu --validation
sudo --preserve-env=DISPLAY,XAUTHORITY python3 tools/gpu/live-trial.py run --dual --lock-check --comparison gpu --validation
```

Lock KDE within a minute of readiness. The external screens may lose
signal during handback. Check the old desktop disappears and stays hidden
while locked. Leave KDE locked for about 15 seconds, then unlock and
verify the original layout. An unlock before recovery completes leaves the
check unverified. The launcher waits up to 90 seconds after recovery.

Check `events.jsonl` for `session_end` with reason `lock`,
`outputs_blanked`, `stopping` and a clean exit. An already blanked output
needs an earlier power event. In `lock-check.json`, `blank_ms` starts at
the worker's lock warning and ends when blank commands complete.
Verify `start_after_lock_ms`, `unlock_verified` and `verified`.

### First live result and correction

An early run started DisplayLinkManager 382 ms before KDE confirmed the
lock. The watcher now revokes permission to send video and creates a
`.lock-pending` marker even if the worker cannot poll. A USB write
already in progress can finish. Before unmasking the service, recovery
checks the original session and waits up to four seconds for activation,
five including helper startup. A missing confirmation appears in
`recovery.json` under `lock_wait`. Recovery still restores the driver
and the lock check fails. It never waits for an unlock.

### Second live result

After the change the official driver started 937 ms after lock confirmation.
Recovery verified the original layout within 5.665 seconds of the warning.
Plasma listed only the laptop panel for about 4.6 seconds while EVDI
ownership changed. This interruption can move windows. A final layout
check alone cannot verify window placement or visible pixels.

## Whole-dock removal and return

The [dock supervisor](../tools/gpu/dock-cycle.py) starts two successive
workers while keeping the official service masked. Each opens a new USB
connection, allocates fresh buffers and verifies both EDIDs. KDE may
move windows while the dock is absent.

### Repeat the dock check

Eject storage connected through the dock and check battery power first.
Unplugging the dock interrupts charging, networking, audio and USB
peripherals. Keep both monitor cables attached to the dock.

```bash
python3 tools/gpu/live-trial.py preflight --dual --dock-cycle --comparison gpu --validation
sudo --preserve-env=DISPLAY,XAUTHORITY python3 tools/gpu/live-trial.py run --dual --dock-cycle --comparison gpu --validation
```

1. Within 30 seconds of readiness disconnect the dock USB cable from
   the laptop.
2. At **Laptop panel verified**, reconnect the same dock to the same
   port. Its interfaces must return within 30 seconds. Reconnect even
   if the prompt never arrives.
3. At **Vino is back on both screens**, move a window on each monitor.
   Verify current content for 20 seconds before handback, then check
   the original desktop and peripherals.

The trial allows two minutes after initial readiness. It requires the
first worker to exit and release both cards. The same product and serial
may return at a new USB address. Session, compositor, port, EVDI cards,
service mask and peripheral bindings must match. A lock, suspend, logout,
second removal or changed identity ends the attempt. An absent dock
results in partial recovery with the panel active and hotplug enabled.

See `dock-events.jsonl` for prompts, `before-undock.jsonl` and
`events.jsonl` for worker logs, and `dock-cycle.json` for restart timing
and verification of DisplayLinkManager after handback.

### Physical dock result

On kernel `7.0.0-44-generic` with EVDI 1.15.1, unplugging during a Dell
transfer returned `NoDevice`. The first worker exited within 45 ms of
detected removal. The laptop-only layout passed verification after
1.26 seconds and the dock's interfaces were stable after 11.69 seconds.
Times below start at interface verification.

| Monitor | First fresh frame | All three buffers | Further updates after readiness | With changed content |
|---|---:|---:|---:|---:|
| Dell P2417H, right | 2.539 s | 2.628 s | 709 | 473 |
| BenQ GL2460, left | 2.560 s | 2.640 s | 273 | 231 |

Both initial frames covered 2,040 strips. The second worker reported
readiness after 2.982 seconds and continued for 20.40 seconds. Neither
worker reported validation or pool errors. DisplayLinkManager became
active 1.20 seconds after the second worker exited. Recovery verified
the layout, both FIFOs and the peripheral bindings. Ethernet had no
carrier. This test covers one reconnect.

## GPU worker failures

Build the [release worker](gpu-phase-2.md#check-the-desktop), then run
the private simulations as the desktop account.

```bash
python3 tools/gpu/live-trial.py gpu-self-test
```

The simulations run real Vulkan comparison and encoding on private
buffers. They withhold a completed result, block the worker or kill it.
A disposable systemd user service simulates the return of device
ownership. DisplayLinkManager remains active. Each case recovered exactly
once, including when the recovery command was repeated.

| Injected failure | Expected systemd result | Worker stopped within | Simulated recovery complete |
|---|---|---:|---:|
| Comparison error | Exit code 1 | 0.109 s | 0.194 s |
| Encoding error | Exit code 1 | 0.116 s | 0.190 s |
| Comparison stall | Watchdog, SIGKILL | 7.377 s | 7.453 s |
| Encoding stall | Watchdog, SIGKILL | 7.569 s | 7.640 s |
| Abrupt exit during encoding | Signal, SIGKILL | 0.076 s | 0.147 s |

Times start at injection. Worker stop times include post-stop helper
startup. A stalled test worker ignores SIGTERM after the five-second
watchdog expires. Systemd then forcibly stops it. These tests leave
the GPU operational.

### Check the physical handback

Stay unlocked. A hung worker cannot blank the displays. The last
frame may remain visible until recovery takes over.

```bash
python3 tools/gpu/live-trial.py preflight --dual --comparison gpu --validation --gpu-fault encode-error
sudo --preserve-env=DISPLAY,XAUTHORITY python3 tools/gpu/live-trial.py run --dual --comparison gpu --validation --gpu-fault encode-error
```

After readiness move a window on either external monitor. The first
matching GPU operation at least three seconds later triggers the fault.
A missed injection ends the trial after 30 seconds. Use one fault per run.
Other choices are `compare-error`, `compare-hang`, `encode-hang` and
`crash`. Let the command finish through recovery.

Compare `gpu-fault-marker.json`, `events.jsonl`, `recovery.json` and
`gpu-fault.json`. Expect two active outputs before injection, no later
logged submissions, the appropriate systemd result, USB and EVDI release,
and the original session and layout. Abrupt worker death can lose buffered
events. Handled errors must also blank both outputs and return clean
validation totals. Allow up to ten seconds for the post-stop helper and
45 seconds from then for recovery. The launcher checks for a stable
DisplayLink invocation beyond the five-second restart interval.

### Live encoding error result

A Dell encoding error stopped further submissions. Vino blanked both
outputs within 2.85 ms of injection and exited with status 1.
The post-stop helper ran within 0.190 seconds, DisplayLinkManager was
active at 1.224 seconds and the layout and FIFOs were verified at
4.063 seconds. Neither encoder recorded Vulkan validation errors.

### Live watchdog result

A stall after a completed Dell encode caused the watchdog to kill Vino
with SIGKILL. The helper ran within 6.488 seconds of injection,
DisplayLinkManager was active at 7.205 seconds and recovery verified
the original layout and both FIFOs at 10.133 seconds. Both physical
fault tests completed without automatic DisplayLink restarts.

## Checks and remaining work

The [dual worker](../revdi/chimera/src/trial/dual.rs) tracks progress,
pending images and retransmissions per screen. A static desktop has no
frame deadline. Wake requires fresh pixels within three seconds. Old
leases must drain before [pool](../revdi/chimera/src/capture_pool.rs)
reuse. Partial captures cannot inherit pre-sleep or disconnected pixels.

A downstream notification triggers [identity checks](../revdi/chimera/src/session.rs)
after 200 ms. Three missed replies with a confirmed neighbour can remove
a display. A four-second grace period after wake covers delayed responses.
The worker retries a missing display every two seconds. A changed EDID
still ends the trial. The [session watcher](../tools/gpu/trial-session.py)
stops the trial on logout, shutdown or loss of the original active session.

The [capture thread](../revdi/chimera/src/trial_capture.rs) drops
superseded or expired DDC/CI requests. Its 40 ms budget leaves room
within EVDI 1.15.1's 50 ms window. Neither monitor issued such a request
during the cable test. Remaining checks include physical monitor controls,
logout, audio playback, wired traffic, real GPU loss, a blocked kernel
call and compositor failure on the shared Radeon.
