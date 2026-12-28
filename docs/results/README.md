# Preserved prototype results

These reports preserve selected evidence from the local, ignored
`gpu-artifacts/` directory. The [October manifest](manifest.json) records
the original source paths and hashes for that batch. The December reports
include the source and build fingerprints for their respective checks.

| Directory | Evidence | Scope |
|---|---|---|
| [Dual GPU capture](gpu-capture-20261228/) | Three paired private copy runs, isolated ABI 2 module build and [dual desktop counters](gpu-capture-20261228/dual-live.json) | CPU per capture and one successful live handover. Desktop activity and power profiles differed |
| [GPU comparison and shared capture](gpu-shared-capture-20261021/) | Replay samples, comparison summary, private DMA-buf validation/performance, userspace build identity and isolated kernel build report | The October ABI 1 checks used private buffers |
| [Native revisions](native-revisions-20261021/) | Replay samples/summary and completed manual trial/profile summaries | Exact CPU strip revisions; manual desktop activity is not a matched performance comparison |
| [USB reuse](usb-reuse-20261021/) | Packet assembly benchmark and completed manual trial/profile summaries | Component timings and sampled CPU attribution |
| [Direct capture with EVDI batching](direct-20261021/) | Four manual trials and aggregate calculations | Observed differences with differing desktop activity |

## Reading the evidence

These reports and the `gpu-*.json` files in the parent directory retain
measurements, workload descriptions and test limitations. The published
copies omit personal feedback, monitor EDIDs, GPU UUIDs, local profiler
commands and transient process and thread IDs. Project paths are relative
to the repository root and temporary run directories use their basenames.
The live comparisons retain scheduled task counts and selected CPU totals
where available. They omit command logs and detailed application lists.
Inclusive CPU groups overlap and cannot be added together.

The manifest records original and published file hashes separately. In the
[retransmission benchmark](../gpu-retransmit-hash-results.json),
`live_trial.input_sha256.before_profile` identifies the original input and
`live_trial.published_sha256.before_profile` identifies the
[published profile](../gpu-cpu-profile-results.json). Other source, input and
binary hashes record what was used at measurement time. The original files
may be absent or have changed since then.

This directory excludes proprietary binaries, extracted shaders, compiled
modules, framebuffer images, raw performance recordings and system journals.
These results alone cannot establish production readiness or show whether
a reduction in CPU time translates to lower laptop power or temperature.
