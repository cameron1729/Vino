#!/usr/bin/python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Opt in to a private Ubuntu DKMS build at boot. Never replace a loaded EVDI."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
HOME = Path('/opt/vino-evdi')
PACKAGE = Path('/opt/vino-daily')
SOURCE = Path('/usr/src/evdi-1.15.1')
SYS = Path('/sys/module/evdi')
UNITS = Path('/etc/systemd/system/systemd-modules-load.service.d')
KERNEL = Path('/etc/kernel')
CMDLINE = Path('/proc/cmdline')
TRIAL = Path('/run/vino-evdi-module-trial.json')
PATH = '/usr/sbin:/usr/bin:/sbin:/bin'
MOK = Path('/var/lib/shim-signed/mok')
SIGNATURES = Path('/sys/module/module/parameters/sig_enforce')
LOCKDOWN = Path('/sys/kernel/security/lockdown')
# Pin the exact Ubuntu source tree and both patches used in the dual desktop run.
# Do not run a Makefile from an arbitrary checkout or accept a self-signed report.
SOURCE_SHA = 'bb04944844b9140aec125cf70f4f29d22be9c7ae47b87a32ae6a257b594bdedc'
PATCHES = {
    'evdi-copy-batching.patch': 'd2f1af9f87bf2317f0fbdb524b57317a5eb595ee14ae8530ea15f8069b9671ca',
    'evdi-shared-capture.patch': '8f5d218db66f9e7b3fc3f1fcece215deb8fb8905fe32615cf733123df5e071ba',
}
ORIGINAL = '12258322BFFCAAE41410871'
CANDIDATE = '325B3E6F728B1837DC1F897'
# Temporary module from the verified 28 December dual capture run.
TRIAL_SHA = '36898b2bf1b4230daa1ba2cdb86dbabf34be38ef911f928e5e3392e7f724a27e'
TRIAL_BUILD_ID = '60527a53a4d7822b51d985eef29d81d6f3c9c385'
MARKER = b'Vino private DKMS build v1\n'
DKMS_CONF = b"""PACKAGE_NAME="vino-evdi"
PACKAGE_VERSION=2
MAKE[0]="make all DKMS_BUILD=1"
CLEAN="make clean KERNELRELEASE=$kernelver DKMS_BUILD=1"
BUILT_MODULE_NAME[0]="evdi"
DEST_MODULE_LOCATION[0]="/kernel/drivers/gpu/drm/evdi"
"""


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def command(*args, cwd='/', timeout=20):
    result = subprocess.run(args, cwd=cwd, timeout=timeout, capture_output=True, text=True,
                            env={'PATH': PATH, 'LC_ALL': 'C', 'HOME': '/'})
    if result.returncode:
        raise RuntimeError(f'{args[0]} failed. {(result.stderr or result.stdout)[-800:].strip()}')
    return result.stdout.strip()


def protected(path, *, directory=False, trial_parent=False):
    """Require unambiguous root-owned paths, including every parent."""
    for parent in (*reversed(path.parents), path):
        s = parent.lstat()
        kind = stat.S_ISDIR if parent != path or directory else stat.S_ISREG
        sticky = trial_parent and parent == Path('/var/tmp') and s.st_mode & stat.S_ISVTX
        require(s.st_uid == 0 and (sticky or not s.st_mode & 0o022) and kind(s.st_mode),
                f'Untrusted owner, type or permissions on {parent}')
    return path


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def validate_kernel(kernel):
    require(os.uname().machine == 'x86_64' and re.fullmatch(r'7\.0\.0-[0-9]+-generic', kernel),
            'Unsupported kernel. Keeping vendor EVDI')


def stock(kernel):
    validate_kernel(kernel)
    vendor = Path('/usr/lib/modules') / kernel / 'updates/dkms'
    selected = Path(command('modinfo', '-k', kernel, '-F', 'filename', 'evdi')).resolve()
    require(selected.parent == vendor and selected.name in ('evdi.ko', 'evdi.ko.zst')
            and command('modinfo', '-F', 'srcversion', protected(selected)) == ORIGINAL,
            'Expected the matching stock EVDI 1.15.1 from Ubuntu DKMS')
    return selected


def check_source(source):
    files = hashlib.sha256()
    for p in sorted(source.rglob('*')):
        require(not p.is_symlink() and (p.is_dir() or p.is_file()), f'Unexpected source entry {p}')
        if p.is_file():
            files.update(f'{digest(p)}  {p.relative_to(source)}\n'.encode())
    require(files.hexdigest() == SOURCE_SHA, 'EVDI source differs from the tested 1.15.1 tree')


def patches():
    data = {name: (HERE / name).read_bytes() for name in PATCHES}
    for name, contents in data.items():
        require(hashlib.sha256(contents).hexdigest() == PATCHES[name], f'Unexpected patch {name}')
    return data


def check_signing(vendor):
    cert = protected(MOK / 'MOK.der')
    key = protected(MOK / 'MOK.priv')  # Metadata only. DKMS handles the private key.
    require(not key.stat().st_mode & 0o077, 'Expected private DKMS signing key permissions')
    serial = command('openssl', 'x509', '-inform', 'DER', '-in', cert, '-noout', '-serial')
    vendor_key = command('modinfo', '-F', 'sig_key', vendor).replace(':', '').upper()
    require(re.fullmatch('serial=[a-fA-F0-9]+', serial) and re.fullmatch('[A-F0-9]+', vendor_key)
            and int(serial.split('=')[1], 16) == int(vendor_key, 16),
            'DKMS certificate serial differs from the installed vendor module')
    # A matching signing identity does not establish that the kernel trusts
    # it. Leave signature policy, key enrolment and firmware settings alone.
    if SIGNATURES.read_text().strip() != 'N' or '[none]' not in LOCKDOWN.read_text().split():
        try:
            command('mokutil', '--test-key', cert)
        except (OSError, RuntimeError) as exc:
            raise RuntimeError('Cannot verify DKMS key enrolment with module enforcement active') from exc


def preflight(kernel):
    vendor = stock(kernel)
    protected(SOURCE, directory=True)
    check_source(SOURCE)
    patches()
    protected((vendor.parents[2] / 'build').resolve() / '.config')
    for name in ('dkms', 'make', 'patch', 'kmodsign', 'openssl', 'modprobe', 'insmod', 'readelf', 'zstd'):
        require(shutil.which(name, path=PATH), f'Missing {name}')
    check_signing(vendor)
    check_loader()
    return {'kernel': kernel, 'original_sha256': digest(vendor), 'srcversion': CANDIDATE, 'abi': 2}


def build(root, kernel, *, unsigned_test=False):
    """Run only DKMS build. Vendor DKMS retains exclusive ownership of evdi.ko."""
    with tempfile.TemporaryDirectory(dir=root) as scratch:
        tmp = Path(scratch)
        tree = tmp / 'dkms'
        tree.mkdir()
        source = tmp / 'src/vino-evdi-2'
        shutil.copytree(SOURCE, source, symlinks=True)
        check_source(source)
        for name in PATCHES:
            patch = root / name
            require(digest(patch) == PATCHES[name], f'Unexpected patch {name}')
            command('patch', '--batch', '--fuzz=0', '-p1', '-i', patch, cwd=source)
        (source / 'dkms.conf').write_bytes(DKMS_CONF)
        opts = []
        if unsigned_test:
            require(os.geteuid() != 0, 'Use the desktop account for the isolated build check')
            # DKMS 3.0.11 consults this for signing. Kbuild still uses the real headers.
            empty = tmp / 'unsigned-test.config'
            empty.touch()
            opts = ['--config', empty]
        command('dkms', 'build', '--dkmstree', tree, '--sourcetree', tmp / 'src',
                '-m', 'vino-evdi', '-v', '2', '-k', kernel, '-j', '4', *opts,
                cwd=tmp, timeout=300)
        out = tree / 'vino-evdi/2' / kernel / 'x86_64/module'
        module = root / 'evdi.ko'
        if (out / 'evdi.ko.zst').is_file():
            command('zstd', '-q', '-d', out / 'evdi.ko.zst', '-o', module)
        else:
            shutil.copyfile(out / 'evdi.ko', module)
        module.chmod(0o644)
        return module


def verify_build(module, kernel, *, unsigned_test=False):
    def field(name):
        return command('modinfo', '-F', name, module)
    require(field('name') == 'evdi' and field('vermagic').split()[0] == kernel
            and field('srcversion') == CANDIDATE and field('depends') == 'drm_ttm_helper'
            and 'shared_capture_abi:' in field('parm'), 'Unexpected private EVDI build')
    if not unsigned_test:
        key = field('sig_key')
        require(key and key == command('modinfo', '-F', 'sig_key', stock(kernel)),
                'DKMS signing key differs from the vendor module')
    match = re.search(r'Build ID: ([0-9a-f]{40})\b', command('readelf', '-n', module))
    require(match, 'Missing GNU build ID')
    return {'build_id': match.group(1), 'sha256': digest(module)}


def inspect(kernel):
    """Validate the private file and the vendor fallback at point of use."""
    original = stock(kernel)
    require(protected(HOME / 'owner').read_bytes() == MARKER, 'Unknown installation')
    folder = HOME / kernel
    metadata = json.loads(protected(folder / 'build.json').read_text())
    module = protected(folder / 'evdi.ko')
    require(isinstance(metadata, dict) and metadata.get('kernel') == kernel and metadata.get('abi') == 2
            and metadata.get('original_sha256') == digest(original)
            and metadata.get('srcversion') == CANDIDATE and metadata.get('sha256') == digest(module)
            and re.fullmatch('[0-9a-f]{40}', str(metadata.get('build_id'))), 'Stale or incomplete EVDI build')
    return metadata


def loaded_configuration(build_id):
    note = (SYS / 'notes/.note.gnu.build-id').read_bytes()
    require(note == bytes.fromhex('040000001400000003000000474e5500' + build_id)
            and (SYS / 'srcversion').read_text().strip() == CANDIDATE
            and (SYS / 'parameters/shared_capture_abi').read_text().strip() == '2'
            and (SYS / 'parameters/copy_batch_rows').read_text().strip() == '0',
            'Running EVDI does not match the verified build or parameters')
    return dict(rows=0, previous=0, srcversion=CANDIDATE)


def temporary_configuration():
    """Accept only the tested temporary image on the original boot and kernel."""
    try:
        pointer = json.loads(protected(TRIAL).read_text())
        directory = Path(pointer['directory'])
        require(directory.parent == Path('/var/tmp') and re.fullmatch('vino-evdi-module-[a-z0-9_]{8}', directory.name),
                'Unexpected temporary EVDI directory')
        state = json.loads(protected(directory / 'state.json', trial_parent=True).read_text())
        recovery = json.loads(protected(directory / 'recovery.json', trial_parent=True).read_text())
        kernel = os.uname().release
        require(state['kernel'] == kernel and state['goal'] == 'candidate' and state['phase'] == 'complete'
                and state['versions'] == {'original': ORIGINAL, 'candidate': CANDIDATE}
                and state['hashes'] == {'original': digest(stock(kernel)), 'candidate': TRIAL_SHA}
                and recovery == {'switched': True, 'errors': [], 'fallback_used': False},
                'Temporary EVDI records differ from the tested build')
        return loaded_configuration(TRIAL_BUILD_ID)
    except (KeyError, TypeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f'Cannot verify temporary EVDI. {exc}') from exc


def installed_configuration():
    """Match the running image to a protected private DKMS build, independently of trial state."""
    try:
        return loaded_configuration(inspect(os.uname().release)['build_id'])
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f'Cannot verify installed EVDI. {exc}') from exc


def module_status():
    result = dict(kernel=os.uname().release, installed=HOME.exists(), active=False,
                  temporary_active=False, staged=False, reboot_required=False, loaded=None)
    try:
        if SYS.exists():
            result['loaded'] = (SYS / 'srcversion').read_text().strip()
        if TRIAL.exists():
            temporary_configuration()
            result['temporary_active'] = True
    except (OSError, RuntimeError) as error:
        result['temporary_error'] = str(error)
    if result['installed']:
        try:
            info = inspect(result['kernel'])
            check_integration(installing=False, complete=True)
            result['staged'] = True
            loaded_configuration(info['build_id'])
            result['active'] = True
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            if result['staged']:
                result['reboot_required'] = not result['temporary_active']
                result['activation'] = 'next boot'
                if not result['temporary_active']:
                    result['reason'] = str(error)
            else:
                result['reason'] = f'Private boot installation incomplete. {error}'
    if result['active']:
        result['activation'] = 'running'
    return result


def boot():
    # Only the early boot service may try to load the candidate. Keep the
    # original modules-load entry in place so a skipped or failed load falls back.
    if SYS.exists() or 'vino.evdi=stock' in CMDLINE.read_text().split():
        return
    kernel = os.uname().release
    inspect(kernel)
    check_loader()
    for dependency in ('amdgpu', 'drm_ttm_helper'):
        # The local /usr/local prefix is writable by the desktop user.
        # Never run helpers from /usr/local/lib/modprobe.d as root.
        command('modprobe', '--config=/etc/modprobe.d', dependency, timeout=30)
    if not SYS.exists():
        command('insmod', HOME / kernel / 'evdi.ko', 'initial_device_count=4', 'copy_batch_rows=0')
        installed_configuration()
        print(f'Verified private EVDI for {kernel}', flush=True)


def check_loader():
    require('evdi' in protected(Path('/etc/modules-load.d/evdi.conf')).read_text().splitlines(),
            'Missing vendor EVDI fallback at boot')
    config = [line.split() for line in command('modprobe', '--showconfig').splitlines()
              if len(line.split()) >= 2 and line.split()[1] == 'evdi']
    require(['options', 'evdi', 'initial_device_count=4'] in config
            and ['softdep', 'evdi', 'pre:', 'amdgpu'] in config and len(config) == 2
            and protected(Path('/etc/modprobe.d/evdi.conf')).read_text().split()
            == ['options', 'evdi', 'initial_device_count=4', 'softdep', 'evdi', 'pre:', 'amdgpu'],
            'Unsupported EVDI loader policy. Keeping vendor EVDI')


def integration():
    helper = f'/usr/bin/python3 -I -S -B {HOME}/daily_module.py'
    # A failed optional build must never block an Ubuntu kernel upgrade.
    hook = f'#!/bin/sh\n{helper} rebuild "$1" || exit 0\n'.encode()
    # The vendor loader must still run if our optional service times out.
    unit = f"""[Unit]
Description=Select the private Vino EVDI build before normal module loading
DefaultDependencies=no
RefuseManualStart=yes
Before=systemd-modules-load.service
ConditionCapability=CAP_SYS_MODULE
ConditionPathExists=!/sys/module/evdi
ConditionKernelCommandLine=!vino.evdi=stock

[Service]
Type=oneshot
Environment=PATH={PATH}
ExecStart=-{helper} boot
TimeoutStartSec=35s
TimeoutStopSec=3s
""".encode()
    return {
        KERNEL / 'postinst.d/zz-vino-evdi': (hook, 0o755),
        KERNEL / 'header_postinst.d/zz-vino-evdi': (hook, 0o755),
        UNITS.parent / 'vino-evdi-load.service': (unit, 0o644),
        UNITS / '50-vino-evdi.conf': (b'[Unit]\nWants=vino-evdi-load.service\n', 0o644)
    }


def publish(root, kernel):
    """A stale, partial or failed build is never selected by the boot helper."""
    info = preflight(kernel)
    folder = root / kernel
    folder.mkdir(mode=0o755, exist_ok=True)
    protected(folder, directory=True)
    with tempfile.TemporaryDirectory(dir=folder) as scratch:
        temp = Path(scratch)
        for name in PATCHES:
            (temp / name).write_bytes((root / name).read_bytes())
        module = build(temp, kernel)
        image = verify_build(module, kernel)
        require(info == preflight(kernel), 'Vendor module changed during the build')
        info.update(image)
        metadata = temp / 'build.json'
        metadata.write_text(json.dumps(info, indent=2) + '\n')
        metadata.chmod(0o644)
        module.replace(folder / 'evdi.ko')
        metadata.replace(folder / 'build.json')
    return info


def check_integration(*, installing, complete=False):
    protected(UNITS.parent, directory=True)
    for path, (data, mode) in integration().items():
        if path.parent != UNITS or os.path.lexists(UNITS):
            protected(path.parent, directory=True)
        if os.path.lexists(path):
            require(not installing and protected(path).read_bytes() == data
                    and stat.S_IMODE(path.stat().st_mode) == mode,
                    f'Refusing to replace or remove unrelated file {path}')
        elif complete:
            raise RuntimeError(f'Missing module integration file {path}')


def check_install():
    protected(HOME.parent, directory=True)
    kernel = os.uname().release
    exists = os.path.lexists(HOME)
    check_integration(installing=not exists, complete=exists)
    for path in (Path('/opt'), Path('/usr')):
        require(path.stat().st_dev == Path('/').stat().st_dev,
                'Early boot needs /opt and /usr on the root filesystem')
    if exists:
        # Setup may be repeated after a cancelled startup. Never overwrite a
        # user's existing installation or report that this invocation owns it.
        info = inspect(kernel)
        owned_payload()
        here = Path(__file__).resolve()
        require(digest(protected(HOME / 'daily_module.py')) == digest(here)
                and all(digest(protected(HOME / name)) == sha for name, sha in PATCHES.items()),
                'Existing private module helper differs. Uninstall it before changing versions')
        check_loader()
    else:
        info = preflight(kernel)
    return dict(info, already_installed=exists)


@contextlib.contextmanager
def serialised():
    # Lock a stable root-owned parent inode across initial install, uninstall
    # and postinst. No stale per-install lock remains after rollback.
    parent = protected(HOME.parent, directory=True)
    fd = os.open(parent, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def install():
    kernel = os.uname().release
    plan = check_install()
    if plan['already_installed']:
        return dict(plan, **module_status(), running_module_changed=False)
    with tempfile.TemporaryDirectory(dir=HOME.parent) as scratch:
        stage = Path(scratch)
        (stage / 'owner').write_bytes(MARKER)
        if not UNITS.exists():
            (stage / 'created-drop-in-directory').touch()
        (stage / 'daily_module.py').write_bytes(protected(PACKAGE / 'daily_module.py').read_bytes())
        for name, data in patches().items():
            (stage / name).write_bytes(data)
        info = publish(stage, kernel)
        stage.chmod(0o755)
        stage.rename(HOME)
    created = []
    try:
        for path, (data, mode) in integration().items():
            path.parent.mkdir(exist_ok=True, mode=0o755)
            with tempfile.TemporaryDirectory(dir=path.parent) as scratch:
                temp = Path(scratch) / 'file'
                temp.write_bytes(data)
                temp.chmod(mode)
                os.link(temp, path)
                created.append(path)
    except BaseException:
        for path in reversed(created):
            path.unlink(missing_ok=True)
        remove_empty_drop_in()
        shutil.rmtree(HOME)
        raise
    return dict(info, **module_status(), already_installed=False, running_module_changed=False)


def check_uninstall():
    protected(HOME, directory=True)
    require(protected(HOME / 'owner').read_bytes() == MARKER, 'Unknown installation')
    check_integration(installing=False)


def remove_empty_drop_in():
    if (HOME / 'created-drop-in-directory').exists():
        with contextlib.suppress(OSError):
            UNITS.rmdir()  # Keep the directory if another drop-in was added.


def owned_payload():
    """Only remove files and kernel directories owned by this installation."""
    files = []
    directories = []
    known = {'daily_module.py', 'owner', 'created-drop-in-directory', *PATCHES}
    for entry in HOME.iterdir():
        if entry.name in known:
            files.append(protected(entry))
        else:
            validate_kernel(entry.name)
            directories.append(protected(entry, directory=True))
            for item in entry.iterdir():
                require(item.name in {'evdi.ko', 'build.json'}, f'Unexpected file {item}')
                files.append(protected(item))
    return files, directories


def uninstall():
    check_uninstall()
    files, directories = owned_payload()
    for path in reversed(integration()):
        path.unlink(missing_ok=True)
    remove_empty_drop_in()
    for path in sorted(files, key=lambda p: p.name == 'owner'):
        path.unlink()
    for path in directories:
        path.rmdir()
    HOME.rmdir()
    return dict(installed=False, running_module_changed=False, stock='next boot')


def rebuild(kernel):
    check_uninstall()
    try:
        return inspect(kernel)
    except (OSError, RuntimeError, ValueError):
        return publish(HOME, kernel)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('status', 'preflight', 'install', 'uninstall',
                                           'test-build', 'rebuild', 'boot'))
    parser.add_argument('kernel', nargs='?')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    if (args.action == 'rebuild') != bool(args.kernel):
        parser.error('Only rebuild requires a kernel version')
    if args.action == 'status':
        result = module_status()
    elif args.action == 'preflight' or args.dry_run:
        if args.action == 'uninstall':
            check_uninstall()
            owned_payload()
            result = {'would_remove': [str(p) for p in (*integration(), HOME)]}
        elif args.action in ('preflight', 'install'):
            result = check_install()
            result['would_install'] = [] if result['already_installed'] else [str(p) for p in (HOME, *integration())]
        else:
            parser.error('--dry-run applies to install and uninstall')
    elif args.action == 'test-build':
        kernel = os.uname().release
        require(os.geteuid() != 0, 'Run the isolated build check as your desktop user')
        preflight(kernel)
        with tempfile.TemporaryDirectory(dir='/tmp') as scratch:
            root = Path(scratch)
            for name, data in patches().items():
                (root / name).write_bytes(data)
            result = verify_build(build(root, kernel, unsigned_test=True), kernel, unsigned_test=True)
    else:
        require(os.geteuid() == 0 and sys.flags.isolated and sys.flags.no_site,
                'Run the installed tool with sudo /usr/bin/python3 -I -S -B')
        os.umask(0o022)
        tool = protected((PACKAGE if args.action == 'install' else HOME) / 'daily_module.py')
        require(Path(__file__).resolve() == tool, f'Run the installed tool at {tool}')
        if args.action == 'boot':
            require(os.environ.get('SYSTEMD_EXEC_PID') == str(os.getpid())
                    and '/system.slice/vino-evdi-load.service' in Path('/proc/self/cgroup').read_text(),
                    'Only the installed early boot unit may load the candidate')
            boot()
            return
        with serialised():
            result = (install() if args.action == 'install' else uninstall()
                      if args.action == 'uninstall' else rebuild(args.kernel))
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f'vino-evdi: {error}')
