# Vino GPU driver

Vino drives two external displays on an Ella USB dock. The tested system runs
KDE on X11 with an AMD Radeon 780M and two 1920×1080 displays at 60 Hz.
The GPU changes are experimental and have had no human code review. Read
the [setup and recovery guide](gpu-daily.md) and the
[kernel module requirements](gpu-daily-module.md#boot-and-updates) before
considering installation.

## Repositories and branches

| Repository | Branch | Scope |
|---|---|---|
| [Vino](https://github.com/cameron1729/Vino/tree/gpu-encoder-prototype) | `gpu-encoder-prototype` | Vulkan encoder, desktop capture, USB transport, supervised trials and daily service |
| [EVDI](https://github.com/cameron1729/evdi/tree/gpu-shared-capture) | `gpu-shared-capture` | Kernel copy batching and shared framebuffer capture ABI 2 on upstream `v1.15.1` |

Both repositories default to `main`. The GPU branches contain the implementation.
The [original kernel work](handover.md) is separate. The userspace driver builds
without the historical `linux/` submodule or proprietary Windows binaries.

## How a frame reaches the dock

1. [EVDI](https://github.com/cameron1729/evdi/blob/gpu-shared-capture/GPU-PROTOTYPE.md)
   makes the compositor's framebuffer available for a bounded time. The
   [supervisor](../tools/gpu/daily_broker.py) passes the buffer and producer
   fence to an unprivileged worker and handles recurring DRM requests.
2. [Shared capture](../revdi/gpu-encoder/src/gpu/shared_capture.rs) waits for
   the producer and copies visible pixels into a private slot on the GPU.
   Publication requires both a completed copy and successful release of the
   EVDI token. On a quiet display the shader can check for identical pixels
   during the copy and avoid a second comparison.
3. [Chimera](../revdi/chimera/src/trial/dual.rs) schedules the displays
   independently. The [encoder](../revdi/gpu-encoder/src/gpu.rs) compares
   and encodes changed strips using Vulkan. Cursor-only changes can use the
   previous frame. [Scanout](../revdi/chimera/src/scanout.rs) tracks which
   strips each of the dock's three rotating buffers still needs.
4. The [USB transport](../revdi/vino-driver/src/usb.rs) reuses packet
   buffers and transfer descriptors. The CPU still handles scheduling,
   cursor events, protocol traffic and USB submissions.

The managed service uses ABI 2 for both displays. The supervised
[`--dual` trial](gpu-phase-2.md) defaults to direct capture on stock EVDI.
Use the [capture guide](gpu-shared-capture.md) to distinguish those paths
when interpreting results.

## What has been tested

| Scope | Evidence |
|---|---|
| Offline codec | [Build, CPU reference and Vulkan verification](gpu-encoder.md) |
| Display takeover | [Device selection and recovery](gpu-phase-1.md) |
| Dual displays | [Scheduling and GPU comparison](gpu-phase-2.md) |
| Desktop events | [Reconnect, lock, suspend and fault injection](gpu-phase-3.md) on the supervised trial path |
| Shared GPU capture | [ABI 2 trial](gpu-shared-capture.md#dual-desktop-result) with 6,499 copies across both displays and no CPU repairs or Vulkan validation errors |
| Managed service | [Capture latency correction](gpu-daily.md#installed-correction) and [continuous operation](gpu-daily.md#first-continuous-update-observations) |

The [comparison with DisplayLink](gpu-live-direct-comparison-results.md)
used an earlier single-monitor build. The [archived measurements](results/README.md)
cover different workloads and capture paths. They do not establish a power,
noise or performance advantage for the current dual-monitor service over
DisplayLink.

## Next work

- Verify cold boot, SDDM handover, logout and kernel updates with the
  [persistent module](gpu-daily-module.md).
- Exercise lock, suspend, replug and recovery on the installed service.
  The supervised trial results cover a different launcher and module.
- Test stalled clients, real GPU failure recovery, monitor controls, audio
  and Ethernet under load. Check both displays after power transitions.
- Measure sustained CPU, energy and display latency with comparable workloads.
  Include both the worker and the supervisor. See the
  [readiness criteria](gpu-production-readiness.md).

## Keeping the repositories in sync

The EVDI branch starts at upstream `v1.15.1` (`33b7b3c9`). Vino carries
the matching [batching patch](../tools/gpu/evdi-copy-batching.patch),
[shared capture patch](../tools/gpu/evdi-shared-capture.patch) and
[ABI header](../tools/gpu/evdi-shared-capture.h). Apply the patches in
that order to **unmodified** upstream source. The companion branch already
contains both changes.

Keep the patches, header and installer checksums in sync with the module.
Use the [preparation tool](../tools/gpu/prepare-evdi-shared.py) for an
isolated build and host checks. Verify the active kernel, loaded module and
display services before any hardware trial. Archived build reports describe
only the system on which each test ran.
