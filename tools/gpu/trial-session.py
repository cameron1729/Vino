#!/usr/bin/python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Guard the selected X11 session and, for Plasma desktops, KDE's screen locker."""

import json
import os
from pathlib import Path
import pwd
import re
import subprocess
import sys
import time

LOGIN = "org.freedesktop.login1"
SESSION = LOGIN + ".Session"
MANAGER = LOGIN + ".Manager"
SEAT = LOGIN + ".Seat"
SEAT_PATH = "/org/freedesktop/login1/seat/seat0"
SAVER = "org.freedesktop.ScreenSaver"


def idle_environment(desktop=None):
    """Use only the desktop's KConfig paths. Allow local recovery after logout."""
    import dbus

    # A sudo launcher may have lost Kubuntu's system-wide KConfig defaults.
    # Only pass the two configuration paths to kreadconfig5. The remaining
    # environment can contain credentials and must never reach trial logs.
    env = {"HOME": pwd.getpwuid(os.getuid()).pw_dir, "PATH": "/usr/bin:/bin"}
    if desktop is None:
        return env
    try:
        manager = desktop.get_object("org.freedesktop.systemd1", "/org/freedesktop/systemd1", introspect=False)
        properties = dbus.Interface(manager, "org.freedesktop.DBus.Properties")
        for item in properties.Get("org.freedesktop.systemd1.Manager", "Environment", timeout=2):
            key, _, value = item.partition("=")
            if key in ("XDG_CONFIG_HOME", "XDG_CONFIG_DIRS") and value:
                env[key] = value
    except dbus.DBusException as error:
        raise RuntimeError("cannot read the desktop configuration paths from the user manager") from error

    return env


def setting(env, key, filename="kscreenlockerrc"):
    try:
        result = subprocess.run(["/usr/bin/kreadconfig5", "--file", filename, "--group", "Daemon",
                                 "--key", key, "--default", "__missing__"], env=env, capture_output=True,
                                timeout=2, check=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError(f"cannot read the KDE screen locker setting {key}") from error
    return result.stdout.strip().lower()


def idle_policy(env):
    """Read the effective KDE 5 lock policy including distribution defaults."""

    enabled = setting(env, "Autolock")
    if enabled == b"false":
        return dict(autolock=False, timeout_s=0)
    if enabled != b"true":
        raise RuntimeError("KDE automatic locking policy is missing or invalid")
    minutes = setting(env, "Timeout")
    if not minutes.isdigit() or len(minutes) > 9 or int(minutes) < 1:
        raise RuntimeError("KDE automatic lock timeout is missing or invalid")
    return dict(autolock=True, timeout_s=int(minutes) * 60)


def local_file(env):
    # Recovery must find the same file when the user manager is gone.
    base = Path(env["HOME"]) / ".config"
    path = base / "kscreenlockerrc"
    if Path(env.get("XDG_CONFIG_HOME", base)) != base or path.is_symlink():
        raise RuntimeError("temporary KDE timeout requires a local ~/.config/kscreenlockerrc")
    return path


def local_timeout(env):
    # Absolute paths isolate the local override. A relative --delete would
    # leave a [$d] entry hiding Kubuntu's inherited timeout.
    value = setting(env, "Timeout", local_file(env))
    if value == b"__missing__":
        return "inherited"
    if not re.fullmatch(rb"[1-9][0-9]{0,8}", value):
        raise RuntimeError("unsupported local KDE lock timeout")
    return value.decode("ascii")


def idle_snapshot(env):
    return dict(idle_policy(env), original=local_timeout(env))


def change_timeout(env, original, *, restore):
    if os.geteuid() == 0 or not re.fullmatch(r"inherited|[1-9][0-9]{0,8}", original):
        raise RuntimeError("expected a desktop user and a saved KDE lock timeout")
    if not restore and not idle_policy(env)["autolock"]:
        raise RuntimeError("KDE automatic locking is disabled")
    expected, target = ("1", original) if restore else (original, "1")
    current = local_timeout(env)
    if restore and current == target:
        return
    if current != expected:
        raise RuntimeError("local KDE lock timeout changed separately, leaving it alone")
    try:
        subprocess.run(["/usr/bin/kwriteconfig5", "--file", local_file(env), "--group", "Daemon",
                        "--key", "Timeout", "--delete" if target == "inherited" else target],
                       env=env, capture_output=True, timeout=2, check=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError("could not update the local KDE lock timeout") from error
    if local_timeout(env) != target:
        raise RuntimeError("KDE lock timeout update did not persist")


def reload_timeout(desktop, env):
    import dbus

    try:
        owner = desktop.get_name_owner(SAVER)
        proxy = desktop.get_object(owner, "/ScreenSaver", introspect=False)
        dbus.Interface(proxy, "org.kde.screensaver").configure(timeout=2)
    except dbus.DBusException as error:
        raise RuntimeError("cannot confirm that KDE reloaded its lock policy") from error
    return idle_snapshot(env)


def theme_pointer():
    """Load the standard arrow as the desktop user, independent of the active cursor."""
    import ctypes as c

    class Image(c.Structure):
        _fields_ = [(key, c.c_uint) for key in ("version", "size", "width", "height",
                                                "xhot", "yhot", "delay")] + [
            ("pixels", c.POINTER(c.c_uint32))]

    # The preflight environment is deliberately minimal. Use the same home
    # directory as the desktop helper started by the privileged launcher.
    os.environ["HOME"] = pwd.getpwuid(os.getuid()).pw_dir
    x11 = c.CDLL("libX11.so.6")
    cursor = c.CDLL("libXcursor.so.1")
    x11.XOpenDisplay.argtypes = [c.c_char_p]
    x11.XOpenDisplay.restype = c.c_void_p
    x11.XCloseDisplay.argtypes = [c.c_void_p]
    cursor.XcursorGetTheme.argtypes = [c.c_void_p]
    cursor.XcursorGetTheme.restype = c.c_char_p
    cursor.XcursorGetDefaultSize.argtypes = [c.c_void_p]
    cursor.XcursorGetDefaultSize.restype = c.c_int
    cursor.XcursorLibraryLoadImage.argtypes = [c.c_char_p, c.c_char_p, c.c_int]
    cursor.XcursorLibraryLoadImage.restype = c.POINTER(Image)
    cursor.XcursorImageDestroy.argtypes = [c.POINTER(Image)]
    cursor.XcursorImageDestroy.restype = None
    display = x11.XOpenDisplay(None)
    if not display:
        raise RuntimeError("cannot open X11 to read the cursor theme")
    try:
        theme = cursor.XcursorGetTheme(display) or b"default"
        size = cursor.XcursorGetDefaultSize(display)
        if not 1 <= size <= 128:
            raise RuntimeError("unsupported X11 pointer size")
        image = cursor.XcursorLibraryLoadImage(b"left_ptr", theme, size)
        if not image:
            raise RuntimeError("cannot load the theme's standard pointer")
        try:
            arrow = image.contents
            if not (1 <= arrow.width <= 128 and 1 <= arrow.height <= 128 and arrow.pixels):
                raise RuntimeError("unsupported X11 pointer image")
            # Preserve transparent padding. EVDI already supplies the adjusted
            # top-left coordinates, so the hotspot is for reporting only.
            return dict(theme=theme.decode(), size=size, width=arrow.width, height=arrow.height,
                        xhot=arrow.xhot, yhot=arrow.yhot, pixels=arrow.pixels[:arrow.width * arrow.height])
        finally:
            cursor.XcursorImageDestroy(image)
    finally:
        x11.XCloseDisplay(display)


def x11_idle_ms():
    """Read milliseconds since input without resetting X11's idle counter."""
    import ctypes as c
    import signal

    class Info(c.Structure):
        _fields_ = [("window", c.c_ulong), ("state", c.c_int), ("kind", c.c_int),
                    ("til_or_since", c.c_ulong), ("idle", c.c_ulong), ("event_mask", c.c_ulong)]

    try:
        x11 = c.CDLL("libX11.so.6")
        xss = c.CDLL("libXss.so.1")
    except OSError as error:
        raise RuntimeError("X11 idle checks require libX11 and libXss") from error
    x11.XOpenDisplay.argtypes = [c.c_char_p]
    x11.XOpenDisplay.restype = c.c_void_p
    x11.XDefaultRootWindow.argtypes = [c.c_void_p]
    x11.XDefaultRootWindow.restype = c.c_ulong
    x11.XCloseDisplay.argtypes = [c.c_void_p]
    xss.XScreenSaverQueryInfo.argtypes = [c.c_void_p, c.c_ulong, c.POINTER(Info)]
    # Xlib has no per-call deadline. An unresponsive X server must end this
    # independent observer, never leave stale evidence queued for a later lock.
    signal.alarm(2)
    try:
        display = x11.XOpenDisplay(None)
        if not display:
            raise RuntimeError("cannot open the X11 display for idle checks")
        try:
            info = Info()
            if not xss.XScreenSaverQueryInfo(display, x11.XDefaultRootWindow(display), c.byref(info)):
                raise RuntimeError("X11 idle counter unavailable")
            return info.idle
        finally:
            x11.XCloseDisplay(display)
    finally:
        signal.alarm(0)


def check_session(properties, identity, *, allow_locked=False):
    if tuple(str(properties[key]) for key in ("Id", "Leader", "TimestampMonotonic")) != identity:
        raise RuntimeError("the original login session has ended")
    if (not properties["Active"] or (properties["LockedHint"] and not allow_locked) or properties["State"] != "active"
            or properties["Type"] != "x11" or properties["User"][0] != os.getuid()):
        raise RuntimeError("expected the original active, unlocked X11 session")


def check_local(properties, greeter):
    if properties["Remote"] or tuple(properties["Seat"]) != ("seat0", SEAT_PATH):
        raise RuntimeError("expected the local seat0 session")
    display = os.environ["DISPLAY"].removesuffix(".0")
    # SDDM can leave the Display property empty. In that case the supervisor
    # obtains DISPLAY from the verified greeter process in this session.
    if (properties.get("Display") or not greeter) and properties.get("Display") != display:
        raise RuntimeError("the X11 display changed")
    if greeter:
        if (properties["Class"] != "greeter" or properties["Service"] != "sddm-greeter"
                or properties["Name"] != "sddm" or pwd.getpwnam("sddm").pw_uid != os.getuid()):
            raise RuntimeError("expected the active SDDM greeter")
    elif properties["Class"] != "user" or properties["Desktop"] != "KDE":
        raise RuntimeError("expected the active KDE desktop")


def seat_changed(interface, values, invalidated, identity, stop, greeter_sessions):
    if interface != SEAT:
        return
    if ("ActiveSession" in invalidated or
            ("ActiveSession" in values and tuple(values["ActiveSession"]) != identity)):
        stop("inactive")
    # Stop the greeter as soon as a new login joins this seat. It can share
    # the same X server while the original greeter process is still running.
    elif greeter_sessions is not None and ("Sessions" in invalidated or
            any(tuple(s) not in greeter_sessions for s in values.get("Sessions", ()))):
        stop("inactive")


def changed(interface, values, invalidated, stop):
    if interface != SESSION:
        return
    if (not values.get("Active", True) or values.get("State", "active") != "active"
            or {"Active", "LockedHint", "State"}.intersection(invalidated)):
        stop("inactive")
    elif values.get("LockedHint"):
        stop("lock")


def owner_guard(bus, name, stop):
    owner = bus.get_name_owner(name)
    bus.add_signal_receiver(lambda _name, old, new: stop("service-lost") if new != owner else None,
                            signal_name="NameOwnerChanged", dbus_interface="org.freedesktop.DBus",
                            bus_name="org.freedesktop.DBus", path="/org/freedesktop/DBus", arg0=name)
    bus.call_on_disconnection(lambda _bus: stop("service-lost"))
    return owner


def subscribe(login, desktop, identity, stop, observe=None, *, recovering=False,
              sleep=None, check_suspend=False, request_delay=False, require_locked=False,
              initialise=None, expected_locked=None):
    import dbus

    sid = identity[0]
    owner = owner_guard(login, LOGIN, stop)
    root = "/org/freedesktop/login1"
    manager = login.get_object(owner, root, introspect=False)
    path = dbus.Interface(manager, MANAGER).GetSession(sid, timeout=2)
    greeter = desktop is None
    standalone = initialise is not None
    login.add_signal_receiver(sleep or (lambda value: stop("suspend") if value else None),
                              signal_name="PrepareForSleep", dbus_interface=MANAGER, bus_name=owner, path=root)
    login.add_signal_receiver(lambda value: stop("shutdown") if value else None,
                              signal_name="PrepareForShutdown", dbus_interface=MANAGER, bus_name=owner, path=root)
    login.add_signal_receiver(lambda *_: stop("logout"), signal_name="SessionRemoved",
                              dbus_interface=MANAGER, bus_name=owner, path=root, arg0=sid)
    login.add_signal_receiver(lambda: stop("lock"), signal_name="Lock",
                              dbus_interface=SESSION, bus_name=owner, path=path)

    def session_changed(interface, values, invalidated):
        if standalone and ({"Type", "Display"}.intersection(invalidated)
                           or values.get("Type", "x11") != "x11"
                           or ("Display" in values and values["Display"] != os.environ["DISPLAY"].removesuffix(".0"))):
            stop("inactive")
        else:
            changed(interface, values, invalidated, stop)

    login.add_signal_receiver(session_changed, signal_name="PropertiesChanged",
                              dbus_interface="org.freedesktop.DBus.Properties",
                              bus_name=owner, path=path, arg0=SESSION)
    if standalone:
        greeter_sessions = set() if greeter else None
        login.add_signal_receiver(lambda *args: seat_changed(*args, (sid, path), stop, greeter_sessions),
                                  signal_name="PropertiesChanged", dbus_interface="org.freedesktop.DBus.Properties",
                                  bus_name=owner, path=SEAT_PATH, arg0=SEAT)
    if greeter:
        def session_property(other_path, key):
            other = login.get_object(owner, other_path, introspect=False)
            return dbus.Interface(other, "org.freedesktop.DBus.Properties").Get(SESSION, key, timeout=1)

        def new_session(other_id, other_path):
            if (other_id, other_path) == (sid, path):
                return
            try:
                other_seat = session_property(other_path, "Seat")
            except dbus.DBusException:
                stop("service-lost")
                return
            if tuple(other_seat) == ("seat0", SEAT_PATH):
                stop("inactive")

        # logind does not emit PropertiesChanged for Seat.Sessions. SDDM
        # may start a user on this X server before ActiveSession changes.
        login.add_signal_receiver(new_session, signal_name="SessionNew", dbus_interface=MANAGER,
                                  bus_name=owner, path=root)

    def activation(active):
        if observe is not None:
            observe(bool(active))
        elif active:
            stop("lock")

    if not greeter:
        saver = owner_guard(desktop, SAVER, stop)
        desktop.add_signal_receiver(lambda: stop("lock"), signal_name="AboutToLock",
                                    dbus_interface="org.kde.screensaver", bus_name=saver, path="/ScreenSaver")
        desktop.add_signal_receiver(activation, signal_name="ActiveChanged", dbus_interface=SAVER,
                                    bus_name=saver, path="/ScreenSaver")

    # Subscribe before taking the snapshot so even a short lock is observed.
    def properties(obj, interface):
        return dbus.Interface(obj, "org.freedesktop.DBus.Properties").GetAll(interface, timeout=2)

    session = properties(login.get_object(owner, path, introspect=False), SESSION)
    check_session(session, identity, allow_locked=recovering or require_locked or (standalone and not greeter))
    if standalone:
        check_local(session, greeter)
        seat = properties(login.get_object(owner, SEAT_PATH, introspect=False), SEAT)
        if tuple(seat["ActiveSession"]) != (sid, path):
            raise RuntimeError("seat0 session changed before startup")
        if greeter:
            greeter_sessions.update(map(tuple, seat["Sessions"]))
            # Catch a login already in progress when the watcher subscribed.
            # Older sessions on other virtual terminals can remain on seat0.
            for other in greeter_sessions - {(sid, path)}:
                if session_property(other[1], "TimestampMonotonic") >= session["TimestampMonotonic"]:
                    raise RuntimeError("a new seat0 login is replacing the greeter")
    state = properties(manager, MANAGER)
    if state["PreparingForSleep"] or state["PreparingForShutdown"]:
        raise RuntimeError("system is preparing to sleep or shut down")
    # KDE initiates sleep. CanSuspend describes the caller, so asking from
    # the system service would check the wrong process even under the same UID.
    if check_suspend:
        permission = dbus.Interface(manager, MANAGER).CanSuspend(timeout=2)
        if permission != "yes":
            raise RuntimeError(f"desktop suspend unavailable (logind CanSuspend returned {permission})")
    if (check_suspend or request_delay) and not standalone and not state["InhibitDelayMaxUSec"]:
        raise RuntimeError("logind has disabled the sleep delay")
    active = False
    if not greeter:
        proxy = desktop.get_object(saver, "/ScreenSaver", introspect=False)
        if observe is not None:
            xml = dbus.Interface(proxy, "org.freedesktop.DBus.Introspectable").Introspect(timeout=2)
            if 'name="ActiveChanged"' not in xml:
                raise RuntimeError("KDE screen locker does not report activation")
        active = bool(dbus.Interface(proxy, SAVER).GetActive(timeout=2))
    if owner != login.get_name_owner(LOGIN) or (not greeter and saver != desktop.get_name_owner(SAVER)):
        raise RuntimeError("login or screen lock service changed")
    if standalone:
        if active != bool(session["LockedHint"]) or (expected_locked is not None and active != expected_locked):
            raise RuntimeError("KDE lock state is changing")
        initialise(active)
    elif require_locked:
        if not active:
            raise RuntimeError("KDE has not locked the original session after resume")
    elif active:
        if not recovering:
            raise RuntimeError("screen is locked")
        # The lock can complete before the independent recovery unit starts.
        activation(True)
    delay_fd = None
    if request_delay and state["InhibitDelayMaxUSec"]:
        try:
            delay_fd = dbus.Interface(manager, MANAGER).Inhibit(
                "sleep", "Vino", "Blank both monitors and release the dock", "delay", timeout=2).take()
        except dbus.DBusException as error:
            if not standalone:
                raise RuntimeError(f"cannot obtain the logind sleep delay ({error.get_dbus_name()})") from error
            print(f"Vino sleep delay unavailable ({error.get_dbus_name()})", file=sys.stderr)
    return delay_fd


def finish_watch(reason, delay_fd, standalone):
    try:
        if reason != "closed":
            print(reason, flush=True)
        if standalone and delay_fd is not None and reason == "suspend":
            # The worker closes the watcher's input after blanking and USB
            # release. Bound our wait even if the worker stalls on shutdown.
            import select
            poll = select.poll()
            poll.register(0, select.POLLHUP | select.POLLERR)
            poll.poll(3000)
    finally:
        if delay_fd is not None:
            os.close(delay_fd)


def main(action, *identity):
    import dbus
    from dbus.mainloop.glib import DBusGMainLoop
    from gi.repository import GLib

    change = action in ("idle-shorten", "idle-restore")
    daily = action in ("check-daily", "watch-daily")
    greeter = action in ("check-greeter", "watch-greeter")
    standalone = daily or greeter or action == "lock-pointer-daily"
    expected_locked = True if action == "lock-pointer-daily" else None
    if daily and len(identity) == 4 and identity[-1] in ("locked", "unlocked"):
        expected_locked = identity[-1] == "locked"
        identity = identity[:3]
    if os.geteuid() == 0 or len(identity) != (4 if change else 3) or action not in (
            "idle-snapshot", "idle-shorten", "idle-restore", "lock-pointer",
            "check", "watch", "watch-cycle", "observe-lock", "observe-repeat", "idle-policy", "wait-lock",
            "check-daily", "watch-daily", "check-greeter", "watch-greeter", "lock-pointer-daily",
            "check-suspend", "check-delay", "check-locked", "watch-suspend", "observe-suspend"):
        raise RuntimeError("expected a desktop account and one session identity")
    if change:
        identity, original = identity[:3], identity[3]
    if action == "idle-restore":
        # Always repair the file first, including during lock, logout and a
        # lost session bus. A missing live reload is reported independently.
        change_timeout(idle_environment(), original, restore=True)
        try:
            desktop = dbus.SessionBus()
        except dbus.DBusException as error:
            raise RuntimeError("KDE timeout restored on disk but the session bus is unavailable") from error
        print(json.dumps(reload_timeout(desktop, idle_environment(desktop))))
        return
    DBusGMainLoop(set_as_default=True)
    loop = GLib.MainLoop()
    login = dbus.SystemBus()
    desktop = None if greeter else dbus.SessionBus()
    reason = None
    recovering = action == "wait-lock"
    repeat = action == "observe-repeat"
    observing = action in ("observe-lock", "observe-suspend") or recovering or repeat
    if repeat:
        x11_idle_ms()  # Fail before readiness and display takeover if the counter is unavailable.
    lock_idle_ms = lock_timer = None
    suspend = action == "watch-suspend"
    cycle = action == "watch-cycle" or suspend or daily
    sleeping = resumed = False
    pending = False
    locked = False

    def stop(event):
        nonlocal reason, pending, lock_idle_ms, lock_timer
        # logind and KDE can both warn about the same lock. Neither a hint
        # nor its removal may authorise sending pixels again.
        if cycle and event == "lock":
            if not (reason or pending or locked or sleeping):
                pending = True
                print("locking", flush=True)
            return
        if observing and event == "lock":
            # Record the first warning. Later hints can arrive after user
            # input or a reset of the X11 idle timer by the screen locker.
            if repeat and not (reason or locked or lock_timer):
                try:
                    lock_idle_ms = x11_idle_ms()
                except RuntimeError:
                    stop("idle-unavailable")
                    return
                lock_timer = GLib.timeout_add(4000, lambda: stop("lock-timeout"))
            return
        reason = reason or event
        loop.quit()

    def observe(active):
        nonlocal locked, pending, lock_timer
        if sleeping:
            if not active:
                stop("unexpected-unlock")
            return
        if repeat and not active and lock_timer:
            stop("unconfirmed-lock")
        if reason or active == locked:
            return
        if recovering:
            stop("locked")
            return
        if cycle:
            if active:
                stop("lock")  # Activation can arrive without AboutToLock.
            locked = active
            pending = False
            print("locked" if active else "unlocked", flush=True)
            return
        timestamp = time.monotonic_ns()
        if repeat and active:
            stop("lock")  # Activation may be the first and only signal.
            if reason:
                return
            GLib.source_remove(lock_timer)
            lock_timer = None
            print("locked", timestamp, lock_idle_ms, flush=True)
        else:
            print("locked" if active else "unlocked", timestamp, flush=True)
        locked = active
        if not active and not repeat:
            stop("closed")

    def prepare_sleep(starting):
        nonlocal sleeping, resumed, locked, pending
        if reason or not suspend:
            return
        if starting:
            if sleeping or resumed:
                stop("second-suspend")
                return
            sleeping = True
            print("suspending", flush=True)
        elif not sleeping or delay_fd is not None:
            stop("unconfirmed-suspend")
        else:
            # The worker independently checks the kernel suspend count,
            # original session and live KDE lock before opening the dock.
            sleeping = pending = False
            resumed = locked = True
            print("resumed", flush=True)

    def parked(*_):
        nonlocal delay_fd
        if not sleeping or os.read(0, 1) != b"S":
            stop("unexpected-ack")
        else:
            os.close(delay_fd)
            delay_fd = None
        return False

    def initialise(active):
        # A new worker can start on an already locked session. Its first
        # unlock must refresh even when it never saw the preceding lock.
        nonlocal locked
        locked = active

    # Probe the real delay from ExecStartPre before the driver switch.
    # Only the worker's watcher holds it until the dock is parked.
    sleep = prepare_sleep if suspend or action == "observe-suspend" else None
    delay_fd = subscribe(login, desktop, identity, stop, observe if observing or cycle else None,
                         recovering=recovering, sleep=sleep, check_suspend=action == "check-suspend",
                         request_delay=suspend or action in ("check-delay", "watch-daily", "watch-greeter"),
                         require_locked=action == "check-locked", initialise=initialise if standalone else None,
                         expected_locked=expected_locked)
    if action == "check-delay":
        os.close(delay_fd)
        return
    if action in ("lock-pointer", "lock-pointer-daily"):
        print(json.dumps(theme_pointer()))
        return
    if action == "idle-policy":
        print(json.dumps(idle_policy(idle_environment(desktop))))
        return
    if action == "idle-snapshot":
        print(json.dumps(idle_snapshot(idle_environment(desktop))))
        return
    if action == "idle-shorten":
        env = idle_environment(desktop)
        change_timeout(env, original, restore=False)
        print(json.dumps(reload_timeout(desktop, env)))
        return
    if action in ("check", "check-suspend", "check-locked", "check-daily", "check-greeter"):
        return
    if recovering:
        # No dependency on the launcher or its pipes. Only bound the time
        # to activation, never wait for the user to unlock in recovery.
        if reason is None:
            GLib.timeout_add(4000, lambda: stop("timeout"))
            loop.run()
        print(reason, flush=True)
        return
    # The worker closes stdin on normal shutdown. No residual process should
    # remain attached to this user's bus after the trial.
    GLib.io_add_watch(0, GLib.IO_HUP | GLib.IO_ERR, lambda *_: stop("closed"))
    if suspend:
        GLib.io_add_watch(0, GLib.IO_IN, parked)
    if not observing:
        GLib.timeout_add_seconds(1, lambda: print("alive", flush=True) or True)

    def ready():
        if reason is None:
            print("ready", flush=True)
        return False

    GLib.idle_add(ready)
    if reason is None:
        loop.run()
    finish_watch(reason, delay_fd, standalone)


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except RuntimeError as error:
        sys.exit(f"trial-session: {error}")
