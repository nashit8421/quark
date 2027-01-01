import hmac
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from quark.jobs import Jobs
from quark.sessions import Sessions
from quark.webhooks import HookFailure, Hooks
from quark.workflows_schedule import cron_schedule


class KweoSchedulingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name)
        self.jobs = Jobs(Sessions(self.workspace / "state"))
        self.definition = {
            "version": 1, "name": "Timed browser routine", "workspace": str(self.workspace), "max_kweo_runs": 1,
            "graph": {"entry": "start", "nodes": {
                "start": {
                    "type": "kweo_workflow", "workflow": {"id": "workflow-1"}, "expected_revision": 4,
                    "credential_env": "QUARK_KWEO_FIXTURE_KEY", "as": "receipt_status",
                },
            }},
        }
        self.now = 600
        clock = patch("quark.jobs.time.time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        environment = patch.dict(os.environ, {"QUARK_KWEO_FIXTURE_KEY": "sample-key-is-not-real"})
        environment.start()
        self.addCleanup(environment.stop)
        request = patch("quark.kweo_workflow_step.local_request")
        self.request = request.start()
        self.addCleanup(request.stop)
        self.first = 660
        self.expires = 1200

    def schedule(self, interval=None, *, cron=None, **overrides):
        options = {"approve_external": True, "kweo_expires_at": self.expires, **overrides}
        if cron is not None:
            options.update(cron=cron, zone="UTC")
            at = cron_schedule(cron, "UTC").next(self.now)
        else:
            at = self.first
        return self.jobs.add(self.definition, at, interval, **options)

    def lookup(self, **metadata):
        return {"workflow": {"id": "workflow-1", "revision": 4, "schedule": None, "trigger": None, **metadata}}

    @staticmethod
    def receipt(status="done"):
        return {"run": {"id": "provider-receipt", "status": status}}

    def test_one_time_approval_does_not_authorize_manual_run(self):
        job = self.schedule()
        with self.assertRaisesRegex(ValueError, "--approve-kweo"):
            self.jobs.enqueue(job, self.now)
        self.assertFalse(self.jobs.work_once())
        self.request.assert_not_called()
        self.now = self.first
        self.request.side_effect = [self.lookup(), self.receipt()]
        self.assertTrue(self.jobs.work_once())
        self.assertFalse(Jobs(self.jobs.sessions).work_once())
        run, = self.jobs.history(job)
        self.assertEqual((run["origin"], run["status"]), ("schedule", "done"))
        self.assertEqual(run["kweo_attempts"][0]["run_id"], "provider-receipt")
        self.assertEqual(run["kweo_attempts"][0]["schedule_owner"], "Quark")
        listing, = self.jobs.list_jobs()
        self.assertFalse(listing["enabled"])
        self.assertEqual(listing["kweo_schedule_remaining"], 0)

    def test_one_time_schedule_does_not_consume_separate_manual_approval(self):
        job = self.schedule()
        self.jobs.enqueue(job, self.now, approve_kweo=True)
        self.request.side_effect = [self.lookup(), self.receipt(), self.lookup(), self.receipt()]
        self.assertTrue(self.jobs.work_once())
        self.assertEqual(self.jobs.list_jobs()[0]["kweo_schedule_remaining"], 1)
        self.now = self.first
        self.assertTrue(self.jobs.work_once())
        self.assertEqual([run["origin"] for run in self.jobs.history(job)], ["schedule", "manual"])

    def test_provider_schedule_trigger_and_unverified_revision_fail_before_claim(self):
        cases = [
            (self.lookup(schedule="0 6 * * *"), "Kweo schedule"),
            (self.lookup(schedule={"cron": "0 6 * * *", "enabled": True}), "Kweo schedule"),
            (self.lookup(schedule={"cron": "0 6 * * *", "enabled": 0}), "Kweo schedule"),
            (self.lookup(trigger={"kind": "webhook"}), "Kweo trigger"),
            (self.lookup(trigger={"kind": "file-watch"}), "Kweo trigger"),
            (self.lookup(trigger={"kind": "page-condition"}), "Kweo trigger"),
            ({"workflow": {"id": "workflow-1", "revision": 4, "schedule": None}}, "schedule and trigger"),
            (self.lookup(revision=None), "revision changed"),
            (self.lookup(revision=5), "revision changed"),
        ]
        for response, reason in cases:
            with self.subTest(response=response):
                self.now = self.first - 1
                job = self.schedule()
                self.request.reset_mock()
                self.request.return_value = response
                self.now = self.first
                self.assertTrue(self.jobs.work_once())
                run, = self.jobs.history(job)
                self.assertEqual(run["status"], "failed")
                self.assertIn(reason, run["detail"])
                self.assertNotIn("kweo_attempts", run)
                self.request.assert_called_once()

    def test_interval_is_bounded_and_uses_existing_coalescing(self):
        with self.assertRaisesRegex(ValueError, "--kweo-max-occurrences"):
            self.schedule(60)
        job = self.schedule(60, kweo_max_occurrences=2)
        self.request.side_effect = [
            self.lookup(schedule={"cron": "0 6 * * *", "enabled": False}), self.receipt(),
            self.lookup(), self.receipt(),
        ]
        self.now = self.first + 130
        self.assertTrue(self.jobs.work_once())
        self.assertFalse(self.jobs.work_once())
        self.now += 60
        self.assertTrue(self.jobs.work_once())
        self.now += 60
        self.assertFalse(self.jobs.work_once())
        runs = self.jobs.history(job)
        self.assertEqual(len(runs), 2)
        self.assertTrue(all(run["status"] == "done" for run in runs))
        self.assertEqual(self.request.call_count, 4)

    def test_cron_expiry_disables_future_occurrences_with_unused_budget(self):
        self.expires = 720
        job = self.schedule(cron="* * * * *", kweo_max_occurrences=2)
        self.request.side_effect = [self.lookup(), self.receipt()]
        self.now = 660
        self.assertTrue(self.jobs.work_once())
        self.now = 720
        self.assertFalse(self.jobs.work_once())
        listing, = self.jobs.list_jobs()
        self.assertEqual(listing["id"], job)
        self.assertFalse(listing["enabled"])
        self.assertEqual(listing["kweo_schedule_remaining"], 1)

    def test_expired_while_checking_provider_does_not_claim_or_post(self):
        job = self.schedule()
        self.now = self.first

        def expired(*_):
            self.now = self.expires
            return self.lookup()

        self.request.side_effect = expired
        self.assertTrue(self.jobs.work_once())
        run, = self.jobs.history(job)
        self.assertIn("unexpired approval", run["detail"])
        self.assertNotIn("kweo_attempts", run)
        self.request.assert_called_once()

    def test_unknown_scheduled_attempt_blocks_dispatch_even_after_reschedule(self):
        job = self.schedule(60, kweo_max_occurrences=2)
        self.now = self.first
        self.request.side_effect = [self.lookup(), ConnectionResetError()]
        self.assertTrue(self.jobs.work_once())
        run, = self.jobs.history(job)
        self.assertEqual(run["kweo_attempts"][0]["status"], "unknown")
        self.jobs.reschedule(job, self.first + 60, 60, approve_external=True,
                             kweo_max_occurrences=2, kweo_expires_at=self.expires)
        self.now += 60
        self.assertFalse(self.jobs.work_once())
        with self.assertRaisesRegex(ValueError, "unconfirmed"):
            self.jobs.enqueue(job, self.now, approve_kweo=True)
        self.assertEqual(self.request.call_count, 2)
        acknowledged = self.jobs.enqueue(job, self.now, approve_kweo=True, acknowledge_kweo=(run["id"],))
        self.jobs.cancel(acknowledged)
        self.request.side_effect = [self.lookup(), self.receipt()]
        self.assertTrue(self.jobs.work_once())

    def test_two_workers_can_claim_only_one_and_second_job_cannot_add_duplicate(self):
        job = self.schedule(60, kweo_max_occurrences=3)
        with self.assertRaisesRegex(ValueError, "already has a schedule"):
            self.schedule()
        self.jobs.enable(job, False)
        with self.assertRaisesRegex(ValueError, "already has a schedule"):
            self.schedule()
        self.jobs.enable(job, True)
        self.now = self.first
        with ThreadPoolExecutor(2) as workers:
            claims = list(workers.map(self.jobs.claim_next, [self.now, self.now]))
        self.assertEqual(sum(claim is not None for claim in claims), 1)
        self.assertEqual(self.jobs.list_jobs()[0]["kweo_schedule_remaining"], 2)

    def test_other_job_unknown_attempt_does_not_starve_unrelated_schedule(self):
        manual = self.jobs.add(self.definition, None, None, approve_external=True)
        self.jobs.enqueue(manual, self.now, approve_kweo=True)
        self.request.side_effect = [self.lookup(), ConnectionResetError()]
        self.assertTrue(self.jobs.work_once())
        self.schedule()
        ordinary = {"version": 1, "name": "Ordinary job", "workspace": str(self.workspace),
                    "graph": {"entry": "start", "nodes": {"start": {"type": "checkpoint"}}}}
        other = self.jobs.add(ordinary, self.first, None)
        self.now = self.first
        self.assertTrue(self.jobs.work_once())
        self.assertFalse(self.jobs.work_once())
        run, = self.jobs.history(other)
        self.assertEqual(run["status"], "done")
        self.assertEqual(self.request.call_count, 2)

    def test_reschedule_and_revise_require_new_approval(self):
        job = self.schedule()
        with self.assertRaisesRegex(ValueError, "explicit approval"):
            self.jobs.reschedule(job, self.first + 30, None, kweo_expires_at=self.expires)
        with self.assertRaisesRegex(ValueError, "--kweo-expires-at"):
            self.jobs.change_revision(job, definition=self.definition, approve=True)
        self.now = self.first

        def revised(*_):
            self.jobs.reschedule(job, self.first + 30, None, approve_external=True, kweo_expires_at=self.expires)
            self.jobs.change_revision(job, definition=self.definition, approve=True, kweo_expires_at=self.expires)
            return self.lookup()

        self.request.side_effect = revised
        self.assertTrue(self.jobs.work_once())
        run, = self.jobs.history(job)
        self.assertEqual(run["status"], "cancelled")
        self.assertNotIn("kweo_attempts", run)
        self.request.assert_called_once()
        self.now = self.first + 30
        self.request.side_effect = [self.lookup(), self.receipt()]
        self.assertTrue(self.jobs.work_once())
        latest, _ = self.jobs.history(job)
        self.assertEqual((latest["revision"], latest["status"]), (2, "done"))

    def test_preexisting_signed_hook_cannot_trigger_revised_kweo_graph(self):
        ordinary = {"version": 1, "name": "Ordinary job", "workspace": str(self.workspace),
                    "graph": {"entry": "start", "nodes": {"start": {"type": "checkpoint"}}}}
        job = self.jobs.add(ordinary, None, None)
        hooks = Hooks(self.jobs.sessions)
        secret = "some-secret-for-the-test-only-long-enough"
        with patch.dict(os.environ, {"QUARK_TEST_HOOK": secret}):
            hooks.add("fixture", job, "QUARK_TEST_HOOK", True)
            self.jobs.change_revision(job, definition=self.definition, approve=True)
            body = json.dumps({"event_id": "7631835d-cf90-44e6-a117-7bebb9d205d9"}).encode()
            sig = hmac.digest(secret.encode(), f"fixture.{self.now}.".encode() + body, "sha256").hex()
            with self.assertRaisesRegex(HookFailure, "not eligible"):
                hooks.accept("fixture", body, str(self.now), sig)
        self.request.assert_not_called()
