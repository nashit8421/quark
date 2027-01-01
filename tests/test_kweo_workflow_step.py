import io
import json
import os
import unittest
from unittest.mock import patch
from urllib.error import URLError

from quark.kweo_workflow_step import (
    KweoWorkflowFailure,
    kweo_stop_scope,
    kweo_workflow_scope,
    run_kweo_workflow_step,
    stop_kweo_workflow_run,
    validate_kweo_workflow_step,
)


class KweoWorkflowStepTests(unittest.TestCase):
    def setUp(self):
        self.step = {
            "type": "kweo_workflow", "as": "status",
            "workflow": {"name": "Check prices"}, "credential_env": "TEST_KWEO_KEY",
            "expected_version": 4, "params": {"count": 2}, "wait_seconds": 3,
        }
        self.key = "example_test_credential"
        self.attempt = None
        self.writes = []
        self.http = []
        self.responses = []
        self.clock = 0
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {"TEST_KWEO_KEY": self.key}).start()
        patch("urllib.request.OpenerDirector.open", side_effect=self.open).start()
        patch("quark.kweo_workflow_step.monotonic", side_effect=lambda: self.clock).start()
        patch("quark.kweo_workflow_step.sleep", side_effect=self.advance).start()

    def advance(self, seconds):
        self.clock += seconds

    def open(self, request, **options):
        self.http.append((request.get_method(), request.full_url, request.data))
        self.assertEqual(request.get_header("Authorization"), f"Bearer {self.key}")
        self.assertGreater(options["timeout"], 0)
        self.assertLessEqual(options["timeout"], 5)
        self.assertTrue(self.responses, f"Unexpected Kweo request: {request.get_method()} {request.full_url}")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return io.BytesIO(json.dumps(response).encode())

    def claim(self, state):
        if self.attempt is not None:
            return False
        self.write(state)
        return True

    def write(self, state):
        self.writes.append(state.copy())
        self.attempt = state.copy()

    def invoke(self, scope=None, **callbacks):
        return run_kweo_workflow_step(
            self.step, approved_scope=kweo_workflow_scope(self.step) if scope is None else scope,
            **{"load_attempt": lambda: self.attempt, "claim_attempt": self.claim,
               "record_attempt": self.write, "cancelled": lambda: False, **callbacks},
        )

    def lookup(self, **fields):
        self.responses.append({"workflow": {
            "id": "wf_123", "name": "Check prices", "version": 4,
            "schedule": {"cron": "0 6 * * *", "enabled": True}, **fields,
        }})

    def provider_run(self, status, run_id="run_456"):
        self.responses.append({"run": {
            "id": run_id, "status": status, "output": {"private": "should never be exported"},
        }})

    def test_approved_name_resolves_to_id_and_tracks_only_safe_status(self):
        scope = kweo_workflow_scope(self.step)
        self.lookup()
        self.provider_run("running")
        self.provider_run("waiting")
        self.provider_run("done")
        receipts = []

        def launched(run_id):
            receipts.append((run_id, len(self.http), self.attempt["status"]))

        output, message, evidence = self.invoke(scope, on_launch_receipt=launched)
        self.assertEqual((output, message), ("done", "Kweo workflow finished."))
        self.assertEqual(evidence["run_id"], "run_456")
        self.assertEqual(evidence["status"], "done")
        self.assertEqual([state["status"] for state in self.writes], ["dispatching", "active", "active", "done"])
        self.assertEqual([state["provider_status"] for state in self.writes], [None, "running", "waiting", "done"])
        base = "http://127.0.0.1:7333/v1"
        self.assertEqual(self.http, [
            ("GET", f"{base}/workflows/Check%20prices", None),
            ("POST", f"{base}/workflows/wf_123/run", b'{"params": {"count": 2}}'),
            ("GET", f"{base}/workflow-runs/run_456", None),
            ("GET", f"{base}/workflow-runs/run_456", None),
        ])
        self.assertNotIn("should never be exported", json.dumps(self.writes))
        self.assertNotIn(self.key, json.dumps([self.step, scope, self.writes]))
        self.assertEqual(self.invoke(scope, on_launch_receipt=launched), (output, message, evidence))
        self.assertEqual(receipts, [("run_456", 2, "dispatching")])
        self.assertEqual(len(self.http), 4)

    def test_definition_changes_require_fresh_scope_and_no_http(self):
        scope = kweo_workflow_scope(self.step)
        self.step["params"]["count"] = 3
        with self.assertRaisesRegex(ValueError, "Explicit approval"):
            self.invoke(scope)
        self.assertEqual(self.http, [])

    def test_wrong_identity_and_version_never_claim_or_start(self):
        for changed, message in (
            ({"name": "Different"}, "explicitly selected"),
            ({"version": 5}, "version changed"),
            ({"version": None}, "version changed"),
            ({"version": "4"}, "version changed"),
        ):
            with self.subTest(changed=changed):
                self.lookup(**changed)
                with self.assertRaisesRegex(ValueError, message):
                    self.invoke()
        self.assertEqual([request[0] for request in self.http], ["GET"] * 4)
        self.assertIsNone(self.attempt)

    def test_metadata_pin_is_required_when_available_and_revision_is_supported(self):
        self.step["workflow"] = {"id": "wf_123"}
        self.step.pop("expected_version")
        self.lookup()
        with self.assertRaisesRegex(ValueError, "pin the expected value"):
            self.invoke()
        self.step["expected_revision"] = "rev-2"
        self.lookup(revision="rev-2")
        self.provider_run("done")
        self.assertEqual(self.invoke()[0], "done")

    def test_unversioned_lookup_without_pin_and_credential_reference(self):
        self.step.pop("expected_version")
        self.step["credential_ref"] = f"env:{self.step.pop('credential_env')}"
        self.lookup(version=None)
        self.provider_run("done")
        self.assertEqual(self.invoke()[0], "done")

    def test_disconnect_on_start_is_latched_without_retry_or_guessed_id(self):
        self.lookup()
        self.responses.append(URLError(ConnectionResetError()))
        for _ in range(2):
            with self.assertRaises(KweoWorkflowFailure) as raised:
                self.invoke(on_launch_receipt=lambda run_id: self.fail(f"Unexpected receipt: {run_id}"))
            self.assertEqual(raised.exception.evidence["status"], "unknown")
            self.assertEqual(raised.exception.evidence["reason"], "start_unconfirmed")
            self.assertIsNone(raised.exception.evidence["run_id"])
        self.assertEqual([request[0] for request in self.http], ["GET", "POST"])
        self.assertEqual([state["status"] for state in self.writes], ["dispatching", "unknown"])

    def test_failed_receipt_sink_retains_known_id_and_does_not_poll_or_retry(self):
        self.lookup()
        self.provider_run("running")

        def journal_unavailable(run_id):
            raise OSError("Journal temporarily unavailable")

        for _ in range(2):
            with self.assertRaises(KweoWorkflowFailure) as raised:
                self.invoke(on_launch_receipt=journal_unavailable)
            self.assertEqual(raised.exception.evidence["run_id"], "run_456")
            self.assertEqual(raised.exception.evidence["reason"], "receipt_record_failed")
        self.assertEqual(self.attempt["run_id"], "run_456")
        self.assertEqual([request[0] for request in self.http], ["GET", "POST"])

    def test_lost_claim_never_starts_and_recovered_claim_never_restarts(self):
        self.lookup()
        with self.assertRaises(KweoWorkflowFailure) as raised:
            self.invoke(claim_attempt=lambda state: (self.claim(state), False)[1])
        self.assertEqual(raised.exception.evidence["status"], "unknown")
        self.assertEqual(self.attempt["status"], "dispatching")
        with self.assertRaises(KweoWorkflowFailure):
            self.invoke()
        self.assertEqual([request[0] for request in self.http], ["GET"])

    def test_poll_disconnect_and_timeout_preserve_id_and_never_stop(self):
        for timeout in (False, True):
            with self.subTest(timeout=timeout):
                self.attempt = None
                self.clock = 0
                self.lookup()
                self.provider_run("running")
                if timeout:
                    self.provider_run("waiting")
                    self.provider_run("waiting")
                else:
                    self.responses.append(URLError(ConnectionResetError()))
                with self.assertRaises(KweoWorkflowFailure) as raised:
                    self.invoke()
                self.assertEqual(raised.exception.evidence["status"], "unknown")
                self.assertEqual(raised.exception.evidence["run_id"], "run_456")
                self.assertEqual(self.attempt["reason"], "timeout" if timeout else "status_unavailable")
        self.assertFalse(any(url.endswith("/stop") for _, url, _ in self.http))

    def test_mismatched_status_response_cannot_substitute_another_run(self):
        self.lookup()
        self.provider_run("running")
        self.provider_run("done", "other_run")
        with self.assertRaises(KweoWorkflowFailure) as raised:
            self.invoke()
        self.assertEqual(raised.exception.evidence["run_id"], "run_456")
        self.assertEqual(raised.exception.evidence["status"], "unknown")

    def test_local_cancellation_never_stops_provider_without_separate_approval(self):
        self.lookup()
        self.provider_run("running")
        with self.assertRaises(KweoWorkflowFailure):
            self.invoke(cancelled=lambda: self.attempt is not None)
        self.assertEqual(self.attempt["reason"], "local_cancelled")
        scope = kweo_stop_scope(self.step, self.attempt)
        with self.assertRaisesRegex(ValueError, "Explicit approval"):
            stop_kweo_workflow_run(self.step, self.attempt, approved_scope={**scope, "run_id": "other"})
        self.assertEqual([request[0] for request in self.http], ["GET", "POST"])
        self.provider_run("stopped")
        evidence = stop_kweo_workflow_run(self.step, self.attempt, approved_scope=scope)
        self.assertEqual(evidence["status"], "stopped")
        self.assertEqual(self.http[-1], ("POST", "http://127.0.0.1:7333/v1/workflow-runs/run_456/stop", b"{}"))

    def test_provider_failure_is_terminal_and_does_not_export_details(self):
        self.lookup()
        self.provider_run("failed")
        with self.assertRaisesRegex(KweoWorkflowFailure, "status failed") as raised:
            self.invoke()
        self.assertEqual(raised.exception.evidence["status"], "failed")
        self.assertEqual(raised.exception.evidence["provider_status"], "failed")

    def test_invalid_selector_credential_endpoint_and_raw_key_fields(self):
        for invalid in (
            {"workflow": {"name": "../webhooks"}}, {"workflow": {"id": "wf_123", "name": "Check prices"}},
            {"credential_env": "x:injected"}, {"credential_ref": "env:OTHER"},
            {"browser_key": self.key}, {"endpoint": "http://example.test"}, {"wait_seconds": True},
            {"params": {"value": {"from": "workspace_secret"}}},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_kweo_workflow_step({**self.step, **invalid})
        self.assertEqual(self.http, [])
