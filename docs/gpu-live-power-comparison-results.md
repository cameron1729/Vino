## Power comparison with background and screen-lock monitoring

The comparison completed all twelve measurements on 20 October 2026
between **22:17:28 and 22:27:54 UTC+08:00**, taking 10 minutes and 26 seconds.
Both Vino workers exited cleanly, recovery reported success, and
an independent check confirmed the official service, compositor and all three
original monitor positions. EVDI batching returned to zero.

There were no input-pacing or Vino changed-update warnings. All 626 screen-lock
guard events were readiness or successful heartbeats, with no lock failures.
Each measurement had a successful lock-state check after its end.

The improved instrumentation worked, but **none of the six power pairs passed
the declared background-load checks**. This run does not establish a power,
heat or fan advantage.

### Observed CPU

The comparison used official/normal EVDI copying versus Vino/128-row copying,
with identical synthetic input at 20 images per second on the Dell's 1080p/60 Hz
mode. It includes both Vino and the EVDI optimisation. Each table entry is the
mean of two thirty-second measurements, expressed as a percentage of one
logical CPU core.

| Workload | Official driver | Vino with batching | Vino difference |
|---|---:|---:|---:|
| Static image | 4.36% | 1.03% | Lower, but official repetitions varied substantially |
| Scrolling pattern | 37.80% | 30.30% | 19.8% less driver CPU |
| Moving colours | 21.26% | 23.97% | 12.7% more driver CPU |

Including Xorg and KWin, scrolling was 45.97% versus 37.28%, while moving
colours was 30.02% versus 30.63%. The moving-colour difference is therefore
small for the complete display stack. Official idle repetitions were 7.18%
and 1.53%; Vino's were 0.87% and 1.20%. Vino sent no USB video bytes in either
measured static interval.

These are observed CPU results under variable background activity, not a
controlled causal estimate. They continue to support a workload-dependent CPU
benefit rather than a universal improvement.

### Why the power comparison is still inconclusive

CPU outside the display stack, replay player, sampler and lock helper ranged
from **0.40 to 1.84 cores** across samples. Every sample exceeded the declared
0.25-core limit, and every matched pair exceeded the 0.10-core spread limit.
Three pairs also exceeded the 5°C starting-temperature spread limit.
The thresholds have not been changed after seeing these results.

The two Vino scrolling samples used nearly the same driver CPU, **29.63% and
30.97%**, but AMD-reported power was **9.72 W and 20.93 W**. Background load was
0.44 and 1.26 cores, with starting AMD temperatures of 48°C and 62°C.
Comparing average watts across drivers would conceal this large variation.

Scheduled maintenance ran for 100 seconds during the first official-driver
block. Another background job ran for 88 seconds during the test. Process
snapshots also recorded hundreds of short-lived processes. These overlaps
limit attribution to individual jobs. One-second process scans identified
only about 0.24–0.34 background cores per sample. Service-level counters
can include CPU time from processes that exited between samples.

The sampler itself used approximately 2.8–3.4% of one core, recorded separately
and applied to both drivers. It does not account for the much larger residual.
CPU temperature, individual fan readings and GPU activity were retained and
independently recomputed, but their observed differences cannot be attributed
to the driver under these conditions. AMD PPT is not wall or whole-laptop
power, and short fan samples do not establish steady-state noise.

### Next experiment

The [follow-up run](gpu-live-cron-off-results.md) paused scheduled
maintenance and recorded service-level CPU counters alongside process
snapshots to include work from short-lived processes.

All CPU counters, power integrals, thermal/activity means, Vino event counts,
guard records, source hashes and recovery state were checked. The
[analysis JSON](gpu-live-power-comparison-results.json) summarises the
measurements and exclusions. Equal codec quality, physical presentation
rate and sustained 60-FPS output remain unmeasured.
