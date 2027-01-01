import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from quark.desktop_gnome_capture import Surface, capture
from quark.desktop_x11_capture import png_rgb


class GnomeCaptureTests(unittest.TestCase):
    def test_capture_is_bound_to_verified_shell_owner_window_and_geometry(self):
        surface = Surface(":1.57", 2**32 + 20, 2, 1)
        bitmap = png_rgb(2, 1, bytes(8))
        bus = Mock()
        bus.call_sync.return_value = SimpleNamespace(unpack=lambda: (surface.identifier, list(bitmap)))
        session = SimpleNamespace(
            gio=SimpleNamespace(DBusCallFlags=SimpleNamespace(NO_AUTO_START=1)),
            glib=SimpleNamespace(Variant=lambda _, value: value, VariantType=SimpleNamespace(new=str), Error=OSError),
        )
        application = SimpleNamespace(pid=42)
        self.assertEqual(capture(session, bus, application, "Example window", surface), bitmap)
        self.assertEqual(bus.call_sync.call_args.args[:5], (
            ":1.57", "/io/quark/WindowCapture", "io.quark.WindowCapture", "Capture",
            (surface.identifier, 42, "Example window", 2, 1),
        ))
        bus.call_sync.return_value = SimpleNamespace(unpack=lambda: (surface.identifier + 1, bitmap))
        with self.assertRaisesRegex(ValueError, "unverified window"):
            capture(session, bus, application, "Example window", surface)
        bus.call_sync.return_value = SimpleNamespace(unpack=lambda: (surface.identifier, png_rgb(1, 2, bytes(8))))
        with self.assertRaisesRegex(ValueError, "verified window geometry"):
            capture(session, bus, application, "Example window", surface)
