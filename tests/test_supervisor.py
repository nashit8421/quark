import contextlib
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from quark.models import runtime_command


@unittest.skipUnless(shutil.which("tmux"), "local supervisor requires tmux")
class SupervisorTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="quark-")
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.state = self.home / "s"
        self.command = [sys.executable, "-m", "quark", "supervisor", "--state-dir", str(self.state)]
        self.addCleanup(self.stop_test_tmux)

    def stop_test_tmux(self):
        subprocess.run(["tmux", "-S", str(self.state / "terminals.sock"), "kill-server"],
                       capture_output=True, timeout=5, check=False)

    @contextlib.contextmanager
    def daemon(self):
        environment = dict(os.environ, HOME=str(self.home), SHELL="/bin/sh")
        with subprocess.Popen(
            [*self.command, "serve"], env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as server:
            try:
                self.assertTrue(select.select([server.stdout], [], [], 5)[0], "supervisor did not launch")
                self.assertIn(b"listening", server.stdout.readline())
                yield
            finally:
                if server.poll() is None:
                    server.send_signal(signal.SIGINT)
                    try:
                        server.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        server.kill()

    def call(self, *arguments):
        result = subprocess.run([*self.command, *arguments], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_terminal_survives_supervisor_restart_and_requires_explicit_cancel(self):
        with self.daemon():
            self.assertEqual(self.call("ping"), {"status": "reachable"})
            row = self.call("start", "--kind", "terminal", "Test terminal")
            identifier = row["id"]
            self.assertEqual(row["status"], "detached")
            self.assertEqual((self.state / "supervisor.sock").stat().st_mode & 0o777, 0o600)
        with self.daemon():
            self.assertEqual(self.call("status", identifier)["status"], "detached")
            denied = subprocess.run([*self.command, "cancel", identifier], text=True, capture_output=True, timeout=10)
            self.assertEqual(denied.returncode, 1)
            self.assertIn("--confirm", denied.stderr)
            self.assertEqual(self.call("cancel", identifier, "--confirm")["status"], "cancelled")
            statuses = [event["status"] for event in self.call("events", identifier)["events"]]
            self.assertEqual(statuses, ["starting", "detached", "cancelled"])

    def test_finished_terminal_has_actual_exit_status_and_buffer(self):
        with self.daemon():
            row = self.call("start", "Help output", "--", "--help")
            for _ in range(20):
                row = self.call("status", row["id"])
                if row["status"] == "done":
                    break
                time.sleep(0.05)
            self.assertEqual(row["status"], "done")
            self.assertEqual(row["exit_code"], 0)
            self.assertIn("Quark terminal workstation", self.call("capture", row["id"])["output"])

    def test_overview_without_live_daemon_uses_saved_state(self):
        with self.daemon():
            row = self.call("start", "--kind", "terminal", "Saved terminal")
        output = subprocess.run(
            [sys.executable, "-m", "quark", "--state-dir", str(self.state), "--overview"],
            capture_output=True, text=True, check=True, timeout=10,
        )
        overview = json.loads(output.stdout)
        self.assertFalse(overview["supervisor"]["observed"])
        self.assertEqual(overview["supervisor"]["last_observed"][0]["id"], row["id"])
        self.assertEqual(overview["ssh_sessions_cached"], [])
        self.assertEqual(overview["jobs"], [])


class InferenceRuntimeTests(unittest.TestCase):
    @patch("quark.models.shutil.which", side_effect=lambda name: f"/installed/{name}")
    def test_local_runtime_does_not_download_or_bind_a_public_interface(self, _):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"OLLAMA_HOST": "0.0.0.0"}):
            model = Path(directory)
            command, environment = runtime_command("vllm", model, 8000)
            self.assertEqual(command, [
                "/installed/vllm", "serve", str(model.resolve()), "--host", "127.0.0.1", "--port", "8000",
            ])
            self.assertEqual(environment["HF_HUB_OFFLINE"], "1")
            command, environment = runtime_command("ollama", None, 11434)
            self.assertEqual(command, ["/installed/ollama", "serve"])
            self.assertEqual(environment["OLLAMA_HOST"], "127.0.0.1:11434")
