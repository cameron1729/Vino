#!/usr/bin/python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Manage Vino's opt-in userspace package and optional permanent setup.

Run with /usr/bin/python3 -I -S from a trusted checkout. The desktop owner
builds the release worker before installation. Only the explicit file list
below is copied. Only setup enables automatic startup and can switch displays.
"""
import argparse
import contextlib
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile


HERE = Path(__file__).absolute().parent
OWNER = (0, 0)
PACKAGE = Path("/opt/vino-daily")
LAUNCHER = Path("/usr/bin/vino")
SYSTEMD = Path("/etc/systemd/system")
VENDOR = "displaylink-driver.service"
GATE = SYSTEMD / (VENDOR + ".d") / "60-vino.conf"
LOCK = Path("/run/vino-daily-install.lock")
PENDING = Path("/run/vino-daily/current.json")
ENABLED = Path("/var/lib/vino-daily/enabled.json")
MANIFEST = PACKAGE / "manifest.json"
MODULE = Path("/opt/vino-evdi/daily_module.py")
STOCK = "12258322BFFCAAE41410871"
PYTHON = ["/usr/bin/python3", "-I", "-S", "-B"]
WORKER = "vino-gpu-live"
WORKER_MARKER = (b"VINO_DAILY=1 selects standalone dual GPU capture with broker protocol 2 "
                 b"and optional validation for continuous use")
FILES = ("install_daily.py", "daily.py", "daily_broker.py", "daily_module.py",
         "daily_login.py", "daily_layout.py", "daily_gate.py", "daily_standalone.py",
         "daily_auto.py", "daily_metrics.py", "live-trial.py", "trial-session.py",
         "display_state.py", "evdi-copy-batching.patch", "evdi-shared-capture.patch")
PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
COMMAND = f"/usr/bin/python3 -I -S -B {PACKAGE}/daily.py"
# If the package has been removed while systemd still has the old drop-in
# cached, the vendor unit must still be able to start.
CONDITION = (f"/bin/sh -c 'test ! -f {PACKAGE}/daily_gate.py || "
             f"exec /usr/bin/python3 -I -S -B {PACKAGE}/daily_gate.py'")
HEADER = f"""[Service]
Environment=PATH={PATH}
NoNewPrivileges=yes
LimitCORE=0
KillMode=control-group
Restart=no
"""
UNITS = {
    "vino-daily.service": f"""[Unit]
Description=Vino dual display supervisor
After=display-manager.service

{HEADER}Type=notify
NotifyAccess=main
ExecStart={COMMAND} serve
ExecStop={COMMAND} graceful
ExecStopPost={COMMAND} recover
WatchdogSec=8s
# Graceful stop owns the short SIGTERM window. A hung child must release
# its device handles before ExecStopPost decides whether to start the fallback.
KillSignal=SIGKILL
WatchdogSignal=SIGKILL
TimeoutAbortSec=3s
TimeoutStartSec=55s
TimeoutStopSec=65s
""",
    "vino-auto.service": f"""[Unit]
Description=Check for the configured Vino dock and active seat
After=display-manager.service

{HEADER}Type=oneshot
# A successful no-op still rearms OnUnitInactiveSec. Keep Python off the
# normal display path when the worker is already running or recovering.
ExecStart=/bin/sh -c 'test -e {PENDING} || exec {COMMAND} auto'
TimeoutStartSec=75s
""",
    "vino-auto.timer": """[Unit]
Description=Check for the configured Vino dock and active seat

[Timer]
OnBootSec=2s
OnUnitInactiveSec=3s
AccuracySec=500ms
Unit=vino-auto.service

[Install]
WantedBy=timers.target
""",
}
# Publish the gate last and remove it first. The installed helper should
# always be available when a newly loaded unit evaluates its condition.
EXTERNAL = {LAUNCHER: f'#!/bin/sh\nexport PATH={PATH}\nexec {COMMAND} "$@"\n'.encode(),
            **{SYSTEMD / k: v.encode() for k, v in UNITS.items()},
            GATE: f"[Service]\nExecCondition={CONDITION}\n".encode()}
TARGETS = {PACKAGE / name for name in (*FILES, WORKER)} | set(EXTERNAL)


def run(*args):
    result = subprocess.run(["/usr/bin/systemctl", "--no-pager", *args], check=True,
                            capture_output=True, text=True, timeout=20, env={"PATH": PATH, "LC_ALL": "C"})
    return result.stdout


def check_units(installed):
    for unit in UNITS:
        output = run("show", unit, "--property=LoadState,ActiveState,FragmentPath,UnitFileState,DropInPaths,Job")
        info = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
        expected_path = str(SYSTEMD / unit) if installed else ""
        expected_state = ("disabled" if unit.endswith(".timer") else "static") if installed else ""
        if (info.get("ActiveState") not in ("inactive", "failed") or info.get("Job") != ""
                or info.get("DropInPaths") != "" or info.get("UnitFileState") != expected_state
                or info.get("FragmentPath") != expected_path
                or info.get("LoadState") != ("loaded" if installed else "not-found")):
            raise RuntimeError(f"{unit} is busy, enabled or externally managed. Disable Vino and check systemd.")
    output = run("show", VENDOR, "--property=LoadState,DropInPaths,ExecCondition")
    info = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    registered = str(GATE) in info.get("DropInPaths", "").split()
    condition = str(PACKAGE / "daily_gate.py") in info.get("ExecCondition", "")
    if (installed != registered or installed != condition or
            (installed and info.get("LoadState") != "loaded")):
        raise RuntimeError(f"unexpected {VENDOR} configuration. Check its service and drop-ins")


def mode(path):
    return 0o755 if path in (PACKAGE / WORKER, LAUNCHER) else 0o644


def read_source(path, uid, gid):
    """Traverse without symlinks and consume one bounded, stable regular file."""
    def check(info):
        if (info.st_uid not in (0, uid) or info.st_mode & 0o002
                or (info.st_mode & 0o020 and info.st_gid != gid)):
            raise RuntimeError(f"untrusted source ownership or permissions for {path}")

    if not path.is_absolute() or ".." in path.parts:
        raise RuntimeError(f"expected an absolute source path, got {path}")
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
    fd = os.open("/", flags | os.O_DIRECTORY)
    try:
        for component in path.parts[1:-1]:
            child = os.open(component, flags | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
            check(os.fstat(fd))
        source = os.open(path.name, flags | os.O_NONBLOCK, dir_fd=fd)
    finally:
        os.close(fd)
    with os.fdopen(source, "rb") as stream:
        before = os.fstat(source)
        check(before)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != uid or not before.st_mode & stat.S_IRUSR
                or not 0 < before.st_size <= 128 * 1024 * 1024):
            raise RuntimeError(f"invalid source file {path}")
        data = stream.read(before.st_size + 1)
        after = os.fstat(source)
        if len(data) != before.st_size or before.st_ctime_ns != after.st_ctime_ns:
            raise RuntimeError(f"source changed while reading {path}")
    return data


def payload(uid, gid, *, created_dropin=False):
    if HERE == PACKAGE:
        raise RuntimeError("install or upgrade from the project checkout")
    result = dict(EXTERNAL)
    for name in FILES:
        data = read_source(HERE / name, uid, gid)
        if name.endswith(".py"):
            compile(data, name, "exec")
        result[PACKAGE / name] = data
    worker = read_source(HERE.parents[1] / "revdi/target/release" / WORKER, uid, gid)
    # Check the release help banner even on stock EVDI where the hardware
    # preflight has to wait until reboot. Never run the checkout ELF as root.
    if not worker.startswith(b"\x7fELF") or WORKER_MARKER not in worker:
        raise RuntimeError("build the standalone vino-gpu-live release worker first")
    result[PACKAGE / WORKER] = worker
    hashes = {str(path): hashlib.sha256(data).hexdigest() for path, data in result.items()}
    result[MANIFEST] = (json.dumps(dict(version=2, installer_uid=uid, sha256=hashes, created_dropin=created_dropin),
                                  sort_keys=True, indent=2) + "\n").encode()
    return result


def trusted_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != OWNER[0] or info.st_mode & 0o022:
        raise RuntimeError(f"untrusted installation directory {path}")


def installed_file(path, target):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (info.st_uid, info.st_gid) != OWNER
            or stat.S_IMODE(info.st_mode) != mode(target)):
        raise RuntimeError(f"unexpected ownership, permissions or link for {target}")
    return path.read_bytes()


def inspect(root, uid):
    for base in (PACKAGE.parent, LAUNCHER.parent, SYSTEMD):
        for directory in reversed((base, *base.parents)):
            trusted_directory(root / directory.relative_to("/"))
    dropin = root / GATE.parent.relative_to("/")
    if os.path.lexists(dropin):
        trusted_directory(dropin)
    if os.path.lexists(root / ENABLED.relative_to("/")):
        raise RuntimeError("Vino is already enabled. For an upgrade, disable Vino and finish recovery first.")
    if os.path.lexists(root / PENDING.relative_to("/")):
        raise RuntimeError("Vino is running or recovering. Disable Vino and finish recovery first.")
    folder = root / PACKAGE.relative_to("/")
    if not os.path.lexists(folder):
        for path in EXTERNAL:
            if os.path.lexists(root / path.relative_to("/")):
                raise RuntimeError(f"refusing to overwrite existing {path}")
        return {}
    trusted_directory(folder)
    if {p.name for p in folder.iterdir()} != {*FILES, WORKER, MANIFEST.name}:
        raise RuntimeError(f"unrecognised files or incomplete package in {PACKAGE}")
    present = {p: installed_file(root / p.relative_to("/"), p) for p in (*TARGETS, MANIFEST)}
    manifest = json.loads(present[MANIFEST])
    if not isinstance(manifest, dict):
        raise RuntimeError("invalid Vino package manifest")
    expected = {"version": 2, "installer_uid": uid, "created_dropin": manifest.get("created_dropin"),
                "sha256": {str(p): hashlib.sha256(present[p]).hexdigest() for p in TARGETS}}
    if type(expected["created_dropin"]) is not bool or manifest != expected:
        raise RuntimeError("package changed or belongs to a different desktop account")
    return present


def rename(source, dest, exchange=False):
    # Linux renameat2 ensures that publication cannot silently replace a new
    # file. An upgrade exchanges the entire package in one filesystem operation.
    libc = ctypes.CDLL(None, use_errno=True)
    at_fdcwd = -100
    flag = 2 if exchange else 1  # RENAME_EXCHANGE or RENAME_NOREPLACE
    if libc.renameat2(at_fdcwd, os.fsencode(source), at_fdcwd, os.fsencode(dest), flag):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), dest)


def stage_file(path, target, data):
    with path.open("xb") as stream:
        os.fchown(stream.fileno(), *OWNER)
        os.fchmod(stream.fileno(), mode(target))
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


@contextlib.contextmanager
def dropin_directory(root, old, new):
    """Never delete another administrator's directory or neighbouring files."""
    path = root / GATE.parent.relative_to("/")
    owned = json.loads((old or new)[MANIFEST])["created_dropin"]
    remove = False
    if owned and not old:
        path.mkdir(mode=0o755)
        remove = True
    try:
        trusted_directory(path)
        yield
        remove = owned and not new
    finally:
        if remove:
            # If another package has added files in the meantime leave them
            # intact. Also retain any backups required after rollback failure.
            with contextlib.suppress(OSError):
                path.rmdir()


def publish(root, old, new):
    """Keep the previous files beside each destination until systemd accepts the change."""
    with dropin_directory(root, old, new), contextlib.ExitStack() as staging:
        work = {}
        for target in (PACKAGE, *EXTERNAL):
            dest = root / target.relative_to("/")
            tmp = tempfile.mkdtemp(prefix=".vino-stage-", dir=dest.parent)
            staging.callback(shutil.rmtree, tmp)
            work[target] = (Path(tmp) / target.name, dest)
        if new:
            folder = work[PACKAGE][0]
            folder.mkdir()
            os.chown(folder, *OWNER)
            folder.chmod(0o755)
            for target, data in new.items():
                path = work[target][0] if target in EXTERNAL else folder / target.name
                stage_file(path, target, data)
        changed = []
        try:
            for target in work if new else reversed(work):
                temp, dest = work[target]
                if new:
                    rename(temp, dest, exchange=bool(old))
                else:
                    rename(dest, temp)
                changed.append(target)
            run("daemon-reload")
            check_units(bool(new))
        except BaseException:
            try:
                for target in reversed(changed):
                    temp, dest = work[target]
                    if new:
                        rename(dest, temp, exchange=bool(old))
                    else:
                        rename(temp, dest)
            except OSError as error:
                # Never delete the saved package if the filesystem itself failed.
                staging.pop_all()
                saved = ", ".join(str(tmp.parent) for tmp, _ in work.values())
                raise RuntimeError(f"failed to restore original files. Inspect {saved}") from error
            if changed:
                run("daemon-reload")
            raise


@contextlib.contextmanager
def exclusive():
    trusted_directory(LOCK.parent)
    fd = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != OWNER[0] or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise RuntimeError(f"unexpected install lock {LOCK}")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def invoke(args, uid, gid, *, desktop=False, display=False):
    """Keep the caller's identity without inheriting Python or desktop search paths."""
    account = pwd.getpwuid(uid)
    env = dict(PATH=PATH, LC_ALL="C.UTF-8", SUDO_UID=str(uid), SUDO_GID=str(gid),
               SUDO_USER=account.pw_name, HOME=account.pw_dir if desktop else "/")
    drop = {}
    if desktop and os.geteuid() == 0:
        drop = dict(user=uid, group=gid, extra_groups=os.getgrouplist(account.pw_name, gid))
    result = subprocess.run(args, cwd="/", env=env, stdin=subprocess.DEVNULL, text=True,
                            capture_output=not display, **drop)
    if result.returncode:
        detail = "" if display else f" {(result.stderr or result.stdout).strip()[-1000:]}"
        raise RuntimeError(f"{args[0]} exited with status {result.returncode}.{detail}")
    return result.stdout


def locked_desktop(uid, gid):
    def login(*args):
        return invoke(["/usr/bin/loginctl", *args, "--value"], uid, gid, desktop=True).strip()
    session = login("show-user", str(uid), "-p", "Display")
    return (session.isascii() and session.isalnum()
            and login("show-session", session, "-p", "LockedHint") == "yes")


def setup(uid, gid, dry_run, lock, root):
    """Use only the installed privileged helpers. Never replace a running module."""
    folder = HERE if dry_run else PACKAGE

    def module(*args):
        helper = MODULE if args[0] == "uninstall" else folder / "daily_module.py"
        return json.loads(invoke([*PYTHON, helper, *args], uid, gid, desktop=dry_run))

    status = module("status")
    if status["temporary_active"] or status["active"]:
        options = []
        activation = "now, at the login screen and at future logins"
    elif status["loaded"] == STOCK:
        options = ["--next-boot"]
        activation = "after reboot"
    else:
        raise RuntimeError("running EVDI is unverified. Check /usr/bin/vino status")
    module("install", "--dry-run")
    if locked_desktop(uid, gid):
        if dry_run:
            return ("Package and boot module checks passed. The desktop is locked, so GPU and desktop "
                    "checks are deferred until unlock. No changes made.")
        raise RuntimeError("unlock KDE before setup. The package is installed but automatic startup is off")
    invoke([*PYTHON, folder / "daily.py", "preflight", *options], uid, gid, desktop=True)
    if dry_run:
        return f"Checks passed for Vino setup {activation}. No changes made."

    print("Preparing the private EVDI build for future boots. The running module stays loaded.", flush=True)
    installation = module("install")
    try:
        if (not installation["staged"] or installation["running_module_changed"]
                or installation["loaded"] != status["loaded"] or installation["reboot_required"] != bool(options)
                or not (options or installation["active"] or installation["temporary_active"])):
            raise RuntimeError("EVDI activation changed during setup")
        # Keep package replacement excluded while allowing the CLI, supervisor
        # and recovery service to take their own shared locks.
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        invoke([str(LAUNCHER), "enable", *options], uid, gid, display=True)
    except BaseException as error:
        if not installation["already_installed"] and not os.path.lexists(root / ENABLED.relative_to("/")):
            try:
                module("uninstall")
            except Exception as rollback:
                raise RuntimeError(f"{error} EVDI rollback failed. {rollback}") from error
            print("Removed the new boot module. Vino userspace remains installed.", file=sys.stderr)
        raise
    return (f"Setup complete. Vino is configured for this dock {activation}. "
            "Vino stays connected through screen locking. DisplayLink is available for recovery.")


def apply(action, uid, gid, dry_run, root=Path("/")):
    with contextlib.nullcontext() if dry_run else exclusive() as lock:
        old = inspect(root, uid)
        check_units(bool(old))
        owned = (json.loads(old[MANIFEST])["created_dropin"] if old
                 else not os.path.lexists(root / GATE.parent.relative_to("/")))
        new = payload(uid, gid, created_dropin=owned) if action != "uninstall" else {}
        if action == "setup":
            if not dry_run and old != new:
                publish(root, old, new)
            return setup(uid, gid, dry_run, lock, root)
        if new == old:
            return "Already installed" if new else "Already absent"
        verb = ("Upgrade" if old else "Install") if new else "Uninstall"
        if dry_run:
            return f"Ready to {verb.lower()} {PACKAGE} and {LAUNCHER}. No changes made."
        publish(root, old, new)
        return f"{verb} complete. The installer did not start any services or change displays."


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["setup", "install", "uninstall"],
                        help="setup installs both components and enables Vino. install and uninstall manage userspace only")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    uid, gid = os.getuid(), os.getgid()
    if os.geteuid() == 0:
        if not sys.flags.isolated or not sys.flags.no_site:
            raise RuntimeError("use sudo /usr/bin/python3 -I -S to run the installer")
        uid = int(os.environ.get("SUDO_UID", "0"))
        gid = int(os.environ.get("SUDO_GID", "0"))
        if (uid <= 0 or gid <= 0 or pwd.getpwuid(uid).pw_name != os.environ.get("SUDO_USER")
                or pwd.getpwuid(uid).pw_gid != gid):
            raise RuntimeError("run from the desktop account using sudo")
    elif not args.dry_run:
        raise RuntimeError("use sudo /usr/bin/python3 -I -S or pass --dry-run")
    print(apply(args.action, uid, gid, args.dry_run))


if __name__ == "__main__":
    try:
        main()
    except (KeyError, OSError, RuntimeError, subprocess.SubprocessError, SyntaxError, ValueError) as error:
        sys.exit(f"install_daily: {error}")
