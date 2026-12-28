# Persistent EVDI for the Vino daily driver

Shared GPU capture requires the experimental EVDI ABI 2. The
[first dual trial](gpu-shared-capture.md#dual-desktop-result) used a
temporary module that lasts until reboot. The daily service can reuse
a verified temporary module without another sign-out.

The [daily setup](../tools/gpu/install_daily.py) installs userspace, stages
the private EVDI build and enables automatic startup. On a matching temporary
module, setup can switch the monitors to Vino immediately. With stock EVDI
loaded, the private build needs the next planned reboot. The module installer
never unloads a driver. **Both Vino and DisplayLinkManager use the patched
EVDI on supported boots.** Keep access to the laptop panel for the first
reboot and review the [stock boot option](#return-to-stock).

## Check and install

From the Vino checkout, these commands only inspect files or run a disposable
unsigned DKMS build. They require the real file ownership and mount layout of
the host. The tests do not need root, running displays or a dock.

```bash
/usr/bin/python3 -I -S -B tools/gpu/daily_module.py status
/usr/bin/python3 -I -S -B tools/gpu/daily_module.py install --dry-run
/usr/bin/python3 -I -S -B tools/gpu/daily_module.py test-build
```

For permanent setup use the daily installer once from the Vino checkout,
with the [worker built](gpu-daily.md#install-and-start) and the desktop unlocked. The monitors may briefly
go dark while switching drivers. The installer never signs out or reboots.

```bash
sudo /usr/bin/python3 -I -S -B tools/gpu/install_daily.py setup
```

For a separate module-only install after installing userspace,
`sudo /usr/bin/python3 -I -S -B /opt/vino-daily/daily_module.py install`
leaves the desktop alone. It reuses an identical installation and refuses
to overwrite modified hooks or helper files. On failure the vendor files
stay in place. No second installer command is needed after normal setup.

After the next planned reboot, check the result.

```bash
/usr/bin/python3 -I -S -B /opt/vino-evdi/daily_module.py status
journalctl -b -u vino-evdi-load.service --no-pager
```

`installed` means the private build directory exists. `staged` checks the
module record, files and boot hooks. `active` requires a running module
matching its protected metadata, binary hash, GNU build ID, ABI and disabled
copy batching. The worker additionally checks the dock and desktop.
`temporary_active` means the tested temporary build is available now.
In that case `activation` can read `next boot` for the persistent build
while `reboot_required` remains false. If neither matching build is running,
a staged private image requires reboot before Vino can use it.
The temporary path accepts the exact build ID and SHA-256 used in the
28 December trial. The root-owned switch and recovery records must confirm
the same kernel, matching vendor module and a completed switch.

## Boot and updates

This package targets the tested Ubuntu x86-64 installation with the EVDI
1.15.1 source tree, existing signing key, 7.0.0 series generic kernel headers,
four configured EVDI cards, AMDGPU and the stock EVDI modules-load entry.
It pins the source tree and both Vino patches, then runs `dkms build` in
private source and DKMS trees. The candidate must match the tested source
version and the signing key identifier of the installed vendor module.
No vendor DKMS source, registered build, module index or initramfs is replaced.

The private helper, patches, metadata and signed module live under
`/opt/vino-evdi`. Both `/opt` and `/usr` must be on the root filesystem.
An optional dependency in `systemd-modules-load.service.d/50-vino-evdi.conf`
orders `vino-evdi-load.service` before the normal loader. It skips an existing
module and checks the exact vendor module fingerprint and configuration.
If the private build is absent, stale or rejected, the normal loader still
runs. This protects against a failed load. A hang or kernel crash inside a
successfully loaded module can still require manual recovery.

The userspace choice is separate. The daily installer adds
`/etc/systemd/system/displaylink-driver.service.d/60-vino.conf`. It checks
the running module and registered dock before the vendor USB rule can launch
DisplayLinkManager. A stock boot leaves that service available. A Vino
failure on a supported boot can start it using the same loaded EVDI.

The `zz-vino-evdi` hooks in `/etc/kernel/postinst.d` and
`/etc/kernel/header_postinst.d` try a private rebuild after vendor DKMS for
a compatible kernel. They skip a verified build and leave package updates
free to finish on errors. Other kernels and changed vendor sources need a
fresh review. If the vendor driver itself cannot build, this installer cannot
restore it. A changed source or signing key never authorises an unverified
candidate. No Vino build is registered for global DKMS autoinstall.

## Return to stock

For a single stock boot, append `vino.evdi=stock` to the Linux command
line in the boot menu. The optional service also recognises an existing
loaded module and never attempts to replace it.

To remove persistence, [disable the daily worker](gpu-daily.md#stop-and-recover)
and let it hand the monitors back first. Then run these commands before
the next planned reboot.
The private helper can also uninstall itself after userspace removal.

```bash
/usr/bin/python3 -I -S -B /opt/vino-evdi/daily_module.py uninstall --dry-run
sudo /usr/bin/python3 -I -S -B /opt/vino-evdi/daily_module.py uninstall
```

The running module stays loaded until reboot. The stock driver then uses the
vendor module. Uninstall refuses unrelated files or modified hooks. Preserve
them and inspect the mismatch before removing any conflicting configuration.

## Checks on 28 December 2026

The boot journal showed AMDGPU initialising 30.55 seconds after boot and
the normal module loader inserting EVDI at 30.58 seconds. The test system's
initramfs contained the EVDI options file and no EVDI module. The vendor
loader requests AMDGPU first and creates four cards. The private service
preserves this order and loads the required DRM TTM helper. Systemd verified
the generated drop-in and its dependency on the private unit before the
normal loader. The vendor udev script requests DisplayLinkManager through
systemd after the display manager starts. The installed Vino condition
can then skip that request before the vendor executable runs.

Isolated, unprivileged DKMS builds against `7.0.0-43-generic` and
`7.0.0-44-generic` produced the expected candidate source version
`325B3E6F728B1837DC1F897`. An isolated signing check used a disposable
certificate and verified the key identifier and unchanged GNU build ID.
Both vendor modules reported the same signing key identifier as the host
DKMS certificate. The host reported Secure Boot and signature enforcement
off. The vendor module loaded with a kernel signature warning, and
`mokutil` reported the current certificate as unenrolled. The installer
does not change boot policy, enrol keys or disable signature checks.

The [disposable tests](../tools/gpu/test_daily_module.py) exercised install,
repeat setup, uninstall, failed builds, updates, boot decisions and provenance
checks. The [first managed start](gpu-daily.md#first-managed-start) confirmed
installation and staging with the temporary module still loaded. Booting
the installed build and real kernel upgrades remain unverified.
