# Vino GPU display driver

> [!WARNING]
> **100% AI-generated GPU prototype. NO HUMAN HAS READ OR REVIEWED THE CODE.**
>
> AI wrote all the changes on this branch for the GPU prototype. The original
> Vino code predates this work. My only hands-on testing has been using it on
> my own laptop. Both monitors feel smooth and the fans are much quieter.
>
> This is experimental software. The installer runs as root, installs a
> modified kernel module and changes how the displays start. A failure could
> leave you without external displays or interrupt your session. Review the
> code and the [recovery steps](docs/gpu-daily.md#stop-and-recover) before
> running it.

## What this branch does

The `gpu-encoder-prototype` branch uses Vulkan to copy, compare and encode
desktop pixels for a DisplayLink Ella dock. The tested setup is a Radeon
780M laptop running KDE on X11 with two 1080p 60 Hz external monitors.
The [daily service](docs/gpu-daily.md) drives both displays and keeps the
official DisplayLink driver available for recovery.

Shared capture uses the experimental ABI 2 changes in
[`cameron1729/evdi:gpu-shared-capture`](https://github.com/cameron1729/evdi/tree/gpu-shared-capture),
based on EVDI `v1.15.1`. Vino includes matching patches for the original EVDI
source. Applying them to the already modified branch would patch it twice.

- [Current status and outstanding checks](docs/gpu-handover.md#next-work)
- [Shared capture and live results](docs/gpu-shared-capture.md)
- [Offline GPU encoder](docs/gpu-encoder.md) and [archived measurements](docs/results/README.md)

This checkout was cloned from `https://github.com/FireBurn/Vino.git`. That remote
was unavailable when this checkpoint was preserved on 2026-10-22. The historical
`linux/` submodule was never initialised here. This backup retains its Git
pointer only. The userspace GPU prototype under
`revdi/` does not require that submodule. Proprietary binaries, extracted shaders
and generated builds remain excluded from Git.

## Historical upstream workspace

The notes below describe the original kernel development project. Its
commands and validation results apply to that workspace. For the GPU
prototype, see the [daily service guide](docs/gpu-daily.md).

This repository is the review and reproducibility workspace for Vino, a Rust
DRM/KMS driver for DisplayLink DL3 USB display devices. It contains the working
kernel tree, the Revdi/Chimera source, generated kernel patches, protocol and
device documentation, and the scripts used to reproduce the review artifacts.

## Source authority and pins

The `vino` branch in `../drm-v3` is the implementation source of truth from
which this cleanup started. Its imported tip is preserved as
`linux:reference/drm-v3-vino`; it is not modified. Upstream-facing work is
`linux:vino` itself: development history is folded into the review series rather
than kept beside it, and the pre-fold branch is retained as
`linux:backup/vino-pre-v3-fold-20260804-2051`.

| Item | Revision |
|---|---|
| `drm-next` parent checked 2026-08-09 | `ea97ab2759506d9a818ffed1009bde01062b4091` |
| `drm-rust-next` tip checked 2026-08-09 | `4c9ba407018e8deb06dbc643112bac8f40404f95` |
| integration base | `4c9ba407018e8deb06dbc643112bac8f40404f95` |
| imported `drm-v3` Vino tip | `19a91f95f35785f5f15ba57c6efffc855c47cc76` |
| kernel review branch | `vino` |
| kernel review head | `b4aaf97dd2432e53f5e6684b4816f49906cc6a55` |

The integration base is the `drm-rust-next` tip itself, which already carries
the current `drm-next` parent through the tree's own merge. The series does not
create an artificial merge or pretend that unmerged Rust DRM dependencies are
already in `drm-next`.

## Layout

- [`linux/`](linux/) — kernel source and authoritative review history;
- [`revdi/`](revdi/README.md) — standalone Revdi, `librevdi`, Chimera, and
  userspace protocol oracle source;
- [`docs/`](docs/README.md) — curated architecture, protocol, reverse-
  engineering, upstream, and test documentation;
- [`patches/`](patches/README.md) — kernel patch series and cover letters
- [`tools/capture/`](tools/capture/README.md) — device-capture toolkit: wire plus
  session keys from a live DLM, and the offline CP decryptor;
- [`tools/hardware/`](tools/hardware/README.md) — safe module reload and the
  scanout performance harness;
- [`tools/regenerate-patches.sh`](tools/regenerate-patches.sh) — deterministic
  patch export;
- [`tools/check-series.sh`](tools/check-series.sh) — apply and tree-identity
  check in a disposable worktree;
- [`tools/validate.sh`](tools/validate.sh) — source-policy and build-only checks;
- [`tools/send-series.sh`](tools/send-series.sh) — prepare a rerolled review
  group, dry-run `git send-email`, and send only when explicitly requested.

Revdi is maintained directly in this repository. It is not represented by a
second generated patch archive.

## Original kernel workflow

```sh
./tools/regenerate-patches.sh
./tools/check-series.sh
./tools/validate.sh
```

Prepare the five Vino patches as a v3 mail series:

```sh
./tools/send-series.sh vino --version 3
```

The send helper stops after creating a cover-letter draft. After editing it,
use `--dry-run --to ADDRESS`; only `--send --to ADDRESS` transmits mail.

These scripts do not install or load modules or kernels, change the bootloader,
access the dock, or reboot.

## Original kernel validation

The kernel Rust core, in-tree EVDI object, and Vino object build. The generated
106-patch series reapplies to the pinned base with an identical tree. Revdi
source synchronization, Cargo workspace tests, library tests, the byte-exact
DLM protocol proof, formatting, and Chimera builds pass. This cleanup did not
install or load a module, install or boot a kernel, or perform a live dock test.
