"""Window-only capture using KWin's compositor-owned window identity."""

import os
import select
import socket
import struct
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from .desktop import BITMAP_BYTE_LIMIT, BITMAP_EDGE_LIMIT
from .desktop_x11_capture import png_rgb


_MANAGER = "org_kde_plasma_window_management"
_VERSION = 22
_DBUS = ("org.freedesktop.DBus", "/org/freedesktop/DBus")
_SCREENSHOT = "org.kde.KWin.ScreenShot2"
_MAX_WINDOWS = 160


def kwin_visual_session():
    return (sys.byteorder == "little" and os.environ.get("XDG_SESSION_TYPE") == "wayland"
            and "kde" in os.environ.get("XDG_CURRENT_DESKTOP", "").casefold().split(":"))


@dataclass(frozen=True)
class Surface:
    identifier: UUID
    compositor_pid: int
    width: int
    height: int


def _word(value):
    return struct.pack("=I", value)


def _string(value):
    value = value.encode("utf-8") + b"\0"
    return _word(len(value)) + value + b"\0" * (-len(value) % 4)


def _read_string(payload):
    size, = struct.unpack_from("=I", payload)
    if size < 1 or len(payload) != 4 + size + (-size % 4) or payload[3 + size] != 0:
        raise ValueError("KWin returned an invalid window identity message.")
    return payload[4:3 + size].decode("utf-8")


class _WindowQuery:
    """Minimal read-only Wayland client; never binds an input or capture interface."""

    def __init__(self, connection):
        self.connection = connection
        self.deadline = time.monotonic() + 2
        self.next_object = 4

    def send(self, object_id, opcode, payload):
        self.connection.sendall(struct.pack("=II", object_id, ((8 + len(payload)) << 16) | opcode) + payload)

    def read(self, size):
        data = bytearray()
        while len(data) < size:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("KWin window identity lookup timed out.")
            self.connection.settimeout(remaining)
            chunk = self.connection.recv(size - len(data))
            if not chunk:
                raise ValueError("KWin closed the window identity connection.")
            data.extend(chunk)
        return bytes(data)

    def allocate(self):
        object_id = self.next_object
        self.next_object += 1
        return object_id

    def roundtrip(self, handle):
        callback = self.allocate()
        self.send(1, 0, _word(callback))
        for _ in range(4096):
            object_id, header = struct.unpack("=II", self.read(8))
            size, opcode = header >> 16, header & 0xffff
            if not 8 <= size <= 32_768 or size % 4:
                break
            payload = self.read(size - 8)
            if object_id == callback and opcode == 0:
                return
            if object_id == 1 and opcode == 0:
                break
            handle(object_id, opcode, payload)
        raise ValueError("KWin did not return bounded window identity evidence.")

    def find(self, pid, title, width, height):
        globals_found = []
        self.send(1, 1, _word(2))

        def registry(object_id, opcode, payload):
            if object_id == 2 and opcode == 0:
                name, = struct.unpack_from("=I", payload)
                if _read_string(payload[4:-4]) == _MANAGER:
                    globals_found.append((name, struct.unpack("=I", payload[-4:])[0]))

        self.roundtrip(registry)
        if len(globals_found) != 1 or globals_found[0][1] < _VERSION:
            raise ValueError("KWin did not expose the required Plasma window identity protocol.")
        self.send(2, 0, _word(globals_found[0][0]) + _string(_MANAGER) + _word(_VERSION) + _word(3))
        windows = {}

        def announce(object_id, opcode, payload):
            if object_id != 3 or opcode != 4:
                return
            if len(windows) >= _MAX_WINDOWS:
                raise ValueError("The compositor window list exceeds the inspection limit.")
            uuid = UUID(_read_string(payload[4:]))
            identifier = self.allocate()
            windows[identifier] = {"uuid": uuid}
            self.send(3, 2, _word(identifier) + _string("{" + str(uuid) + "}"))

        self.roundtrip(announce)

        def properties(object_id, opcode, payload):
            if object_id == 3:
                announce(object_id, opcode, payload)
            if object_id not in windows:
                return
            window = windows[object_id]
            if opcode == 0:
                window["title"] = _read_string(payload)
            elif opcode in {2, 7, 10}:
                key = {2: "state", 7: "parent", 10: "pid"}[opcode]
                window[key] = struct.unpack("=I", payload)[0]
            elif opcode in {5, 6}:
                window["unmapped" if opcode == 5 else "complete"] = True
            elif opcode == 17:
                window["size"] = struct.unpack("=iiII", payload)[2:]

        self.roundtrip(properties)
        matches = [
            window["uuid"] for window in windows.values()
            if window.get("complete") and not window.get("unmapped") and not window.get("parent")
            and window.get("pid") == pid and window.get("title") == title and window.get("size") == (width, height)
            and window.get("state", 0) & 1 and not window.get("state", 0) & (2 | 0x4000 | 0x200000)
        ]
        if len(matches) != 1:
            raise ValueError("KWin could not confirm exactly one matching foreground window.")
        return matches[0]


def identify(app, title, bounds):
    if not kwin_visual_session():
        raise ValueError("KWin window capture requires a supported KDE Wayland session.")
    # The caller already verified the display name, runtime directory,
    # socket owner, session seat, and lock state using logind.
    path = Path(os.environ["XDG_RUNTIME_DIR"]) / os.environ["WAYLAND_DISPLAY"]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(2)
            connection.connect(str(path))
            peer, uid, _ = struct.unpack("=3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            executable = (Path("/proc") / str(peer) / "exe").resolve(strict=True)
            if (uid != os.getuid() or executable not in {Path("/usr/bin/kwin_wayland"), Path("/bin/kwin_wayland")}
                    or executable.stat().st_uid != 0):
                raise ValueError("The Wayland socket is not owned by the installed KWin compositor.")
            identifier = _WindowQuery(connection).find(app.pid, title, *bounds[2:])
    except (OSError, struct.error, UnicodeError):
        raise ValueError("Could not establish a verified KWin window identity.") from None
    return Surface(identifier, peer, *bounds[2:])


def _read_pixels(descriptor, size):
    data = bytearray()
    deadline = time.monotonic() + 2
    while len(data) <= size:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([descriptor], [], [], remaining)[0]:
            break
        chunk = os.read(descriptor, min(65_536, size + 1 - len(data)))
        if not chunk:
            if len(data) == size:
                return data
            break
        data.extend(chunk)
    raise ValueError("KWin returned incomplete or oversized window pixels.")


def capture(session, bus, surface):
    owner, = session.call(bus, _DBUS, _DBUS[0], "GetNameOwner", "(s)", "(s)", (_SCREENSHOT,))
    pid, = session.call(bus, _DBUS, _DBUS[0], "GetConnectionUnixProcessID", "(u)", "(s)", (owner,))
    if pid != surface.compositor_pid:
        raise ValueError("The screenshot service is not owned by the verified compositor.")
    read_end, write_end = os.pipe()
    try:
        descriptor_list = session.gio.UnixFDList.new()
        descriptor = descriptor_list.append(write_end)
        try:
            options = {"include-shadow": session.glib.Variant("b", False)}
            reply, _ = bus.call_with_unix_fd_list_sync(
                owner, "/org/kde/KWin/ScreenShot2", _SCREENSHOT, "CaptureWindow",
                session.glib.Variant("(sa{sv}h)", ("{" + str(surface.identifier) + "}", options, descriptor)),
                session.glib.VariantType.new("(a{sv})"), session.gio.DBusCallFlags.NO_AUTO_START,
                2000, descriptor_list, None,
            )
        except session.glib.Error:
            raise ValueError("KWin did not authorize or confirm this window capture.") from None
        finally:
            del descriptor_list
            os.close(write_end)
            write_end = -1
        metadata, = reply.unpack()
        width, height, stride, pixel_format = (metadata.get(key) for key in ("width", "height", "stride", "format"))
        if (metadata.get("windowId") != "{" + str(surface.identifier) + "}" or metadata.get("type") != "raw"
                or metadata.get("scale") != 1.0 or
                any(type(value) is not int for value in (width, height, stride, pixel_format)) or
                (width, height) != (surface.width, surface.height) or stride != width * 4 or pixel_format not in {4, 6}
                or not 0 < width <= BITMAP_EDGE_LIMIT or not 0 < height <= BITMAP_EDGE_LIMIT):
            raise ValueError("KWin did not confirm the selected window and supported bitmap geometry.")
        pixels = _read_pixels(read_end, stride * height)
    finally:
        if write_end != -1:
            os.close(write_end)
        os.close(read_end)
    bitmap = png_rgb(width, height, pixels)
    if len(bitmap) > BITMAP_BYTE_LIMIT:
        raise ValueError("The KWin window capture exceeds the PNG size limit.")
    return bitmap
