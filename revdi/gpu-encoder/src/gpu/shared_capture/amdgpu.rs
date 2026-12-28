// SPDX-License-Identifier: GPL-2.0-or-later
//! Check the original AMDGPU allocation before relying on implicit sync.
//! Import on a separate DRM file so our GEM handle cannot alias a RADV handle.

use anyhow::{ensure, Context, Result};
use ash::vk;
use std::fs::{self, File, OpenOptions};
use std::os::fd::{AsRawFd, BorrowedFd, FromRawFd, OwnedFd};
use std::os::unix::fs::{FileTypeExt, MetadataExt, OpenOptionsExt};
use std::path::Path;

// Linux drm.h and amdgpu_drm.h. GEM_OP returns the creation parameters
// via a pointer in value. Preferred domains do not indicate current placement.
#[repr(C)]
struct PrimeHandle {
    handle: u32,
    flags: u32,
    fd: i32,
}

#[repr(C)]
#[derive(Default, Clone, Copy)]
struct CreateInfo {
    size: u64,
    alignment: u64,
    domains: u64,
    flags: u64,
}

#[repr(C)]
struct GemOp {
    handle: u32,
    op: u32,
    value: u64,
}

const DRM: u32 = b'd' as u32;
const PRIME_FD_TO_HANDLE: libc::Ioctl = libc::_IOWR::<PrimeHandle>(DRM, 0x2e);
const AMDGPU_GEM_OP: libc::Ioctl = libc::_IOWR::<GemOp>(DRM, 0x40 + 0x10);
const GET_GEM_CREATE_INFO: u32 = 0;
const GTT: u64 = 1 << 1;
const VRAM: u64 = 1 << 2;
const EXPLICIT_SYNC: u64 = 1 << 7;
const MIN_SIZE: u64 = 1920 * 1080 * 4;
const MAX_SIZE: u64 = 8192 * 1088 + 65535;

fn render_node(instance: &ash::Instance, physical: vk::PhysicalDevice) -> Result<File> {
    // SAFETY: the caller supplies a physical device enumerated on this instance.
    let extensions = unsafe { instance.enumerate_device_extension_properties(physical)? };
    ensure!(
        extensions
            .iter()
            .any(|e| e.extension_name_as_c_str() == Ok(ash::ext::physical_device_drm::NAME)),
        "shared capture requires VK_EXT_physical_device_drm"
    );
    let mut drm = vk::PhysicalDeviceDrmPropertiesEXT::default();
    let mut driver = vk::PhysicalDeviceDriverProperties::default();
    let mut properties = vk::PhysicalDeviceProperties2::default()
        .push_next(&mut drm)
        .push_next(&mut driver);
    // SAFETY: the two property structures remain live and writable during the call.
    unsafe { instance.get_physical_device_properties2(physical, &mut properties) };
    ensure!(
        properties.properties.vendor_id == 0x1002
            && properties.properties.device_type == vk::PhysicalDeviceType::INTEGRATED_GPU
            && driver.driver_id == vk::DriverId::MESA_RADV
            && drm.has_render == vk::TRUE
            && drm.render_major == 226
            && drm.render_minor >= 128,
        "shared capture requires an integrated AMD GPU using RADV with a DRM render node"
    );
    let node = format!("renderD{}", drm.render_minor);
    // The EVDI acquire ioctl checks the exporting module. Neither that check
    // nor DMA-buf fdinfo identifies the exporting PCI device. A cross-device
    // import would query a wrapper allocation, so reject ambiguous hardware.
    let driver_dir = Path::new("/sys/bus/pci/drivers/amdgpu");
    let device = fs::canonicalize(format!("/sys/class/drm/{node}/device"))?;
    let mut candidates = Vec::new();
    for entry in fs::read_dir(driver_dir)? {
        let entry = entry?;
        if entry.file_name().as_encoded_bytes().contains(&b':') {
            candidates.push(fs::canonicalize(entry.path())?);
        }
    }
    ensure!(
        candidates == [device],
        "shared capture needs a single AMDGPU device matching the RADV render node"
    );
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .custom_flags(libc::O_NOFOLLOW)
        .open(format!("/dev/dri/{node}"))?;
    let meta = file.metadata()?;
    ensure!(
        meta.file_type().is_char_device()
            && i64::from(libc::major(meta.rdev())) == drm.render_major
            && i64::from(libc::minor(meta.rdev())) == drm.render_minor,
        "DRM render node does not match the selected Vulkan device"
    );
    Ok(file)
}

fn validate_info(info: CreateInfo, length: u64) -> Result<()> {
    ensure!(
        info.flags & EXPLICIT_SYNC == 0,
        "AMDGPU source uses explicit sync (BO flags {:#x})",
        info.flags
    );
    // Permit CPU access, memory placement, clearing, wipe and cache hints.
    // Reject special-purpose, encrypted, discardable, DCC and unknown flags.
    const CPU_ACCESS_FLAGS: u64 = 0b111;
    const VRAM_FLAGS: u64 = (1 << 3) | (1 << 5) | (1 << 9);
    const CACHE_FLAGS: u64 = 0b111 << 13;
    const ALLOWED: u64 = CPU_ACCESS_FLAGS | VRAM_FLAGS | CACHE_FLAGS;
    ensure!(
        info.size == length
            && info.domains != 0
            && info.domains & !(GTT | VRAM) == 0
            && info.flags & !ALLOWED == 0,
        "unsupported AMDGPU source (size {}, expected {length}, domains {:#x}, BO flags {:#x})",
        info.size,
        info.domains,
        info.flags
    );
    Ok(())
}

pub(super) fn check_source(
    instance: &ash::Instance,
    physical: vk::PhysicalDevice,
    fd: BorrowedFd<'_>,
    length: u64,
) -> Result<()> {
    ensure!(
        (MIN_SIZE..=MAX_SIZE).contains(&length),
        "unexpected AMDGPU allocation size {length}"
    );
    // Even an AMDGPU GEM object can be exported by the common DRM helper.
    // This sanity check supplements the kernel's module ownership check.
    let fdinfo = fs::read_to_string(format!("/proc/self/fdinfo/{}", fd.as_raw_fd()))?;
    ensure!(
        matches!(
            fdinfo
                .lines()
                .find_map(|line| line.strip_prefix("exp_name:"))
                .map(str::trim),
            Some("drm" | "amdgpu")
        ),
        "expected an original DRM DMA-buf"
    );
    let node = render_node(instance, physical)?;
    let mut prime = PrimeHandle {
        handle: 0,
        flags: 0,
        fd: fd.as_raw_fd(),
    };
    // SAFETY: both descriptors are borrowed until the ioctl returns and
    // prime is writable. Closing this independent DRM file releases its handle.
    if unsafe { libc::ioctl(node.as_raw_fd(), PRIME_FD_TO_HANDLE, &mut prime) } != 0 {
        return Err(std::io::Error::last_os_error())
            .context("importing the AMDGPU source for inspection");
    }
    let mut info = CreateInfo::default();
    let mut op = GemOp {
        handle: prime.handle,
        op: GET_GEM_CREATE_INFO,
        value: std::ptr::addr_of_mut!(info) as u64,
    };
    // SAFETY: both op and the referenced create-info record are writable
    // for the duration of the synchronous ioctl.
    if unsafe { libc::ioctl(node.as_raw_fd(), AMDGPU_GEM_OP, &mut op) } != 0 {
        return Err(std::io::Error::last_os_error())
            .context("querying AMDGPU source creation flags");
    }
    validate_info(info, length)
}

pub(super) fn fixture(
    instance: &ash::Instance,
    physical: vk::PhysicalDevice,
    length: u64,
) -> Result<OwnedFd> {
    allocate_fixture(instance, physical, length, 0)
}

fn allocate_fixture(
    instance: &ash::Instance,
    physical: vk::PhysicalDevice,
    length: u64,
    flags: u64,
) -> Result<OwnedFd> {
    #[repr(C)]
    union GemCreate {
        input: CreateInfo,
        handle: u32,
    }
    const GEM_CREATE: libc::Ioctl = libc::_IOWR::<GemCreate>(DRM, 0x40);
    const PRIME_HANDLE_TO_FD: libc::Ioctl = libc::_IOWR::<PrimeHandle>(DRM, 0x2d);
    ensure!(
        (MIN_SIZE..=MAX_SIZE).contains(&length),
        "invalid private GTT allocation size"
    );
    let node = render_node(instance, physical)?;
    let mut create = GemCreate {
        input: CreateInfo {
            size: length,
            alignment: 4096,
            domains: GTT,
            flags,
        },
    };
    // SAFETY: this is the complete drm_amdgpu_gem_create input/output union.
    if unsafe { libc::ioctl(node.as_raw_fd(), GEM_CREATE, &mut create) } != 0 {
        return Err(std::io::Error::last_os_error())
            .context("creating private AMDGPU GTT allocation");
    }
    let mut prime = PrimeHandle {
        // SAFETY: the successful ioctl filled the output handle.
        handle: unsafe { create.handle },
        flags: (libc::O_RDWR | libc::O_CLOEXEC) as u32,
        fd: -1,
    };
    // SAFETY: prime refers to our new object on the live private render file.
    if unsafe { libc::ioctl(node.as_raw_fd(), PRIME_HANDLE_TO_FD, &mut prime) } != 0 {
        return Err(std::io::Error::last_os_error())
            .context("exporting private AMDGPU GTT allocation");
    }
    ensure!(prime.fd >= 0, "invalid AMDGPU DMA-buf descriptor");
    // SAFETY: exporting this private allocation transferred a fresh fd to us.
    Ok(unsafe { OwnedFd::from_raw_fd(prime.fd) })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::fd::AsFd;

    #[test]
    fn only_ordinary_implicit_amdgpu_sources_are_supported() {
        let base = CreateInfo {
            size: MIN_SIZE,
            domains: GTT,
            ..Default::default()
        };
        for domains in [GTT, VRAM, GTT | VRAM] {
            validate_info(CreateInfo { domains, ..base }, MIN_SIZE).unwrap();
        }
        for flags in [EXPLICIT_SYNC, 1 << 6, 1 << 10, 1 << 12, 1 << 16, 1 << 63] {
            assert!(validate_info(CreateInfo { flags, ..base }, MIN_SIZE).is_err());
        }
        assert!(validate_info(CreateInfo { domains: 0, ..base }, MIN_SIZE).is_err());
        assert!(validate_info(CreateInfo { domains: 1, ..base }, MIN_SIZE).is_err());
        assert!(validate_info(base, MIN_SIZE + 4096).is_err());
    }

    #[test]
    #[ignore = "requires RADV and a single integrated Radeon, uses only private GTT allocations"]
    fn private_amdgpu_sources_distinguish_implicit_and_explicit_sync() -> Result<()> {
        let encoder = super::super::GpuEncoder::new(None, true)?;
        let instance = &encoder.ctx.instance.raw;
        let physical = encoder.ctx.physical;
        let implicit = fixture(instance, physical, MIN_SIZE)?;
        check_source(instance, physical, implicit.as_fd(), MIN_SIZE)?;
        // Querying the BO on a separate file must still work and preserve
        // the implicit policy while RADV has this same allocation imported.
        let key = super::super::source_key(implicit.as_fd())?;
        let imported =
            super::super::ImportedBuffer::new(encoder.ctx.clone(), implicit.as_fd(), key)?;
        check_source(instance, physical, implicit.as_fd(), key.length)?;
        drop(imported);
        ensure!(
            check_source(instance, physical, implicit.as_fd(), MIN_SIZE + 4096).is_err(),
            "GEM size mismatch accepted"
        );
        let explicit = allocate_fixture(instance, physical, MIN_SIZE, EXPLICIT_SYNC)?;
        let error = check_source(instance, physical, explicit.as_fd(), MIN_SIZE).unwrap_err();
        ensure!(error.to_string().contains("explicit sync"), "{error}");
        ensure!(encoder.validation_errors() == 0, "Vulkan validation failed");
        Ok(())
    }
}
