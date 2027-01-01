"""Exact foreign-toplevel capture on supported Sway, Hyprland, and Niri sessions."""

import json
import os
import re
import socket
import stat
import struct
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .desktop import BITMAP_BYTE_LIMIT, BITMAP_EDGE_LIMIT


_IDENTIFIER = re.compile(r"[0-9a-f]{8,128}", re.ASCII)
_SIGNATURE = re.compile(r"[0-9a-zA-Z_-]{1,160}", re.ASCII)
_IPC_LIMIT = 512 * 1024
_IPC_HEADER = struct.Struct("=6sII")


def compositor():
    if os.environ.get("XDG_SESSION_TYPE") == "wayland":
        desktops = os.environ.get("XDG_CURRENT_DESKTOP", "").casefold().split(":")
        return next((name for name in ("sway", "hyprland", "niri") if name in desktops), None)
    return None


def _peer(connection):
    return struct.unpack("=3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[:2]


def _protocol_socket(path):
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError("The compositor socket does not belong to the local user.")
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        connection.settimeout(1)
        connection.connect(str(path))
    except OSError:
        connection.close()
        raise
    return connection


def _ipc_location(name):
    # Derive both paths from the local Wayland socket, not from an ambient IPC
    # override or an executable found in the user's workspace.
    runtime = Path(f"/run/user/{os.getuid()}")
    display = os.environ.get("WAYLAND_DISPLAY", "")
    if (os.environ.get("XDG_RUNTIME_DIR") != str(runtime)
            or not re.fullmatch(r"wayland-[0-9]+", display) or os.environ.get("WAYLAND_SOCKET")):
        raise ValueError("No verified local Wayland display is available.")
    with _protocol_socket(runtime / display) as connection:
        pid, uid = _peer(connection)
    binaries = ("Hyprland", "hyprland") if name == "hyprland" else (name,)
    executable = (Path("/proc") / str(pid) / "exe").resolve(strict=True)
    if (uid != os.getuid() or executable.stat().st_uid != 0
            or executable not in {Path(directory) / binary
                                  for directory in ("/usr/bin", "/usr/local/bin") for binary in binaries}):
        raise ValueError("The Wayland socket is not owned by the installed compositor.")
    if name == "sway":
        return pid, runtime / f"sway-ipc.{uid}.{pid}.sock"
    if name == "niri":
        return pid, runtime / f"niri.{display}.{pid}.sock"
    signature = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
    if not _SIGNATURE.fullmatch(signature):
        raise ValueError("No verified Hyprland instance is available.")
    return pid, runtime / "hypr" / signature / ".socket.sock"


def _received(connection, size, deadline, *, exact, line=False):
    data = bytearray()
    while len(data) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("The compositor IPC request timed out.")
        connection.settimeout(remaining)
        packet = connection.recv(min(65_536, size - len(data)))
        if not packet:
            if not exact:
                return bytes(data)
            break
        data.extend(packet)
        if line and b"\n" in packet:
            return bytes(data).split(b"\n", 1)[0]
    if exact and len(data) == size:
        return bytes(data)
    raise ValueError("The compositor returned incomplete or oversized IPC evidence.")


def _query(name, location, *, locked=False):
    pid, path = location
    with _protocol_socket(path) as connection:
        if _peer(connection) != (pid, os.getuid()):
            raise ValueError("The IPC socket is not owned by the active compositor.")
        deadline = time.monotonic() + 1
        if name == "sway":
            connection.sendall(_IPC_HEADER.pack(b"i3-ipc", 0, 4))  # GET_TREE
            magic, size, reply = _IPC_HEADER.unpack(_received(connection, _IPC_HEADER.size, deadline, exact=True))
            if magic != b"i3-ipc" or reply != 4 or not 0 < size <= _IPC_LIMIT:
                raise ValueError("Sway returned invalid tree evidence.")
            return json.loads(_received(connection, size, deadline, exact=True))
        if name == "niri":
            connection.sendall(b'"FocusedWindow"\n')
            connection.shutdown(socket.SHUT_WR)
            data = json.loads(_received(connection, _IPC_LIMIT + 1, deadline, exact=False, line=True))
            body = data.get("Ok") if isinstance(data, dict) else None
            return body.get("FocusedWindow") if isinstance(body, dict) else None
        connection.sendall(b"j/locked" if locked else b"j/activewindow")
        return json.loads(_received(connection, _IPC_LIMIT + 1, deadline, exact=False))


def hyprland_unlocked():
    try:
        return _unlocked(_ipc_location("hyprland"))
    except (OSError, ValueError, RecursionError):
        return False


def _unlocked(location):
    result = _query("hyprland", location, locked=True)
    return isinstance(result, dict) and result.get("locked") is False


@dataclass(frozen=True)
class Surface:
    compositor: str
    compositor_pid: int
    identifier: str
    width: int
    height: int


def _sway_window(tree, pid, title, width, height):
    pending = [tree]
    matches = []
    for _ in range(1024):
        if not pending:
            return matches[0] if len(matches) == 1 else None
        item = pending.pop()
        if not isinstance(item, dict):
            return None
        for field in ("nodes", "floating_nodes"):
            children = item.get(field, [])
            if not isinstance(children, list) or len(children) + len(pending) > 1024:
                return None
            pending.extend(children)
        rect = item.get("window_rect")
        if (item.get("focused") is True and item.get("visible") is True and item.get("shell") == "xdg_shell"
                and item.get("pid") == pid and item.get("name") == title and isinstance(rect, dict)
                and (rect.get("width"), rect.get("height")) == (width, height)):
            matches.append(item.get("foreign_toplevel_identifier"))
    return None


def _hyprland_window(item, pid, title, width, height):
    if (isinstance(item, dict) and item.get("mapped") is True and item.get("hidden") is False
            and item.get("xwayland") is False and item.get("pid") == pid and item.get("title") == title
            and item.get("size") == [width, height]):
        return item.get("stableId")
    return None


def _niri_window(item, pid, title, width, height):
    if not isinstance(item, dict):
        return None
    layout, identifier = item.get("layout"), item.get("id")
    if (item.get("is_focused") is True and item.get("pid") == pid and item.get("title") == title
            and isinstance(layout, dict) and layout.get("window_size") == [width, height]
            and type(identifier) is int and 0 < identifier < 2**64):
        return str(identifier)
    return None


def _valid_identifier(name, identifier):
    if not isinstance(identifier, str):
        return False
    if name == "niri":
        return re.fullmatch(r"[1-9][0-9]{0,19}", identifier) is not None
    return _IDENTIFIER.fullmatch(identifier) is not None


def identify(app, title, bounds):
    name = compositor()
    if name is None:
        raise ValueError("Sway, Hyprland, or Niri capture is unavailable in this session.")
    try:
        location = _ipc_location(name)
        if name == "hyprland" and not _unlocked(location):
            raise ValueError("Hyprland did not confirm an unlocked session.")
        window = _query(name, location)
        width, height = bounds[2:]
        find = {"sway": _sway_window, "hyprland": _hyprland_window, "niri": _niri_window}[name]
        identifier = find(window, app.pid, title, width, height)
    except (OSError, RecursionError) as error:
        raise ValueError("The compositor did not confirm the selected Wayland window.") from error
    if not _valid_identifier(name, identifier):
        raise ValueError("The compositor did not provide a verified foreign-toplevel identifier.")
    return Surface(name, location[0], identifier, width, height)


def capture(surface):
    if (compositor() != surface.compositor or not _valid_identifier(surface.compositor, surface.identifier)
            or not 0 < surface.width <= BITMAP_EDGE_LIMIT or not 0 < surface.height <= BITMAP_EDGE_LIMIT):
        raise ValueError("The selected Wayland window is no longer eligible for capture.")
    try:
        if _ipc_location(surface.compositor)[0] != surface.compositor_pid:
            raise ValueError("The compositor changed before capture.")
        for executable in (Path("/usr/bin/grim"), Path("/usr/local/bin/grim")):
            if executable.is_file() and executable.stat().st_uid == 0:
                break
        else:
            raise ValueError("Window capture requires an installed grim with foreign-toplevel support.")
        display = Path(os.environ["XDG_RUNTIME_DIR"]) / os.environ["WAYLAND_DISPLAY"]
        with _protocol_socket(display) as connection:
            if _peer(connection) != (surface.compositor_pid, os.getuid()):
                raise ValueError("The Wayland socket no longer belongs to the selected compositor.")
            descriptor = connection.fileno()
            bitmap = subprocess.run(
                [str(executable), "-T", surface.identifier, "-s", "1", "-t", "png", "-"],
                env={**os.environ, "WAYLAND_SOCKET": str(descriptor)}, pass_fds=(descriptor,),
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=3,
            ).stdout
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("The compositor or grim did not provide the selected window bitmap.") from error
    if (not 24 <= len(bitmap) <= BITMAP_BYTE_LIMIT or not bitmap.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
            or struct.unpack_from(">II", bitmap, 16) != (surface.width, surface.height)):
        raise ValueError("The captured bitmap does not match the verified Wayland window geometry.")
    return bitmap
