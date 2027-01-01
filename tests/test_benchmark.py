import io
import json
import os
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from quark.benchmark import benchmark_cli
from quark.native import RunError


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manifest = self.root / "manifest.json"
        self.fixture = self.root / "public"
        self.fixture.mkdir()
        (self.fixture / "note.txt").write_text("before\n", encoding="utf-8")
        self.results = self.root / "results"
        self.task = {
            "id": "note", "fixture": "public", "prompt": "Change before to after in note.txt.",
        }
        self.manifest.write_text(json.dumps({"tasks": [self.task]}), encoding="utf-8")

    def cli(self, *args, expected=0):
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            status = benchmark_cli([str(arg) for arg in args])
        self.assertEqual(status, expected, error.getvalue())
        return json.loads(output.getvalue()) if status == 0 else error.getvalue()

    def prepare(self, *args):
        return self.cli("prepare", self.manifest, "--output", self.results, *args)

    def native(self, *args, **kwargs):
        return self.cli(
            "run-native", self.results, "--endpoint", "http://127.0.0.1:19876/v1",
            "--model", "fake", *args, **kwargs,
        )

    def test_native_repeats_start_from_frozen_public_fixture_and_record_first_usage(self):
        hidden = self.root / "grading.txt"
        hidden.write_text("private checks", encoding="utf-8")
        (self.fixture / "linked.txt").symlink_to(hidden)
        os.link(hidden, self.fixture / "hardlinked.txt")
        (self.fixture / ".env").write_text("PRIVATE=example", encoding="utf-8")
        plan = self.prepare()
        self.assertEqual(plan["repeats"], 3)
        self.assertEqual(len(plan["runs"]), 6)
        (self.fixture / "note.txt").write_text("owner changed this after prepare\n", encoding="utf-8")
        original_usage = {"prompt_tokens": 14, "completion_tokens": 2, "vendor_detail": {"more": 9}}
        payloads = []

        def fake_completion(url, api_key, payload, display):
            payloads.append(json.loads(json.dumps(payload)))
            self.assertEqual(url, "http://127.0.0.1:19876/v1/chat/completions")
            self.assertIsNone(api_key)
            self.assertIsNone(display)
            self.assertEqual({tool["function"]["name"] for tool in payload["tools"]}, {"read", "list", "edit"})
            self.assertEqual(payload["messages"][1]["content"], self.task["prompt"])
            phase = (len(payloads) - 1) % 3
            if phase == 2:
                tool_result = json.loads(payload["messages"][-1]["content"])
                self.assertEqual(tool_result["edited"], "note.txt")
                return {"choices": [{"message": {"content": "Done"}}]}
            if phase == 0:
                name, arguments, usage = "read", {"path": "note.txt"}, original_usage
            else:
                tool_result = json.loads(payload["messages"][-1]["content"])
                self.assertEqual(tool_result["text"], "before\n")
                name, arguments, usage = "edit", {
                    "path": "note.txt", "old": "before", "new": "after",
                    "expected_version": tool_result["version"],
                }, {"prompt_tokens": 0, "total_tokens": 0, "prompt_tokens_details": {"cached_tokens": 0}}
            return {
                "usage": usage, "choices": [{"message": {"tool_calls": [{
                    "type": "function", "id": name,
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }]}}],
            }

        with patch("quark.native.request_completion", side_effect=fake_completion):
            runs = self.native()
            self.assertEqual(self.native(), [])
        self.assertEqual(len(payloads), 9)
        for result in runs:
            self.assertEqual(result["status"], "ok")
            directory = self.results / "runs" / result["run_id"]
            records = [json.loads(line) for line in (directory / "usage.jsonl").read_text().splitlines()]
            self.assertEqual(records[0]["call"], 1)
            self.assertEqual(records[0]["usage"], original_usage)
            self.assertIsNone(records[-1]["usage"])
            with tarfile.open(directory / "submission.tar") as archive:
                self.assertEqual(archive.getnames(), ["note.txt"])
                self.assertEqual(archive.extractfile("note.txt").read(), b"after\n")
        self.assertEqual((self.fixture / "note.txt").read_text(), "owner changed this after prepare\n")
        summary = self.cli("report", self.results)["engines"]
        native = summary["native"]
        self.assertEqual(native["observed_model_events"], 9)
        self.assertEqual(native["observed_tool_events"], 6)
        self.assertEqual(native["tokens"]["prompt_tokens"], {"reported_sum": 42, "calls_reporting": 6})
        self.assertEqual(native["tokens"]["total_tokens"], {"reported_sum": 0, "calls_reporting": 3})
        self.assertEqual(native["tokens"]["cached_tokens"], {"reported_sum": 0, "calls_reporting": 3})
        self.assertIsNone(native["passed_runs"])
        self.assertEqual(summary["pi"]["status_counts"]["pending"], 3)
        self.assertIsNone(summary["pi"]["tokens"]["totalTokens"]["reported_sum"])

    def test_pi_export_import_and_external_grades(self):
        self.prepare("--repeats", 2)
        one, two = self.root / "pi-one", self.root / "pi-two"
        self.cli("export-pi", self.results, "note.pi.1", "--output", one)
        self.assertEqual((one / "prompt.txt").read_text(), self.task["prompt"])
        edited = one / "workspace"
        (edited / "note.txt").write_text("after\n", encoding="utf-8")
        (edited / "untrusted.py").write_text("raise SystemExit('must not execute')\n", encoding="utf-8")
        self.cli("export-pi", self.results, "note.pi.2", "--output", two)
        self.assertEqual((two / "workspace" / "note.txt").read_text(), "before\n")
        self.assertFalse((two / "workspace" / "untrusted.py").exists())
        events = self.root / "pi.jsonl"
        known_usage = {"input": 12, "output": 3, "cacheRead": 1, "cacheWrite": 0, "totalTokens": 16,
                       "cost": {"total": 0}}
        zero_usage = {"input": 0, "output": 0, "cacheRead": 0, "totalTokens": 0}
        raw = "".join(json.dumps(event) + "\n" for event in [
            {"type": "session", "version": 3},
            {"type": "agent_start"},
            {"type": "message_end", "message": {
                "role": "assistant", "stopReason": "toolUse", "usage": known_usage, "model": "fake",
            }},
            {"type": "tool_execution_start", "toolName": "edit"},
            {"type": "tool_execution_end", "toolName": "edit", "isError": False},
            {"type": "message_end", "message": {
                "role": "assistant", "stopReason": "stop", "usage": zero_usage,
                "model": "fake", "provider": "stub", "content": [{"type": "text", "text": "Edited."}],
            }},
            {"type": "agent_end", "willRetry": False},
            {"type": "agent_settled"},
        ])
        events.write_text(raw, encoding="utf-8")
        result = self.cli(
            "import-pi", self.results, "note.pi.1", "--events", events, "--workspace", edited,
            "--exit-code", 0, "--elapsed-ms", 123,
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["provider"], "stub")
        directory = self.results / "runs" / "note.pi.1"
        self.assertEqual((directory / "pi-events.jsonl").read_text(), raw)
        self.assertEqual((directory / "answer.txt").read_text(), "Edited.")
        with tarfile.open(directory / "submission.tar") as archive:
            self.assertIn("untrusted.py", archive.getnames())

        grades = self.root / "grades.json"
        grade = {"run_id": "note.pi.1", "submission_sha256": result["submission_sha256"], "passed": True}
        grades.write_text(json.dumps([grade]), encoding="utf-8")
        pi = self.cli("report", self.results, "--grades", grades)["engines"]["pi"]
        self.assertEqual(pi["graded_runs"], 1)
        self.assertEqual(pi["passed_runs"], 1)
        self.assertEqual(pi["median_elapsed_ms"], 123)
        self.assertEqual(pi["observed_tool_events"], 1)
        self.assertEqual(pi["observed_model_events"], 2)
        self.assertEqual(pi["tokens"]["totalTokens"], {"reported_sum": 16, "calls_reporting": 1})
        self.assertIsNone(pi["billed_cost"])
        grade["submission_sha256"] = "not the submitted archive"
        grades.write_text(json.dumps([grade]), encoding="utf-8")
        self.assertIn("does not match", self.cli("report", self.results, "--grades", grades, expected=1))

    def test_failed_runs_and_unknown_usage_are_included(self):
        self.prepare("--repeats", 1)
        with patch("quark.native.request_completion", side_effect=RunError("endpoint offline")):
            result, = self.native("--run-id", "note.native.1")
        self.assertEqual(result["status"], "error")
        message = self.native("--run-id", "note.native.1", expected=1)
        self.assertIn("already has an attempt", message)

        output = self.root / "pi"
        self.cli("export-pi", self.results, "note.pi.1", "--output", output)
        events = self.root / "pi.jsonl"
        events.write_text("", encoding="utf-8")
        result = self.cli(
            "import-pi", self.results, "note.pi.1", "--events", events, "--workspace", output / "workspace",
            "--exit-code", 1,
        )
        self.assertEqual(result["status"], "error")
        engines = self.cli("report", self.results)["engines"]
        self.assertEqual(engines["native"]["failed_model_events"], 1)
        self.assertEqual(engines["native"]["tokens"]["total_tokens"], {"reported_sum": None, "calls_reporting": 0})
        self.assertEqual(engines["pi"]["status_counts"]["error"], 1)
        self.assertIsNone(engines["pi"]["median_elapsed_ms"])

    def test_manifest_cannot_select_commands_or_escape_public_fixture_scope(self):
        for changes in ({"command": ["python3", "grade.py"]}, {"fixture": ".."}, {"fixture": "."}):
            with self.subTest(changes=changes):
                self.manifest.write_text(json.dumps({"tasks": [{**self.task, **changes}]}), encoding="utf-8")
                self.cli("prepare", self.manifest, "--output", self.results, expected=1)
                self.assertFalse(self.results.exists())
        self.manifest.write_text(json.dumps({"tasks": [self.task]}), encoding="utf-8")
        self.cli("prepare", self.manifest, "--output", self.fixture / "results", expected=1)
        self.assertFalse((self.fixture / "results").exists())
