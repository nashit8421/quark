import os
import unittest
from pathlib import Path
from unittest.mock import patch

from quark.__main__ import require_local_desktop_terminal
from quark.capabilities import Capabilities, editor_command


class EditorLaunchTests(unittest.TestCase):
    def test_linux_uses_installed_entry_and_treats_workspace_as_a_uri(self):
        workspace = Path("/example/Project with spaces")
        entry = Path("/usr/share/applications/code.desktop")
        with (
            patch("quark.capabilities.sys.platform", "linux"),
            patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-test"}, clear=True),
            patch("quark.capabilities.shutil.which", return_value="/usr/bin/gio"),
            patch.object(Path, "is_file", lambda path: path == entry),
            patch.object(Path, "resolve", lambda path: path),
        ):
            self.assertEqual(editor_command("code.desktop", workspace), (
                ["/usr/bin/gio", "launch", str(entry), "file:///example/Project%20with%20spaces"], "GIO",
            ))
            with self.assertRaisesRegex(ValueError, "desktop entry filename"):
                editor_command("../untrusted.desktop", workspace)

    @patch("quark.capabilities.subprocess.run")
    @patch("quark.capabilities.editor_command", return_value=(["/usr/bin/gio", "launch", "fixture"], "GIO"))
    def test_editor_never_launches_after_denial_or_from_remote_session(self, command, spawn):
        capabilities = Capabilities(None, "code.desktop", None)
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "not authorized"):
                capabilities.execute(Path("/work"), "open_workspace", {}, lambda *_: False)
        with patch.dict(os.environ, {"SSH_CONNECTION": "fixture"}):
            with self.assertRaisesRegex(ValueError, "local Quark session"):
                capabilities.execute(Path("/work"), "open_workspace", {}, lambda *_: True)
        self.assertEqual(command.call_count, 1)
        spawn.assert_not_called()

    @patch("sys.stdin.isatty", return_value=True)
    @patch("sys.stdout.isatty", return_value=True)
    def test_native_desktop_requires_a_directly_attached_session(self, stdout, stdin):
        with patch.dict(os.environ, {}, clear=True):
            require_local_desktop_terminal()
        for scope in ("SSH_TTY", "TMUX"):
            with self.subTest(scope=scope), patch.dict(os.environ, {scope: "fixture"}, clear=True):
                with self.assertRaisesRegex(ValueError, "directly attached local terminal"):
                    require_local_desktop_terminal()
