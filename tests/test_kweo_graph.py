import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from quark.jobs import Jobs
from quark.sessions import Sessions
from quark.webhooks import Hooks


def graph(workspace: Path) -> dict:
    return {
        "version": 1, "name": "Approved browser routine", "workspace": str(workspace), "max_kweo_runs": 1,
        "graph": {"entry": "checkpoint", "nodes": {
            "checkpoint": {"type": "checkpoint", "next": "browser"},
            "browser": {
                "type": "kweo_workflow", "workflow": {"id": "workflow-1"},
                "expected_revision": 4, "credential_env": "QUARK_KWEO_FIXTURE_KEY",
                "params": {"label": "approved literal"}, "as": "receipt_status", "next": "verified",
            },
            "verified": {"type": "require_text", "from": "receipt_status", "contains": "done"},
        }},
    }


class KweoGraphTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name)
        self.state = Sessions(self.workspace / "state")
        self.jobs = Jobs(self.state)
        self.definition = graph(self.workspace)
        environment = patch.dict(os.environ, {"QUARK_KWEO_FIXTURE_KEY": "sample-key-is-not-real"})
        environment.start()
        self.addCleanup(environment.stop)

    @patch("quark.kweo_workflow_step.local_request")
    def test_external_scope_and_occurrence_require_explicit_approval(self, request):
        with self.assertRaisesRegex(ValueError, "explicit approval"):
            self.jobs.add(self.definition, None, None)
        with self.assertRaisesRegex(ValueError, "--kweo-expires-at"):
            self.jobs.add(self.definition, 100, None, approve_external=True)
        identifier = self.jobs.add(self.definition, None, None, approve_external=True)
        with self.assertRaisesRegex(ValueError, "--approve-kweo"):
            self.jobs.enqueue(identifier, 0)
        with self.assertRaisesRegex(ValueError, "Webhook schedules"):
            Hooks(self.state).add("fixture", identifier, "QUARK_KWEO_FIXTURE_KEY", False)
        request.assert_not_called()
        request.side_effect = [
            {"workflow": {"id": "workflow-1", "revision": 4}},
            {"run": {"id": "provider-receipt", "status": "done"}},
        ]
        run_id = self.jobs.enqueue(identifier, 0, approve_kweo=True)
        self.assertTrue(self.jobs.work_once())
        completed, = self.jobs.history(identifier)
        self.assertEqual(completed["status"], "done")
        self.assertEqual(completed["kweo_attempts"][0]["run_id"], "provider-receipt")
        self.assertEqual(completed["kweo_attempts"][0]["status"], "done")
        self.assertNotIn("sample-key-is-not-real", str(completed))
        self.assertEqual(request.call_args_list[1].args[1], "/workflows/workflow-1/run")
        with self.assertRaisesRegex(ValueError, "not replayed"):
            self.jobs.replay(run_id, 0)

    @patch("quark.kweo_workflow_step.sleep")
    @patch("quark.kweo_workflow_step.local_request")
    def test_unknown_outcome_retains_receipt_and_blocks_unacknowledged_retry(self, request, sleep):
        request.side_effect = [
            {"workflow": {"id": "workflow-1", "revision": 4}},
            {"run": {"id": "receipt-unknown", "status": "running"}},
            ConnectionError("disconnected"),
        ]
        identifier = self.jobs.add(self.definition, None, None, approve_external=True)
        run_id = self.jobs.enqueue(identifier, 0, approve_kweo=True)
        self.assertTrue(self.jobs.work_once())
        failed, = Jobs(self.state).history(identifier)
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["kweo_attempts"][0]["run_id"], "receipt-unknown")
        self.assertEqual(failed["kweo_attempts"][0]["status"], "unknown")
        with self.assertRaisesRegex(ValueError, "unconfirmed"):
            self.jobs.enqueue(identifier, 0, approve_kweo=True)
        self.assertEqual(request.call_count, 3)
        new_id = self.jobs.enqueue(identifier, 0, approve_kweo=True, acknowledge_kweo=(run_id,))
        self.assertNotEqual(run_id, new_id)
        self.jobs.cancel(new_id)
        self.jobs.enqueue(identifier, 0, approve_kweo=True)
        old = next(row for row in self.jobs.history(identifier) if row["id"] == run_id)
        self.assertIsNotNone(old["kweo_acknowledged_at"])

    @patch("quark.kweo_workflow_step.local_request")
    def test_interruption_before_launch_claim_resumes_sequential_and_parallel(self, request):
        for parallel in (False, True):
            with self.subTest(parallel=parallel):
                definition = graph(self.workspace)
                nodes = definition["graph"]["nodes"]
                if parallel:
                    browser = nodes.pop("browser")
                    del browser["next"]
                    nodes.pop("verified")
                    nodes["browser"] = {
                        "type": "parallel", "allow_effects": True, "checkpoint_effects": True,
                        "branches": {
                            "launch": {"entry": "run", "nodes": {"run": browser}},
                            "report": {"entry": "done", "nodes": {
                                "done": {"type": "report", "message": "Other branch."},
                            }},
                        },
                    }
                request.reset_mock()
                request.side_effect = [
                    KeyboardInterrupt(),
                    {"workflow": {"id": "workflow-1", "revision": 4}},
                    {"run": {"id": "receipt-after-resume", "status": "done"}},
                ]
                identifier = self.jobs.add(definition, None, None, approve_external=True)
                run_id = self.jobs.enqueue(identifier, 0, approve_kweo=True)
                with self.assertRaises(KeyboardInterrupt):
                    self.jobs.work_once()
                self.assertNotIn("kweo_attempts", self.jobs.history(identifier)[0])
                self.assertEqual(self.jobs.resume_run(run_id), run_id)
                self.assertTrue(self.jobs.work_once())
                self.assertEqual(self.jobs.history(identifier)[0]["status"], "done")
                self.assertEqual([call.args[1] for call in request.call_args_list], [
                    "/workflows/workflow-1", "/workflows/workflow-1", "/workflows/workflow-1/run",
                ])

    @patch("quark.kweo_workflow_step.sleep")
    @patch("quark.kweo_workflow_step.local_request")
    def test_launch_status_and_provider_id_are_durable_before_first_poll(self, request, _sleep):
        identifier = self.jobs.add(self.definition, None, None, approve_external=True)
        run_id = self.jobs.enqueue(identifier, 0, approve_kweo=True)

        def respond(*args):
            if args[1] == "/workflows/workflow-1":
                return {"workflow": {"id": "workflow-1", "revision": 4}}
            if args[1] == "/workflows/workflow-1/run":
                return {"run": {"id": "saved-run", "status": "running"}}
            with self.state.connect() as connection:
                row = connection.execute("""
                    SELECT receipt_id, state FROM workflow_kweo_attempts WHERE run_id = ?
                """, (run_id,)).fetchone()
            evidence = json.loads(row["state"])
            self.assertEqual(row["receipt_id"], "saved-run")
            self.assertEqual((evidence["run_id"], evidence["provider_status"]), ("saved-run", "running"))
            raise KeyboardInterrupt

        request.side_effect = respond
        with self.assertRaises(KeyboardInterrupt):
            self.jobs.work_once()
        request.side_effect = None
        request.return_value = {"run": {"id": "saved-run", "status": "done"}}
        self.assertEqual(self.jobs.resume_run(run_id, refresh_kweo=True), run_id)
        self.assertTrue(self.jobs.work_once())
        self.assertEqual(self.jobs.history(identifier)[0]["status"], "done")
        self.assertEqual([call.args[1] for call in request.call_args_list], [
            "/workflows/workflow-1", "/workflows/workflow-1/run",
            "/workflow-runs/saved-run", "/workflow-runs/saved-run",
        ])

    @patch("quark.kweo_workflow_step.local_request")
    def test_lost_launch_response_is_reconciled_with_the_id_saved_before_post(self, request):
        identifier = self.jobs.add(self.definition, None, None, approve_external=True)
        run_id = self.jobs.enqueue(identifier, 0, approve_kweo=True)
        requested = None
        actual_workflow = "unrelated"

        def provider(_client, path, _deadline, body=None):
            nonlocal requested
            if path == "/workflows/workflow-1":
                return {"workflow": {"id": "workflow-1", "revision": 4}, "requested_run_id": True}
            if path == "/workflows/workflow-1/run-with-id":
                requested = body["run_id"]
                self.assertRegex(requested, r"^quark_[0-9a-f]{32}$")
                with self.state.connect() as connection:
                    state = connection.execute("""
                        SELECT state FROM workflow_kweo_attempts WHERE run_id = ?
                    """, (run_id,)).fetchone()["state"]
                self.assertEqual(json.loads(state)["requested_run_id"], requested)
                raise ConnectionError("Provider started the workflow but its response was lost.")
            self.assertIsNone(body)
            self.assertEqual(path, f"/workflow-runs/{requested}")
            return {"run": {"id": requested, "workflow": {"id": actual_workflow}, "status": "done"}}

        request.side_effect = provider
        self.assertTrue(self.jobs.work_once())
        with self.assertRaisesRegex(ValueError, "requested run ID and workflow"):
            self.jobs.resume_run(run_id, refresh_kweo=True)
        actual_workflow = "workflow-1"
        self.assertEqual(self.jobs.resume_run(run_id, refresh_kweo=True), run_id)
        self.assertTrue(self.jobs.work_once())
        completed, = self.jobs.history(identifier)
        self.assertEqual(completed["status"], "done")
        self.assertEqual(completed["kweo_attempts"][0]["run_id"], requested)
        self.assertEqual([call.args[1] for call in request.call_args_list], [
            "/workflows/workflow-1", "/workflows/workflow-1/run-with-id",
            f"/workflow-runs/{requested}", f"/workflow-runs/{requested}",
        ])

    @patch("quark.kweo_workflow_step.local_request")
    def test_crash_after_durable_launch_intent_cannot_be_checkpoint_resumed(self, request):
        request.side_effect = [{"workflow": {"id": "workflow-1", "revision": 4}}, KeyboardInterrupt()]
        identifier = self.jobs.add(self.definition, None, None, approve_external=True)
        run_id = self.jobs.enqueue(identifier, 0, approve_kweo=True)
        with self.assertRaises(KeyboardInterrupt):
            self.jobs.work_once()
        result, = self.jobs.history(identifier)
        self.assertEqual(result["status"], "interrupted")
        self.assertEqual(result["kweo_attempts"][0]["status"], "unknown")
        self.assertIsNone(result["kweo_attempts"][0]["run_id"])
        with self.assertRaisesRegex(ValueError, "without a confirmed successful outcome"):
            self.jobs.resume_run(run_id)

    @patch("quark.kweo_workflow_step.local_request")
    def test_recovers_completed_kweo_step_after_worker_exit_before_step_record(self, request):
        request.side_effect = [
            {"workflow": {"id": "workflow-1", "revision": 4}},
            {"run": {"id": "durable-provider-id", "status": "done"}},
        ]
        identifier = self.jobs.add(self.definition, None, None, approve_external=True)
        run_id = self.jobs.enqueue(identifier, 0, approve_kweo=True)

        from quark.jobs import execute_workflow

        def fail_before_record(workflow, inputs, record, cancelled, reads, **kwargs):
            def record_or_interrupt(index, kind, detail, evidence):
                if kind == "kweo_workflow":
                    raise KeyboardInterrupt
                record(index, kind, detail, evidence)

            return execute_workflow(workflow, inputs, record_or_interrupt, cancelled, reads, **kwargs)

        with patch("quark.jobs.execute_workflow", side_effect=fail_before_record), self.assertRaises(KeyboardInterrupt):
            self.jobs.work_once()
        self.assertEqual(self.jobs.resume_run(run_id), run_id)
        self.assertTrue(self.jobs.work_once())
        row, = self.jobs.history(identifier)
        self.assertEqual((row["id"], row["status"]), (run_id, "done"))
        self.assertEqual([step["kind"] for step in row["steps"]], ["checkpoint", "kweo_workflow", "require_text"])
        self.assertEqual(request.call_count, 2)

    @patch("quark.kweo_workflow_step.local_request")
    def test_unknown_tail_can_resume_after_explicit_read_only_refresh(self, request):
        request.side_effect = [
            {"workflow": {"id": "workflow-1", "revision": 4}},
            {"run": {"id": "durable-provider-id", "status": "unexpected"}},
            {"run": {"id": "different-id", "status": "done"}},
            {"run": {"id": "durable-provider-id", "status": "done"}},
        ]
        identifier = self.jobs.add(self.definition, None, None, approve_external=True)
        run_id = self.jobs.enqueue(identifier, 0, approve_kweo=True)
        self.assertTrue(self.jobs.work_once())
        with self.assertRaises(ValueError):
            self.jobs.resume_run(run_id)
        self.assertEqual(request.call_count, 2)
        # The provider run ID can survive in the attempt even if writing
        # the dedicated launch receipt failed.
        with self.jobs.sessions.connect() as connection:
            connection.execute("UPDATE workflow_kweo_attempts SET receipt_id = NULL WHERE run_id = ?", (run_id,))
        with self.assertRaises(ValueError):
            self.jobs.resume_run(run_id, refresh_kweo=True)
        self.assertEqual(self.jobs.history(identifier)[0]["status"], "failed")
        self.assertEqual(self.jobs.resume_run(run_id, refresh_kweo=True), run_id)
        self.assertTrue(self.jobs.work_once())
        self.assertEqual(self.jobs.history(identifier)[0]["status"], "done")
        self.assertEqual([(call.args[1], len(call.args)) for call in request.call_args_list[2:]],
                         [("/workflow-runs/durable-provider-id", 3)] * 2)

    @patch("quark.kweo_workflow_step.local_request")
    def test_scheduled_checkpoint_reuses_receipt_even_when_schedule_budget_is_spent(self, request):
        request.side_effect = [
            {"workflow": {"id": "workflow-1", "revision": 4, "schedule": None, "trigger": None}},
            {"run": {"id": "timed-receipt", "status": "done"}},
        ]
        now = int(time.time())
        identifier = self.jobs.add(self.definition, now, None,
                                   approve_external=True, kweo_expires_at=now + 60)
        from quark.jobs import execute_workflow

        def fail_after_record(workflow, inputs, record, cancelled, reads, **kwargs):
            def record_or_interrupt(index, kind, detail, evidence):
                record(index, kind, detail, evidence)
                if kind == "kweo_workflow":
                    raise KeyboardInterrupt

            return execute_workflow(workflow, inputs, record_or_interrupt, cancelled, reads, **kwargs)

        with patch("quark.jobs.execute_workflow", side_effect=fail_after_record), self.assertRaises(KeyboardInterrupt):
            self.jobs.work_once()
        interrupted, = self.jobs.history(identifier)
        self.assertEqual(interrupted["origin"], "schedule")
        self.assertEqual(self.jobs.list_jobs()[0]["kweo_schedule_remaining"], 0)
        self.jobs.resume_run(interrupted["id"])
        self.assertTrue(self.jobs.work_once())
        done, = self.jobs.history(identifier)
        self.assertEqual((done["id"], done["status"]), (interrupted["id"], "done"))
        self.assertEqual(request.call_count, 2)

    @patch("quark.kweo_workflow_step.local_request")
    def test_resume_combines_confirmed_notification_and_kweo_evidence(self, request):
        from quark.jobs import execute_workflow

        for interrupted_kind in ("notify", "kweo_workflow"):
            with self.subTest(interrupted_kind=interrupted_kind):
                request.reset_mock()
                request.side_effect = [
                    {"workflow": {"id": "workflow-1", "revision": 4}},
                    {"run": {"id": "mixed-receipt", "status": "done"}},
                ]
                definition = graph(self.workspace)
                nodes = definition["graph"]["nodes"]
                if interrupted_kind == "kweo_workflow":
                    nodes["checkpoint"]["next"] = "notify"
                    nodes["notify"] = {"type": "notify", "message": "Fixture only.", "next": "browser"}
                else:
                    nodes["browser"]["next"] = "notify"
                    nodes["notify"] = {"type": "notify", "message": "Fixture only.", "next": "verified"}
                identifier = self.jobs.add(definition, None, None, approve_external=True)
                run_id = self.jobs.enqueue(identifier, 0, approve_kweo=True)

                def interrupt_before_event(workflow, inputs, record, cancelled, reads, **kwargs):
                    def record_or_interrupt(index, kind, detail, evidence):
                        if kind == interrupted_kind:
                            raise KeyboardInterrupt
                        record(index, kind, detail, evidence)

                    return execute_workflow(workflow, inputs, record_or_interrupt, cancelled, reads, **kwargs)

                with redirect_stdout(StringIO()) as stdout:
                    with patch("quark.jobs.execute_workflow", side_effect=interrupt_before_event):
                        with self.assertRaises(KeyboardInterrupt):
                            self.jobs.work_once(notifications=True)
                    self.jobs.resume_run(run_id)
                    self.assertTrue(self.jobs.work_once(notifications=True))
                self.assertEqual(stdout.getvalue().count("Fixture only."), 1)
                completed, = self.jobs.history(identifier)
                self.assertEqual(completed["status"], "done")
                self.assertEqual(request.call_count, 2)
