"""Read a verified XComposite window pixmap in a short-lived Xlib process."""

import ctypes as c
import json
import os
import struct
import sys
import zlib

from .desktop import BITMAP_BYTE_LIMIT, BITMAP_EDGE_LIMIT


class ClientSpec(c.Structure):
    _fields_ = [("client", c.c_ulong), ("mask", c.c_uint)]


class ClientID(c.Structure):
    _fields_ = [("spec", ClientSpec), ("length", c.c_long), ("value", c.c_void_p)]


class Image(c.Structure):
    _fields_ = [
        ("width", c.c_int), ("height", c.c_int), ("xoffset", c.c_int), ("format", c.c_int),
        ("data", c.c_void_p), ("byte_order", c.c_int), ("bitmap_unit", c.c_int),
        ("bitmap_bit_order", c.c_int), ("bitmap_pad", c.c_int), ("depth", c.c_int),
        ("bytes_per_line", c.c_int), ("bits_per_pixel", c.c_int), ("red_mask", c.c_ulong),
        ("green_mask", c.c_ulong), ("blue_mask", c.c_ulong),
    ]


class Visual(c.Structure):
    _fields_ = [
        ("ext_data", c.c_void_p), ("visualid", c.c_ulong), ("kind", c.c_int),
        ("red", c.c_ulong), ("green", c.c_ulong), ("blue", c.c_ulong),
        ("bits_per_rgb", c.c_int), ("map_entries", c.c_int),
    ]


class WindowAttributes(c.Structure):
    _fields_ = [
        *[(name, c.c_int) for name in ("x", "y", "width", "height", "border", "depth")],
        ("visual", c.POINTER(Visual)), ("root", c.c_ulong), ("kind", c.c_int),
        ("bit_gravity", c.c_int), ("win_gravity", c.c_int), ("backing_store", c.c_int),
        ("backing_planes", c.c_ulong), ("backing_pixel", c.c_ulong),
        ("save_under", c.c_int), ("colormap", c.c_ulong), ("map_installed", c.c_int),
        ("map_state", c.c_int), ("all_event_masks", c.c_long), ("your_event_mask", c.c_long),
        ("do_not_propagate_mask", c.c_long), ("override_redirect", c.c_int), ("screen", c.c_void_p),
    ]


def bind(library, name, result, *arguments):
    function = getattr(library, name)
    function.restype = result
    function.argtypes = arguments
    return function


def png_rgb(width, height, pixels):
    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    rows = bytearray()
    for start in range(0, len(pixels), width * 4):
        row = pixels[start:start + width * 4]
        rgb = bytearray(width * 3)
        rgb[0::3], rgb[1::3], rgb[2::3] = row[2::4], row[1::4], row[0::4]
        rows.extend(b"\0" + rgb)
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows))
            + chunk(b"IEND", b""))


def capture(pid, bounds, *, identify=False):
    # Abort on a vanished resource or an unsupported extension. The caller
    # handles the exit and timeout; the X server releases the grab on disconnect.
    xlib = c.CDLL("libX11.so.6")
    xres = c.CDLL("libXres.so.1")
    composite = c.CDLL("libXcomposite.so.1")
    pointer, xid = c.c_void_p, c.c_ulong
    pint, puint, pxid = c.POINTER(c.c_int), c.POINTER(c.c_uint), c.POINTER(xid)
    free = bind(xlib, "XFree", c.c_int, pointer)
    close = bind(xlib, "XCloseDisplay", c.c_int, pointer)
    root_window = bind(xlib, "XDefaultRootWindow", xid, pointer)
    grab = bind(xlib, "XGrabServer", c.c_int, pointer)
    atom = bind(xlib, "XInternAtom", xid, pointer, c.c_char_p, c.c_int)
    prop = bind(xlib, "XGetWindowProperty", c.c_int, pointer, xid, xid, c.c_long, c.c_long, c.c_int, xid,
                pxid, pint, pxid, pxid, c.POINTER(pointer))
    attributes = bind(xlib, "XGetWindowAttributes", c.c_int, pointer, xid, c.POINTER(WindowAttributes))
    translate = bind(xlib, "XTranslateCoordinates", c.c_int, pointer, xid, xid, c.c_int, c.c_int, pint, pint, pxid)
    tree = bind(xlib, "XQueryTree", c.c_int, pointer, xid, pxid, pxid, c.POINTER(pxid), puint)
    query = bind(xres, "XResQueryClientIds", c.c_int, pointer, c.c_long, c.POINTER(ClientSpec),
                 c.POINTER(c.c_long), c.POINTER(c.POINTER(ClientID)))
    version = bind(xres, "XResQueryVersion", c.c_int, pointer, pint, pint)
    client_pid = bind(xres, "XResGetClientPid", c.c_int, c.POINTER(ClientID))
    destroy_ids = bind(xres, "XResClientIdsDestroy", None, c.c_long, c.POINTER(ClientID))
    pixmap_of = bind(composite, "XCompositeNameWindowPixmap", xid, pointer, xid)
    get_image = bind(xlib, "XGetImage", c.POINTER(Image), pointer, xid, c.c_int, c.c_int, c.c_uint, c.c_uint,
                     c.c_ulong, c.c_int)
    destroy_image = bind(xlib, "XDestroyImage", c.c_int, c.POINTER(Image))
    error_callback = c.CFUNCTYPE(c.c_int, pointer, pointer)
    reject_error = error_callback(lambda *_: os._exit(1))
    bind(xlib, "XSetErrorHandler", pointer, error_callback)(reject_error)
    display = bind(xlib, "XOpenDisplay", pointer, c.c_char_p)(None)
    if not display:
        raise ValueError("The local X server is unavailable.")

    def verify_owner(window):
        ids = c.POINTER(ClientID)()
        count = c.c_long()
        spec = ClientSpec(window, 2)  # XRES_CLIENT_ID_PID_MASK, resolved by the server.
        if query(display, 1, c.byref(spec), c.byref(count), c.byref(ids)) != 0:
            raise ValueError("The X server did not confirm window ownership.")
        try:
            if count.value != 1 or ids[0].spec.mask != 2 or client_pid(ids) != pid:
                raise ValueError("The X window does not belong to the selected process.")
        finally:
            destroy_ids(count, ids)

    try:
        major, minor = c.c_int(), c.c_int()
        if not version(display, c.byref(major), c.byref(minor)) or (major.value, minor.value) < (1, 2):
            raise ValueError("The local X server cannot verify client process IDs.")
        grab(display)
        root = root_window(display)
        active = atom(display, b"_NET_ACTIVE_WINDOW", 1)
        kind, fmt, count, remainder, data = xid(), c.c_int(), xid(), xid(), pointer()
        if not active or prop(display, root, active, 0, 1, 0, 33, c.byref(kind), c.byref(fmt),
                              c.byref(count), c.byref(remainder), c.byref(data)):
            raise ValueError("The window manager did not report an active window.")
        try:
            if kind.value != 33 or fmt.value != 32 or count.value != 1 or remainder.value or not data:
                raise ValueError("The window manager did not report exactly one active window.")
            window = c.cast(data, pxid)[0]
        finally:
            free(data)
        if not window or window == root:
            raise ValueError("The root display is outside the window capture scope.")
        origin_x, origin_y, child = c.c_int(), c.c_int(), xid()
        surface = WindowAttributes()
        if (not attributes(display, window, c.byref(surface)) or surface.root != root
                or surface.border or surface.depth != 24 or surface.kind != 1 or surface.map_state != 2
                or surface.override_redirect or not surface.visual
                or not translate(display, window, root, 0, 0, c.byref(origin_x), c.byref(origin_y), c.byref(child))
                or (origin_x.value, origin_y.value, surface.width, surface.height) != tuple(bounds)
                or not 0 < surface.width <= BITMAP_EDGE_LIMIT or not 0 < surface.height <= BITMAP_EDGE_LIMIT):
            raise ValueError("The active X window geometry could not be verified.")
        visual = surface.visual.contents
        if (visual.kind, visual.red, visual.green, visual.blue) != (4, 0xff0000, 0xff00, 0xff):
            raise ValueError("The compositor window visual is unsupported.")
        width, height = surface.width, surface.height
        pending = [window]
        visited = set()
        while pending:
            current = pending.pop()
            if current in visited or len(visited) >= 160:
                raise ValueError("The X window contains an unverified subwindow tree.")
            visited.add(current)
            verify_owner(current)
            children, total, parent, surface_root = pxid(), c.c_uint(), xid(), xid()
            if not tree(display, current, c.byref(surface_root), c.byref(parent), c.byref(children), c.byref(total)):
                raise ValueError("The X window tree could not be verified.")
            try:
                if total.value + len(pending) + len(visited) > 160:
                    raise ValueError("The X window contains too many subwindows.")
                pending.extend(children[index] for index in range(total.value))
            finally:
                free(children)
        if identify:
            return window, b""

        pixmap = pixmap_of(display, window)
        image = get_image(display, pixmap, 0, 0, width, height, xid(-1), 2)
        if not image:
            raise ValueError("The compositor did not provide a window-only pixmap.")
        try:
            frame = image.contents
            if (not frame.data or (frame.width, frame.height, frame.depth, frame.bits_per_pixel,
                                  frame.byte_order, frame.bytes_per_line) != (width, height, 24, 32, 0, width * 4)):
                raise ValueError("The compositor window pixel format is unsupported.")
            pixels = c.string_at(frame.data, frame.bytes_per_line * frame.height)
        finally:
            destroy_image(image)
    finally:
        close(display)
    bitmap = png_rgb(width, height, pixels)
    if not 0 < len(bitmap) <= BITMAP_BYTE_LIMIT:
        raise ValueError("The window capture exceeds the PNG size limit.")
    return window, bitmap


if __name__ == "__main__":
    try:
        pid, bounds, identify = json.loads(sys.argv[1])
        window, bitmap = capture(pid, bounds, identify=identify)
        sys.stdout.buffer.write(struct.pack(">Q", window) + bitmap)
    except (AttributeError, OSError, ValueError):
        sys.exit(1)
