import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from quark.desktop_grim_capture import capture, identify, _sway_window
from quark.desktop_x11_capture import png_rgb


class GrimCaptureTests(unittest.TestCase):
    def test_sway_matches_only_a_visible_focused_native_window_with_exact_pid(self):
        window = {"name": "Editor", "shell": "xdg_shell", "visible": True, "focused": True, "pid": 83,
                  "window_rect": {"width": 80, "height": 60}, "foreign_toplevel_identifier": "1234abcd"}
        self.assertEqual(_sway_window({"nodes": [window]}, 83, "Editor", 80, 60), "1234abcd")
        self.assertIsNone(_sway_window({"nodes": [window, window]}, 83, "Editor", 80, 60))
        self.assertIsNone(_sway_window(window, 84, "Editor", 80, 60))
        self.assertIsNone(_sway_window({**window, "shell": "xwayland"}, 83, "Editor", 80, 60))

    def test_hyprland_identifies_unlocked_native_surface_and_captures_only_its_id(self):
        pid = 93
        bound_window = {"pid": pid, "title": "Editor", "size": [2, 1], "stableId": "deafbeef",
                        "mapped": True, "hidden": False, "xwayland": False}
        bitmap = png_rgb(2, 1, bytes(8))
        connection = MagicMock()
        connection.__enter__.return_value.fileno.return_value = 17
        with (patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/fixture", "WAYLAND_DISPLAY": "wayland-0"}),
              patch("quark.desktop_grim_capture.compositor", return_value="hyprland"),
              patch("quark.desktop_grim_capture._ipc_location", return_value=(80, Path("/fixture"))),
              patch("quark.desktop_grim_capture._query", side_effect=[{"locked": 0}, {"locked": False}, bound_window]),
              patch("quark.desktop_grim_capture._protocol_socket", return_value=connection),
              patch("quark.desktop_grim_capture._peer", return_value=(80, os.getuid())),
              patch.object(Path, "is_file", return_value=True),
              patch.object(Path, "stat", return_value=SimpleNamespace(st_uid=0)),
              patch("quark.desktop_grim_capture.subprocess.run", return_value=SimpleNamespace(stdout=bitmap)) as run):
            with self.assertRaisesRegex(ValueError, "unlocked"):
                identify(SimpleNamespace(pid=pid), "Editor", (0, 0, 2, 1))
            surface = identify(SimpleNamespace(pid=pid), "Editor", (0, 0, 2, 1))
            self.assertEqual(capture(surface), bitmap)
            self.assertEqual(run.call_args.args[0], ["/usr/bin/grim", "-T", "deafbeef", "-s", "1", "-t", "png", "-"])
            self.assertEqual(run.call_args.kwargs["pass_fds"], (17,))
            run.return_value.stdout = png_rgb(1, 2, bytes(8))
            with self.assertRaisesRegex(ValueError, "window geometry"):
                capture(surface)

    def test_niri_uses_decimal_foreign_toplevel_id_of_the_matching_focused_window(self):
        app = SimpleNamespace(pid=192)
        window = {"id": 5, "pid": 192, "title": "Editor", "is_focused": True,
                  "layout": {"window_size": [80, 60]}}
        with (patch("quark.desktop_grim_capture.compositor", return_value="niri"),
              patch("quark.desktop_grim_capture._ipc_location", return_value=(80, Path("/fixture"))),
              patch("quark.desktop_grim_capture._query", return_value=window)):
            self.assertEqual(identify(app, "Editor", (0, 0, 80, 60)).identifier, "5")
            window["is_focused"] = False
            with self.assertRaisesRegex(ValueError, "verified foreign-toplevel"):
                identify(app, "Editor", (0, 0, 80, 60))
