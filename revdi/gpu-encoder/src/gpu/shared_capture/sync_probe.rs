// SPDX-License-Identifier: GPL-2.0-or-later
//! Before accepting any compositor memory, check the actual Vulkan queue
//! against an ordinary, private AMDGPU buffer with implicit synchronisation.

use super::*;

#[repr(C)]
struct ExportSyncFile {
    flags: u32,
    fd: i32,
}

pub(super) fn export(fd: BorrowedFd<'_>, flags: u32) -> Result<OwnedFd> {
    const EXPORT: libc::Ioctl = libc::_IOWR::<ExportSyncFile>(b'b' as u32, 2);
    let mut args = ExportSyncFile { flags, fd: -1 };
    // SAFETY: the borrowed DMA-buf lives through the ioctl. A successful
    // export transfers a fresh sync_file descriptor to this process.
    if unsafe { libc::ioctl(fd.as_raw_fd(), EXPORT, &mut args) } != 0 {
        return Err(std::io::Error::last_os_error()).context("exporting DMA-buf reservation fence");
    }
    ensure!(args.fd >= 0, "missing DMA-buf reservation fence");
    Ok(unsafe { OwnedFd::from_raw_fd(args.fd) })
}

// DMA_BUF_SYNC_WRITE asks for the dependencies a subsequent writer sees,
// including outstanding reads. An already completed copy proves nothing.
const WRITE: u32 = 2;

pub(super) fn observe(fd: BorrowedFd<'_>) -> Result<(OwnedFd, bool)> {
    let fence = export(fd, WRITE)?;
    let mut poll = libc::pollfd {
        fd: fence.as_raw_fd(),
        events: libc::POLLIN,
        revents: 0,
    };
    // SAFETY: one live descriptor and one writable pollfd, no wait.
    let status = unsafe { libc::poll(&mut poll, 1, 0) };
    if status < 0 {
        return Err(std::io::Error::last_os_error()).context("polling DMA-buf reservation");
    }
    Ok((fence, status == 0))
}

pub(super) fn verify(copier: &mut SharedCaptureCopier) -> Result<()> {
    const BYTES: u64 = 1920 * 1080 * 4;
    let ctx = copier.ctx.clone();
    let owned = amdgpu::fixture(&ctx.instance.raw, ctx.physical, BYTES)?;
    let fd = owned.as_fd();
    let key = source_key(fd)?;
    ensure!(key.length == BYTES, "unexpected private allocation size");
    amdgpu::check_source(&ctx.instance.raw, ctx.physical, fd, key.length)?;
    let input = ImportedBuffer::with_usage(
        ctx.clone(),
        fd,
        key,
        vk::BufferUsageFlags::TRANSFER_SRC
            | vk::BufferUsageFlags::TRANSFER_DST
            | if copier.background.is_some() {
                vk::BufferUsageFlags::STORAGE_BUFFER
            } else {
                vk::BufferUsageFlags::empty()
            },
    )?;
    amdgpu::check_source(&ctx.instance.raw, ctx.physical, fd, key.length)?;
    let target = super::super::Buffer::new(ctx.clone(), BYTES as usize, true)?;
    copier.regions.clear();
    copier.regions.push(vk::BufferCopy::default().size(BYTES));
    // Use ordinary transfers. Never park the GPU on an unsignalled user fence.
    // The only possible new work on this private allocation is our copy.
    for attempt in 0..4u32 {
        let pattern = 0x8c01_3f27 ^ attempt;
        fill_fixture_on_gpu(copier, &input, pattern, true)?;
        wait_producer(export(fd, WRITE)?.as_fd())?;
        if copier.submit_copy(&input, target.raw, Some(fd))? {
            // SAFETY: submit_copy waited for both fences. The target is
            // coherent, exclusively owned and mapped for this entire range.
            let bytes = unsafe { std::slice::from_raw_parts(target.mapped, BYTES as usize) };
            ensure!(
                bytes
                    .as_chunks::<4>()
                    .0
                    .iter()
                    .all(|pixel| *pixel == pattern.to_le_bytes()),
                "private AMDGPU capture returned stale data"
            );
            if copier.background.is_none() {
                return Ok(());
            }
            // Verify the compute reader also publishes its dependency on
            // the imported allocation. Never use a live screen as a probe.
            let output = super::super::Buffer::new(ctx, BYTES as usize, true)?;
            let key = CopyKey {
                input: input.raw,
                stride: 1920 * 4,
                offset: 0,
            };
            let mut observed = false;
            for i in 0..4 {
                let value = if i % 2 == 0 {
                    pattern ^ 0xff00_0000
                } else {
                    pattern ^ 1
                };
                fill_fixture_on_gpu(copier, &input, value, true)?;
                wait_producer(export(fd, WRITE)?.as_fd())?;
                let (same, pending) = copier.compare_copy(key, target.raw, output.raw, Some(fd))?;
                observed |= pending;
                ensure!(
                    same == (i % 2 == 0),
                    "incorrect AMDGPU background comparison"
                );
                // SAFETY: the completed fence covers the entire private output.
                let pixels = unsafe { std::slice::from_raw_parts(output.mapped, BYTES as usize) };
                ensure!(
                    pixels
                        .as_chunks::<4>()
                        .0
                        .iter()
                        .all(|p| *p == value.to_le_bytes()),
                    "incorrect AMDGPU compute copy"
                );
                if observed && i >= 1 {
                    return Ok(());
                }
            }
            bail!("could not observe a pending compute read on the DMA-buf reservation");
        }
    }
    bail!("could not observe a pending GPU copy on the original DMA-buf reservation")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    #[ignore = "requires AMDGPU and RADV, uses only a private GTT buffer"]
    fn implicit_reader_is_visible_to_a_future_writer() -> Result<()> {
        let mut gpu = GpuEncoder::new(None, true)?;
        let _pool = gpu.create_capture_pool(1920, 1080, 1088)?;
        let _verified = gpu.create_verified_shared_capture_copier()?;
        ensure!(gpu.validation_errors() == 0, "Vulkan validation failed");
        Ok(())
    }
}
