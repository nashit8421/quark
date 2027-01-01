"""Verify the local graphical login and open its accessibility bus without prompting."""

import os
import re
import stat
from pathlib import Path


_DBUS = ("org.freedesktop.DBus", "/org/freedesktop/DBus")
_LOGIN = ("org.freedesktop.login1", "/org/freedesktop/login1")
_A11Y = ("org.a11y.Bus", "/org/a11y/bus")
_DISPLAY = re.compile(r"(:[0-9]+)(?:\.[0-9]+)?", re.ASCII)
_LOCAL_ADDRESS = re.compile(r"unix:(?:path|abstract)=/[^;,]+(?:,guid=[0-9a-f]{32})?", re.ASCII)
_SCREENSAVERS = (
    ("org.gnome.ScreenSaver", "/org/gnome/ScreenSaver"),
    ("org.cinnamon.ScreenSaver", "/org/cinnamon/ScreenSaver"),
    ("org.mate.ScreenSaver", "/org/mate/ScreenSaver"),
    ("org.xfce.ScreenSaver", "/org/xfce/ScreenSaver"),
    ("org.freedesktop.ScreenSaver", "/ScreenSaver"),
)


class BusError(ValueError):
    """A fixed D-Bus operation failed; raw service errors are not exposed."""


def x11_visual_session():
    return (os.environ.get("XDG_SESSION_TYPE", "x11") == "x11"
            and _DISPLAY.fullmatch(os.environ.get("DISPLAY", "")) is not None
            and not any(os.environ.get(name) for name in ("WAYLAND_DISPLAY", "WAYLAND_SOCKET")))


class LinuxSession:
    def __init__(self):
        import gi

        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi, Gio, GLib

        if hasattr(Gio, "DesktopAppInfo"):
            self.desktop_info = Gio.DesktopAppInfo
        else:
            gi.require_version("GioUnix", "2.0")
            from gi.repository import GioUnix

            self.desktop_info = GioUnix.DesktopAppInfo
        self.gio = Gio
        self.glib = GLib
        self.roles = Atspi.Role
        self.states = Atspi.StateType
        self.accessibility = None
        self._address = None

    def call(self, connection, endpoint, interface, method, reply_signature, signature="", args=()):
        try:
            return connection.call_sync(
                *endpoint, interface, method, self.glib.Variant(signature, args) if signature else None,
                self.glib.VariantType.new(reply_signature), self.gio.DBusCallFlags.NO_AUTO_START, 400, None,
            ).unpack()
        except self.glib.Error:
            raise BusError("A required Linux desktop service did not confirm a D-Bus request.") from None

    def property(self, connection, endpoint, interface, name, signature):
        # Inspect the nested variant before unpacking; integer and boolean
        # values must not compare equal to a reply of the wrong type.
        try:
            result = connection.call_sync(
                *endpoint, "org.freedesktop.DBus.Properties", "Get",
                self.glib.Variant("(ss)", (interface, name)), self.glib.VariantType.new("(v)"),
                self.gio.DBusCallFlags.NO_AUTO_START, 400, None,
            ).get_child_value(0).get_variant()
        except self.glib.Error:
            raise BusError("A required Linux desktop property was unavailable.") from None
        if result.get_type_string() != signature:
            raise BusError("A required Linux desktop property had an unexpected type.")
        return result.unpack()

    def _bus(self, kind):
        try:
            return self.gio.bus_get_sync(kind, None)
        except self.glib.Error:
            raise BusError("A required local D-Bus connection was unavailable.") from None

    def _owner(self, connection, name) -> bool:
        return self.call(connection, _DBUS, _DBUS[0], "NameHasOwner", "(b)", "(s)", (name,))[0]

    def _logind(self, system, uid):
        manager = "org.freedesktop.login1.Manager"
        try:
            path, = self.call(system, _LOGIN, manager, "GetSessionByPID", "(o)", "(u)", (os.getpid(),))
        except BusError:
            # Desktop terminals started by the per-user service manager may
            # be outside the login scope. Resolve the user's display session
            # from logind; never select it from a caller-supplied session ID.
            prefix = f"/user.slice/user-{uid}.slice/user@{uid}.service/"
            try:
                groups = Path("/proc/self/cgroup").read_text(encoding="ascii").splitlines()
            except (OSError, UnicodeError):
                raise BusError("The caller is not in a verified desktop login scope.") from None
            if not any(line.split(":", 2)[-1].startswith(prefix)
                       for line in groups if line.startswith("0::") or ":name=systemd:" in line):
                raise BusError("The caller is not in a verified desktop login scope.") from None
            user, = self.call(system, _LOGIN, manager, "GetUser", "(o)", "(u)", (uid,))
            _, path = self.property(system, (_LOGIN[0], user), "org.freedesktop.login1.User", "Display", "(so)")
        return _LOGIN[0], path

    def _unlocked(self, session) -> bool:
        found = False
        for service, path in _SCREENSAVERS:
            if self._owner(session, service):
                found = True
                if self.call(session, (service, path), service, "GetActive", "(b)")[0]:
                    return False
        return found

    def verified_session(self):
        uid = os.getuid()
        session_type = os.environ.get("XDG_SESSION_TYPE", "x11")
        match = _DISPLAY.fullmatch(os.environ.get("DISPLAY", ""))
        if (not uid or os.geteuid() != uid or session_type not in {"wayland", "x11"}
                or any(os.environ.get(name) for name in ("WAYLAND_SOCKET", "SSH_CONNECTION", "SSH_CLIENT",
                                                         "SSH_TTY", "DBUS_SYSTEM_BUS_ADDRESS"))):
            raise BusError("A local graphical desktop session could not be verified.")
        if session_type == "wayland":
            display = os.environ.get("WAYLAND_DISPLAY", "")
            runtime = Path(f"/run/user/{uid}")
            if os.environ.get("XDG_RUNTIME_DIR") != str(runtime) or not re.fullmatch(r"wayland-[0-9]+", display):
                raise BusError("The Wayland display is not a verified local socket.")
            try:
                socket = (runtime / display).lstat()
            except OSError:
                raise BusError("The Wayland display socket is unavailable.") from None
            if not stat.S_ISSOCK(socket.st_mode) or socket.st_uid != uid:
                raise BusError("The Wayland display is not a verified local socket.")
        elif not match or os.environ.get("WAYLAND_DISPLAY"):
            raise BusError("A local X11 display could not be verified.")
        # Refuse redirected or nonstandard session buses, including an
        # implicit D-Bus autolaunch through an unverified X display.
        address = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
        if not re.fullmatch(rf"unix:path=/run/user/{uid}/bus(?:,guid=[0-9a-f]{{32}})?", address):
            raise BusError("The local desktop session bus could not be verified.")
        system = self._bus(self.gio.BusType.SYSTEM)
        endpoint = self._logind(system, uid)
        interface = "org.freedesktop.login1.Session"

        def read(name, signature):
            return self.property(system, endpoint, interface, name, signature)

        if (read("User", "(uo)")[0] != uid or read("Type", "s") != session_type
                or not read("Active", "b") or read("Remote", "b")
                or read("Class", "s") != "user" or not read("Seat", "(so)")[0]
                or (session_type == "x11" and read("Display", "s") != match[1]) or read("LockedHint", "b")):
            raise BusError("An active, unlocked local graphical session could not be verified.")
        session = self._bus(self.gio.BusType.SESSION)
        from .desktop_grim_capture import compositor, hyprland_unlocked

        unlocked = hyprland_unlocked() if compositor() == "hyprland" else self._unlocked(session)
        if not unlocked:
            raise BusError("The session's screen locker did not confirm that it was unlocked.")
        return session

    def connect_accessibility(self, session):
        if not self._owner(session, _A11Y[0]):
            raise BusError("The AT-SPI service is not running.")
        if not self.property(session, _A11Y, "org.a11y.Status", "IsEnabled", "b"):
            raise BusError("Accessibility is disabled in the local desktop session.")
        address, = self.call(session, _A11Y, _A11Y[0], "GetAddress", "(s)")
        if not _LOCAL_ADDRESS.fullmatch(address):
            raise BusError("The accessibility bus did not provide a local Unix socket.")
        if self.accessibility is None or self.accessibility.is_closed() or self._address != address:
            flags = self.gio.DBusConnectionFlags
            try:
                self.accessibility = self.gio.DBusConnection.new_for_address_sync(
                    address, flags.AUTHENTICATION_CLIENT | flags.MESSAGE_BUS_CONNECTION, None, None,
                )
            except self.glib.Error:
                raise BusError("The local accessibility bus could not be opened.") from None
            self._address = address
        if not self._owner(self.accessibility, "org.a11y.atspi.Registry"):
            raise BusError("The local AT-SPI registry is not running.")
        return self.accessibility
