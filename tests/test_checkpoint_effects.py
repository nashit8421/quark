import io
import json
import os
import struct
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from quark.checkpoint_effects import checkpoint_effect_result
from quark.checkpoint_executor import execute as execute_detached_sandbox, read_model_input
from quark.jobs import Jobs
from quark.sessions import Sessions
from quark.workflows import execute_workflow


MODEL = {
    "type": "local_model", "endpoint": "http://127.0.0.1:8000", "model": "fixture",
    "instruction": "Return true or false.", "from": "source", "as": "decision", "checkpoint_output": "boolean",
}
SANDBOX = {
    "type": "sandbox_check", "backend": "macos", "command": "fixture",
    "as": "exit_status", "checkpoint_output": "exit_status",
}
NOTICE = {"type": "notify", "message": "Fixture notification."}
KWEO = {
    "type": "kweo_workflow", "workflow": {"id": "workflow-1"}, "expected_revision": 4,
    "credential_env": "QUARK_CHECKPOINT_FIXTURE_KEY", "as": "browser",
}


class CheckpointEffectsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.sessions = Sessions(self.root / "state")
        self.jobs = Jobs(self.sessions)

    def enqueue(self, *steps, kweo=False):
        steps = ({"type": "checkpoint"}, *steps, {"type": "report", "message": "Continued."})
        nodes = {
            f"step{index}": {**step, **({"next": f"step{index + 1}"} if index < len(steps) - 1 else {})}
            for index, step in enumerate(steps)
        }
        definition = {
            "version": 1, "name": "Checkpoint effects fixture", "workspace": str(self.root),
            "max_model_calls": 1, "max_sandbox_checks": 1,
            "inputs": {"source": {"type": "text", "default": "fixture"}},
            "graph": {"entry": "step0", "nodes": nodes},
        }
        if kweo:
            definition["max_kweo_runs"] = 1
        job = self.jobs.add(definition, None, None, approve_external=kweo)
        return job, self.jobs.enqueue(job, 0, approve_kweo=kweo)

    def crash_at_event(self, target, *, after=False, notifications=False):
        def intercept(workflow, inputs, record, cancelled, reads, **kwargs):
            def crash_record(index, kind, detail, evidence):
                if kind == target:
                    if after:
                        record(index, kind, detail, evidence)
                    raise SystemExit(91)
                record(index, kind, detail, evidence)

            return execute_workflow(workflow, inputs, crash_record, cancelled, reads, **kwargs)

        with patch("quark.jobs.execute_workflow", side_effect=intercept), self.assertRaises(SystemExit):
            self.jobs.work_once(notifications=notifications)

    def test_detached_sandbox_can_commit_after_scheduler_is_interrupted_exactly_once(self):
        job, run = self.enqueue({**SANDBOX, "detached_checkpoint": True})

        def connector(*_):
            self.jobs.recover(run)
            return "raw fixture output", "done", {"exit_code": 0}

        def worker_launch(sessions, run_id, index, node):
            with sessions.connect() as connection:
                token = connection.execute(
                    "SELECT executor_token FROM workflow_checkpoint_effects WHERE run_id = ? AND step = ?",
                    (run_id, index),
                ).fetchone()[0]
            execute_detached_sandbox(sessions, run_id, index, node, token=token)
            with self.assertRaisesRegex(ValueError, "no unclaimed dispatch"):
                execute_detached_sandbox(sessions, run_id, index, node, token=token)
            raise SystemExit(91)

        with (patch("quark.jobs.launch_checkpoint_executor", side_effect=worker_launch),
              patch("quark.checkpoint_executor.run_connector", side_effect=connector) as dispatch):
            with self.assertRaises(SystemExit):
                self.jobs.work_once()
            self.assertEqual(self.jobs.resume_run(run), run)
            self.assertTrue(self.jobs.work_once())
            dispatch.assert_called_once()
        done, = self.jobs.history(job)
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["steps"][1]["evidence"]["result"], {"exit_code": 0})

    def test_unclaimed_executor_is_replaced_and_the_old_token_cannot_dispatch(self):
        job, run = self.enqueue({**SANDBOX, "detached_checkpoint": True})
        old_token = None

        def launch(sessions, run_id, index, node):
            nonlocal old_token
            with sessions.connect() as connection:
                token = connection.execute(
                    "SELECT executor_token FROM workflow_checkpoint_effects WHERE run_id = ? AND step = ?",
                    (run_id, index),
                ).fetchone()[0]
            if old_token is None:
                old_token = token
                raise SystemExit(91)
            self.assertNotEqual(token, old_token)
            with self.assertRaisesRegex(ValueError, "no unclaimed dispatch"):
                execute_detached_sandbox(sessions, run_id, index, node, token=old_token)
            execute_detached_sandbox(sessions, run_id, index, node, token=token)
            with sessions.connect() as connection:
                mode, receipt = connection.execute("""
                    SELECT mode, receipt FROM workflow_checkpoint_effects WHERE run_id = ? AND step = ?
                """, (run_id, index)).fetchone()
            return checkpoint_effect_result(mode, json.loads(receipt))

        with (patch("quark.jobs.launch_checkpoint_executor", side_effect=launch),
              patch("quark.checkpoint_executor.run_connector", return_value=("", "", {"exit_code": 0})) as dispatch):
            with self.assertRaises(SystemExit):
                self.jobs.work_once()
            dispatch.assert_not_called()
            self.assertEqual(self.jobs.resume_run(run), run)
            self.assertTrue(self.jobs.work_once())
            dispatch.assert_called_once()
        done, = self.jobs.history(job)
        self.assertEqual(done["status"], "done")

    def test_model_executor_uses_complete_bounded_input_before_claim(self):
        payload = "selected café".encode()
        framed = struct.pack(">I", len(payload)) + payload
        self.assertEqual(read_model_input(io.BytesIO(framed)), "selected café")
        for invalid in (framed[:-1], framed + b"extra", struct.pack(">I", 16_385)):
            with self.assertRaises(ValueError):
                read_model_input(io.BytesIO(invalid))

        (self.root / "source.txt").write_text("private selected contents", encoding="utf-8")
        job, run = self.enqueue(
            {"type": "read", "path": "source.txt", "as": "selection"},
            {**MODEL, "from": "selection", "detached_checkpoint": True},
            {"type": "require_text", "from": "decision", "contains": "true"},
        )

        def model(workspace, kind, step, values):
            self.assertEqual((kind, values), ("local_model", {"selection": "private selected contents"}))
            self.jobs.recover(run)
            return "true", "done", {"usage": {}}

        def launch(sessions, identifier, index, node, *, input_text):
            with sessions.connect() as connection:
                saved = connection.execute("""
                    SELECT executor_token, executor_spec FROM workflow_checkpoint_effects WHERE run_id = ? AND step = ?
                """, (identifier, index)).fetchone()
            self.assertNotIn(input_text, saved["executor_spec"])
            execute_detached_sandbox(sessions, identifier, index, node, token=saved["executor_token"], input_text=input_text)
            raise SystemExit(91)

        with (patch("quark.jobs.launch_checkpoint_executor", side_effect=launch),
              patch("quark.checkpoint_executor.run_connector", side_effect=model) as dispatch):
            with self.assertRaises(SystemExit):
                self.jobs.work_once()
            self.assertEqual(self.jobs.resume_run(run), run)
            self.assertTrue(self.jobs.work_once())
            dispatch.assert_called_once()
        done, = self.jobs.history(job)
        self.assertEqual(done["status"], "done")
        self.assertNotIn("private selected contents", json.dumps(done))

    @patch("quark.workflows.run_connector")
    def test_intent_without_receipt_blocks_resume_before_and_during_dispatch(self, connector):
        for boundary in ("before", "during"):
            with self.subTest(boundary=boundary):
                job, run = self.enqueue(MODEL)
                connector.reset_mock()
                connector.side_effect = SystemExit(91)
                if boundary == "before":
                    with patch("quark.jobs.dispatch_checkpoint_effect", side_effect=SystemExit(91)):
                        with self.assertRaises(SystemExit):
                            self.jobs.work_once()
                else:
                    with self.assertRaises(SystemExit):
                        self.jobs.work_once()
                self.jobs = Jobs(self.sessions)
                with self.assertRaisesRegex(ValueError, "without a successful checkpoint receipt"):
                    self.jobs.resume_run(run)
                self.assertFalse(self.jobs.work_once())
                self.assertEqual(connector.call_count, int(boundary == "during"))
                row, = self.jobs.history(job)
                self.assertEqual(row["status"], "interrupted")
                self.assertEqual([step["kind"] for step in row["steps"]], ["checkpoint"])

    @patch("quark.workflows.run_connector")
    def test_sandbox_status_and_model_boolean_rebuild_values_without_raw_output(self, connector):
        connector.side_effect = [
            ("sandbox secret fixture", "private sandbox diagnostics", {"exit_code": 0}),
            (" true\n", "private model diagnostics", {"usage": {"text": "provider secret"}}),
        ]
        job, run = self.enqueue(
            SANDBOX, {"type": "require_text", "from": "exit_status", "contains": "0"},
            MODEL, {"type": "require_text", "from": "decision", "contains": "true"},
        )
        self.crash_at_event("local_model")
        self.jobs = Jobs(self.sessions)
        self.assertEqual(self.jobs.resume_run(run), run)
        queued, = self.jobs.history(job)
        self.assertEqual(queued["steps"][-1]["evidence"]["result"], {"boolean": True, "model_call_attempted": True})
        self.assertTrue(self.jobs.work_once())
        row, = self.jobs.history(job)
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["model_calls"], 1)
        self.assertEqual(row["steps"][:len(queued["steps"])], queued["steps"])
        self.assertEqual(connector.call_count, 2)
        database = (self.sessions.directory / "sessions.sqlite3").read_bytes()
        for text in (b"sandbox secret fixture", b"private sandbox diagnostics", b"private model diagnostics",
                     b"provider secret"):
            self.assertNotIn(text, database)

    @patch("quark.workflows.run_connector")
    def test_opt_in_text_resumes_without_exporting_the_receipt_to_history(self, connector):
        value = "private multiline\ncheckpoint text  "
        connector.return_value = value, "private diagnostics", {}
        job, run = self.enqueue(
            {**MODEL, "checkpoint_output": "text"},
            {"type": "require_text", "from": "decision", "contains": value},
        )
        self.crash_at_event("local_model")
        self.assertEqual(self.jobs.resume_run(run), run)
        self.assertTrue(self.jobs.work_once())
        done, = self.jobs.history(job)
        self.assertEqual(done["status"], "done")
        self.assertNotIn(value.strip(), json.dumps(done))
        self.assertNotIn("private diagnostics", json.dumps(done))
        self.assertEqual(done["steps"][1]["evidence"]["result"]["bytes"], len(value))
        connector.assert_called_once()

    @patch("quark.workflows.run_connector")
    def test_non_boolean_reply_is_rejected_without_persisting_its_text(self, connector):
        connector.return_value = "true and here is private model text", "private details", {}
        job, _ = self.enqueue(MODEL)
        self.assertTrue(self.jobs.work_once())
        row, = self.jobs.history(job)
        self.assertEqual(row["status"], "failed")
        self.assertIn("must be true or false", row["detail"])
        self.assertNotIn("private", json.dumps(row))

    def test_notification_flush_without_receipt_is_uncertain(self):
        job, run = self.enqueue(NOTICE)
        with redirect_stdout(io.StringIO()) as output:
            with patch("quark.jobs.complete_checkpoint_effect", side_effect=SystemExit(91)):
                with self.assertRaises(SystemExit):
                    self.jobs.work_once(notifications=True)
            with self.assertRaisesRegex(ValueError, "without a successful checkpoint receipt"):
                self.jobs.resume_run(run)
            self.assertFalse(self.jobs.work_once(notifications=True))
        self.assertEqual(output.getvalue(), f"Workflow {run}: Fixture notification.\n")
        row, = self.jobs.history(job)
        self.assertEqual([step["kind"] for step in row["steps"]], ["checkpoint"])

    def test_notification_receipt_prevents_duplicate_after_crash_on_either_side_of_event(self):
        for after, notifications in ((False, True), (True, True), (False, False)):
            with self.subTest(after=after, notifications=notifications), redirect_stdout(io.StringIO()) as output:
                job, run = self.enqueue(NOTICE)
                self.crash_at_event("notify", after=after, notifications=notifications)
                self.assertEqual(self.jobs.resume_run(run), run)
                self.assertTrue(self.jobs.work_once(notifications=True))
                self.assertEqual(output.getvalue(), f"Workflow {run}: Fixture notification.\n" if notifications else "")
                row, = self.jobs.history(job)
                self.assertEqual(row["status"], "done")
                self.assertEqual([step["kind"] for step in row["steps"]], ["checkpoint", "notify", "report"])
                self.assertEqual(row["steps"][1]["evidence"]["result"], {
                    "notification": "stdout_flushed" if notifications else "disabled",
                })

    def test_tampered_notification_receipt_cannot_recover_the_job_event(self):
        job, run = self.enqueue(NOTICE)
        self.crash_at_event("notify")
        with self.sessions.connect() as connection:
            connection.execute("UPDATE workflow_checkpoint_effects SET node = 'different' WHERE run_id = ?", (run,))
        with self.assertRaisesRegex(ValueError, "path could not be verified"):
            self.jobs.resume_run(run)
        row, = self.jobs.history(job)
        self.assertEqual([step["kind"] for step in row["steps"]], ["checkpoint"])

    @patch.dict(os.environ, {"QUARK_CHECKPOINT_FIXTURE_KEY": "fake-key"})
    @patch("quark.kweo_workflow_step.local_request")
    def test_offline_replay_composes_kweo_and_local_receipts_in_either_order(self, request):
        for effects in ((NOTICE, KWEO), (KWEO, NOTICE)):
            with self.subTest(tail=effects[-1]["type"]), redirect_stdout(io.StringIO()) as output:
                request.reset_mock()
                request.side_effect = [
                    {"workflow": {"id": "workflow-1", "revision": 4}},
                    {"run": {"id": "mixed-provider-receipt", "status": "done"}},
                ]
                job, run = self.enqueue(*effects, kweo=True)
                self.crash_at_event(effects[-1]["type"], notifications=True)
                self.assertEqual(self.jobs.resume_run(run), run)
                self.assertTrue(self.jobs.work_once(notifications=True))
                row, = self.jobs.history(job)
                self.assertEqual(row["status"], "done")
                self.assertEqual([step["kind"] for step in row["steps"]],
                                 ["checkpoint", effects[0]["type"], effects[1]["type"], "report"])
                self.assertEqual(output.getvalue(), f"Workflow {run}: Fixture notification.\n")
                self.assertEqual(request.call_count, 2)
