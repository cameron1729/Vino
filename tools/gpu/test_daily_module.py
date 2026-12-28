# SPDX-License-Identifier: GPL-2.0-or-later
"""Run the module lifecycle in a disposable tree, with all host operations replaced."""
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('daily_module', Path(__file__).with_name('daily_module.py'))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class PrivateModuleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.root = root
        self.version = '7.0.0-44-generic'
        self.vendor = root / 'vendor.ko'
        self.vendor.write_bytes(b'original')
        for name, value in {'HOME': root / 'opt/vino-evdi', 'PACKAGE': root / 'opt/vino-daily',
                            'SYS': root / 'sys/module/evdi',
                            'UNITS': root / 'etc/systemd/system/systemd-modules-load.service.d',
                            'KERNEL': root / 'etc/kernel', 'CMDLINE': root / 'cmdline',
                            'TRIAL': root / 'run/trial.json'}.items():
            self.use(patch.object(module, name, value))
        for folder in (module.HOME.parent, module.UNITS.parent, module.KERNEL / 'postinst.d',
                       module.KERNEL / 'header_postinst.d'):
            folder.mkdir(parents=True, exist_ok=True)
        module.CMDLINE.write_text('quiet')
        module.PACKAGE.mkdir()
        (module.PACKAGE / 'daily_module.py').write_bytes(Path(module.__file__).read_bytes())
        self.use(patch.object(module.os, 'uname', return_value=SimpleNamespace(
            release=self.version, machine='x86_64')))
        self.use(patch.object(module, 'protected', side_effect=self.local))
        self.command = self.use(patch.object(module, 'command', side_effect=self.no_commands))
        self.use(patch.object(module, 'stock', side_effect=self.stock))
        self.loader = self.use(patch.object(module, 'check_loader'))
        self.use(patch.object(module, 'preflight', side_effect=self.preflight))
        self.build = self.use(patch.object(module, 'build', side_effect=self.fake_build))
        self.verify = self.use(patch.object(module, 'verify_build', side_effect=self.verify_build))

    def use(self, mock):
        result = mock.start()
        self.addCleanup(mock.stop)
        return result

    def local(self, path, *, directory=False):
        self.assertTrue(path.is_relative_to(self.root))
        if path.is_symlink() or not (path.is_dir() if directory else path.is_file()):
            raise RuntimeError('bad path')
        return path

    def stock(self, kernel):
        module.validate_kernel(kernel)
        return self.vendor

    def preflight(self, kernel):
        return {'kernel': kernel, 'original_sha256': module.digest(self.stock(kernel)),
                'srcversion': module.CANDIDATE, 'abi': 2}

    @staticmethod
    def no_commands(*args, **kwargs):
        raise AssertionError(f'Unexpected command {args}')

    @staticmethod
    def fake_build(root, kernel):
        path = root / 'evdi.ko'
        path.write_bytes(kernel.encode())
        return path

    @staticmethod
    def verify_build(module_file, _):
        return dict(build_id='ab' * 20, sha256=module.digest(module_file))

    @staticmethod
    def loaded():
        (module.SYS / 'parameters').mkdir(parents=True)
        (module.SYS / 'notes').mkdir()
        (module.SYS / 'notes/.note.gnu.build-id').write_bytes(
            bytes.fromhex('040000001400000003000000474e5500' + 'ab' * 20))
        (module.SYS / 'srcversion').write_text(module.CANDIDATE)
        (module.SYS / 'parameters/copy_batch_rows').write_text('0')
        (module.SYS / 'parameters/shared_capture_abi').write_text('2')

    def test_preflight_and_install_are_separate_from_live_state(self):
        self.assertFalse(module.check_install()['already_installed'])
        self.assertFalse(module.HOME.exists())
        result = module.install()
        self.assertEqual(result['activation'], 'next boot')
        self.assertTrue(result['reboot_required'])
        self.assertFalse(result['already_installed'])
        self.assertTrue(result['staged'])
        self.assertEqual(module.module_status()['active'], False)
        for path, (content, mode) in module.integration().items():
            self.assertEqual(path.read_bytes(), content)
            self.assertEqual(path.stat().st_mode & 0o777, mode)
            if path.parent == module.UNITS:
                self.assertIn(b'Wants=vino-evdi-load.service', content)
            else:
                self.assertIn(b'/usr/bin/python3 -I -S -B ', content)
        self.loaded()
        self.assertEqual(module.installed_configuration(), dict(rows=0, previous=0, srcversion=module.CANDIDATE))
        self.assertTrue(module.module_status()['active'])
        self.assertFalse(module.module_status()['reboot_required'])
        module.uninstall()
        self.assertFalse(module.HOME.exists())
        self.assertFalse(module.UNITS.exists())
        self.assertFalse(any(p.exists() for p in module.integration()))
        self.assertTrue(module.SYS.exists())
        self.assertEqual(self.vendor.read_bytes(), b'original')
        self.command.assert_not_called()

    def test_repeated_setup_reuses_staged_image_without_rebuilding(self):
        module.install()
        self.assertTrue(module.check_install()['already_installed'])
        inactive = module.install()
        self.assertTrue(inactive['already_installed'])
        self.assertFalse(inactive['active'])
        self.assertTrue(inactive['reboot_required'])
        self.loaded()
        active = module.install()
        self.assertTrue(active['already_installed'])
        self.assertEqual(active['activation'], 'running')
        self.assertFalse(active['reboot_required'])
        self.assertEqual(self.build.call_count, 1)

    def test_setup_dry_run_is_machine_readable_before_and_after_staging(self):
        def plan():
            with patch.object(module.sys, 'argv', ['daily_module.py', 'install', '--dry-run']), \
                    patch('builtins.print') as output:
                module.main()
            return json.loads(output.call_args.args[0])
        first = plan()
        self.assertFalse(first['already_installed'])
        self.assertIn(str(module.HOME), first['would_install'])
        self.build.assert_not_called()
        module.install()
        second = plan()
        self.assertTrue(second['already_installed'])
        self.assertEqual(second['would_install'], [])
        self.assertEqual(self.build.call_count, 1)

    def test_original_module_wins_a_race_during_dependency_loading(self):
        module.install()
        def on_load(*args, **kwargs):
            if args[-1] == 'drm_ttm_helper':
                self.loaded()
                (module.SYS / 'srcversion').write_text(module.ORIGINAL)
        self.command.side_effect = on_load
        module.boot()
        self.assertTrue(all(c.args[0] == 'modprobe' for c in self.command.call_args_list))
        status = module.module_status()
        self.assertEqual(status['loaded'], module.ORIGINAL)
        self.assertTrue(status['staged'])
        self.assertFalse(status['active'])
        self.assertTrue(status['reboot_required'])

    def test_staged_module_and_verified_temporary_do_not_require_immediate_reboot(self):
        module.TRIAL.parent.mkdir()
        module.TRIAL.touch()
        with patch.object(module, 'temporary_configuration'):
            result = module.install()
        self.assertTrue(result['temporary_active'])
        self.assertFalse(result['reboot_required'])
        self.assertEqual(result['activation'], 'next boot')

    def test_repeat_setup_rejects_broken_hooks_or_helper(self):
        module.install()
        helper = module.HOME / 'daily_module.py'
        data = helper.read_bytes()
        helper.write_bytes(b'changed')
        with self.assertRaisesRegex(RuntimeError, 'helper differs'):
            module.install()
        helper.write_bytes(data)
        path = next(iter(module.integration()))
        path.unlink()
        self.assertFalse(module.module_status()['staged'])
        with self.assertRaisesRegex(RuntimeError, 'Missing module integration'):
            module.install()
        self.assertEqual(self.build.call_count, 1)
        module.uninstall()

    def test_checks_digest_build_id_abi_and_parameter(self):
        module.install()
        self.loaded()
        for path in (self.vendor, module.HOME / self.version / 'evdi.ko', module.HOME / self.version / 'build.json',
                     module.SYS / 'notes/.note.gnu.build-id', module.SYS / 'parameters/shared_capture_abi',
                     module.SYS / 'srcversion', module.SYS / 'parameters/copy_batch_rows'):
            with self.subTest(path=path):
                data = path.read_bytes()
                path.write_bytes(b'changed')
                self.assertFalse(module.module_status()['active'])
                path.write_bytes(data)
                self.assertTrue(module.module_status()['active'])

    def test_temporary_state_and_loaded_image_must_agree(self):
        self.loaded()
        note = module.SYS / 'notes/.note.gnu.build-id'
        note.write_bytes(note.read_bytes()[:16] + bytes.fromhex(module.TRIAL_BUILD_ID))
        directory = '/var/tmp/vino-evdi-module-abcdefgh'
        records = {
            module.TRIAL: {'directory': directory},
            Path(directory) / 'state.json': dict(phase='complete', kernel=self.version, goal='candidate',
                versions=dict(candidate=module.CANDIDATE, original=module.ORIGINAL),
                hashes=dict(original=module.digest(self.vendor), candidate=module.TRIAL_SHA)),
            Path(directory) / 'recovery.json': dict(switched=True, errors=[], fallback_used=False)}

        def stage(path, *, trial_parent=False):
            self.assertEqual(trial_parent, path != module.TRIAL)
            return SimpleNamespace(read_text=lambda: json.dumps(records[path]))
        with patch.object(module, 'protected', side_effect=stage):
            self.assertEqual(module.temporary_configuration()['srcversion'], module.CANDIDATE)
            for key, data in [('goal', 'restore'), ('kernel', 'another'), ('phase', 'failed'),
                              ('hashes', {}), ('versions', {})]:
                with patch.dict(records[Path(directory) / 'state.json'], {key: data}):
                    with self.assertRaises(RuntimeError):
                        module.temporary_configuration()
            with patch.dict(records[module.TRIAL], {'directory': '/tmp/fake'}):
                with self.assertRaises(RuntimeError):
                    module.temporary_configuration()
            records[Path(directory) / 'recovery.json']['fallback_used'] = True
            with self.assertRaises(RuntimeError):
                module.temporary_configuration()

    def test_keeps_unknown_files(self):
        path = next(iter(module.integration()))
        path.write_bytes(b'unrelated')
        with self.assertRaises(RuntimeError):
            module.install()
        self.assertEqual(path.read_bytes(), b'unrelated')
        path.unlink()
        module.install()
        path.write_bytes(b'edited')
        with self.assertRaises(RuntimeError):
            module.uninstall()
        self.assertEqual(path.read_bytes(), b'edited')
        self.assertTrue(module.HOME.exists())

    def test_failed_build_leaves_vendor_untouched(self):
        self.verify.side_effect = RuntimeError('signing')
        with self.assertRaisesRegex(RuntimeError, 'signing'):
            module.install()
        self.assertFalse(any(p.exists() for p in module.integration()))
        self.assertFalse(module.HOME.exists())
        self.assertEqual(self.vendor.read_bytes(), b'original')

    def test_partial_install_rolls_back_only_our_hooks(self):
        original = os.link
        last = list(module.integration())[-1]

        def interrupted(source, destination):
            if destination == last:
                destination.write_bytes(b'other')
            original(source, destination)
        with patch.object(module.os, 'link', side_effect=interrupted):
            with self.assertRaises(FileExistsError):
                module.install()
        self.assertFalse(module.HOME.exists())
        self.assertEqual([p for p in module.integration() if p.exists()], [last])
        self.assertEqual(last.read_bytes(), b'other')

    def test_uninstall_checks_all_private_files_before_removal(self):
        module.UNITS.mkdir()
        module.install()
        new = module.HOME / self.version / 'manual-backup'
        new.write_bytes(b'other')
        with self.assertRaisesRegex(RuntimeError, 'Unexpected file'):
            module.uninstall()
        self.assertTrue(all(p.exists() for p in module.integration()))
        self.assertEqual(new.read_bytes(), b'other')
        new.unlink()
        module.uninstall()
        self.assertTrue(module.UNITS.exists())

    def test_header_and_image_hooks_do_not_build_twice(self):
        module.install()
        added = '7.0.0-45-generic'
        self.assertEqual(module.rebuild(added), module.rebuild(added))
        self.assertEqual(self.build.call_count, 2)
        self.assertEqual(module.inspect(self.version)['kernel'], self.version)
        self.assertEqual(module.inspect(added)['kernel'], added)

    def test_unsupported_update_keeps_stock_and_previous_build(self):
        module.install()
        for kernel in ('8.0.0-1-generic', '../', '7.0.0-../etc', '7.0.0-45-generic\n'):
            with self.assertRaises(RuntimeError):
                module.rebuild(kernel)
        self.assertEqual(self.build.call_count, 1)
        self.assertEqual(module.inspect(self.version)['kernel'], self.version)

    def test_boot_requires_intact_vendor_and_candidate(self):
        module.install()
        self.vendor.write_bytes(b'changed')
        with self.assertRaises(RuntimeError):
            module.boot()
        self.command.assert_not_called()

    def test_boot_defers_to_manual_override_and_already_loaded_driver(self):
        module.install()
        module.CMDLINE.write_text('quiet vino.evdi=stock')
        module.boot()
        module.CMDLINE.write_text('quiet')
        self.loaded()
        module.boot()
        self.command.assert_not_called()

    def test_boot_only_loads_dependencies_and_verified_module(self):
        module.install()
        self.command.side_effect = None
        with patch.object(module, 'installed_configuration') as verify, patch('builtins.print'):
            module.boot()
            verify.assert_called_once()
        self.assertEqual([item.args for item in self.command.call_args_list], [
            ('modprobe', '--config=/etc/modprobe.d', 'amdgpu'),
            ('modprobe', '--config=/etc/modprobe.d', 'drm_ttm_helper'),
            ('insmod', module.HOME / self.version / 'evdi.ko', 'initial_device_count=4', 'copy_batch_rows=0')])
        self.loader.assert_called_once()

    def test_locked_while_installing(self):
        with module.serialised(), self.assertRaises(BlockingIOError), module.serialised():
            self.fail('second lock was allowed')
        with module.serialised():
            pass

    def test_input_tampering_refuses_build(self):
        with patch.object(module, 'HERE', self.root):
            for name in module.PATCHES:
                (self.root / name).write_bytes(b'untrusted')
            with self.assertRaisesRegex(RuntimeError, 'Unexpected patch'):
                module.patches()
        with self.assertRaisesRegex(RuntimeError, 'source differs'):
            module.check_source(self.root)
        (self.root / 'alias').symlink_to(self.vendor)
        with self.assertRaisesRegex(RuntimeError, 'Unexpected source'):
            module.check_source(self.root)

    def test_marker_mismatch_refuses_removal(self):
        module.install()
        (module.HOME / 'owner').write_bytes(b'modified')
        with self.assertRaisesRegex(RuntimeError, 'Unknown installation'):
            module.uninstall()
        self.assertTrue(module.HOME.exists())


class IsolationTests(unittest.TestCase):
    def test_matching_certificate_needs_trust_when_enforced(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp)
            key = marker / 'MOK.priv'
            key.touch(mode=0o600)
            enforce = marker / 'enforce'
            lockdown = marker / 'lockdown'
            enforce.write_text('N')
            lockdown.write_text('[none] integrity confidentiality')
            with patch.multiple(module, SIGNATURES=enforce, LOCKDOWN=lockdown, MOK=marker), \
                    patch.object(module, 'protected', side_effect=lambda path: path), \
                    patch.object(module, 'command') as run:
                run.side_effect = ['serial=00AF30', 'AF:30']
                module.check_signing('vendor')
                run.side_effect = ['serial=00AF30', '99:98']
                with self.assertRaisesRegex(RuntimeError, 'serial differs'):
                    module.check_signing('vendor')
                enforce.write_text('Y')
                run.side_effect = ['serial=00AF30', 'AF:30', RuntimeError('not enrolled')]
                with self.assertRaisesRegex(RuntimeError, 'enrolment'):
                    module.check_signing('vendor')
                self.assertEqual(run.call_args.args, ('mokutil', '--test-key', marker / 'MOK.der'))
                enforce.write_text('N')
                lockdown.write_text('none [integrity] confidentiality')
                run.side_effect = ['serial=00AF30', 'AF:30', 'enrolled']
                module.check_signing('vendor')
                self.assertEqual(run.call_args.args[0], 'mokutil')
                key.chmod(0o644)
                with self.assertRaisesRegex(RuntimeError, 'permissions'):
                    module.check_signing('vendor')

    def test_exact_sticky_parent_exception_is_limited_to_temporary_state(self):
        path = Path('/var/tmp/vino-evdi-module-abcdefgh/state.json')
        attrs = {Path('/var/tmp'): 0o41777, path: 0o100644}
        with patch.object(Path, 'lstat', lambda p: SimpleNamespace(st_mode=attrs.get(p, 0o40755), st_uid=0)):
            self.assertEqual(module.protected(path, trial_parent=True), path)
            with self.assertRaises(RuntimeError):
                module.protected(path)
            attrs[Path('/var/tmp')] = 0o40777
            with self.assertRaises(RuntimeError):
                module.protected(path, trial_parent=True)
            attrs.update({Path('/var/tmp'): 0o41777, path.parent: 0o41777})
            with self.assertRaises(RuntimeError):
                module.protected(path, trial_parent=True)

    def test_all_ancestors_checked_for_ownership_permissions_and_type(self):
        for blocker in ({'st_uid': 1}, {'st_mode': 0o40775}, {'st_mode': 0o120777}):
            def info(path):
                attrs = dict(st_mode=0o100644 if path.name == 'evdi.ko' else 0o40755, st_uid=0)
                if path.name == 'parent':
                    attrs.update(blocker)
                return SimpleNamespace(**attrs)
            with patch.object(Path, 'lstat', info):
                self.assertTrue(module.protected(Path('/good/evdi.ko')))
                with self.assertRaises(RuntimeError):
                    module.protected(Path('/parent/folder/evdi.ko'))

    def test_command_environment(self):
        with patch.object(module.subprocess, 'run', return_value=SimpleNamespace(
                stdout='ok', returncode=0)) as run:
            module.command('dkms', 'build')
        self.assertEqual(run.call_args.kwargs['env'],
                         {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LC_ALL': 'C', 'HOME': '/'})


if __name__ == '__main__':
    unittest.main()
