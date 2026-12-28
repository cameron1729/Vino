// SPDX-License-Identifier: GPL-2.0-or-later
//! Opt-in worker faults. Finish real Vulkan work before withholding its result.

use super::{dual_resources, monotonic_ns, notify, Cli, DirectPool, GpuEncoder, STOP};
use anyhow::{bail, ensure, Context, Result};
use serde_json::json;
use std::cell::Cell;
use std::fs::File;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::rc::Rc;
use std::sync::{atomic::Ordering, Arc, OnceLock};
use std::time::{Duration, Instant};
use vino_chimera::{
    capture_pool::{CaptureRect, FrameLease},
    kvino::DockProfile,
    scanout::StripEncoder,
    surface::{NativeAllocationId, NativeSurface},
};

#[derive(
    Clone, Copy, Debug, PartialEq, Eq, clap::ValueEnum, serde::Deserialize, serde::Serialize,
)]
#[serde(rename_all = "kebab-case")]
pub(super) enum Fault {
    CompareError,
    EncodeError,
    CompareHang,
    EncodeHang,
    Crash,
}

impl Fault {
    fn stage(self) -> &'static str {
        match self {
            Self::CompareError | Self::CompareHang => "compare",
            Self::EncodeError | Self::EncodeHang | Self::Crash => "encode",
        }
    }
}

// Both encoders and the readiness callback run on the same presentation thread.
#[derive(Clone)]
pub(super) struct Trigger {
    fault: Fault,
    marker: PathBuf,
    due: Rc<Cell<Option<Instant>>>,
    guard: Option<Arc<OnceLock<Instant>>>,
}

impl Trigger {
    pub(super) fn new(
        fault: Fault,
        path: &Path,
        guard: Option<Arc<OnceLock<Instant>>>,
    ) -> Result<Self> {
        ensure!(!path.try_exists()?, "GPU fault marker already exists");
        Ok(Self {
            fault,
            marker: path.to_owned(),
            due: Rc::default(),
            guard,
        })
    }

    pub(super) fn arm(&self) {
        self.due.set(Some(Instant::now() + Duration::from_secs(3)));
    }

    fn completed(&self, stage: &str, head: usize, validation_errors: usize) -> Result<()> {
        if stage != self.fault.stage() || !self.due.get().is_some_and(|t| Instant::now() >= t) {
            return Ok(());
        }
        if STOP.load(Ordering::Relaxed)
            || self
                .guard
                .as_ref()
                .is_some_and(|guard| guard.get().is_some())
        {
            return Ok(());
        }
        ensure!(
            validation_errors == 0,
            "Vulkan validation failed before injection"
        );
        self.due.set(None);
        let mut marker = File::create_new(&self.marker)?;
        writeln!(
            marker,
            "{}",
            json!({
                "fault": self.fault, "stage": stage, "head": head, "monotonic_ns": monotonic_ns()?,
            })
        )?;
        marker.flush()?;
        match self.fault {
            Fault::CompareError | Fault::EncodeError => bail!("injected GPU failure at {stage}"),
            Fault::CompareHang | Fault::EncodeHang => {
                // SAFETY: only this supervised test worker ignores termination.
                // Its independent service watchdog must escalate to SIGKILL.
                let previous = unsafe { libc::signal(libc::SIGTERM, libc::SIG_IGN) };
                ensure!(
                    previous != libc::SIG_ERR,
                    "cannot simulate a stalled worker"
                );
                std::thread::sleep(Duration::from_secs(15));
                // SAFETY: restore the disposition returned by signal above.
                unsafe { libc::signal(libc::SIGTERM, previous) };
                bail!("watchdog failed to terminate stalled GPU worker");
            }
            Fault::Crash => {
                // SAFETY: raise targets the current worker only.
                unsafe { libc::raise(libc::SIGKILL) };
                bail!("failed to terminate GPU worker");
            }
        }
    }
}

pub(super) struct Checked<'a> {
    gpu: &'a mut GpuEncoder,
    trigger: &'a Trigger,
    head: usize,
}

pub(super) fn wrap<'a>(gpu: &'a mut [GpuEncoder; 2], trigger: &'a Trigger) -> [Checked<'a>; 2] {
    let [first, second] = gpu;
    [(0, first), (1, second)].map(|(head, gpu)| Checked { gpu, trigger, head })
}

impl StripEncoder for Checked<'_> {
    type Error = anyhow::Error;

    fn compare_native_strips(
        &mut self,
        previous: NativeSurface<'_>,
        current: NativeSurface<'_>,
        width: usize,
        height: usize,
        changed: &mut [bool],
    ) -> Result<()> {
        self.gpu
            .compare_native_strips(previous, current, width, height, changed)?;
        self.trigger
            .completed("compare", self.head, self.gpu.validation_errors())
    }

    fn encode_native_strips(
        &mut self,
        dock: DockProfile,
        surface: NativeSurface<'_>,
        coords: &[(usize, usize)],
    ) -> Result<Vec<Vec<u8>>> {
        let result = self.gpu.encode_native_strips(dock, surface, coords)?;
        if !coords.is_empty() {
            self.trigger
                .completed("encode", self.head, self.gpu.validation_errors())?;
        }
        Ok(result)
    }

    fn encode_strips(
        &mut self,
        dock: DockProfile,
        width: usize,
        rgb: &[u8],
        coords: &[(usize, usize)],
    ) -> Result<Vec<Vec<u8>>> {
        self.gpu.encode_strips(dock, width, rgb, coords)
    }
}

fn synthetic_frame(pool: &DirectPool, blue: u8) -> Result<FrameLease> {
    let mut writer = pool.acquire().map_err(anyhow::Error::msg)?;
    writer.pixels_mut()[0] = blue;
    writer
        .complete_grab(&[CaptureRect {
            x1: 0,
            y1: 0,
            x2: pool.width() as i32,
            y2: pool.height() as i32,
        }])
        .map_err(anyhow::Error::msg)?
        .context("incomplete private frame")
}

fn exercise(pool: &DirectPool, encoder: &mut Checked<'_>) -> Result<()> {
    let previous = synthetic_frame(pool, 0)?;
    let current = synthetic_frame(pool, 255)?;
    let [before, after] = [&previous, &current].map(|frame| {
        NativeSurface::new(
            frame.pixels(),
            pool.width(),
            pool.height().next_multiple_of(16),
            pool.height(),
            pool.stride(),
            NativeAllocationId {
                pool: frame.pool_id(),
                slot: frame.slot_id(),
            },
            None,
        )
    });
    let (before, after) = (before?, after?);
    let mut flags = vec![false; (after.width() / 64) * (after.height() / 16)];
    encoder.compare_native_strips(before, after, 64, 16, &mut flags)?;
    ensure!(
        flags[0] && !flags[1..].contains(&true),
        "unexpected private GPU comparison"
    );
    let strips = encoder.encode_native_strips(vino_gpu_encoder::ella(), after, &[(0, 0)])?;
    ensure!(
        strips.len() == 1 && !strips[0].is_empty(),
        "missing private GPU strip"
    );
    Ok(())
}

/// Exercise both private capture pools without opening USB or registering EVDI.
pub(super) fn private(args: &Cli, fault: Fault, directory: &Path) -> Result<()> {
    let trigger = Trigger::new(fault, &directory.join("gpu-fault-marker.json"), None)?;
    let mut events = File::create_new(directory.join("events.jsonl"))?;
    let (mut gpu, pools) = dual_resources(args, None)?;
    let mut encoders = wrap(&mut gpu, &trigger);
    for (pool, encoder) in pools.iter().zip(&mut encoders) {
        exercise(pool, encoder)?;
    }
    ensure!(
        encoders.iter().all(|e| e.gpu.validation_errors() == 0),
        "Vulkan validation failed during warmup"
    );
    writeln!(
        events,
        "{}",
        json!({
            "event":"dual_ready", "monotonic_ns":monotonic_ns()?, "validation_errors":0,
        })
    )?;
    events.flush()?;
    notify(b"READY=1\nWATCHDOG=1")?;
    trigger.due.set(Some(Instant::now()));
    let head = usize::from(fault.stage() == "encode");
    let error = exercise(&pools[head], &mut encoders[head])
        .err()
        .context("GPU fault did not fire")?;
    let validation_errors: usize = gpu.iter().map(GpuEncoder::validation_errors).sum();
    writeln!(
        events,
        "{}",
        json!({
            "event":"exit", "ok":false, "error":error.to_string(),
            "monotonic_ns":monotonic_ns()?, "validation_errors":validation_errors,
        })
    )?;
    events.flush()?;
    Err(error)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn marker() -> PathBuf {
        std::env::temp_dir().join(format!(
            "vino-trigger-{}-{}.json",
            std::process::id(),
            monotonic_ns().unwrap()
        ))
    }

    #[test]
    fn injection_only_fires_on_the_first_matching_stage_after_both_heads_are_ready() -> Result<()> {
        let path = marker();
        let trigger = Trigger::new(Fault::CompareError, &path, None)?;
        let other = trigger.clone();
        other.completed("compare", 0, 0)?;
        trigger.arm();
        other.completed("compare", 0, 0)?;
        trigger.due.set(Some(Instant::now()));
        other.completed("encode", 0, 0)?;
        assert!(!path.exists());
        let error = other.completed("compare", 1, 0).unwrap_err();
        assert_eq!(error.to_string(), "injected GPU failure at compare");
        trigger.completed("compare", 0, 0)?;
        assert!(Trigger::new(Fault::CompareError, &path, None).is_err());
        let event: serde_json::Value = serde_json::from_reader(File::open(&path)?)?;
        std::fs::remove_file(&path)?;
        assert_eq!(event["head"], 1);
        assert_eq!(event["stage"], "compare");
        assert_eq!(event["fault"], "compare-error");
        assert!(event["monotonic_ns"].as_u64().unwrap() <= monotonic_ns()?);
        Ok(())
    }

    #[test]
    fn real_errors_and_revoked_permission_prevent_injection() -> Result<()> {
        let path = marker();
        let guard = Arc::new(OnceLock::new());
        let trigger = Trigger::new(Fault::EncodeError, &path, Some(guard.clone()))?;
        trigger.due.set(Some(Instant::now()));
        assert!(trigger
            .completed("encode", 0, 1)
            .unwrap_err()
            .to_string()
            .contains("validation"));
        guard.set(Instant::now()).unwrap();
        trigger.completed("encode", 0, 0)?;
        assert!(!path.exists());
        Ok(())
    }
}
