import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from quark.checkpoint_kweo import ensure_checkpoint_kweo_table, mark_checkpoint_kweo_intent, prepare_checkpoint_kweo
from quark.kweo import PROVENANCE
from quark.kweo_workflow_step import KWEO_WORKFLOW_STEP, kweo_workflow_scope, require_approval
from quark.workflow_kweo import ensure_tables
from quark.workflows import execute_workflow, validate_definition


class KweoCheckpointTests(unittest.TestCase):
    def setUp(self):
        workspace = self.enterContext(tempfile.TemporaryDirectory())
        self.kweo_step = {
            "type": KWEO_WORKFLOW_STEP, "workflow": {"id": "workflow-1"}, "expected_revision": 3,
            "credential_env": "TEST_KWEO_KEY", "as": "status", "next": "output",
        }
        self.workflow = validate_definition({
            "version": 1, "name": "Kweo checkpoint", "workspace": str(Path(workspace).resolve()),
            "max_kweo_runs": 1,
            "inputs": {"choose_kweo": {"type": "boolean"}},
            "graph": {"entry": "before", "nodes": {
                "before": {"type": "checkpoint", "next": "choose"},
                "choose": {"type": "branch", "condition": {"from": "choose_kweo", "equals": True},
                           "then": "kweo", "else": "skip"},
                "skip": {"type": "report", "message": "Skipped."},
                "kweo": self.kweo_step,
                "output": {"type": "report_value", "from": "status"},
            }},
        })
        self.inputs = {"choose_kweo": True}
        self.prefix = [("checkpoint", "before", None), ("branch", "choose", True)]
        self.receipt_id = "provider-run-1"
        scope = kweo_workflow_scope(self.kweo_step)
        self.receipt = {
            **PROVENANCE, "schedule_owner": "Kweo", "approval_sha256": require_approval(scope, scope),
            "workflow_id": "workflow-1", "run_id": self.receipt_id, "status": "done",
            "provider_status": "done",
        }
        self.connection = sqlite3.connect(":memory:")
        self.addCleanup(self.connection.close)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript("""
            CREATE TABLE job_runs (id TEXT PRIMARY KEY, job_id TEXT, origin TEXT, revision INTEGER,
                status TEXT, cancel_requested INTEGER, recorded_step INTEGER, effect_started INTEGER, inputs TEXT,
                kweo_schedule_generation TEXT);
            CREATE TABLE job_events (run_id TEXT, step INTEGER, kind TEXT, detail TEXT, evidence TEXT,
                PRIMARY KEY (run_id, step));
        """)
        ensure_tables(self.connection)
        ensure_checkpoint_kweo_table(self.connection)
        self.connection.execute(
            "INSERT INTO job_runs VALUES ('run', 'job', 'manual', 4, 'running', 0, 2, 0, ?, NULL)",
            (json.dumps(self.inputs),),
        )
        self.connection.execute("INSERT INTO workflow_kweo_approvals VALUES ('job', 4, ?)", (json.dumps([scope]),))

    def interrupted(self, recorded_step=2):
        self.connection.execute("UPDATE job_runs SET status = 'interrupted', recorded_step = ?", (recorded_step,))

    def put_intent(self, node="kweo"):
        self.assertTrue(mark_checkpoint_kweo_intent(self.connection, "run", 3, node))

    def put_attempt(self, *, node="kweo", **changes):
        state = {**self.receipt, **changes}
        self.connection.execute(
            "INSERT INTO workflow_kweo_attempts VALUES ('run', ?, ?, ?)",
            (node, json.dumps(state), self.receipt_id),
        )

    def plan(self, prefix=None):
        run = self.connection.execute("SELECT * FROM job_runs").fetchone()
        return prepare_checkpoint_kweo(self.connection, run, self.workflow, self.prefix if prefix is None else prefix)

    def test_recovered_receipt_records_once_and_continues_with_only_done(self):
        self.put_intent()
        self.put_attempt()
        self.interrupted()
        prefix, reconstruct = self.plan()
        row = self.connection.execute("SELECT step, kind, evidence FROM job_events").fetchone()
        self.assertEqual((row["step"], row["kind"]), (3, KWEO_WORKFLOW_STEP))
        self.assertEqual(json.loads(row["evidence"]), {"node": "kweo", "status": "done", "result": self.receipt})
        self.assertEqual(self.connection.execute("SELECT recorded_step FROM job_runs").fetchone()[0], 3)
        self.assertEqual(self.plan(prefix)[0], prefix)
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM job_events").fetchone()[0], 1)

        record = Mock()
        forbidden = Mock(side_effect=AssertionError("Unexpected external action"))
        execute_workflow(
            self.workflow, self.inputs, record, lambda: False, checkpoint_prefix=prefix,
            checkpoint_kweo=reconstruct, before_effect=forbidden, before_kweo_effect=forbidden,
            external_kweo=forbidden,
        )
        forbidden.assert_not_called()
        record.assert_called_once()
        index, kind, detail, evidence = record.call_args.args
        self.assertEqual((index, kind, detail, evidence["result"]), (4, "report_value", "done", "done"))

    def test_intent_alone_and_unmarked_attempt_are_not_proof(self):
        self.put_intent()
        self.interrupted()
        with self.assertRaisesRegex(ValueError, "matching checkpoint intent and receipt"):
            self.plan()
        self.connection.execute("DELETE FROM workflow_checkpoint_kweo_intents")
        self.put_attempt()
        with self.assertRaisesRegex(ValueError, "matching checkpoint intent and receipt"):
            self.plan()

    def test_only_confirmed_successful_and_scope_matched_evidence_is_accepted(self):
        self.put_intent()
        self.interrupted()
        for changes in (
            {"status": "active", "provider_status": "running"},
            {"status": "unknown", "provider_status": "done", "reason": "receipt_record_failed"},
            {"status": "failed", "provider_status": "failed"},
            {"status": "stopped", "provider_status": "stopped"},
            {"provider_status": "waiting"},
            {"run_id": "other-provider-id"},
            {"workflow_id": "different-workflow"},
            {"approval_sha256": "0" * 64},
            {"provider_output": "discard this"},
        ):
            with self.subTest(changes=changes):
                self.put_attempt(**changes)
                with self.assertRaises(ValueError):
                    self.plan()
                self.connection.execute("DELETE FROM workflow_kweo_attempts")
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM job_events").fetchone()[0], 0)

    def test_pinned_revision_requires_its_own_approval(self):
        self.put_intent()
        self.put_attempt()
        self.interrupted()
        self.connection.execute("UPDATE workflow_kweo_approvals SET revision = 5")
        with self.assertRaisesRegex(ValueError, "pinned revision"):
            self.plan()

    def test_recorded_kweo_result_must_match_its_journal(self):
        self.put_intent()
        self.put_attempt()
        self.interrupted(recorded_step=3)
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.plan([*self.prefix, (KWEO_WORKFLOW_STEP, "kweo", {**self.receipt, "run_id": "another-id"})])

    def test_valid_receipt_does_not_recover_an_unselected_node(self):
        self.put_intent()
        self.put_attempt()
        self.interrupted()
        self.connection.execute("UPDATE job_runs SET inputs = ?", (json.dumps({"choose_kweo": False}),))
        with self.assertRaisesRegex(ValueError, "path could not be verified"):
            self.plan([("checkpoint", "before", None), ("branch", "choose", False)])
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM job_events").fetchone()[0], 0)

    def test_no_checkpoint_or_unrelated_effect_start_still_blocks(self):
        self.put_intent()
        self.put_attempt()
        self.interrupted()
        self.connection.execute("UPDATE job_runs SET effect_started = 1")
        with self.assertRaisesRegex(ValueError, "notification or connector"):
            self.plan()
        self.connection.execute("UPDATE job_runs SET effect_started = 0")
        with self.assertRaisesRegex(ValueError, "no recorded checkpoint"):
            self.plan([("report", "skipped", ""), self.prefix[1]])

    def test_execution_cannot_replace_proof_with_a_live_connector(self):
        forbidden = Mock(side_effect=AssertionError("Unexpected external action"))
        prefix = [*self.prefix, (KWEO_WORKFLOW_STEP, "kweo", self.receipt)]
        with self.assertRaisesRegex(ValueError, "path could not be verified"):
            execute_workflow(
                self.workflow, self.inputs, forbidden, lambda: False,
                checkpoint_prefix=prefix, external_kweo=forbidden,
            )
        forbidden.assert_not_called()


if __name__ == "__main__":
    unittest.main()
