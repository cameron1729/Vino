# SPDX-License-Identifier: GPL-2.0-or-later
"""Exercise the userspace package under a temporary root with no live service changes."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import os
import shlex
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("install_daily", Path(__file__).with_name("install_daily.py"))
pkg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pkg)


class Installation(unittest.TestCase):
    def path(self, target):
        return self.root / target.relative_to("/")

    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        for top in (pkg.PACKAGE.parent, pkg.LAUNCHER.parent, pkg.SYSTEMD, pkg.LOCK.parent):
            self.path(top).mkdir(parents=True)
        for directory in self.root.rglob("*"):
            directory.chmod(0o755)
        stack.enter_context(patch.object(pkg, "LOCK", self.path(pkg.LOCK)))
        stack.enter_context(patch.object(pkg, "OWNER", (os.getuid(), os.getgid())))
        self.src = {name: b"# example\n" for name in pkg.FILES}
        self.src[pkg.WORKER] = b"\x7fELF " + pkg.WORKER_MARKER
        self.commands = []
        self.unit_state = {}
        self.fail_reload = False
        stack.enter_context(patch.object(pkg, "read_source", side_effect=lambda f, *a: self.src[f.name]))
        stack.enter_context(patch.object(pkg, "run", side_effect=self.run_systemctl))

    def run_systemctl(self, *args):
        self.commands.append(args)
        if args == ("daemon-reload",):
            if self.fail_reload:
                self.fail_reload = False
                raise RuntimeError("could not reload")
            return ""
        operation, name, properties = args
        self.assertEqual(operation, "show")
        if name == pkg.VENDOR:
            registered = self.path(pkg.GATE).is_file()
            info = dict(LoadState="loaded", ActiveState="active",
                        DropInPaths=str(pkg.GATE) if registered else "",
                        ExecCondition=pkg.CONDITION if registered else "")
            info.update(self.unit_state.get(name, {}))
            return "\n".join(f"{k}={v}" for k, v in info.items())
        self.assertIn(name, pkg.UNITS)
        installed = self.path(pkg.SYSTEMD / name).is_file()
        state = dict(LoadState="loaded" if installed else "not-found",
                     ActiveState="inactive", FragmentPath=str(pkg.SYSTEMD / name) if installed else "",
                     UnitFileState=("disabled" if name.endswith(".timer") else "static") if installed else "",
                     Job="", DropInPaths="")
        state.update(self.unit_state.get(name, {}))
        return "\n".join(f"{k}={v}" for k, v in state.items())

    def apply(self, action="install", dry=False):
        return pkg.apply(action, 1234, 1234, dry, self.root)

    def test_idempotent_install_upgrade_uninstall(self):
        self.assertIn("No changes", self.apply(dry=True))
        self.assertFalse(pkg.LOCK.exists())
        self.assertEqual(pkg.inspect(self.root, 1234), {})
        self.assertIn("Install complete", self.apply())
        self.assertIn("Already installed", self.apply())
        with self.assertRaisesRegex(RuntimeError, "desktop account"):
            pkg.inspect(self.root, 4321)
        self.src["daily.py"] = b"x = 2\n"
        self.assertIn("Upgrade complete", self.apply())
        self.assertEqual(self.path(pkg.PACKAGE / "daily.py").read_bytes(), b"x = 2\n")
        self.assertIn("Uninstall complete", self.apply("uninstall"))
        self.assertIn("Already absent", self.apply("uninstall"))
        self.assertEqual(pkg.inspect(self.root, 1234), {})
        self.assertEqual(self.commands.count(("daemon-reload",)), 3)
        self.assertEqual(list(self.root.rglob(".vino-stage-*")), [])

    def test_reload_failure_restores_old_payload_and_units(self):
        self.fail_reload = True
        with self.assertRaisesRegex(RuntimeError, "reload"):
            self.apply()
        self.assertEqual(pkg.inspect(self.root, 1234), {})
        self.assertFalse(self.path(pkg.GATE.parent).exists())
        self.apply()
        old = pkg.inspect(self.root, 1234)
        self.src["daily.py"] = b"x = 3\n"
        for action in ("install", "uninstall"):
            self.fail_reload = True
            with self.assertRaisesRegex(RuntimeError, "reload"):
                self.apply(action)
            self.assertEqual(pkg.inspect(self.root, 1234), old)

    def test_rename_failure_rolls_back_published_files(self):
        self.apply()
        old = pkg.inspect(self.root, 1234)
        self.src["daily.py"] = b"x = 3\n"
        rename = pkg.rename

        def fail_on_timer(src, dest, exchange=False):
            if dest.name == "vino-auto.timer":
                raise OSError("device full")
            rename(src, dest, exchange)

        with patch.object(pkg, "rename", side_effect=fail_on_timer):
            with self.assertRaisesRegex(OSError, "device full"):
                self.apply()
        self.assertEqual(pkg.inspect(self.root, 1234), old)

    def test_no_replace_even_if_file_appears_during_staging(self):
        source = self.root / "source"
        dest = self.root / "dest"
        source.write_text("new")
        dest.write_text("original")
        with self.assertRaises(FileExistsError):
            pkg.rename(source, dest)
        self.assertEqual(dest.read_text(), "original")

    def test_foreign_file_symlink_or_writable_destination(self):
        self.path(pkg.GATE.parent).mkdir(mode=0o755)
        for name in (pkg.PACKAGE, *pkg.EXTERNAL):
            target = self.path(name)
            target.symlink_to("/does-not-exist")
            with self.assertRaises((RuntimeError, OSError)):
                self.apply()
            self.assertTrue(target.is_symlink())
            target.unlink()
        self.path(pkg.LAUNCHER).write_text("foreign")
        with self.assertRaisesRegex(RuntimeError, "overwrite"):
            self.apply()
        self.path(pkg.LAUNCHER).unlink()
        self.path(pkg.PACKAGE.parent).chmod(0o775)
        with self.assertRaisesRegex(RuntimeError, "untrusted"):
            self.apply()

    def test_requires_worker_with_brokered_frame_requests(self):
        self.src[pkg.WORKER] = b"\x7fELF VINO_DAILY=1 selects standalone dual GPU capture."
        with self.assertRaisesRegex(RuntimeError, "release worker"):
            self.apply()
        self.assertFalse(self.path(pkg.PACKAGE).exists())

    def test_gate_lifecycle_and_release_payload(self):
        gate = self.path(pkg.GATE)
        self.apply(dry=True)
        self.assertFalse(gate.parent.exists())
        self.apply()
        self.assertEqual(gate.read_text(), f"[Service]\nExecCondition={pkg.CONDITION}\n")
        self.assertEqual(gate.stat().st_mode & 0o777, 0o644)
        for name in ("daily_gate.py", "daily_standalone.py", "daily_login.py", "daily_layout.py"):
            self.assertTrue(self.path(pkg.PACKAGE / name).is_file())
        self.src["daily_gate.py"] += b"# updated\n"
        self.apply()
        self.apply("uninstall")
        self.assertFalse(gate.parent.exists())

    def test_vendor_configuration_preserved(self):
        gate = self.path(pkg.GATE)
        gate.parent.mkdir(mode=0o755)
        self.apply()
        self.apply("uninstall")
        self.assertEqual(list(gate.parent.iterdir()), [])
        gate.parent.rmdir()
        self.apply()
        local = gate.with_name("40-local.conf")
        local.write_text("[Unit]\nDescription=Local driver\n")
        self.apply("uninstall")
        self.assertEqual(list(gate.parent.iterdir()), [local])
        self.assertIn("Local driver", local.read_text())
        gate.write_text("foreign")
        with self.assertRaisesRegex(RuntimeError, "overwrite"):
            self.apply()
        self.assertEqual(gate.read_text(), "foreign")

    def test_dropin_symlink_or_writable_directory_refused(self):
        gate = self.path(pkg.GATE)
        gate.parent.symlink_to(self.root)
        with self.assertRaisesRegex(RuntimeError, "untrusted"):
            self.apply()
        self.assertFalse((self.root / gate.name).exists())
        gate.parent.unlink()
        gate.parent.mkdir()
        gate.parent.chmod(0o777)
        with self.assertRaisesRegex(RuntimeError, "untrusted"):
            self.apply()

    def test_gate_registration_failure_rolls_back_and_removes_new_directory(self):
        self.unit_state[pkg.VENDOR] = dict(ExecCondition="")
        with self.assertRaisesRegex(RuntimeError, "unexpected displaylink-driver"):
            self.apply()
        self.assertFalse(self.path(pkg.GATE.parent).exists())
        self.assertEqual(pkg.inspect(self.root, 1234), {})
        self.assertEqual(self.commands.count(("daemon-reload",)), 2)

    def test_modified_gate_never_removed_or_replaced(self):
        self.apply()
        gate = self.path(pkg.GATE)
        gate.write_text("[Service]\nExecCondition=/usr/bin/false\n")
        for action in ("install", "uninstall"):
            with self.assertRaisesRegex(RuntimeError, "package changed"):
                self.apply(action)
            self.assertIn("/usr/bin/false", gate.read_text())

    def test_early_staging_failure_cleans_only_owned_directory(self):
        gate = self.path(pkg.GATE)
        with patch.object(pkg, "stage_file", side_effect=OSError("full")):
            with self.assertRaisesRegex(OSError, "full"):
                self.apply()
            self.assertFalse(gate.parent.exists())
            gate.parent.mkdir(mode=0o755)
            with self.assertRaisesRegex(OSError, "full"):
                self.apply()
            self.assertEqual(list(gate.parent.iterdir()), [])

    def test_gate_does_not_block_fallback_if_package_disappears(self):
        gate = self.root / "daily_gate.py"
        condition = pkg.CONDITION.replace(str(pkg.PACKAGE / gate.name), str(gate))
        for status in (None, 0, 1):
            if status is not None:
                gate.write_text(f"raise SystemExit({status})")
            result = subprocess.run(shlex.split(condition), capture_output=True, text=True)
            self.assertEqual(result.returncode, status or 0)

    def test_rejects_local_edits_and_hard_links(self):
        self.apply()
        launcher = self.path(pkg.LAUNCHER)
        os.link(launcher, self.root / "alias")
        with self.assertRaisesRegex(RuntimeError, "link"):
            self.apply("uninstall")
        (self.root / "alias").unlink()
        launcher.write_bytes(b"local changes")
        with self.assertRaisesRegex(RuntimeError, "package changed"):
            self.apply("install")
        self.assertEqual(launcher.read_bytes(), b"local changes")

    def test_units_must_be_idle_and_disabled(self):
        self.apply()
        cases = {"ActiveState": "active", "Job": "123", "UnitFileState": "enabled",
                 "DropInPaths": "override", "FragmentPath": "/usr/lib/systemd/system/vino-auto.timer"}
        for key, value in cases.items():
            self.unit_state["vino-auto.timer"] = {key: value}
            with self.assertRaisesRegex(RuntimeError, "busy"):
                self.apply("uninstall")
        self.unit_state["vino-auto.timer"] = {}
        for name in (pkg.PENDING, pkg.ENABLED):
            path = self.path(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
            with self.assertRaisesRegex(RuntimeError, "recovery"):
                self.apply("uninstall")
            path.unlink()

    def test_unsafe_source_or_old_binary_fails_before_publication(self):
        for worker in (b"\x7fELF", b"\x7fELF VINO_DAILY=1 selects managed dual GPU capture."):
            self.src[pkg.WORKER] = worker
            with self.assertRaisesRegex(RuntimeError, "release worker"):
                self.apply()
        self.src["daily.py"] = b"if("
        with self.assertRaises(SyntaxError):
            self.apply()
        self.assertFalse(self.path(pkg.PACKAGE).exists())

    def test_lock_exclusion_and_no_symlink(self):
        with pkg.exclusive(), self.assertRaises(BlockingIOError):
            self.apply()
        pkg.LOCK.unlink()
        pkg.LOCK.symlink_to(self.root / "other")
        with self.assertRaises(OSError):
            self.apply()
        self.assertFalse((self.root / "other").exists())

    def setup_commands(self, *, stock=False, locked=False, preexisting=False,
                       fail=None, save_policy=False, unverified=False):
        calls = []

        def observe(args, uid, gid, *, desktop=False, display=False):
            self.assertEqual((uid, gid), (1234, 1234))
            if args[0] == str(pkg.LAUNCHER):
                self.assertFalse(desktop)
                self.assertTrue(display)
                self.assertEqual(args[1], "enable")
                calls.append(args[1:])
                # Simulate the launcher taking its own shared install lock.
                with pkg.LOCK.open("rb") as stream:
                    pkg.fcntl.flock(stream, pkg.fcntl.LOCK_SH | pkg.fcntl.LOCK_NB)
                if save_policy:
                    policy = self.path(pkg.ENABLED)
                    policy.parent.mkdir(parents=True)
                    policy.touch()
                if fail == "enable":
                    raise RuntimeError("no startup")
                return
            self.assertEqual(args[:len(pkg.PYTHON)], pkg.PYTHON)
            helper, *command = args[len(pkg.PYTHON):]
            calls.append(command)
            if command[0] == "preflight":
                self.assertTrue(desktop)
                self.assertEqual(helper.name, "daily.py")
                if fail == "preflight":
                    raise RuntimeError("preflight failed")
                return "{}"
            self.assertEqual(helper.name, "daily_module.py")
            if not desktop:
                self.assertEqual(helper, pkg.MODULE if command[0] == "uninstall"
                                 else pkg.PACKAGE / "daily_module.py")
            if command[0] == "status":
                return json.dumps(dict(active=False, temporary_active=not stock and not unverified,
                                       loaded=pkg.STOCK if stock else "candidate"))
            if command == ["install"] and fail == "build":
                raise RuntimeError("build failed")
            return json.dumps(dict(already_installed=preexisting, staged=True, reboot_required=stock,
                                   loaded=pkg.STOCK if stock else "candidate", active=False,
                                   temporary_active=not stock and fail != "module",
                                   running_module_changed=False))

        for item in [patch.object(pkg, "invoke", side_effect=observe),
                     patch.object(pkg, "locked_desktop", return_value=locked)]:
            item.start()
            self.addCleanup(item.stop)
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        return calls

    def test_setup_calls_preflight_then_installs_and_enables(self):
        calls = self.setup_commands()
        message = self.apply("setup")
        self.assertIn("future logins", message)
        self.assertIn("stays connected through screen locking", message)
        self.assertIn("DisplayLink is available for recovery", message)
        self.assertEqual(calls, [["status"], ["install", "--dry-run"], ["preflight"],
                                 ["install"], ["enable"]])

    def test_stock_boot_defers_activation(self):
        calls = self.setup_commands(stock=True)
        self.assertIn("after reboot", self.apply("setup"))
        self.assertIn(["preflight", "--next-boot"], calls)
        self.assertEqual(calls[-1], ["enable", "--next-boot"])

    def test_setup_dry_run_without_writes(self):
        calls = self.setup_commands()
        self.assertIn("No changes", self.apply("setup", dry=True))
        self.assertEqual(calls, [["status"], ["install", "--dry-run"], ["preflight"]])
        self.assertFalse(pkg.LOCK.exists())
        self.assertEqual(pkg.inspect(self.root, 1234), {})

    def test_setup_locked_dry_run_defers_and_real_setup_stops(self):
        calls = self.setup_commands(locked=True)
        self.assertIn("deferred", self.apply("setup", dry=True))
        self.assertFalse(pkg.LOCK.exists())
        self.assertEqual(pkg.inspect(self.root, 1234), {})
        with self.assertRaisesRegex(RuntimeError, "unlock KDE"):
            self.apply("setup")
        self.assertEqual(calls, [["status"], ["install", "--dry-run"]] * 2)

    def test_unknown_module_never_installs(self):
        calls = self.setup_commands(unverified=True)
        with self.assertRaisesRegex(RuntimeError, "unverified"):
            self.apply("setup")
        self.assertEqual(calls, [["status"]])

    def test_preflight_failure_leaves_boot_and_desktop_alone(self):
        calls = self.setup_commands(fail="preflight")
        with self.assertRaisesRegex(RuntimeError, "preflight failed"):
            self.apply("setup")
        self.assertEqual(calls[-1], ["preflight"])
        self.assertNotIn(["install"], calls)

    def test_build_failure_never_enables(self):
        calls = self.setup_commands(fail="build")
        with self.assertRaisesRegex(RuntimeError, "build failed"):
            self.apply("setup")
        self.assertEqual(calls[-1], ["install"])

    def test_enable_failure_rolls_back_only_new_module(self):
        calls = self.setup_commands(fail="enable")
        with self.assertRaisesRegex(RuntimeError, "no startup"):
            self.apply("setup")
        self.assertEqual(calls[-2:], [["enable"], ["uninstall"]])
        self.assertTrue(self.path(pkg.MANIFEST).is_file())

    def test_changed_temporary_module_rolls_back_before_enable(self):
        calls = self.setup_commands(fail="module")
        with self.assertRaisesRegex(RuntimeError, "activation changed"):
            self.apply("setup")
        self.assertEqual(calls[-2:], [["install"], ["uninstall"]])
        self.assertNotIn(["enable"], calls)

    def test_enable_failure_keeps_existing_module(self):
        calls = self.setup_commands(preexisting=True, fail="enable")
        with self.assertRaisesRegex(RuntimeError, "no startup"):
            self.apply("setup")
        self.assertEqual(calls[-1], ["enable"])

    def test_enable_failure_after_policy_keeps_module(self):
        calls = self.setup_commands(fail="enable", save_policy=True)
        with self.assertRaisesRegex(RuntimeError, "no startup"):
            self.apply("setup")
        self.assertEqual(calls[-1], ["enable"])
        with self.assertRaisesRegex(RuntimeError, "already enabled"):
            self.apply("setup")

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze unavailable")
    def test_unit_files_verify_offline(self):
        self.apply()
        units = [self.path(pkg.SYSTEMD / name) for name in pkg.UNITS]
        vendor = self.path(pkg.SYSTEMD / pkg.VENDOR)
        vendor.write_text("[Unit]\nDescription=Simulated driver\n[Service]\nExecStart=/usr/bin/true\n")
        units.append(vendor)
        result = subprocess.run(["systemd-analyze", "verify", "--man=no", "--generators=no",
                                 "--recursive-errors=no", *units], capture_output=True, text=True,
                                env=dict(os.environ, SYSTEMD_UNIT_PATH=f"{vendor.parent}:",
                                         SYSTEMD_LOG_LEVEL="debug"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(str(pkg.PACKAGE / "daily_gate.py"), result.stdout)
        self.assertIn("WantedBy=timers.target", pkg.UNITS["vino-auto.timer"])
        for key in ("OnBootSec=2s", "OnUnitInactiveSec=3s", "AccuracySec=500ms"):
            self.assertIn(key, pkg.UNITS["vino-auto.timer"])
        self.assertIn("After=display-manager.service", pkg.UNITS["vino-auto.service"])
        self.assertIn(f"test -e {pkg.PENDING} || exec {pkg.COMMAND} auto", pkg.UNITS["vino-auto.service"])
        self.assertNotIn("WantedBy", pkg.UNITS["vino-daily.service"])
        self.assertIn(f"ExecStop={pkg.COMMAND} graceful", pkg.UNITS["vino-daily.service"])
        self.assertIn("ExecStopPost=", pkg.UNITS["vino-daily.service"])
        self.assertIn("NotifyAccess=main", pkg.UNITS["vino-daily.service"])
        self.assertIn("WatchdogSec=8s", pkg.UNITS["vino-daily.service"])
        self.assertIn("KillSignal=SIGKILL", pkg.UNITS["vino-daily.service"])
        self.assertIn("WatchdogSignal=SIGKILL", pkg.UNITS["vino-daily.service"])
        self.assertIn("TimeoutAbortSec=3s", pkg.UNITS["vino-daily.service"])
        self.assertIn("Restart=no", pkg.UNITS["vino-daily.service"])
        self.assertIn(b'/usr/bin/python3 -I -S -B /opt/vino-daily/daily.py "$@"',
                      self.path(pkg.LAUNCHER).read_bytes())


class SourceTests(unittest.TestCase):
    def test_setup_identity_and_privilege_drop(self):
        account = SimpleNamespace(pw_name="desktop", pw_dir="/home/desktop", pw_gid=502)
        with (patch.object(pkg.pwd, "getpwuid", return_value=account),
              patch.object(pkg.os, "geteuid", return_value=0),
              patch.object(pkg.os, "getgrouplist", return_value=[502, 503]),
              patch.object(pkg.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "ok")) as run):
            for desktop in (True, False):
                pkg.invoke(["example"], 501, 502, desktop=desktop)
                options = run.call_args.kwargs
                env = options["env"]
                self.assertEqual((env["SUDO_UID"], env["SUDO_GID"], env["SUDO_USER"]),
                                 ("501", "502", "desktop"))
                self.assertEqual(env["PATH"], pkg.PATH)
                self.assertNotIn("PYTHONPATH", env)
                self.assertNotIn("DISPLAY", env)
                if desktop:
                    self.assertEqual(options["user"], 501)
                    self.assertEqual(options["group"], 502)
                    self.assertEqual(options["extra_groups"], [502, 503])
                else:
                    self.assertNotIn("user", options)

    def test_excludes_foreign_files_links_and_named_pipes(self):
        uid, gid = os.getuid(), os.getgid()
        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp) / "checkout"
            checkout.mkdir(mode=0o700)
            script = checkout / "daily.py"
            script.write_bytes(b"# example\n")
            script.chmod(0o600)
            (checkout / "link.py").symlink_to(script)
            os.mkfifo(checkout / "pipe")
            original_open = os.open

            def open_source(path, *args, **kwargs):
                return original_open(tmp if path == "/" else path, *args, **kwargs)

            with patch.object(pkg.os, "open", side_effect=open_source):
                path = Path("/checkout/daily.py")
                self.assertEqual(pkg.read_source(path, uid, gid), b"# example\n")
                with self.assertRaises(RuntimeError):
                    pkg.read_source(path, uid + 1, gid)
                with self.assertRaises(OSError):
                    pkg.read_source(path.with_name("link.py"), uid, gid)
                with self.assertRaises(RuntimeError):
                    pkg.read_source(path.with_name("pipe"), uid, gid)
                script.chmod(0o666)
                with self.assertRaises(RuntimeError):
                    pkg.read_source(path, uid, gid)

    def test_no_follow_and_regular_source(self):
        # /tmp itself is deliberately untrusted. /bin is a symlink on Ubuntu.
        uid, gid = os.getuid(), os.getgid()
        if Path("/bin").is_symlink():
            with self.assertRaises(OSError):
                pkg.read_source(Path("/bin/sh"), uid, gid)
        with self.assertRaises((OSError, RuntimeError)):
            pkg.read_source(Path("/tmp/not-a-vino-source"), uid, gid)
        with self.assertRaises((OSError, RuntimeError)):
            pkg.read_source(Path("/usr/bin"), uid, gid)


if __name__ == "__main__":
    unittest.main()
