import io
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from quark.jobs import Jobs, jobs_cli
from quark.native import tool_result
from quark.recording import Recordings
from quark.sessions import Sessions


def call(name, **arguments):
    return {"function": {"name": name, "arguments": json.dumps(arguments)}}


class WorkflowRecordingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        self.state = self.base / "state"
        self.note = self.workspace / "notes.txt"
        self.note.write_text("private first line\nrecorded observation\n", encoding="utf-8")

    def cli(self, *argv):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(jobs_cli(list(argv), self.state), 0)
        return output.getvalue().strip()

    def test_record_native_observations_export_and_replay_until_mismatch(self):
        command = (
            "record", "start", "Read then list", "--workspace", str(self.workspace),
            "--read", "notes.txt", "--list", ".",
        )
        preview = json.loads(self.cli(*command))
        self.assertNotIn("id", preview)
        self.assertFalse(self.state.exists())
        identifier = json.loads(self.cli(*command, "--approve"))["id"]
        recorder = Recordings(Sessions(self.state))
        recorder.check_active(identifier, self.workspace)
        for action in (call("read", path="./notes.txt", start_line=2, end_line=2), call("list", path=".")):
            result = tool_result(self.workspace, action, "read-only", None, lambda *_: False, None)
            self.assertTrue(recorder.observe(identifier, self.workspace, action, result))
        with self.assertRaisesRegex(ValueError, "Stop"):
            self.cli("record", "export", identifier)
        self.cli("record", "stop", identifier)
        with self.assertRaisesRegex(ValueError, "no longer active"):
            recorder.check_active(identifier, self.workspace)

        graph_json = self.cli("record", "export", identifier)
        self.assertNotIn("private first line", graph_json)
        self.assertNotIn("recorded observation", graph_json)
        self.assertNotIn("recorded observation", self.cli("record", "show", identifier))
        exported = self.base / "export.json"
        exported.write_text(graph_json, encoding="utf-8")
        job = json.loads(self.cli("add", str(exported), "--approve"))["id"]
        original = self.cli("run", job)
        self.cli("work-once")

        self.note.write_text("edited outside selection\nrecorded observation\n", encoding="utf-8")
        same = self.cli("replay", original, "--verify")
        self.cli("work-once")
        (self.workspace / "new.txt").touch()
        listing_changed = self.cli("replay", original)
        self.cli("work-once")
        self.note.write_text("edited outside selection\nedited selection\n", encoding="utf-8")
        text_changed = self.cli("replay", original)
        self.cli("work-once")
        history = {row["id"]: row for row in json.loads(self.cli("history", job))}
        self.assertEqual(history[original]["status"], "done")
        self.assertEqual(history[same]["status"], "done")
        self.assertEqual(history[listing_changed]["status"], "failed")
        self.assertIn("action_2", history[listing_changed]["detail"])
        self.assertEqual(history[text_changed]["status"], "failed")
        self.assertIn("action_1", history[text_changed]["detail"])
        self.assertEqual(len(history[text_changed]["steps"]), 1)
        self.assertEqual(history[text_changed]["model_calls"], 0)

    def test_only_approved_selectors_are_recorded_and_truncation_blocks_export(self):
        recorder = Recordings(Sessions(self.state))
        with self.assertRaisesRegex(ValueError, "secret material"):
            recorder.start("Invalid", self.workspace, reads=["password.txt"])
        identifier = recorder.start("Read note", self.workspace, reads=["notes.txt"])
        other = self.base / "other"
        other.mkdir()
        good = {"text": "hello", "truncated": False}
        with self.assertRaisesRegex(ValueError, "different workspace"):
            recorder.observe(identifier, other, call("read", path="notes.txt"), good)
        for action in (
            call("bash", command="external password"),
            call("browser_type", target="password", value="test password"),
            call("read", path="unapproved.txt"),
            call("read", path="notes.txt", prompt="hidden argument"),
            call("read", path="../outside"),
        ):
            self.assertFalse(recorder.observe(identifier, self.workspace, action, good))
        self.assertFalse(recorder.observe(
            identifier, self.workspace, call("read", path="notes.txt"), {"error": "temporary failure"},
        ))
        self.assertEqual(recorder.show(identifier)["actions"], [])
        self.assertFalse(recorder.observe(
            identifier, self.workspace, call("read", path="notes.txt"),
            {"text": "partial secret", "truncated": True},
        ))
        recorder.stop(identifier)
        shown = json.dumps(recorder.show(identifier))
        for ignored in ("external password", "test password", "temporary failure", "partial secret"):
            self.assertNotIn(ignored, shown)
        with self.assertRaisesRegex(ValueError, "complete, replayable"):
            recorder.export(identifier)

    def watch_fixture(self):
        definition = {
            "name": "File change fixture", "workspace": str(self.workspace),
            "steps": [{"type": "report", "message": "Input changed."}],
        }
        definition_file = self.base / "watch.json"
        definition_file.write_text(json.dumps(definition), encoding="utf-8")
        return definition, definition_file

    def test_file_watch_persists_debounce_and_deduplicates_concurrent_polling(self):
        _, definition = self.watch_fixture()
        command = ("add", str(definition), "--watch-file", "notes.txt", "--debounce", "4")
        with patch("quark.jobs.time.time", return_value=100):
            preview = json.loads(self.cli(*command))
            self.assertEqual(preview["trigger"]["type"], "file_change")
            self.assertEqual(preview["trigger"]["debounce_seconds"], 4)
            self.assertIsNone(preview["next_at"])
            self.assertFalse(self.state.exists())
            identifier = json.loads(self.cli(*command, "--approve"))["id"]
        jobs = Jobs(Sessions(self.state))
        self.assertIsNone(jobs.claim_next(100))
        self.note.write_text("change one", encoding="utf-8")
        self.assertIsNone(jobs.claim_next(102))
        self.note.write_text("change two is the final value", encoding="utf-8")
        self.assertIsNone(jobs.claim_next(104))
        self.assertIsNone(jobs.claim_next(106))
        with ThreadPoolExecutor(max_workers=2) as pool:
            polls = [pool.submit(Jobs(Sessions(self.state)).poll_file_watches, 108) for _ in range(2)]
            for poll in polls:
                poll.result(timeout=10)
        restarted = Jobs(Sessions(self.state))
        run, = restarted.history(identifier)
        self.assertEqual(run["origin"], "file")
        self.assertEqual(run["status"], "queued")
        with patch("quark.jobs.time.time", return_value=110):
            self.assertTrue(restarted.work_once())
            self.assertFalse(restarted.work_once())
        self.assertEqual(restarted.history(identifier)[0]["status"], "done")

    def test_watch_pause_symlink_fail_closed_and_dispatch_after_deletion(self):
        definition, _ = self.watch_fixture()
        jobs = Jobs(Sessions(self.state))
        with patch("quark.jobs.time.time", return_value=200):
            identifier = jobs.add(definition, None, None, watch_path="notes.txt", debounce=2)
        self.assertIsNone(jobs.claim_next(200))
        self.note.unlink()
        other = self.base / "outside.txt"
        other.write_text("outside", encoding="utf-8")
        os.symlink(other, self.note)
        self.assertIsNone(jobs.claim_next(202))
        self.assertIn("unsafe", jobs.list_jobs()[0]["watch_error"])
        jobs.enable(identifier, False)
        self.note.unlink()
        self.assertIsNone(jobs.claim_next(204))
        jobs.enable(identifier, True)
        self.assertIsNone(jobs.claim_next(206))
        jobs.poll_file_watches(208)
        run, = jobs.history(identifier)
        self.assertEqual(run["status"], "queued")
        self.assertIsNone(jobs.list_jobs()[0]["watch_error"])
        self.cli("reschedule", identifier, "--manual", "--approve")
        self.assertEqual(jobs.history(identifier)[0]["status"], "cancelled")
        self.assertEqual(jobs.list_jobs()[0]["trigger"]["type"], "manual")


if __name__ == "__main__":
    unittest.main()
