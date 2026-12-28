// SPDX-License-Identifier: GPL-2.0-or-later
//! Private copy benchmark. Both paths use the same AMDGPU GTT source and
//! alternate slots in the same Vulkan capture pool. No EVDI, compositor or USB.

use super::*;
use crate::workload::{generate, Case, DEFAULT_SEED};
use serde_json::json;
use vino_chimera::{
    capture_pool::FrameLease,
    scanout::StripEncoder,
    surface::{NativeAllocationId, NativeSurface},
};

const WIDTH: usize = 1920;
const HEIGHT: usize = 1080;
const PADDED: usize = 1088;
const STRIDE: usize = WIDTH * 4;
const BYTES: usize = STRIDE * HEIGHT;
const WARMUP: usize = 8;
const SAMPLES: usize = 64;
const CASES: [Case; 5] = [
    Case::Small,
    Case::Small,
    Case::Scroll,
    Case::Scroll,
    Case::Motion,
];

struct Source {
    fd: OwnedFd,
    mapped: *mut libc::c_void,
    stride: usize,
}

impl Source {
    fn new(gpu: &GpuEncoder) -> Result<Self> {
        Self::with_stride(gpu, STRIDE)
    }

    fn with_stride(gpu: &GpuEncoder, stride: usize) -> Result<Self> {
        ensure!((STRIDE..=8192).contains(&stride));
        let length = stride * HEIGHT;
        let fd = amdgpu::fixture(&gpu.ctx.instance.raw, gpu.ctx.physical, length as u64)?;
        ensure!(source_key(fd.as_fd())?.length == length as u64);
        // SAFETY: the private DMA-buf covers the requested range. Only this
        // test thread can initiate access and every producer waits for completion.
        let mapped = unsafe {
            libc::mmap(
                std::ptr::null_mut(),
                length,
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_SHARED,
                fd.as_raw_fd(),
                0,
            )
        };
        if mapped == libc::MAP_FAILED {
            return Err(std::io::Error::last_os_error()).context("mapping the private GTT source");
        }
        ensure!(!mapped.is_null());
        Ok(Self { fd, mapped, stride })
    }

    fn sync(&self, flags: u64) -> Result<()> {
        // Linux dma-buf.h. Bracket CPU access even though our GPU producer
        // already waited for its submission fence before handing over the BO.
        const SYNC: libc::Ioctl = libc::_IOW::<u64>(b'b' as u32, 0);
        // SAFETY: the ioctl reads a single flags word on our live DMA-buf.
        if unsafe { libc::ioctl(self.fd.as_raw_fd(), SYNC, &flags) } != 0 {
            return Err(std::io::Error::last_os_error()).context("synchronising the GTT mapping");
        }
        Ok(())
    }

    fn write(&mut self, pixels: &[u8]) -> Result<()> {
        self.sync(WRITE)?;
        // SAFETY: the previous GPU read has finished and this mapping is unique.
        unsafe { std::slice::from_raw_parts_mut(self.mapped.cast(), self.stride * HEIGHT) }
            .copy_from_slice(pixels);
        self.sync(WRITE | END)
    }

    fn read(&self, writer: &mut WriteLease, times: &mut Times) -> Result<()> {
        ensure!(self.stride == STRIDE);
        let dst = &mut writer.pixels_mut()[..BYTES];
        let start = clock();
        self.sync(READ)?;
        // SAFETY: no writes overlap this synchronous CPU read of the mapping.
        let pixels = unsafe { std::slice::from_raw_parts(self.mapped.cast(), BYTES) };
        let copy = clock();
        dst.copy_from_slice(pixels);
        times.copy_only.record(copy);
        self.sync(READ | END)?;
        times.cpu.record(start);
        Ok(())
    }

    fn capture(
        &self,
        copier: &mut SharedCaptureCopier,
        writer: &mut WriteLease,
        times: &mut Times,
        first: bool,
    ) -> Result<bool> {
        let start = clock();
        let fd = self.fd.as_fd();
        let fence = sync_probe::export(fd, READ as u32)?;
        let stats = copier.copy_frame(
            SharedFramebuffer {
                fd,
                producer_fence: Some(fence.as_fd()),
                width: WIDTH,
                height: HEIGHT,
                stride: self.stride,
                offset: 0,
                modifier: 0,
                format: XRGB8888,
                size: (self.stride * HEIGHT) as u64,
            },
            writer,
        )?;
        drop(fence);
        times.gpu.record(start);
        ensure!(stats.imports == u64::from(first) && stats.bytes == BYTES as u64);
        Ok(stats.same_background)
    }
}

const READ: u64 = 1;
const WRITE: u64 = 2;
const END: u64 = 4;

impl Drop for Source {
    fn drop(&mut self) {
        // SAFETY: this exact range belongs to Source and no view escapes it.
        unsafe { libc::munmap(self.mapped, self.stride * HEIGHT) };
    }
}

fn clock() -> (Duration, Instant) {
    (thread_cpu(), Instant::now())
}

#[derive(Default)]
struct Elapsed {
    cpu: Duration,
    wall: Duration,
}

impl Elapsed {
    fn record(&mut self, (cpu, wall): (Duration, Instant)) {
        self.wall += wall.elapsed();
        self.cpu += thread_cpu() - cpu;
    }

    fn mean_ms(&self, other: &Self) -> serde_json::Value {
        Self {
            cpu: self.cpu + other.cpu,
            wall: self.wall + other.wall,
        }
        .per_sample(2 * SAMPLES)
    }
    fn per_sample(&self, samples: usize) -> serde_json::Value {
        let mean = |d: Duration| (d.as_secs_f64() * 1e6 / samples as f64).round() / 1000.0;
        json!({"thread_cpu_ms":mean(self.cpu), "wall_ms":mean(self.wall)})
    }
}

#[derive(Default)]
struct Times {
    cpu: Elapsed,
    copy_only: Elapsed,
    gpu: Elapsed,
}

fn view(frame: &FrameLease) -> Result<NativeSurface<'_>> {
    NativeSurface::new(
        frame.pixels(),
        WIDTH,
        PADDED,
        HEIGHT,
        STRIDE,
        NativeAllocationId {
            pool: frame.pool_id(),
            slot: frame.slot_id(),
        },
        None,
    )
    .map_err(anyhow::Error::msg)
}

/// Replay the work forced by a compositor repaint on the other head. Every
/// copy has a real fence and a new destination, even when no RGB value changed.
/// Keep these timings separate from the full copy benchmark and USB transport.
fn quiet_head(validation: bool, timestamps: bool, combined: bool) -> Result<serde_json::Value> {
    let mut gpu = if timestamps {
        GpuEncoder::new(None, validation)?
    } else {
        GpuEncoder::desktop(None, validation)?
    };
    let pool = gpu.create_capture_pool(WIDTH, HEIGHT, PADDED)?;
    let mut copier = gpu.verified_copier(combined)?;
    let mut source = Source::new(&gpu)?;
    let pixels = vec![0x62; BYTES];
    source.write(&pixels)?;
    let mut previous = None;
    let mut flags = vec![true; WIDTH / 64 * (PADDED / 16)];
    let mut times = Times::default();
    let mut compare = Elapsed::default();
    let mut start = clock();
    for i in 0..WARMUP + SAMPLES {
        if i == WARMUP {
            times = Times::default();
            compare = Elapsed::default();
            start = clock();
        }
        let mut writer = pool.acquire().map_err(anyhow::Error::msg)?;
        let same = source.capture(&mut copier, &mut writer, &mut times, i == 0)?;
        ensure!(
            same == (combined && i > 0),
            "incorrect quiet background flag"
        );
        if same {
            continue;
        }
        let frame = writer
            .complete_grab(&[CaptureRect {
                x1: 0,
                y1: 0,
                x2: WIDTH as i32,
                y2: HEIGHT as i32,
            }])
            .map_err(anyhow::Error::msg)?
            .context("missing quiet frame")?;
        if let Some(last) = &previous {
            let then = clock();
            gpu.compare_native(view(last)?, view(&frame)?, &mut flags)?;
            compare.record(then);
            ensure!(
                !flags.iter().any(|&changed| changed),
                "identical frame marked changed"
            );
        }
        previous = Some(frame);
    }
    let mut total = Elapsed::default();
    total.record(start);
    ensure!(previous.unwrap().pixels()[..BYTES] == pixels);
    ensure!(gpu.validation_errors() == 0);
    ensure!(
        gpu.stage_times.compare_dispatches
            == if combined {
                0
            } else {
                (WARMUP + SAMPLES - 1) as u64
            }
    );
    ensure!(gpu.has_timestamps() == timestamps);
    Ok(
        json!({"validation":validation, "timestamps":timestamps, "combined":combined, "samples":SAMPLES,
              "copy":times.gpu.per_sample(SAMPLES), "compare":compare.per_sample(SAMPLES),
              "total":total.per_sample(SAMPLES)}),
    )
}

#[test]
#[ignore = "private 1080p unchanged desktop on RADV, needs the validation layer"]
fn quiet_desktop_cost() -> Result<()> {
    let cases = [
        (true, true, false),
        (true, false, false),
        (false, false, false),
        (true, false, true),
        (false, false, true),
    ];
    for (validation, timestamps, combined) in cases.into_iter().chain(cases.into_iter().rev()) {
        println!("{}", quiet_head(validation, timestamps, combined)?);
    }
    Ok(())
}

#[test]
#[ignore = "private 1080p change detection on RADV, needs the validation layer"]
fn quiet_desktop_detects_single_pixel_changes() -> Result<()> {
    let mut gpu = GpuEncoder::desktop(None, true)?;
    let pool = gpu.create_capture_pool(WIDTH, HEIGHT, PADDED)?;
    let mut copier = gpu.create_desktop_copier()?;
    let mut times = Times::default();
    // Change both the source allocation and its pitch while keeping the
    // previous image alive. X bytes and invisible row padding can vary.
    let mut visible = vec![0x71; BYTES];
    let mut sources = [Source::new(&gpu)?, Source::with_stride(&gpu, 8192)?];
    for (index, source) in sources.iter_mut().enumerate() {
        let mut data = vec![0; source.stride * HEIGHT];
        for i in 0..22 {
            match i {
                1 => visible[3] ^= 0xff,
                3 => visible[BYTES - 2] ^= 1,
                13 => visible[0] ^= 1,
                _ => (),
            }
            data.fill(i);
            for (row, rgbx) in data
                .chunks_exact_mut(source.stride)
                .zip(visible.chunks_exact(STRIDE))
            {
                row[..STRIDE].copy_from_slice(rgbx);
            }
            source.write(&data)?;
            let mut writer = pool.acquire().map_err(anyhow::Error::msg)?;
            let same = source.capture(&mut copier, &mut writer, &mut times, i == 0)?;
            // First capture and the seven ordinary transfers after motion
            // go to the regular presentation path, even for equal pixels.
            let expected = (index > 0 && i == 0) || matches!(i, 1 | 2 | 11 | 12 | 21);
            ensure!(
                same == expected,
                "wrong equality flag on source {index}, frame {i}"
            );
            let (image, tail) = writer.pixels_mut().split_at(BYTES);
            ensure!(image == visible && tail.iter().all(|&v| v == 0));
            if !same {
                writer
                    .complete_grab(&[CaptureRect {
                        x1: 0,
                        y1: 0,
                        x2: WIDTH as i32,
                        y2: HEIGHT as i32,
                    }])
                    .map_err(anyhow::Error::msg)?
                    .context("missing frame")?;
            }
        }
    }
    drop(copier);
    ensure!(gpu.validation_errors() == 0);
    Ok(())
}

fn check_codec(
    gpu: &mut GpuEncoder,
    frame: &FrameLease,
    previous: Option<&FrameLease>,
    mut rgb: Vec<u8>,
) -> Result<()> {
    let current = view(frame)?;
    if let Some(previous) = previous {
        let before = view(previous)?;
        let mut reference = vec![false; WIDTH / 64 * (PADDED / 16)];
        let mut actual = reference.clone();
        current.changed_strips(before, 64, 16, &mut reference)?;
        gpu.compare_native(before, current, &mut actual)?;
        ensure!(actual == reference, "GPU strip comparison differs from CPU");
    }
    rgb.resize(WIDTH * PADDED * 3, 0);
    let coords = [(0, 0), (960, 512), (WIDTH - 64, PADDED - 16)];
    let expected = crate::CpuEncoder::new(1)?.encode_strips(crate::ella(), WIDTH, &rgb, &coords)?;
    let encoded = gpu.encode_native_strips(crate::ella(), current, &coords)?;
    ensure!(encoded == expected, "GPU Ella bytes differ from CPU");
    Ok(())
}

fn run_head(head: usize, validation: bool) -> Result<Times> {
    let mut gpu = GpuEncoder::new(None, validation)?;
    let pool = gpu.create_capture_pool(WIDTH, HEIGHT, PADDED)?;
    let mut copier = gpu.create_verified_shared_capture_copier()?;
    let mut source = Source::new(&gpu)?;
    let mut producer = GpuEncoder::new(None, validation)?;
    let _producer_pool = producer.create_capture_pool(WIDTH, HEIGHT, PADDED)?;
    let mut fill = producer.create_shared_capture_copier()?;
    let fd = source.fd.as_fd();
    let buffer = ImportedBuffer::with_usage(
        producer.ctx.clone(),
        fd,
        source_key(fd)?,
        vk::BufferUsageFlags::TRANSFER_DST,
    )?;

    let mut times = Times::default();
    let mut previous = None;
    let mut expected = vec![0; BYTES];
    let count = if validation {
        CASES.len() + 1
    } else {
        WARMUP + SAMPLES
    };
    for i in 0..count {
        if i == WARMUP {
            times = Times::default();
        }
        // Validate scrolling, motion and sparse changes against known RGB data.
        // Timed cases use fresh GPU fills to avoid warming the CPU source cache.
        let mut rgb = if let Some(&case) = CASES.get(i).filter(|_| validation) {
            let rgb = generate(case, WIDTH, HEIGHT, i, head, DEFAULT_SEED);
            for (dst, &[r, g, b]) in expected
                .as_chunks_mut::<4>()
                .0
                .iter_mut()
                .zip(rgb.as_chunks::<3>().0)
            {
                *dst = [b, g, r, i as u8];
            }
            source.write(&expected)?;
            Some(rgb)
        } else {
            let pixel = [i as u8, 73 + head as u8, 0xb9 ^ i as u8, 0xec];
            expected.as_chunks_mut::<4>().0.fill(pixel);
            fill_fixture_on_gpu(&mut fill, &buffer, u32::from_le_bytes(pixel), true)?;
            None
        };
        let gpu_first = (head + i).is_multiple_of(2);
        for gpu_path in [gpu_first, !gpu_first] {
            let mut writer = pool.acquire().map_err(anyhow::Error::msg)?;
            if gpu_path {
                source.capture(&mut copier, &mut writer, &mut times, i == 0)?;
            } else {
                source.read(&mut writer, &mut times)?;
            }
            let frame = writer
                .complete_grab(&[CaptureRect {
                    x1: 0,
                    y1: 0,
                    x2: WIDTH as i32,
                    y2: HEIGHT as i32,
                }])
                .map_err(anyhow::Error::msg)?
                .context("missing full capture")?;
            let (visible, tail) = frame.pixels().split_at(BYTES);
            ensure!(
                visible == expected && tail.iter().all(|&v| v == 0),
                "incorrect copy or padding on head {head}, iteration {i}, GPU {gpu_path}"
            );
            if gpu_path {
                if let Some(rgb) = rgb.take() {
                    check_codec(&mut gpu, &frame, previous.as_ref(), rgb)?;
                    previous = Some(frame);
                }
            }
        }
    }
    drop((copier, fill, buffer, pool, _producer_pool));
    ensure!(
        gpu.validation_errors() == 0 && producer.validation_errors() == 0,
        "Vulkan validation errors on head {head}"
    );
    Ok(times)
}

#[test]
#[ignore = "private dual 1080p copy benchmark, requires integrated RADV and Vulkan validation"]
fn dual_shared_benchmark() -> Result<()> {
    let run = |validation| -> Result<(Times, Times)> {
        let second = std::thread::spawn(move || run_head(1, validation));
        let first = run_head(0, validation);
        let second = second.join().expect("second capture thread panicked");
        Ok((first?, second?))
    };
    run(true)?;
    let (a, b) = run(false)?;
    println!(
        "{}",
        json!({
            "heads": 2, "bytes_per_frame": BYTES, "warmup_per_head": WARMUP,
            "samples_per_head": SAMPLES, "validation_errors": 0,
            "native_comparisons": 2 * (CASES.len() - 1), "native_encodes": 2 * CASES.len(),
            "cpu_copy_only": a.copy_only.mean_ms(&b.copy_only),
            "cpu_with_dma_buf_sync": a.cpu.mean_ms(&b.cpu),
            "gpu_with_fence_export": a.gpu.mean_ms(&b.gpu),
        })
    );
    Ok(())
}
