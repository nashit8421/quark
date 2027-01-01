"""ScreenCaptureKit single-window capture and public window visibility checks."""

import ctypes as c
import math
import platform
from itertools import count
from threading import Event, Lock

from .desktop import BITMAP_BYTE_LIMIT, BITMAP_EDGE_LIMIT, ScreenshotScope
from .desktop_macos import _INDEX, _PTR, _UTF8, _Rect, _bind, _library


_ON_SCREEN = 1 << 0
_WINDOW_LIST_LIMIT = 512
_CAPTURE_TIMEOUT = 5


def _contains(outer, inner):
    x, y, width, height = outer
    ix, iy, iw, ih = inner
    return x <= ix and y <= iy and ix + iw <= x + width and iy + ih <= y + height


def _overlaps(first, second):
    x, y, width, height = first
    sx, sy, sw, sh = second
    return x < sx + sw and sx < x + width and y < sy + sh and sy < y + height


def _visible_id(rows, pid, bounds, *, require_sharing=True):
    """Match exactly one AX/CG window, and reject even partial occlusion."""
    matches = [row for row in rows if row[1] == pid and row[2] == 0 and row[3] == bounds]
    if len(matches) != 1:
        raise ValueError("The selected AX window could not be uniquely matched to an onscreen window.")
    selected = matches[0]
    if selected[4] != 1 or (require_sharing and selected[5] not in (1, 2)):
        raise ValueError("The selected window is translucent or protected from capture.")
    for row in rows:
        if row == selected:
            return selected[0]
        if row[4] > 0 and _overlaps(row[3], bounds):
            raise ValueError("The selected window is obscured.")
    raise ValueError("The selected window is no longer visible.")


# ScreenCaptureKit takes asynchronous Objective-C blocks. These Blocks ABI
# literals capture only an integer token; the framework copies the block if
# it keeps it after the call. The process-wide callback looks up a live
# request, so an OS reply after a timeout cannot access freed request state.
class _BlockDescriptor(c.Structure):
    _fields_ = [("reserved", c.c_ulong), ("size", c.c_ulong)]


class _Block(c.Structure):
    _fields_ = [("isa", _PTR), ("flags", c.c_int), ("reserved", c.c_int), ("invoke", _PTR),
                ("descriptor", c.POINTER(_BlockDescriptor)), ("token", c.c_ulong)]


_descriptor = _BlockDescriptor(0, c.sizeof(_Block))
_tokens = count(1)
_pending = {}
_lock = Lock()


@c.CFUNCTYPE(None, c.POINTER(_Block), _PTR, _PTR)
def _complete(block, value, error):
    with _lock:
        entry = _pending.pop(block.contents.token, None)
        if entry is not None:
            event, result, retain = entry
            result.append(retain(value) if value and not error else None)
            event.set()


class WindowVisibility:
    def __init__(self, ax):
        self.ax = ax
        frameworks = "/System/Library/Frameworks/"
        self._cg = cg = _library(frameworks + "CoreGraphics.framework/CoreGraphics")
        cf = _library(frameworks + "CoreFoundation.framework/CoreFoundation")
        self.windows = _bind(cg, "CGWindowListCopyWindowInfo", _PTR, c.c_uint32, c.c_uint32)
        self.read_rect = _bind(cg, "CGRectMakeWithDictionaryRepresentation", c.c_bool, _PTR, c.POINTER(_Rect))
        self.display_bounds = _bind(cg, "CGDisplayBounds", _Rect, c.c_uint32)
        self.active_displays = _bind(cg, "CGGetActiveDisplayList", c.c_int,
                                     c.c_uint32, c.POINTER(c.c_uint32), c.POINTER(c.c_uint32))
        self.number_type = _bind(cf, "CFNumberGetTypeID", c.c_ulong)
        self.number_get = _bind(cf, "CFNumberGetValue", c.c_ubyte, _PTR, _INDEX, _PTR)
        self.dictionary_type = _bind(cf, "CFDictionaryGetTypeID", c.c_ulong)
        self._keys = {
            name: _PTR.in_dll(cg, f"kCGWindow{name}").value
            for name in ("Number", "OwnerPID", "Layer", "Bounds", "Alpha", "SharingState")
        }

    def _number(self, row, name, *, real=False):
        field = self.ax.dictionary_value(row, self._keys[name])
        value = c.c_double() if real else c.c_int64()
        # kCFNumberDoubleType / kCFNumberSInt64Type.
        if (not field or self.ax.get_type(field) != self.number_type()
                or not self.number_get(field, 13 if real else 4, c.byref(value))
                or real and not math.isfinite(value.value)):
            raise ValueError("macOS returned invalid window visibility metadata.")
        return value.value

    def _window_rows(self):
        ax = self.ax
        with ax._owned(self.windows(_ON_SCREEN, 0)) as windows:
            if not windows or ax.get_type(windows) != ax.array_type():
                raise ValueError("macOS could not verify the selected window's visibility.")
            count = ax.array_count(windows)
            if not 0 < count <= _WINDOW_LIST_LIMIT:
                raise ValueError("The visible window list is unavailable or oversized.")
            for index in range(count):
                row = ax.array_value(windows, index)
                if not row or ax.get_type(row) != self.dictionary_type():
                    raise ValueError("macOS returned invalid window visibility metadata.")
                bounds = _Rect()
                metadata = ax.dictionary_value(row, self._keys["Bounds"])
                if not metadata or not self.read_rect(metadata, c.byref(bounds)):
                    raise ValueError("The visible window bounds could not be verified.")
                if not all(math.isfinite(value) for value in bounds.bounds):
                    raise ValueError("macOS returned invalid window bounds.")
                yield (self._number(row, "Number"), self._number(row, "OwnerPID"), self._number(row, "Layer"),
                       bounds.bounds, self._number(row, "Alpha", real=True), self._number(row, "SharingState"))

    def visible_window(self, pid, bounds, *, require_sharing=False):
        displays = (c.c_uint32 * 32)()
        total = c.c_uint32()
        if (self.active_displays(len(displays), displays, c.byref(total)) or not 0 < total.value <= len(displays)
                or not any(_contains(self.display_bounds(display).bounds, bounds) for display in displays[:total.value])):
            raise ValueError("The selected window must be entirely visible on one display.")
        return _visible_id(list(self._window_rows()), pid, bounds, require_sharing=require_sharing)


class WindowCapture(WindowVisibility):
    def __init__(self, ax):
        super().__init__(ax)
        frameworks = "/System/Library/Frameworks/"
        self._sck = _library(frameworks + "ScreenCaptureKit.framework/ScreenCaptureKit")
        cf = _library(frameworks + "CoreFoundation.framework/CoreFoundation")
        io = _library(frameworks + "ImageIO.framework/ImageIO")
        self._blocks = _library("/usr/lib/libSystem.B.dylib")
        objc = _library("/usr/lib/libobjc.A.dylib")
        self._stack_block = c.addressof(c.c_byte.in_dll(self._blocks, "_NSConcreteStackBlock"))
        self.preflight = _bind(self._cg, "CGPreflightScreenCaptureAccess", c.c_bool)
        self.image_width = _bind(self._cg, "CGImageGetWidth", c.c_size_t, _PTR)
        self.image_height = _bind(self._cg, "CGImageGetHeight", c.c_size_t, _PTR)
        self.data_new = _bind(cf, "CFDataCreateMutable", _PTR, _PTR, _INDEX)
        self.data_length = _bind(cf, "CFDataGetLength", _INDEX, _PTR)
        self.data_ptr = _bind(cf, "CFDataGetBytePtr", _PTR, _PTR)
        self.destination = _bind(io, "CGImageDestinationCreateWithData", _PTR, _PTR, _PTR, c.c_size_t, _PTR)
        self.add_image = _bind(io, "CGImageDestinationAddImage", None, _PTR, _PTR, _PTR)
        self.finalize = _bind(io, "CGImageDestinationFinalize", c.c_bool, _PTR)
        send = c.cast(objc.objc_msgSend, _PTR).value
        self.set_integer = c.CFUNCTYPE(None, _PTR, _PTR, _INDEX)(send)
        self.set_bool = c.CFUNCTYPE(None, _PTR, _PTR, c.c_bool)(send)
        self.get_uint = c.CFUNCTYPE(c.c_uint32, _PTR, _PTR)(send)
        self.responds = c.CFUNCTYPE(c.c_bool, _PTR, _PTR, _PTR)(send)
        self.capture_image = c.CFUNCTYPE(None, _PTR, _PTR, _PTR, _PTR, _PTR)(send)
        self.get_shareable = c.CFUNCTYPE(None, _PTR, _PTR, c.c_bool, c.c_bool, _PTR)(send)
        if platform.machine() == "x86_64":
            stret = c.cast(objc.objc_msgSend_stret, _PTR).value
            self.send_stret = c.CFUNCTYPE(None, c.POINTER(_Rect), _PTR, _PTR)(stret)
            self.get_rect = self._get_rect_stret
        else:
            self.get_rect = c.CFUNCTYPE(_Rect, _PTR, _PTR)(send)

    def visible_window(self, pid, bounds, *, require_sharing=True):
        if not self.preflight():
            raise ValueError("Existing macOS Screen Recording permission is required for window screenshots.")
        return super().visible_window(pid, bounds, require_sharing=require_sharing)

    def _get_rect_stret(self, obj, selector):
        rect = _Rect()
        self.send_stret(c.byref(rect), obj, selector)
        return rect

    def _async_result(self, start):
        event = Event()
        result = []
        token = next(_tokens)
        block = _Block(self._stack_block, 0, 0, c.cast(_complete, _PTR), c.pointer(_descriptor), token)
        with _lock:
            _pending[token] = event, result, self.ax.retain
        try:
            start(c.byref(block))
            event.wait(_CAPTURE_TIMEOUT)
        finally:
            with _lock:
                _pending.pop(token, None)
        if not result or not result[0]:
            raise ValueError("ScreenCaptureKit did not return an approved window capture result.")
        return self.ax._owned(result[0])

    @staticmethod
    def bitmap_size(bounds):
        width, height = bounds[2:]
        scale = min(1, BITMAP_EDGE_LIMIT / max(width, height))
        return max(1, round(width * scale)), max(1, round(height * scale))

    def _window(self, content, pid, scope):
        ax = self.ax
        sel = ax.selector
        windows = ax.send_object(content, sel(b"windows"))
        total = ax.send_count(windows, sel(b"count"))
        if not 0 < total <= _WINDOW_LIST_LIMIT:
            raise ValueError("ScreenCaptureKit did not return a bounded onscreen window list.")
        for index in range(total):
            candidate = ax.send_index(windows, sel(b"objectAtIndex:"), index)
            if self.get_uint(candidate, sel(b"windowID")) != scope.window_id:
                continue
            owner = ax.send_object(candidate, sel(b"owningApplication"))
            if (owner and ax.send_int(owner, sel(b"processID")) == pid
                    and ax.send_long(candidate, sel(b"windowLayer")) == 0
                    and ax.send_bool(candidate, sel(b"isOnScreen"))
                    and self.get_rect(candidate, sel(b"frame")).bounds == scope.bounds):
                return candidate
            break
        raise ValueError("ScreenCaptureKit could not confirm the selected native window's identity.")

    def png(self, pid, scope: ScreenshotScope):
        ax = self.ax
        sel = ax.selector
        manager = ax.get_class(b"SCScreenshotManager")
        capture_selector = sel(b"captureImageWithFilter:configuration:completionHandler:")
        if not manager or not self.responds(manager, sel(b"respondsToSelector:"), capture_selector):
            raise ValueError("ScreenCaptureKit single-window screenshots are unavailable on this version of macOS.")
        if not self.preflight():
            raise ValueError("Existing macOS Screen Recording permission is required for window screenshots.")
        pool = ax.send_object(ax.get_class(b"NSAutoreleasePool"), sel(b"new"))
        try:
            shareable = ax.get_class(b"SCShareableContent")
            with self._async_result(lambda block: self.get_shareable(
                    shareable, sel(b"getShareableContentExcludingDesktopWindows:onScreenWindowsOnly:completionHandler:"),
                    True, True, block)) as content:
                window = self._window(content, pid, scope)
                allocated = ax.send_object(ax.get_class(b"SCContentFilter"), sel(b"alloc"))
                with ax._owned(ax.send_arg(allocated, sel(b"initWithDesktopIndependentWindow:"), window)) as window_filter:
                    config = ax.send_object(ax.get_class(b"SCStreamConfiguration"), sel(b"new"))
                    with ax._owned(config):
                        if not window_filter or not config:
                            raise ValueError("ScreenCaptureKit could not initialize a single-window capture.")
                        if self.get_rect(window_filter, sel(b"contentRect")).bounds[2:] != scope.bounds[2:]:
                            raise ValueError("ScreenCaptureKit could not verify the exact window capture bounds.")
                        self.set_integer(config, sel(b"setWidth:"), scope.width)
                        self.set_integer(config, sel(b"setHeight:"), scope.height)
                        self.set_integer(config, sel(b"setCaptureResolution:"), 2)  # SCCaptureResolutionNominal
                        self.set_bool(config, sel(b"setShowsCursor:"), False)
                        self.set_bool(config, sel(b"setScalesToFit:"), True)
                        self.set_bool(config, sel(b"setPreservesAspectRatio:"), False)
                        self.set_bool(config, sel(b"setIgnoreShadowsSingleWindow:"), True)
                        self.set_bool(config, sel(b"setIgnoreGlobalClipSingleWindow:"), False)
                        children = sel(b"setIncludeChildWindows:")
                        if self.responds(config, sel(b"respondsToSelector:"), children):
                            self.set_bool(config, children, False)
                        ax._require_ready()
                        if not self.preflight() or self.visible_window(pid, scope.bounds) != scope.window_id:
                            raise ValueError("The selected window changed before its pixels could be captured.")
                        with self._async_result(lambda block: self.capture_image(
                                manager, capture_selector, window_filter, config, block)) as image:
                            return self._encode(image, scope)
        finally:
            ax.send_void(pool, sel(b"drain"))

    def _encode(self, image, scope):
        if (self.image_width(image), self.image_height(image)) != (scope.width, scope.height):
            raise ValueError("ScreenCaptureKit returned unexpected bitmap dimensions.")
        ax = self.ax
        with ax._owned(self.data_new(None, 0)) as data, ax._owned(
                ax.string_create(None, b"public.png", _UTF8)) as png_type:
            if not data or not png_type:
                raise ValueError("macOS could not allocate the screenshot encoder.")
            with ax._owned(self.destination(data, png_type, 1, None)) as destination:
                if not destination:
                    raise ValueError("macOS could not create the screenshot encoder.")
                self.add_image(destination, image, None)
                if not self.finalize(destination):
                    raise ValueError("macOS could not encode the screenshot.")
                length = self.data_length(data)
                if not 0 < length <= BITMAP_BYTE_LIMIT:
                    raise ValueError("The encoded window screenshot exceeded the bitmap limit.")
                return c.string_at(self.data_ptr(data), length)
