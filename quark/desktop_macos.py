"""Fixed macOS Accessibility operations; no Apple Events, scripts, or input injection."""

import ctypes as c
import math
import time
from collections import deque
from contextlib import contextmanager

from .desktop import (
    EDIT_ROLES, PRESS_ROLES, RESTRICTED_ACTION, RESTRICTED_FIELD, RESTRICTED_VISUAL_APP, SENSITIVE,
    Application, Control, Observation, Screenshot, ScreenshotScope, ScreenshotTarget, Window,
    validate_text, visible_label,
)


_PTR = c.c_void_p
_INDEX = c.c_long
_UTF8 = 0x08000100
_MISSING = {-25205, -25212}  # Attribute unsupported / no value.
_WINDOW_LIMIT = 20
_NODE_LIMIT = 160
_DEPTH_LIMIT = 16
_TIME_LIMIT = 4
_BLOCKED_ROLES = {"AXAlert", "AXDialog", "AXSheet"}
_BLOCKED_SUBROLES = {
    "AXDialog", "AXSystemDialog", "AXSecureTextField", "AXCloseButton", "AXMinimizeButton",
    "AXZoomButton", "AXFullScreenButton",
}
_TRAVERSE = {
    "AXWindow", "AXGroup", "AXSplitGroup", "AXScrollArea", "AXTabGroup", "AXToolbar",
    "AXLayoutArea", "AXOutline", "AXList", "AXTable", "AXRow", "AXCell",
}
_NATIVE_LEAVES = {
    "AXStaticText", "AXScrollBar", "AXSlider", "AXIncrementor", "AXProgressIndicator",
    "AXPopUpButton", "AXMenuButton", "AXComboBox", "AXSeparator", "AXValueIndicator",
}


def _library(path: str):
    return c.CDLL(path)


def _bind(library, name, result, *params):
    function = getattr(library, name)
    function.restype = result
    function.argtypes = params
    return function


class _Reference:
    def __init__(self, api, address):
        self.api = api
        self.address = address

    def __del__(self):
        self.api.release(self.address)

    def __eq__(self, other):
        return (isinstance(other, _Reference) and self.api is other.api
                and bool(self.api.equal(self.address, other.address)))


class MacDesktop:
    def __init__(self):
        frameworks = "/System/Library/Frameworks/"
        ax = _library(frameworks + "ApplicationServices.framework/ApplicationServices")
        cf = _library(frameworks + "CoreFoundation.framework/CoreFoundation")
        cg = _library(frameworks + "CoreGraphics.framework/CoreGraphics")
        self._appkit = _library(frameworks + "AppKit.framework/AppKit")
        objc = _library("/usr/lib/libobjc.A.dylib")
        self.get_class = _bind(objc, "objc_getClass", _PTR, c.c_char_p)
        self.selector = _bind(objc, "sel_registerName", _PTR, c.c_char_p)
        send = c.cast(objc.objc_msgSend, _PTR).value
        self.send_object = c.CFUNCTYPE(_PTR, _PTR, _PTR)(send)
        self.send_index = c.CFUNCTYPE(_PTR, _PTR, _PTR, c.c_ulong)(send)
        self.send_string = c.CFUNCTYPE(_PTR, _PTR, _PTR, c.c_char_p)(send)
        self.send_arg = c.CFUNCTYPE(_PTR, _PTR, _PTR, _PTR)(send)
        self.send_int = c.CFUNCTYPE(c.c_int, _PTR, _PTR)(send)
        self.send_long = c.CFUNCTYPE(c.c_long, _PTR, _PTR)(send)
        self.send_count = c.CFUNCTYPE(c.c_ulong, _PTR, _PTR)(send)
        self.send_bool = c.CFUNCTYPE(c.c_bool, _PTR, _PTR)(send)
        self.send_activate = c.CFUNCTYPE(c.c_bool, _PTR, _PTR, c.c_ulong)(send)
        self.send_double = c.CFUNCTYPE(c.c_double, _PTR, _PTR)(send)
        self.send_void = c.CFUNCTYPE(None, _PTR, _PTR)(send)
        self.trusted = _bind(ax, "AXIsProcessTrusted", c.c_ubyte)
        self.create_app = _bind(ax, "AXUIElementCreateApplication", _PTR, c.c_int)
        self.ax_type = _bind(ax, "AXUIElementGetTypeID", c.c_ulong)
        self.get_pid = _bind(ax, "AXUIElementGetPid", c.c_int, _PTR, c.POINTER(c.c_int))
        self.timeout = _bind(ax, "AXUIElementSetMessagingTimeout", c.c_int, _PTR, c.c_float)
        self.copy_value = _bind(ax, "AXUIElementCopyAttributeValue", c.c_int, _PTR, _PTR, c.POINTER(_PTR))
        self.count_values = _bind(ax, "AXUIElementGetAttributeValueCount", c.c_int, _PTR, _PTR, c.POINTER(_INDEX))
        self.copy_values = _bind(ax, "AXUIElementCopyAttributeValues", c.c_int,
                                 _PTR, _PTR, _INDEX, _INDEX, c.POINTER(_PTR))
        self.copy_actions = _bind(ax, "AXUIElementCopyActionNames", c.c_int, _PTR, c.POINTER(_PTR))
        self.perform = _bind(ax, "AXUIElementPerformAction", c.c_int, _PTR, _PTR)
        self.is_settable = _bind(ax, "AXUIElementIsAttributeSettable", c.c_int, _PTR, _PTR, c.POINTER(c.c_ubyte))
        self.set_value = _bind(ax, "AXUIElementSetAttributeValue", c.c_int, _PTR, _PTR, _PTR)
        self.element_at_position = _bind(ax, "AXUIElementCopyElementAtPosition", c.c_int,
                                         _PTR, c.c_float, c.c_float, c.POINTER(_PTR))
        self.ax_value_type = _bind(ax, "AXValueGetTypeID", c.c_ulong)
        self.ax_value_get = _bind(ax, "AXValueGetValue", c.c_bool, _PTR, c.c_uint32, _PTR)
        self.retain = _bind(cf, "CFRetain", _PTR, _PTR)
        self.release = _bind(cf, "CFRelease", None, _PTR)
        self.equal = _bind(cf, "CFEqual", c.c_ubyte, _PTR, _PTR)
        self.get_type = _bind(cf, "CFGetTypeID", c.c_ulong, _PTR)
        self.array_type = _bind(cf, "CFArrayGetTypeID", c.c_ulong)
        self.array_count = _bind(cf, "CFArrayGetCount", _INDEX, _PTR)
        self.array_value = _bind(cf, "CFArrayGetValueAtIndex", _PTR, _PTR, _INDEX)
        self.array_contains = _bind(cf, "CFArrayContainsValue", c.c_ubyte, _PTR, _CFRange, _PTR)
        self.dictionary_value = _bind(cf, "CFDictionaryGetValue", _PTR, _PTR, _PTR)
        self.string_type = _bind(cf, "CFStringGetTypeID", c.c_ulong)
        self.string_length = _bind(cf, "CFStringGetLength", _INDEX, _PTR)
        self.string_create = _bind(cf, "CFStringCreateWithCString", _PTR, _PTR, c.c_char_p, c.c_uint32)
        self.string_copy = _bind(cf, "CFStringGetCString", c.c_ubyte, _PTR, _PTR, _INDEX, c.c_uint32)
        self.bool_type = _bind(cf, "CFBooleanGetTypeID", c.c_ulong)
        self.bool_value = _bind(cf, "CFBooleanGetValue", c.c_ubyte, _PTR)
        self.session = _bind(cg, "CGSessionCopyCurrentDictionary", _PTR)

    @contextmanager
    def _owned(self, address):
        try:
            yield address
        finally:
            if address:
                self.release(address)

    def _constant(self, name: str):
        return self._owned(self.string_create(None, name.encode("ascii"), _UTF8))

    def _session_flag(self, session, name):
        with self._constant(name) as key:
            value = self.dictionary_value(session, key)
            return self._boolean(value) if value else None

    def _desktop_available(self) -> bool:
        with self._owned(self.session()) as session:
            if not session:
                return False
            # The lock flag is absent on ordinary unlocked sessions.
            return (
                self._session_flag(session, "kCGSSessionOnConsoleKey") is True
                and self._session_flag(session, "kCGSessionLoginDoneKey") is True
                and self._session_flag(session, "CGSSessionScreenIsLocked") is not True
            )

    def status(self) -> dict:
        trusted = bool(self.trusted())  # This API never prompts or changes permissions.
        status = "ready"
        if not trusted:
            status = "accessibility_permission_required"
        elif not self._desktop_available():
            status = "desktop_session_unavailable"
        return {"platform": "macos", "accessibility_trusted": trusted, "status": status}

    def _require_ready(self):
        if not self.trusted() or not self._desktop_available():
            raise ValueError("macOS Accessibility or the unlocked desktop session is unavailable.")

    def _application(self, bundle: str, *, active: bool = False, activate: Application | None = None) -> Application:
        pool = self.send_object(self.get_class(b"NSAutoreleasePool"), self.selector(b"new"))
        try:
            identifier = self.send_string(self.get_class(b"NSString"), self.selector(b"stringWithUTF8String:"),
                                          bundle.encode("ascii"))
            apps = self.send_arg(self.get_class(b"NSRunningApplication"),
                                 self.selector(b"runningApplicationsWithBundleIdentifier:"), identifier)
            if self.send_count(apps, self.selector(b"count")) != 1:
                raise ValueError("Exactly one running instance of the selected app is required.")
            app = self.send_index(apps, self.selector(b"objectAtIndex:"), 0)
            actual_bundle = self.send_object(app, self.selector(b"bundleIdentifier"))
            launch_date = self.send_object(app, self.selector(b"launchDate"))
            pid = self.send_int(app, self.selector(b"processIdentifier"))
            if (not actual_bundle or not identifier or not self.equal(actual_bundle, identifier)
                    or not launch_date or pid <= 0 or self.send_bool(app, self.selector(b"isTerminated"))
                    or self.send_long(app, self.selector(b"activationPolicy")) != 0):
                raise ValueError("The selected app is not a running, ordinary macOS application.")
            if active and not self.send_bool(app, self.selector(b"isActive")):
                raise ValueError("Bring the selected app and window to the front before pressing a control.")
            launched = self.send_double(launch_date, self.selector(b"timeIntervalSinceReferenceDate"))
            if not math.isfinite(launched):
                raise ValueError("The selected app's launch identity could not be verified.")
            identity = Application(bundle, pid, launched)
            if activate is not None:
                if identity != activate:
                    raise ValueError("The selected app changed before it could be activated.")
                if not self.send_bool(app, self.selector(b"isActive")):
                    # NSApplicationActivateIgnoringOtherApps. There is no
                    # synthetic input or fallback if macOS declines activation.
                    if not self.send_activate(app, self.selector(b"activateWithOptions:"), 1 << 1):
                        raise ValueError("macOS declined activation of the selected app.")
            return identity
        finally:
            self.send_void(pool, self.selector(b"drain"))

    def _boolean(self, value):
        if not value or self.get_type(value) != self.bool_type():
            raise ValueError("The macOS accessibility API returned an invalid Boolean.")
        return bool(self.bool_value(value))

    def _attribute(self, element, name):
        value = _PTR()
        with self._constant(name) as key:
            error = self.copy_value(element.address, key, c.byref(value))
        if error and error not in _MISSING:
            raise ValueError("macOS could not read a required accessibility attribute.")
        return self._owned(value.value)

    def _text(self, element, name) -> str:
        with self._attribute(element, name) as value:
            if value is None:
                return ""
            if self.get_type(value) != self.string_type():
                raise ValueError("macOS returned invalid accessibility text.")
            buffer = c.create_string_buffer(1025)
            if not self.string_copy(value, buffer, len(buffer), _UTF8):
                raise ValueError("macOS accessibility text could not be safely read.")
            text = buffer.value.decode("utf-8")
            if len(text.encode("utf-16-le")) // 2 != self.string_length(value):
                raise ValueError("macOS accessibility text could not be safely read.")
            return text

    def _flag(self, element, name) -> bool:
        with self._attribute(element, name) as value:
            return self._boolean(value) if value else False

    def _elements(self, element, name, limit):
        count, values = _INDEX(), _PTR()
        with self._constant(name) as key:
            error = self.count_values(element.address, key, c.byref(count))
            if error in _MISSING or not error and count.value == 0:
                return ()
            if error or not 0 < count.value <= limit:
                raise ValueError("macOS accessibility returned an unavailable or oversized element list.")
            error = self.copy_values(element.address, key, 0, count.value, c.byref(values))
        with self._owned(values.value) as array:
            if (error or not array or self.get_type(array) != self.array_type()
                    or self.array_count(array) != count.value):
                raise ValueError("The macOS accessibility element list changed while it was being read.")
            elements = []
            for index in range(count.value):
                child = self.array_value(array, index)
                if not child or self.get_type(child) != self.ax_type():
                    raise ValueError("macOS returned an invalid accessibility element.")
                elements.append(_Reference(self, self.retain(child)))
            return tuple(elements)

    def _check_pid(self, element, app):
        pid = c.c_int()
        if self.get_pid(element.address, c.byref(pid)) or pid.value != app.pid:
            raise ValueError("A macOS accessibility element escaped the selected app.")

    def _windows(self, app) -> tuple[tuple[Window, ...], bool]:
        self._require_ready()
        if self._application(app.bundle) != app:
            raise ValueError("The selected app changed before its windows could be read.")
        reference = self.create_app(app.pid)
        if not reference:
            raise ValueError("The selected app's accessibility interface is unavailable.")
        root = _Reference(self, reference)
        if self.timeout(reference, 0.3):
            raise ValueError("macOS could not set a bounded accessibility response time.")
        windows = []
        modal = False
        for element in self._elements(root, "AXWindows", _WINDOW_LIMIT):
            self._check_pid(element, app)
            role = self._text(element, "AXRole")
            subrole = self._text(element, "AXSubrole")
            if role in _BLOCKED_ROLES or subrole in _BLOCKED_SUBROLES or self._flag(element, "AXModal"):
                modal = True
                continue
            if role != "AXWindow" or subrole != "AXStandardWindow" or self._flag(element, "AXMinimized"):
                continue
            label = self._text(element, "AXTitle")
            if SENSITIVE.search(label):
                modal = True
                continue
            windows.append(Window(element, visible_label(label)))
        if self._application(app.bundle) != app:
            raise ValueError("The selected app changed while its windows were being read.")
        return tuple(windows), modal

    def windows(self, bundle: str) -> tuple[Application, tuple[Window, ...]]:
        self._require_ready()
        app = self._application(bundle)
        windows, _ = self._windows(app)
        return app, windows

    def _supports_press(self, element):
        actions = _PTR()
        error = self.copy_actions(element.address, c.byref(actions))
        with self._owned(actions.value) as array, self._constant("AXPress") as action:
            return bool(not error and array and self.get_type(array) == self.array_type()
                        and self.array_contains(array, _CFRange(0, self.array_count(array)), action))

    def _supports_text(self, element):
        settable = c.c_ubyte()
        with self._constant("AXValue") as key:
            return not self.is_settable(element.address, key, c.byref(settable)) and bool(settable.value)

    def controls(self, app: Application, window: Window) -> Observation:
        return self._inspect(app, window)

    def _inspect(self, app: Application, window: Window, *, visual: bool = False) -> Observation:
        stop = time.monotonic() + _TIME_LIMIT
        windows, modal = self._windows(app)
        if modal or window not in windows:
            raise ValueError("The observed window is no longer available, or the app has a restricted dialog.")
        queue = deque([(window.reference, 0)])
        controls = []
        editable = []
        native_tree = not RESTRICTED_VISUAL_APP.search(app.bundle)
        remaining = _NODE_LIMIT
        while queue:
            if not remaining or time.monotonic() >= stop:
                return Observation(tuple(controls), False)
            element, depth = queue.popleft()
            remaining -= 1
            self._check_pid(element, app)
            role = self._text(element, "AXRole")
            subrole = self._text(element, "AXSubrole")
            if role in _BLOCKED_ROLES or subrole in {"AXSecureTextField", "AXDialog", "AXSystemDialog"}:
                return Observation((), False)
            if subrole in _BLOCKED_SUBROLES:
                continue
            if role not in _TRAVERSE | PRESS_ROLES | EDIT_ROLES | _NATIVE_LEAVES:
                native_tree = False
                if visual:
                    return Observation((), False)
                continue
            title = self._text(element, "AXTitle")
            description = self._text(element, "AXDescription")
            if SENSITIVE.search(f"{title} {description}"):
                return Observation((), False)
            label = visible_label(title or description)
            if role in PRESS_ROLES:
                if label:
                    controls.append(Control(element, role, label,
                                            self._flag(element, "AXEnabled") and self._supports_press(element)))
            if role in EDIT_ROLES:
                if visual:
                    return Observation((), False)
                if native_tree:
                    placeholder = self._text(element, "AXPlaceholderValue")
                    identifier = self._text(element, "AXIdentifier")
                    help_text = self._text(element, "AXHelp")
                    metadata = f"{title} {description} {placeholder} {identifier} {help_text}"
                    if SENSITIVE.search(metadata):
                        return Observation((), False)
                    label = visible_label(title or description or placeholder)
                    if (label and subrole in {"", "AXStandardTextField", "AXStandardTextArea"}
                            and not RESTRICTED_FIELD.search(metadata) and not RESTRICTED_ACTION.search(metadata)
                            and self._flag(element, "AXEnabled") and self._supports_text(element)):
                        editable.append(Control(element, role, label, False, True))
            if visual and role == "AXStaticText" and SENSITIVE.search(self._text(element, "AXValue")):
                return Observation((), False)
            if visual and role not in _TRAVERSE | PRESS_ROLES | {"AXStaticText", "AXScrollBar", "AXSeparator"}:
                return Observation((), False)
            children = self._elements(element, "AXChildren", _NODE_LIMIT)
            if children and (depth >= _DEPTH_LIMIT or len(queue) + len(children) > remaining):
                return Observation(tuple(controls), False)
            queue.extend((child, depth + 1) for child in children)
        if native_tree:
            controls.extend(editable)
        return Observation(tuple(controls), time.monotonic() < stop and (native_tree or not visual))

    def _verify_front(self, app: Application, window: Window) -> None:
        self._require_ready()
        if self._application(app.bundle, active=True) != app:
            raise ValueError("The selected app changed before its focused window could be verified.")
        root = self.create_app(app.pid)
        if not root:
            raise ValueError("The selected app's accessibility interface is unavailable.")
        with self._attribute(_Reference(self, root), "AXFocusedWindow") as focused:
            if not focused or not self.equal(focused, window.reference.address):
                raise ValueError("Bring the selected window to the front before pressing a control.")

    def focus(self, app: Application, window: Window) -> None:
        windows, modal = self._windows(app)
        if modal or window not in windows:
            raise ValueError("The selected window changed or has a restricted dialog.")
        self._application(app.bundle, activate=app)
        self._check_pid(window.reference, app)
        with self._constant("AXRaise") as action:
            if self.perform(window.reference.address, action):
                raise ValueError("macOS did not confirm raising the selected window.")
        deadline = time.monotonic() + 0.75
        while True:
            try:
                self._verify_front(app, window)
                return
            except ValueError:
                if time.monotonic() >= deadline:
                    raise ValueError("The selected window did not become focused.") from None
                time.sleep(0.05)

    def press(self, app: Application, window: Window, control: Control) -> None:
        observed = self.controls(app, window)
        matches = [item for item in observed.controls if item.label.casefold() == control.label.casefold()]
        if (not observed.complete or len(matches) != 1 or matches[0] != control or not control.pressable
                or control.role not in PRESS_ROLES or SENSITIVE.search(control.label)
                or RESTRICTED_ACTION.search(control.label)):
            raise ValueError("The observed desktop control changed before it could be pressed.")
        self._verify_front(app, window)
        self._press(control)

    def _press(self, control):
        with self._constant("AXPress") as action:
            if self.perform(control.reference.address, action):
                raise ValueError("macOS did not confirm the press. The action may have occurred; observe again.")

    def _check_window(self, element, window: Window) -> None:
        with self._attribute(element, "AXWindow") as owner:
            if not owner or self.get_type(owner) != self.ax_type() or not self.equal(owner, window.reference.address):
                raise ValueError("The native control is outside the selected window.")

    def type_text(self, app: Application, window: Window, control: Control, text: str, fresh) -> None:
        from .desktop_capture import WindowVisibility

        if (RESTRICTED_VISUAL_APP.search(app.bundle) or not control.editable or control.role not in EDIT_ROLES
                or not visible_label(control.label) or SENSITIVE.search(control.label)
                or RESTRICTED_FIELD.search(control.label) or RESTRICTED_ACTION.search(control.label)):
            raise ValueError("This app or control is outside the native text-entry scope.")
        validate_text(text, control.role)
        observed = self.controls(app, window)
        matches = [item for item in observed.controls if item.label.casefold() == control.label.casefold()]
        if not observed.complete or matches != [control]:
            raise ValueError("The observed native text control changed before text could be entered.")
        element = matches[0].reference
        self._check_pid(element, app)
        self._check_window(element, window)
        self._verify_front(app, window)
        WindowVisibility(self).visible_window(app.pid, self._frame(window.reference))
        with self._constant("AXValue") as key, self._owned(self.string_create(None, text.encode("utf-8"), _UTF8)) as value:
            if not value or not self._supports_text(element) or not fresh():
                raise ValueError("The native text target expired or is no longer writable.")
            if self.set_value(element.address, key, value):
                raise ValueError("macOS did not confirm text entry. The value may have changed; observe again.")

    def _frame(self, element):
        point = _Point()
        size = _Size()
        for name, kind, result in (("AXPosition", 1, point), ("AXSize", 2, size)):
            with self._attribute(element, name) as value:
                if not value or self.get_type(value) != self.ax_value_type() or not self.ax_value_get(
                        value, kind, c.byref(result)):
                    raise ValueError("The native accessibility bounds could not be verified.")
        bounds = point.x, point.y, size.width, size.height
        if not all(math.isfinite(value) for value in bounds) or min(bounds[2:]) <= 0:
            raise ValueError("macOS returned invalid native accessibility bounds.")
        return bounds

    def _capture_api(self):
        from .desktop_capture import WindowCapture

        try:
            return WindowCapture(self)
        except (AttributeError, OSError) as exc:
            raise ValueError("Window screenshots require the macOS 14+ ScreenCaptureKit APIs.") from exc

    def _visual_scope(self, app, window, capture) -> ScreenshotScope:
        if RESTRICTED_VISUAL_APP.search(app.bundle):
            raise ValueError("This app is outside the screenshot scope.")
        self._verify_front(app, window)
        bounds = self._frame(window.reference)
        window_id = capture.visible_window(app.pid, bounds)
        observed = self._inspect(app, window, visual=True)
        if not observed.complete:
            raise ValueError("The window is not a verifiable native surface for screenshots.")
        controls = []
        for control in observed.controls:
            if (control.pressable and not RESTRICTED_ACTION.search(control.label)
                    and sum(other.label.casefold() == control.label.casefold() for other in observed.controls) == 1):
                self._check_window(control.reference, window)
                controls.append((control, self._frame(control.reference)))
        width, height = capture.bitmap_size(bounds)
        self._verify_front(app, window)
        if self._frame(window.reference) != bounds or capture.visible_window(app.pid, bounds) != window_id:
            raise ValueError("The selected window moved, became obscured, or changed during observation.")
        return ScreenshotScope(window_id, bounds, width, height, tuple(controls))

    def screenshot(self, app: Application, window: Window) -> Screenshot:
        capture = self._capture_api()
        scope = self._visual_scope(app, window, capture)
        png = capture.png(app.pid, scope)
        if self._visual_scope(app, window, capture) != scope:
            raise ValueError("The selected window or its native controls changed during capture.")
        return Screenshot(scope, png)

    def hit_test(self, app: Application, window: Window, scope: ScreenshotScope, x: int, y: int) -> Control:
        capture = self._capture_api()
        current = self._visual_scope(app, window, capture)
        if (current.window_id, current.bounds, current.width, current.height) != (
                scope.window_id, scope.bounds, scope.width, scope.height):
            raise ValueError("The selected window moved or changed since the screenshot.")
        if not (0 <= x < scope.width and 0 <= y < scope.height):
            raise ValueError("The selected pixel is outside the screenshot.")
        left, top, width, height = scope.bounds
        point_x = left + (x + 0.5) * width / scope.width
        point_y = top + (y + 0.5) * height / scope.height
        hit = _PTR()
        with self._owned(self.create_app(app.pid)) as root:
            if not root or self.timeout(root, 0.3):
                raise ValueError("The selected app's accessibility hit-testing is unavailable.")
            error = self.element_at_position(root, point_x, point_y, c.byref(hit))
        with self._owned(hit.value) as address:
            if error or not address or self.get_type(address) != self.ax_type():
                raise ValueError("No native control matched the screenshot pixel.")
            for control, bounds in current.controls:
                bx, by, bw, bh = bounds
                if (bx <= point_x < bx + bw and by <= point_y < by + bh and (control, bounds) in scope.controls
                        and self.equal(address, control.reference.address)):
                    self._check_pid(control.reference, app)
                    self._check_window(control.reference, window)
                    self._verify_front(app, window)
                    if self._frame(window.reference) == scope.bounds and capture.visible_window(
                            app.pid, scope.bounds) == scope.window_id:
                        return control
        raise ValueError("The screenshot pixel no longer maps to a safe observed native control.")

    def click(self, app: Application, window: Window, target: ScreenshotTarget, fresh) -> None:
        control = self.hit_test(app, window, target.scope, target.x, target.y)
        if control != target.control or not fresh():
            raise ValueError("The approved screenshot target changed or expired.")
        self._press(control)


class _CFRange(c.Structure):
    _fields_ = [("location", _INDEX), ("length", _INDEX)]


class _Point(c.Structure):
    _fields_ = [("x", c.c_double), ("y", c.c_double)]


class _Size(c.Structure):
    _fields_ = [("width", c.c_double), ("height", c.c_double)]


class _Rect(c.Structure):
    _fields_ = [("origin", _Point), ("size", _Size)]

    @property
    def bounds(self):
        return self.origin.x, self.origin.y, self.size.width, self.size.height
