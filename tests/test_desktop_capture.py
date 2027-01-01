import ctypes as c
import platform
import sys
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from quark.desktop import Application, Control, Observation, ScreenshotScope, ScreenshotTarget, Window
from quark.desktop_capture import WindowCapture, _visible_id
from quark.desktop_macos import MacDesktop, _Rect


APP = Application("org.example.NativeApp", 70, 10)
WINDOW = Window(SimpleNamespace(address=1), "Document")
FIELD = Control(SimpleNamespace(address=2), "AXTextField", "Title", False, True)
BUTTON = Control(SimpleNamespace(address=3), "AXButton", "Preview", True)
BOUNDS = (400, 100, 400, 200)
SCOPE = ScreenshotScope(9, BOUNDS, 200, 100, ((BUTTON, (435, 130, 40, 30)),))


class WindowVisibilityTests(unittest.TestCase):
    def test_window_must_be_unique_opaque_shareable_and_unoccluded(self):
        window = (9, APP.pid, 0, BOUNDS, 1, 1)
        above_outside = (8, 42, 0, (0, 0, 400, 200), 1, 1)
        above_overlap = (7, 42, 12, (399, 0, 2, 200), 1, 1)
        self.assertEqual(_visible_id([above_outside, window, above_overlap], APP.pid, BOUNDS), 9)
        rejected = (
            [above_overlap, window],
            [(7, 42, 0, BOUNDS, 1, 1)],
            [window, (12, APP.pid, 0, BOUNDS, 1, 1)],
            [(9, APP.pid, 0, BOUNDS, 0.5, 1)],
            [(9, APP.pid, 0, BOUNDS, 1, 0)],
        )
        for rows in rejected:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                _visible_id(rows, APP.pid, BOUNDS)

    def test_capture_requires_preexisting_screen_recording_access(self):
        capture = WindowCapture.__new__(WindowCapture)
        capture.preflight = Mock(return_value=False)
        capture.active_displays = Mock()
        with self.assertRaisesRegex(ValueError, "Existing macOS Screen Recording permission"):
            capture.visible_window(APP.pid, BOUNDS)
        capture.active_displays.assert_not_called()

    @unittest.skipUnless(sys.platform == "darwin" and int(platform.mac_ver()[0].split(".")[0]) >= 14,
                         "ScreenCaptureKit screenshot symbols require macOS 14+")
    def test_actual_native_symbols_struct_return_and_block_copy_without_desktop_access(self):
        ax = MacDesktop()
        capture = WindowCapture(ax)
        copy = capture._blocks._Block_copy
        copy.argtypes, copy.restype = (c.c_void_p,), c.c_void_p
        release = capture._blocks._Block_release
        release.argtypes, release.restype = (c.c_void_p,), None
        from quark.desktop_capture import _complete

        with ax._constant("fixture") as string:
            def respond(block):
                copied = copy(block)
                try:
                    _complete(c.cast(copied, _complete.argtypes[0]), string, None)
                finally:
                    release(copied)

            with capture._async_result(respond) as actual:
                self.assertEqual(actual, string)
        rect = capture.get_rect(None, ax.selector(b"frame"))
        self.assertIsInstance(rect, _Rect)


class NativeActionTests(unittest.TestCase):
    def setUp(self):
        self.backend = MacDesktop.__new__(MacDesktop)
        self.backend._verify_front = Mock()
        self.backend._check_pid = Mock()
        self.backend._check_window = Mock()
        self.backend._frame = Mock(return_value=BOUNDS)

    def test_text_uses_axvalue_and_rechecks_editability_and_freshness(self):
        backend = self.backend
        backend.controls = Mock(return_value=Observation((FIELD,), True))
        backend._supports_text = Mock(return_value=True)
        backend._constant = nullcontext
        backend._owned = nullcontext
        backend.string_create = Mock(return_value=4)
        backend.set_value = Mock(return_value=0)
        with patch("quark.desktop_capture.WindowVisibility") as visibility:
            backend.type_text(APP, WINDOW, FIELD, "New title", lambda: True)
            visibility.return_value.visible_window.assert_called_once_with(APP.pid, BOUNDS)
            backend.set_value.assert_called_once_with(FIELD.reference.address, "AXValue", 4)
            backend.set_value.reset_mock()
            with self.assertRaisesRegex(ValueError, "expired"):
                backend.type_text(APP, WINDOW, FIELD, "New title", lambda: False)
            backend._supports_text.return_value = False
            with self.assertRaisesRegex(ValueError, "writable"):
                backend.type_text(APP, WINDOW, FIELD, "New title", lambda: True)
            backend.controls.return_value = Observation((
                Control(SimpleNamespace(address=99), FIELD.role, FIELD.label, False, True),
            ), True)
            with self.assertRaisesRegex(ValueError, "changed"):
                backend.type_text(APP, WINDOW, FIELD, "New title", lambda: True)
            backend.set_value.assert_not_called()

    def test_text_observation_does_not_read_axvalue_and_screenshot_denies_text_fields(self):
        backend = self.backend
        backend._windows = Mock(return_value=((WINDOW,), False))
        backend._elements = Mock(side_effect=lambda ref, *_: (FIELD.reference,) if ref is WINDOW.reference else ())
        backend._flag = Mock(return_value=True)
        backend._supports_text = Mock(return_value=True)

        def text(ref, name):
            self.assertNotEqual(name, "AXValue")
            if name == "AXRole":
                return "AXWindow" if ref is WINDOW.reference else FIELD.role
            if name == "AXTitle":
                return WINDOW.label if ref is WINDOW.reference else FIELD.label
            return ""

        backend._text = Mock(side_effect=text)
        self.assertEqual(backend.controls(APP, WINDOW), Observation((FIELD,), True))
        self.assertEqual(backend._inspect(APP, WINDOW, visual=True), Observation((), False))

    def test_ax_hit_test_uses_app_root_and_exact_screenshot_geometry(self):
        backend = self.backend
        backend._visual_scope = Mock(return_value=SCOPE)
        backend._capture_api = Mock()
        backend._capture_api.return_value.visible_window.return_value = SCOPE.window_id
        backend._owned = nullcontext
        backend.create_app = Mock(return_value=5)
        backend.timeout = Mock(return_value=0)
        backend.get_type = Mock(return_value=11)
        backend.ax_type = Mock(return_value=11)
        backend.equal = lambda first, second: first == second

        def hit(root, x, y, output):
            self.assertEqual((root, x, y), (5, 441, 141))
            c.cast(output, c.POINTER(c.c_void_p))[0] = BUTTON.reference.address
            return 0

        backend.element_at_position = Mock(side_effect=hit)
        self.assertEqual(backend.hit_test(APP, WINDOW, SCOPE, 20, 20), BUTTON)
        backend.create_app.assert_called_once_with(APP.pid)
        backend._check_window.assert_called_once_with(BUTTON.reference, WINDOW)
        backend._visual_scope.return_value = ScreenshotScope(9, BOUNDS, 200, 100, ((BUTTON, (434, 130, 40, 30)),))
        with self.assertRaisesRegex(ValueError, "safe observed native control"):
            backend.hit_test(APP, WINDOW, SCOPE, 20, 20)

    def test_click_repeats_hit_test_and_does_not_press_a_replacement(self):
        backend = self.backend
        target = ScreenshotTarget(SCOPE, BUTTON, 20, 20, "observation")
        backend.hit_test = Mock(return_value=FIELD)
        backend._press = Mock()
        with self.assertRaisesRegex(ValueError, "changed"):
            backend.click(APP, WINDOW, target, lambda: True)
        backend.hit_test.assert_called_once_with(APP, WINDOW, SCOPE, 20, 20)
        backend._press.assert_not_called()
        backend.hit_test.return_value = BUTTON
        backend.click(APP, WINDOW, target, lambda: True)
        backend._press.assert_called_once_with(BUTTON)
