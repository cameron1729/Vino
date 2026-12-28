# Phase 1 — Display takeover and recovery

The [trial supervisor](../tools/gpu/live-trial.py) and
[comparison coordinator](../tools/gpu/compare-live.py) share
[device discovery and layout recovery](../tools/gpu/display_state.py).
Both leave the laptop panel active and use an independent systemd service
to restore DisplayLinkManager after a trial, even if the launcher exits.

This guide covers bounded KDE/X11 trials. See [Phase 2](gpu-phase-2.md)
for dual output and the [daily service](gpu-daily.md) for persistent use.

## Preflight

From the repository root, check device selection without claiming USB,
connecting EVDI, stopping services or changing the X11 layout.

```bash
python3 tools/gpu/live-trial.py preflight --encoder gpu --source desktop --capture direct --cursor client
```

- The supervisor selects an Ella dock by USB ID `17e9:4307` and physical
  path. It records the instance and peripheral bindings. A second dock that
  would lose its driver during takeover prevents the trial.
- Complete EDIDs match active X11 outputs to EVDI cards. Spare cards are
  tracked separately. Comparisons require the nominated display. Ordinary
  trials prefer the lowest eligible card. Availability is provisional until
  DisplayLinkManager releases it.
- The [worker](../revdi/gpu-encoder/src/live.rs) checks the selected
  integrated Radeon by stable identity. `--dock`, `--card` and `--device`
  allow explicit overrides subject to the same checks. CPU pattern trials
  require no Vulkan device.

The December 2026 test layout illustrates why a card number alone cannot
identify a physical monitor. Card indices and connector names can change
between handovers.

| Display | Observed card | Mode at 60 Hz | Position |
|---|---|---|---|
| Laptop, primary | 1, AMD | 1920×1200 | 960, 1080 |
| BenQ GL2460 | 3, EVDI | 1920×1080 | 0, 0 |
| Dell P2417H | 2, EVDI | 1920×1080 | 1920, 0 |

## Guard the handover

1. The supervisor repeats discovery under an exclusive lock. It saves
   the session, layout, service overrides, EVDI version and compositor
   state in a protected, root-owned `original.json`. Mutable progress
   goes in `state.json` and worker permissions and EDIDs in
   `selection.json`. Keep these files private.
2. It verifies the staged worker and rechecks the desktop before the first
   change. Recording intent before each change allows recovery to handle a
   crash before the outcome is recorded.
3. Once DisplayLinkManager has released the devices, the
   [USB transport](../revdi/vino-driver/src/usb.rs) claims Ella interfaces
   0 and 1. The worker checks the physical EDID before connecting EVDI
   or sending a pattern. A mismatch aborts the trial. Stock EVDI cannot
   reserve a card atomically between the availability check and connection.
   Any connection error therefore also triggers recovery.
4. Only the panel and selected trial outputs may change. Comparison
   blocks share the original snapshot across all driver switches.

## Recovery

The recovery unit has a 45-second limit. Each subprocess has a bounded
share of the remaining time. Recovery checks device release, restores
trial-owned settings and masks, and attempts the remaining independent
steps even if one fails. An absent dock leaves normal hotplug enabled.

X11 recovery matches outputs by EDID on every attempt. If one monitor
is missing, the panel and available monitor return first. The panel can
temporarily take over as primary. Recovery checks modes, numeric refresh
rates (including 59.94 versus 60 Hz), placement, primary display, audio
and Ethernet bindings. If the original session has ended, it leaves the
new session's layout untouched.

Read `service_result`, `errors` and `restored` in `recovery.json` separately.
A failed worker can still return a fully restored desktop.

| Outcome | Meaning |
|---|---|
| Complete | All original state verified, including peripherals. Only this sets `restored` to true. |
| Partial | Ownership resolved and the panel usable in a surviving session, but a screen, dock or the original session was absent at the deadline. |
| Failed | Service ownership, panel usability or another required restoration check failed. |

## Verification

The [discovery](../tools/gpu/test_display_state.py),
[trial](../tools/gpu/test_live_trial.py) and
[comparison](../tools/gpu/test_live_comparison.py) tests cover ambiguous
EDIDs, changed device identities, failed takeover, interrupted recovery,
late displays, expired sessions and incorrect refresh rates. Both launchers
passed seven simulated systemd cases each. The
[first dual trial](gpu-phase-2.md#first-live-result) verified physical
handover and restoration at 60 Hz. Driver bindings alone cannot demonstrate
uninterrupted audio or network traffic.
