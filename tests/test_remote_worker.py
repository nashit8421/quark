import contextlib
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from quark.hosts import bounded_ssh, hosts_cli
from quark.remote_worker import (
    WorkerSpec, lock, prepare_workspace, remote_worker_cli, usage_summary, worker_directory,
    worker_status, write_record,
)


class RemoteWorkerTest(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary)
        self.enterContext(patch("quark.remote_worker.Path.home", return_value=self.root))
        self.enterContext(patch("quark.remote_worker.socket.gethostname", return_value="worker-fixture.local"))
        self.local_state = self.root / "local-state"
        self.workspace = self.root / "worker's workspace $(literal)"
        self.workspace.mkdir()
        self.profile = "expensive code model"
        self.config = self.root / "remote profile.toml"
        self.config.write_text(
            '[profiles."expensive code model"]\nmodel = "test"\nendpoint = "http://fixture.invalid/v1"\n'
            'api_key_ref = "env:REMOTE_FIXTURE_KEY"\n'
        )
        self.attached = {}
        self.launches = []

    def cli(self, *arguments):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = hosts_cli(list(arguments), self.local_state)
        return code, json.loads(output.getvalue()), errors.getvalue()

    def mock_ssh(self, command, environment, batch):
        self.assertEqual(command[0], "ssh")
        self.assertIn("StrictHostKeyChecking=ask", command)
        self.assertIn("ForwardAgent=no", command)
        self.assertIn("ClearAllForwardings=yes", command)
        self.assertIn("ControlPath=none", command)
        self.assertEqual(command[-3:-1], ["-T", "remote-fixture"])
        shell, flag, script = shlex.split(command[-1])
        self.assertEqual((shell, flag), ("/bin/sh", "-c"))
        launch = shlex.split(script)
        self.assertEqual(launch[:5], ["exec", "/opt/Quark venv/bin/python", "-I", "-m", "quark.remote_worker"])
        self.assertEqual(batch, launch[5] == "status")
        self.assertIn(f"BatchMode={'yes' if batch else 'no'}", command)
        if batch:
            self.assertEqual(environment["SSH_ASKPASS_REQUIRE"], "never")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = remote_worker_cli(launch[5:])
        return subprocess.CompletedProcess(command, code, output.getvalue(), "")

    def mock_tmux(self, command, **kwargs):
        self.assertEqual(command[:3], ["tmux", "-L", "quark"])
        if command[3] == "list-sessions":
            if not self.attached:
                return subprocess.CompletedProcess(command, 1, "", "no server running on /tmp/tmux/quark\n")
            listing = "".join(f"{name} {clients}\n" for name, clients in self.attached.items())
            return subprocess.CompletedProcess(command, 0, listing, "")
        self.assertEqual(command[3:6], ["new-session", "-d", "-s"])
        backend = command[6]
        self.assertEqual(command[7:], ["--", sys.executable, "-I", "-m", "quark.remote_worker", "launch", backend[6:]])
        self.attached[backend] = 0
        self.launches.append(backend)
        return subprocess.CompletedProcess(command, 0, "", "")

    def start(self):
        return self.cli(
            "worker", "start", "remote-fixture", "--path", str(self.workspace),
            "--remote-python", "/opt/Quark venv/bin/python", "--remote-profile", self.profile,
            "--remote-config", str(self.config), "--allow-shared-workspace", "--max-calls", "7",
        )

    def test_worker_launch_attachment_telemetry_and_retry_across_cli_calls(self):
        transport = self.enterContext(patch("quark.hosts.bounded_ssh", side_effect=self.mock_ssh))
        self.enterContext(patch("quark.remote_worker.fixed_command", side_effect=self.mock_tmux))
        code, session, diagnostic = self.start()
        self.assertEqual(code, 0)
        identifier, backend = session["id"], session["backend_id"]
        self.assertIn(identifier, diagnostic)
        self.assertEqual(session["engine"], "native")
        self.assertEqual(session["state"], "detached")
        self.assertEqual(session["worker"]["observation"]["state"], "starting")
        self.assertEqual(session["worker"]["observation"]["remote_host"], "worker-fixture.local")
        self.assertEqual(session["worker"]["observation"]["workspace"], str(self.workspace.resolve()))
        self.assertEqual(session["worker"]["observation"]["usage"]["state"], "not_recorded")
        self.assertEqual(self.cli("retry", identifier)[0], 0)
        self.assertEqual(self.launches, [backend])
        self.attached[backend] = 1
        code, status, _ = self.cli("worker", "status", identifier)
        self.assertEqual((code, status["state"]), (0, "attached"))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), patch(
            "quark.hosts.subprocess.call", return_value=0,
        ) as attach, patch("quark.hosts.probe", return_value=({backend: "detached"}, "missing", None)):
            self.assertEqual(hosts_cli(["attach", identifier], self.local_state), 0)
        command = attach.call_args.args[0]
        self.assertEqual(command[-3:-1], ["-tt", "remote-fixture"])
        self.assertEqual(shlex.split(command[-1])[-1], f"exec tmux -L quark attach-session -t ={backend}")

        transport.side_effect = None
        transport.return_value = subprocess.CompletedProcess([], 255, "", "ssh: Connection refused")
        code, status, _ = self.cli("worker", "status", identifier)
        self.assertEqual((code, status["state"]), (1, "disconnected"))
        self.assertIsNone(status["worker"]["observation"])
        self.assertEqual(status["worker"]["last_observed"]["state"], "starting")
        transport.side_effect = self.mock_ssh

        def fake_native(arguments, *, cwd):
            self.assertEqual(arguments[:7], [sys.executable, "-I", "-m", "quark", "--engine", "native", "--chat"])
            self.assertIn(f"--profile={self.profile}", arguments)
            self.assertIn(f"--config={self.config}", arguments)
            self.assertIn("--permissions=read-only", arguments)
            self.assertIn("--max-calls=7", arguments)
            self.assertEqual(cwd, str(self.workspace.resolve()))
            self.assertNotIn("REMOTE_FIXTURE_KEY", " ".join(arguments))
            active = worker_status(worker_directory(identifier, create=False), identifier)
            self.assertEqual(active["worker"]["state"], "running")
            logfile = worker_directory(identifier, create=False) / "usage" / "test.jsonl"
            descriptor = os.open(logfile, os.O_WRONLY | os.O_CREAT, 0o600)
            with os.fdopen(descriptor, "w") as log:
                log.write('{"event":"model","status":"ok","usage":{"prompt_tokens":12,"completion_tokens":5,'
                          '"prompt_tokens_details":{"cached_tokens":2}},"raw":"opaque-log-only-fixture"}\n')
                log.write('{"event":"model","status":"error","usage":null}\n{"event":"tool","name":"edit"}\n')
            return 7

        with patch("quark.remote_worker.subprocess.call", side_effect=fake_native):
            self.assertEqual(remote_worker_cli(["launch", identifier]), 7)
        del self.attached[backend]
        code, status, _ = self.cli("worker", "status", identifier)
        self.assertEqual((code, status["state"]), (0, "missing"))
        observation = status["worker"]["observation"]
        self.assertEqual((observation["state"], observation["engine"], observation["exit_code"]), ("exited", "native", 7))
        usage = observation["usage"]
        self.assertEqual((usage["state"], usage["model_calls"], usage["failed_model_calls"], usage["tool_calls"]),
                         ("reported", 2, 1, 1))
        self.assertEqual(usage["tokens"]["prompt_tokens"], {"reported_total": 12, "calls_reporting": 1})
        self.assertIsNone(usage["tokens"]["total_tokens"]["reported_total"])
        self.assertIsNone(usage["billed_cost"])
        self.assertNotIn("opaque-log-only-fixture", json.dumps(status))
        self.assertEqual(self.cli("retry", identifier)[0], 1)
        self.assertEqual(self.launches, [backend])

    def test_missing_remote_profile_never_creates_tmux_and_invalid_reply_fails_closed(self):
        self.config.write_text("[profiles.other]\nmodel = 'test'\n")
        transport = self.enterContext(patch("quark.hosts.bounded_ssh", side_effect=self.mock_ssh))
        self.enterContext(patch("quark.remote_worker.fixed_command", side_effect=self.mock_tmux))
        code, status, _ = self.start()
        self.assertEqual(code, 1)
        self.assertEqual(status["worker"]["observation"]["state"], "not_found")
        self.assertEqual(status["worker"]["observation"]["operation_error"]["code"], "worker_profile")
        self.assertEqual(self.launches, [])
        transport.side_effect = None
        transport.return_value = subprocess.CompletedProcess([], 0, '{"protocol":"quark-worker-v1","id":"wrong"}', "")
        code, status, _ = self.cli("worker", "status", status["id"])
        self.assertEqual((code, status["state"]), (1, "unknown"))
        self.assertEqual(status["worker"]["error"]["code"], "worker_protocol")

    def test_lost_worker_lease_does_not_invent_an_exit_and_usage_skips_unsafe_entries(self):
        identifier = str(uuid4())
        directory = worker_directory(identifier, create=True)
        write_record(directory, {"phase": "running", "workspace": str(self.workspace)})
        with patch("quark.remote_worker.fixed_command", side_effect=self.mock_tmux):
            observation = worker_status(directory, identifier)["worker"]
            self.assertEqual((observation["state"], observation["error"], observation["exit_code"]),
                             ("unknown", "worker_interrupted", None))
            with lock(directory, "worker.lock"):
                self.assertEqual(worker_status(directory, identifier)["worker"]["state"], "running")
        logs = directory / "usage"
        logs.mkdir(mode=0o700)
        secret = self.root / "private"
        secret.write_text('{"event":"model","usage":{"total_tokens":999}}\n')
        (logs / "forged.jsonl").symlink_to(secret)
        usage = usage_summary(logs)
        self.assertEqual(usage["state"], "partial")
        self.assertEqual(usage["model_calls"], 0)
        self.assertIsNone(usage["tokens"]["total_tokens"]["reported_total"])

    def test_git_worktree_uses_committed_head_and_preserves_checkout(self):
        def git(*arguments):
            return subprocess.run(
                ["git", "-C", str(self.workspace), "-c", "core.hooksPath=/dev/null", *arguments],
                env=os.environ | {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"},
                capture_output=True, text=True, timeout=10, check=True,
            ).stdout.strip()

        git("init")
        tracked = self.workspace / "source.txt"
        tracked.write_text("committed\n")
        git("add", "source.txt")
        git("-c", "user.name=Quark Test", "-c", "user.email=fixture@example.invalid", "commit", "-m", "fixture")
        tracked.write_text("uncommitted\n")
        directory = worker_directory(str(uuid4()), create=True)
        clone = prepare_workspace(
            directory, WorkerSpec(str(self.workspace), self.profile, str(self.config), "scoped", 5, "worktree"),
        )
        self.assertEqual((clone / "source.txt").read_text(), "committed\n")
        self.assertEqual(tracked.read_text(), "uncommitted\n")
        self.assertIn("detached", git("worktree", "list", "--porcelain"))

    def test_worker_ssh_capture_bounds_output_and_preserves_exit(self):
        result = bounded_ssh(
            [sys.executable, "-I", "-c", "import sys; print('fixture'); sys.exit(7)"], os.environ, True,
        )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (7, "fixture\n", ""))
        with self.assertRaisesRegex(ValueError, "exceeded"):
            bounded_ssh([sys.executable, "-I", "-c", "print('x' * 100000)"], os.environ, True)


if __name__ == "__main__":
    unittest.main()
