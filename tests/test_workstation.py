import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from quark.capabilities import Capabilities
from quark.jobs import Jobs, load_workflow
from quark.native import NoRedirects
from quark.sandbox import archive_workspace
from quark.sessions import Sessions
from quark.terminal import claude, codex, ssh
from quark.workspace import edit_file, list_directory, read_file, read_snapshot


def tool_call(name, arguments):
    return {
        "id": name, "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


def completion(message, usage=None):
    return {"choices": [{"message": message, "finish_reason": "stop"}], "usage": usage}


class MockEndpoint(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((payload, self.headers.get("Authorization")))
        status, response = self.server.replies.pop(0)
        self.send_response(status)
        if isinstance(response, bytes):
            self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(response if isinstance(response, bytes) else json.dumps(response).encode())

    def do_GET(self):
        self.server.requests.append((self.path, self.headers.get("Authorization")))
        status, response = self.server.replies.pop(0)
        self.send_response(status)
        self.end_headers()
        self.wfile.write(json.dumps(response).encode())


class WorkstationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        self.file = self.workspace / "main.py"
        self.file.write_text("print('before')\n")
        self.logs = self.base / "logs"
        self.state = self.base / "state"
        self.command = [
            sys.executable, "-m", "quark", "--state-dir", str(self.state),
            "--usage-dir", str(self.logs),
        ]

    def start_endpoint(self, *replies):
        server = ThreadingHTTPServer(("127.0.0.1", 0), MockEndpoint)
        server.requests = []
        server.replies = list(replies)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        endpoint = f"http://127.0.0.1:{server.server_port}/v1"
        return server, ["--workspace", str(self.workspace), "--endpoint", endpoint, "--model", "fixture"]

    def cli(self, *args):
        return subprocess.run([*self.command, *args], capture_output=True, text=True, timeout=10)

    def test_scoped_edit_usage_and_session_resume(self):
        server, endpoint = self.start_endpoint(
            (200, completion({"tool_calls": [tool_call("edit", {
                "path": "main.py", "old": "'before'", "new": "'after'",
            })]}, {"prompt_tokens": 12, "prompt_tokens_details": {"cached_tokens": 2}})),
            (200, completion({"content": "Updated main.py."})),
            (200, completion({"content": "Still updated."}, {"completion_tokens": 4})),
        )
        changed = self.cli(*endpoint, "--permissions", "scoped", "--save-session", "Rename the greeting")
        self.assertEqual(changed.returncode, 0, changed.stderr)
        self.assertEqual(self.file.read_text(), "print('after')\n")
        tool_reply = json.loads(server.requests[1][0]["messages"][-1]["content"])
        self.assertEqual(tool_reply["edited"], "main.py")
        self.assertEqual(tool_reply["version"], read_snapshot(self.workspace, "main.py")["version"])
        sessions = json.loads(self.cli("--list-sessions").stdout)
        identifier = sessions[0]["id"]
        resumed = self.cli("--resume", identifier, "What changed?")
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(server.requests[2][0]["messages"][-2]["content"], "Updated main.py.")
        self.assertTrue(all(auth is None for _, auth in server.requests))
        stats = json.loads(self.cli("--stats", "--resume", identifier).stdout)
        self.assertEqual(stats["model_calls"], 3)
        self.assertEqual(stats["tool_calls"], 1)
        self.assertEqual(stats["tokens"]["cached_tokens"], {"calls_reporting": 1, "reported_total": 2})
        self.assertIsNone(stats["billed_cost"])

    def test_read_only_rejects_unsolicited_edit(self):
        server, endpoint = self.start_endpoint(
            (200, completion({"tool_calls": [tool_call("edit", {
                "path": "main.py", "old": "'before'", "new": "'after'",
            })]})),
            (200, completion({"content": "No changes."})),
        )
        result = self.cli(*endpoint, "Explain the file")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.file.read_text(), "print('before')\n")
        self.assertEqual(
            json.loads(server.requests[1][0]["messages"][-1]["content"]),
            {"error": "Edit was not authorized."},
        )

    def test_usage_is_logged_on_provider_error(self):
        _, endpoint = self.start_endpoint((403, {"error": "private details"}))
        result = self.cli(*endpoint, "Explain the file")
        self.assertEqual(result.returncode, 1)
        self.assertIn("HTTP 403", result.stderr)
        self.assertNotIn("private details", result.stderr)
        log, = self.logs.iterdir()
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        record = json.loads(log.read_text())
        self.assertEqual(record["status"], "error")
        self.assertIsNone(record["usage"])

    def test_streaming_tool_call_fragments_and_usage(self):
        def events(*chunks):
            return b"".join(b"data: " + json.dumps(chunk).encode() + b"\n\n" for chunk in chunks) + b"data: [DONE]\n\n"

        server, endpoint = self.start_endpoint(
            (200, events(
                {"choices": [{"delta": {"tool_calls": [
                    {"index": 0, "id": "read-1", "type": "function",
                     "function": {"name": "read", "arguments": '{"path":'}},
                ]}}]},
                {"choices": [{"delta": {"tool_calls": [
                    {"index": 0, "function": {"arguments": '"main.py"}'}},
                ]}, "finish_reason": "tool_calls"}]},
                {"choices": [], "usage": {"prompt_tokens": 10}},
            )),
            (200, events(
                {"choices": [{"delta": {"content": "Read "}}]},
                {"choices": [{"delta": {"content": "it."}, "finish_reason": "stop"}]},
                {"choices": [], "usage": {"completion_tokens": 3}},
            )),
        )
        result = self.cli(*endpoint, "--stream", "Read the file")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "Read it.")
        self.assertIn("before", server.requests[1][0]["messages"][-1]["content"])
        log, = self.logs.iterdir()
        first, _, last = map(json.loads, log.read_text().splitlines())
        self.assertEqual(first["usage"]["prompt_tokens"], 10)
        self.assertEqual(last["usage"]["completion_tokens"], 3)

    def test_refinement_uses_same_call_budget(self):
        server, endpoint = self.start_endpoint(
            (200, completion({"content": "First answer"})),
            (200, completion({"content": "Reviewed answer"})),
        )
        result = self.cli(*endpoint, "--refine", "--max-calls", "2", "Review the project")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "Reviewed answer")
        self.assertEqual(server.requests[1][0]["messages"][-2]["content"], "First answer")
        log, = self.logs.iterdir()
        self.assertEqual([json.loads(line)["phase"] for line in log.read_text().splitlines()],
                         ["task", "refine"])

    def test_model_discovery_does_not_make_a_completion_call(self):
        server, endpoint = self.start_endpoint((200, {"data": [{"id": "second"}, {"id": "first"}]}))
        result = self.cli(*endpoint, "--discover-models")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), ["first", "second"])
        self.assertEqual(server.requests, [("/v1/models", None)])
        self.assertFalse(self.logs.exists())

    def test_profile_auto_route_is_logged_and_can_be_pinned_back_to_primary(self):
        server, endpoint = self.start_endpoint(
            (200, completion({"content": "Plan ready."}, {"total_tokens": 90})),
            (200, completion({"content": "Plan retained."}, {"total_tokens": 85})),
            (200, completion({"content": "Routine result."}, {"total_tokens": 80})),
        )
        base_url = endpoint[endpoint.index("--endpoint") + 1]
        profile = self.base / "routing.toml"
        profile.write_text(
            f'[profiles.fixture]\nworkspace = {json.dumps(str(self.workspace))}\n'
            f'endpoint = {json.dumps(base_url)}\nmodel = "primary"\nadvanced_model = "reviewer"\n'
            'advanced_effort = "high"\nauto = true\ntoken_budget = 9000\nmax_output_tokens = 900\n'
        )
        task = "Plan a production database migration."
        first = self.cli("--config", str(profile), "--profile", "fixture", "--save-session", task)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("Auto route:", first.stderr)
        identifier = json.loads(self.cli("--list-sessions").stdout)[0]["id"]
        resumed = self.cli("--resume", identifier, task)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        pinned = self.cli("--resume", identifier, "--model", "primary", task)
        self.assertEqual(pinned.returncode, 0, pinned.stderr)
        self.assertEqual([payload["model"] for payload, _ in server.requests], ["reviewer", "reviewer", "primary"])
        self.assertEqual(server.requests[0][0]["reasoning_effort"], "high")
        self.assertEqual(server.requests[0][0]["max_tokens"], 900)

    def test_native_recording_only_keeps_approved_observation_evidence(self):
        server, endpoint = self.start_endpoint(
            (200, completion({"tool_calls": [tool_call("read", {"path": "main.py"})]})),
            (200, completion({"content": "Read the workspace file."})),
        )
        jobs = [sys.executable, "-m", "quark", "jobs", "--state-dir", str(self.state)]
        started = subprocess.run(
            [*jobs, "record", "start", "test", "--workspace", str(self.workspace),
             "--read", "main.py", "--approve"], check=True, capture_output=True, text=True, timeout=10,
        )
        identifier = json.loads(started.stdout)["id"]
        result = self.cli(*endpoint, "--record", identifier, "Read main.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("before", server.requests[1][0]["messages"][-1]["content"])
        shown = subprocess.run(
            [*jobs, "record", "show", identifier], check=True, capture_output=True, text=True, timeout=10,
        )
        entry, = json.loads(shown.stdout)["actions"]
        self.assertEqual(entry["selector"]["path"], "main.py")
        self.assertNotIn("before", shown.stdout)

    def test_workspace_edit_and_snapshot_boundaries(self):
        (self.base / "outside").write_text("outside")
        (self.workspace / "linked").symlink_to(self.base / "outside")
        os.link(self.base / "outside", self.workspace / "hardlinked")
        (self.workspace / ".env").write_text("TOKEN=hidden")
        os.mkfifo(self.workspace / "pipe")
        for path in ("../outside", "linked", "hardlinked", ".env", "pipe"):
            with self.subTest(path=path), self.assertRaises((OSError, ValueError)):
                read_file(self.workspace, path)
        with self.assertRaises(ValueError):
            edit_file(self.workspace, "main.py", "missing text", "replacement")
        with self.assertRaises(FileExistsError):
            edit_file(self.workspace, "main.py", None, "replacement")
        self.assertEqual(self.file.read_text(), "print('before')\n")
        edit_file(self.workspace, "new.py", None, "print('new')\n")
        self.assertIn("new.py", list_directory(self.workspace, ".")["entries"])
        snapshot = io.BytesIO()
        archive_workspace(self.workspace, snapshot)
        with tarfile.open(fileobj=snapshot) as archive:
            self.assertEqual(sorted(archive.getnames()), ["main.py", "new.py"])

    def test_workspace_lock_serializes_editing_turns(self):
        sessions = Sessions(self.state)
        with sessions.claim_workspace(self.workspace):
            with self.assertRaisesRegex(ValueError, "editing this workspace"):
                with sessions.claim_workspace(self.workspace):
                    self.fail("Concurrent editing turn obtained the workspace lock.")

    def test_large_file_line_ranges_and_edit_versions(self):
        self.file.write_text("intro\n" + "\u2603" * 9000 + "\nfinal line\n")
        partial = read_snapshot(self.workspace, "main.py", 3, 3)
        self.assertEqual(partial["text"], "final line\n")
        self.assertEqual(partial["line_count"], 3)
        self.assertFalse(partial["truncated"])
        self.assertTrue(read_snapshot(self.workspace, "main.py")["truncated"])
        new_version = edit_file(self.workspace, "main.py", "final line", "done", partial["version"])
        self.assertNotEqual(partial["version"], new_version)
        with self.assertRaisesRegex(ValueError, "version changed"):
            edit_file(self.workspace, "main.py", "done", "stale", partial["version"])
        self.assertEqual(read_snapshot(self.workspace, "main.py", 3)["text"], "done\n")

    def test_workflow_survives_restart_and_does_not_duplicate_occurrences(self):
        path = self.base / "workflow.json"
        path.write_text(json.dumps({
            "name": "Verify the greeting", "workspace": "workspace", "steps": [
                {"type": "read", "path": "main.py", "as": "source"},
                {"type": "require_text", "from": "source", "contains": "before"},
                {"type": "report", "message": "Greeting found."},
            ],
        }))
        definition = load_workflow(path)
        now = int(time.time())
        jobs = Jobs(Sessions(self.state))
        completed_job = jobs.add(definition, now - 120, None)
        interrupted_job = jobs.add(definition, now - 60, None)
        self.assertTrue(jobs.work_once())
        interrupted_run, _ = jobs.claim_next(now)
        restarted = Jobs(Sessions(self.state))
        restarted.recover()
        self.assertFalse(restarted.work_once())
        completed, = restarted.history(completed_job)
        interrupted, = restarted.history(interrupted_job)
        self.assertEqual(completed["status"], "done")
        self.assertEqual(completed["steps"][-1]["detail"], "Greeting found.")
        self.assertEqual(interrupted["id"], interrupted_run)
        self.assertEqual(interrupted["status"], "interrupted")

    def test_recurring_workflow_coalesces_missed_runs(self):
        jobs = Jobs(Sessions(self.state))
        now = int(time.time())
        identifier = jobs.add({"name": "Recurring", "workspace": str(self.workspace), "steps": [
            {"type": "report", "message": "Completed."},
        ]}, now - 601, 60)
        self.assertTrue(jobs.work_once())
        self.assertFalse(jobs.work_once())
        report, = jobs.history(identifier)
        self.assertEqual(report["status"], "done")
        queued = jobs.enqueue(identifier, now)
        jobs.cancel(queued)
        self.assertFalse(jobs.work_once())

    @patch.object(Capabilities, "kweo")
    def test_browser_requires_approval_and_limits_reads_to_opened_tabs(self, kweo):
        capabilities = Capabilities("mock-key", None, NoRedirects())
        with self.assertRaisesRegex(ValueError, "not authorized"):
            capabilities.execute(self.workspace, "browser_open", {"url": "https://example.com"}, lambda *_: False)
        kweo.assert_not_called()
        with self.assertRaisesRegex(ValueError, "opened in this turn"):
            capabilities.execute(self.workspace, "browser_read", {"tab": "other"}, lambda *_: True)
        kweo.side_effect = [{"tab": {"id": "new-tab"}}, {"text": "visible"}]
        capabilities.execute(self.workspace, "browser_open", {"url": "https://example.com"}, lambda *_: True)
        result = capabilities.execute(self.workspace, "browser_read", {"tab": "new-tab"}, lambda *_: True)
        self.assertEqual(result["text"], "visible")

    @patch("quark.terminal.subprocess.call", return_value=0)
    @patch("quark.terminal.subprocess.run")
    @patch("quark.terminal.shutil.which", return_value="/test/claude")
    def test_claude_requires_official_subscription_without_api_opt_in(self, which, probe, launch):
        probe.return_value = subprocess.CompletedProcess([], 0, '{"loggedIn":true,"authMethod":"apiKey"}')
        with self.assertRaisesRegex(ValueError, "subscription"):
            claude(self.workspace, None, None, False)
        launch.assert_not_called()
        probe.return_value = subprocess.CompletedProcess([], 0, json.dumps({
            "loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "test",
        }))
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "not-a-real-key"}):
            with patch("builtins.print"):
                self.assertEqual(claude(self.workspace, None, "Inspect the workspace", False), 0)
        self.assertNotIn("ANTHROPIC_API_KEY", launch.call_args.kwargs["env"])
        self.assertIn("--session-id", launch.call_args.args[0])
        with patch("builtins.print"):
            claude(self.workspace, None, "Inspect the workspace", True, headless=True, model="sonnet")
        self.assertIn("stream-json", launch.call_args.args[0])
        self.assertIn("sonnet", launch.call_args.args[0])

    @patch("quark.terminal.subprocess.call", return_value=0)
    def test_ssh_preserves_host_key_verification(self, launch):
        self.assertEqual(ssh("obelix", "coding"), 0)
        command = launch.call_args.args[0]
        self.assertIn("ForwardAgent=no", command)
        self.assertIn("StrictHostKeyChecking=ask", command)
        self.assertEqual(command[-7:], ["-t", "obelix", "tmux", "new-session", "-A", "-s", "coding"])
        with self.assertRaises(ValueError):
            ssh("obelix", "coding; invalid")

    @patch("quark.terminal.subprocess.call", return_value=0)
    @patch("quark.terminal.subprocess.run")
    @patch("quark.terminal.shutil.which", return_value="/test/codex")
    def test_codex_routes_to_official_json_mode_without_inherited_api_key(self, which, probe, launch):
        probe.return_value = subprocess.CompletedProcess([], 0, "", "Logged in using ChatGPT\n")
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-only", "OPENAI_BASE_URL": "http://example.invalid"}):
            result = codex(self.workspace, None, "Inspect", False,
                           headless=True, model="test", effort="low", permissions="read-only")
        self.assertEqual(result, 0)
        command = launch.call_args.args[0]
        self.assertIn("--json", command)
        self.assertIn("--no-daemon", command)
        self.assertIn("read-only", command)
        self.assertNotIn("OPENAI_API_KEY", launch.call_args.kwargs["env"])
        self.assertNotIn("OPENAI_BASE_URL", launch.call_args.kwargs["env"])
