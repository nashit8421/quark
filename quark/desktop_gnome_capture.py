"""Client for Quark's optional, compositor-confirmed GNOME window capture."""

import os
import struct
from dataclasses import dataclass
from pathlib import Path

from .desktop import BITMAP_BYTE_LIMIT
from .desktop_linux_session import BusError


_BUS_NAME = "io.quark.WindowCapture"
_OBJECT_PATH = "/io/quark/WindowCapture"
_DBUS = ("org.freedesktop.DBus", "/org/freedesktop/DBus")


def gnome_visual_session():
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").casefold().split(":")
    return os.environ.get("XDG_SESSION_TYPE") == "wayland" and "gnome" in desktop


@dataclass(frozen=True)
class Surface:
    owner: str
    identifier: int
    width: int
    height: int


def identify(session, bus, app, title, bounds):
    try:
        owner, = session.call(bus, _DBUS, _DBUS[0], "GetNameOwner", "(s)", "(s)", (_BUS_NAME,))
        pid, = session.call(bus, _DBUS, _DBUS[0], "GetConnectionUnixProcessID", "(u)", "(s)", (owner,))
        process = Path("/proc") / str(pid)
        executable = (process / "exe").resolve(strict=True)
        if (process.stat().st_uid != os.getuid() or executable.stat().st_uid != 0
                or executable not in {Path("/usr/bin/gnome-shell"), Path("/bin/gnome-shell")}):
            raise ValueError("The capture service is not running inside the installed GNOME Shell.")
        width, height = bounds[2:]
        window_id, = session.call(bus, (owner, _OBJECT_PATH), _BUS_NAME, "Identify", "(t)", "(usuu)",
                                  (app.pid, title, width, height))
    except (OSError, BusError):
        raise ValueError("The GNOME capture extension is unavailable or did not confirm this window.") from None
    if type(window_id) is not int or not 0 < window_id < 2**53:
        raise ValueError("GNOME Shell did not confirm the selected foreground window.")
    return Surface(owner, window_id, width, height)


def capture(session, bus, app, title, surface):
    try:
        reply = bus.call_sync(
            surface.owner, _OBJECT_PATH, _BUS_NAME, "Capture",
            session.glib.Variant("(tusuu)", (surface.identifier, app.pid, title, surface.width, surface.height)),
            session.glib.VariantType.new("(tay)"), session.gio.DBusCallFlags.NO_AUTO_START, 24_000, None,
        )
    except session.glib.Error:
        raise ValueError("GNOME Shell did not approve or complete the window capture.") from None
    identifier, pixels = reply.unpack()
    if identifier != surface.identifier or not 24 <= len(pixels) <= BITMAP_BYTE_LIMIT:
        raise ValueError("GNOME Shell returned an unverified window capture.")
    bitmap = bytes(pixels)
    if (not bitmap.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
            or struct.unpack_from(">II", bitmap, 16) != (surface.width, surface.height)):
        raise ValueError("The GNOME bitmap does not match the verified window geometry.")
    return bitmap
