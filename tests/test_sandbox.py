import os
import shlex
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from quark.sandbox import macos_sandbox_available, run_macos_bash


@unittest.skipUnless(macos_sandbox_available(), "The macOS sandbox launcher is unavailable.")
class MacOSSandbox(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = base / "workspace"
        self.root.mkdir()
        self.source = self.root / "source"
        self.source.write_text("original\n")
        self.outside = base / "outside canary"
        self.outside.write_text("external\n")
        self.outside_path = shlex.quote(str(self.outside))
        self.staging_parent = base / "staging"
        self.staging_parent.mkdir()
        self.enterContext(patch.object(tempfile, "tempdir", str(self.staging_parent)))

    def test_workspace_is_filtered_and_copy_has_no_writeback(self):
        (self.root / ".env").write_text("private value")
        (self.root / ".docker").mkdir()
        (self.root / ".docker" / "config.json").write_text("private config")
        (self.root / "symlink").symlink_to(self.outside)
        os.link(self.outside, self.root / "hardlink")
        with patch.dict(os.environ, QUARK_SANDBOX_TEST_SECRET="private environment"):
            result = run_macos_bash(
                self.root,
                'test ! -e .env && test ! -e .docker && test ! -e symlink && test ! -e hardlink && '
                'test -z "${QUARK_SANDBOX_TEST_SECRET+x}" && printf "staged\\n" > source && exec /bin/cat source',
            )
        self.assertEqual(result, {"exit_code": 0, "output": "staged\n"})
        self.assertEqual(self.source.read_text(), "original\n")
        self.assertEqual(list(self.staging_parent.iterdir()), [])

    def test_external_file_cannot_be_read_or_written(self):
        read_result = run_macos_bash(self.root, f"exec /bin/cat {self.outside_path}")
        write_result = run_macos_bash(self.root, f"printf replacement > {self.outside_path}")
        for result in (read_result, write_result):
            self.assertNotEqual(result["exit_code"], 0)
            self.assertIn("Operation not permitted", result["output"])
            self.assertNotIn("external\n", result["output"])
        self.assertEqual(self.outside.read_text(), "external\n")

    def test_loopback_socket_and_child_process_are_denied(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            result = run_macos_bash(self.root, f": >/dev/tcp/127.0.0.1/{port}")
            self.assertNotEqual(result["exit_code"], 0)
            self.assertIn("connect: Operation not permitted", result["output"])
            listener.settimeout(0.05)
            with self.assertRaises(TimeoutError):
                listener.accept()
        result = run_macos_bash(self.root, "(printf 'a child ran')")
        self.assertNotEqual(result["exit_code"], 0)
        self.assertIn("fork: Operation not permitted", result["output"])

    def test_time_and_output_limits_clean_up_the_copy(self):
        with self.assertRaisesRegex(ValueError, "output limit"):
            run_macos_bash(self.root, 'printf "%20000s" x')
        with patch("quark.sandbox.COMMAND_TIMEOUT", 0.5):
            with self.assertRaisesRegex(ValueError, "time limit"):
                run_macos_bash(self.root, "while :; do :; done")
        self.assertEqual(list(self.staging_parent.iterdir()), [])

    def test_unenforced_launch_does_not_run_the_command(self):
        with patch("quark.sandbox.MACOS_PROFILE", "(version 1) (allow default)"):
            with self.assertRaisesRegex(ValueError, "could not verify workspace isolation"):
                run_macos_bash(self.root, f"printf replacement > {self.outside_path}")
        self.assertEqual(self.outside.read_text(), "external\n")
