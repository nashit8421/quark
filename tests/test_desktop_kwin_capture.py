import struct
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID

from quark.desktop_kwin_capture import Surface, _WindowQuery, _string, _word, capture


IDENTIFIER = UUID("a9df18aa-5cf0-4d9e-a3e9-77825fba407e")


class KWinCaptureTests(unittest.TestCase):
    def test_window_identity_uses_compositor_pid_state_and_client_size(self):
        query = _WindowQuery(None)
        query.send = Mock()

        def lookup(pid, state=1):
            def registry(handle):
                handle(2, 0, _word(41) + _string("org_kde_plasma_window_management") + _word(22))

            def windows(handle):
                handle(3, 4, _word(17) + _string("{" + str(IDENTIFIER) + "}"))

            def properties(handle):
                object_id = query.next_object - 1
                handle(object_id, 0, _string("Example editor"))
                handle(object_id, 2, _word(state))
                handle(object_id, 10, _word(pid))
                handle(object_id, 17, struct.pack("=iiII", 20, 30, 80, 60))
                handle(object_id, 6, b"")

            phases = iter((registry, windows, properties))
            query.roundtrip = Mock(side_effect=lambda handler: next(phases)(handler))
            return query.find(113, "Example editor", 80, 60)

        self.assertEqual(lookup(113), IDENTIFIER)
        for args in ((114,), (113, 1 | 0x200000)):
            with self.assertRaisesRegex(ValueError, "matching foreground window"):
                lookup(*args)

    def test_capture_uses_exact_uuid_and_checks_returned_identity_before_reading_pixels(self):
        surface = Surface(IDENTIFIER, 67, 2, 1)
        metadata = {"windowId": "{" + str(IDENTIFIER) + "}", "width": 2, "height": 1, "stride": 8,
                    "format": 4, "type": "raw", "scale": 1.0}
        bus = Mock()
        bus.call_with_unix_fd_list_sync.return_value = (SimpleNamespace(unpack=lambda: (metadata,)), None)
        session = SimpleNamespace(
            call=Mock(side_effect=lambda *args: (":1.7",) if args[3] == "GetNameOwner" else (67,)),
            gio=SimpleNamespace(UnixFDList=SimpleNamespace(new=lambda: SimpleNamespace(append=lambda fd: 0)),
                                DBusCallFlags=SimpleNamespace(NO_AUTO_START=1)),
            glib=SimpleNamespace(Variant=lambda _, value: value, VariantType=SimpleNamespace(new=str), Error=OSError),
        )
        with patch("quark.desktop_kwin_capture._read_pixels", return_value=bytes(8)) as pixels:
            self.assertTrue(capture(session, bus, surface).startswith(b"\x89PNG"))
            self.assertEqual(bus.call_with_unix_fd_list_sync.call_args.args[:4],
                             (":1.7", "/org/kde/KWin/ScreenShot2", "org.kde.KWin.ScreenShot2", "CaptureWindow"))
            self.assertEqual(bus.call_with_unix_fd_list_sync.call_args.args[4][0], metadata["windowId"])
            metadata["windowId"] = "{00000000-0000-0000-0000-000000000000}"
            with self.assertRaisesRegex(ValueError, "selected window"):
                capture(session, bus, surface)
            pixels.assert_called_once()
