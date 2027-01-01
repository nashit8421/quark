import copy
import io
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from quark.jobs import Jobs, jobs_cli, load_workflow, parse_schedule, utc_string
from quark.sessions import Sessions
from quark.workflows import validate_definition
from quark.workflows_schedule import Cron
from quark.workspace import read_file


GRAPH = {
    "version": 1,
    "name": "Review fixture",
    "workspace": "workspace",
    "inputs": {"enabled": {"type": "boolean", "default": True}},
    "max_steps": 9,
    "graph": {
        "entry": "enabled",
        "nodes": {
            "enabled": {
                "type": "branch", "condition": {"from": "enabled", "equals": True},
                "then": "read", "else": "fallback",
            },
            "read": {"type": "read", "path": "sample.txt", "as": "content", "next": "match"},
            "match": {
                "type": "branch", "condition": {"from": "content", "contains": "READY"},
                "then": "reviews", "else": "fallback",
            },
            "reviews": {
                "type": "repeat", "times": 2, "next": "done",
                "body": {
                    "entry": "check",
                    "nodes": {
                        "check": {"type": "require_text", "from": "content", "contains": "READY", "next": "mark"},
                        "mark": {"type": "checkpoint"},
                    },
                },
            },
            "done": {"type": "report", "message": "Review complete."},
            "fallback": {"type": "report", "message": "Review unavailable."},
        },
    },
}


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.source = self.workspace / "sample.txt"
        self.source.write_text("READY: confidential fixture", encoding="utf-8")
        self.state = self.root / "state"
        self.path = self.root / "workflow.json"
        self.path.write_text(json.dumps(GRAPH), encoding="utf-8")

    def cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(jobs_cli(list(args), self.state), 0)
        return out.getvalue().strip()

    def test_cli_graph_preview_branches_and_bounded_repeat(self):
        preview = json.loads(self.cli("add", str(self.path)))
        self.assertEqual(preview["trigger"], {"type": "manual"})
        self.assertEqual(preview["permissions"], ["read_workspace"])
        self.assertEqual(preview["input_values"], {"enabled": True})
        self.assertNotIn("id", preview)
        self.assertFalse(self.state.exists())
        job_id = json.loads(self.cli("add", str(self.path), "--approve"))["id"]
        positive = self.cli("run", job_id)
        negative = self.cli("run", job_id, "--inputs", '{"enabled": false}')
        self.cli("work-once")
        self.cli("work-once")
        history = {run["id"]: run for run in json.loads(self.cli("history", job_id))}
        self.assertEqual(history[positive]["status"], "done")
        self.assertEqual(history[positive]["model_calls"], 0)
        self.assertEqual([step["evidence"]["node"] for step in history[positive]["steps"]], [
            "enabled", "read", "match", "reviews", "reviews[1]/check", "reviews[1]/mark",
            "reviews[2]/check", "reviews[2]/mark", "done",
        ])
        self.assertEqual([step["kind"] for step in history[negative]["steps"]], ["branch", "report"])
        self.assertEqual(history[negative]["steps"][-1]["detail"], "Review unavailable.")
        self.assertNotIn("confidential fixture", json.dumps(history))
        with self.assertRaisesRegex(ValueError, "boolean"):
            self.cli("run", job_id, "--inputs", '{"enabled": 1}')

    def test_validation_rejects_cycles_ambiguous_outputs_and_unsafe_steps(self):
        for change, description in (
            (lambda g: g["graph"]["nodes"]["done"].update(next="enabled"), "cycle"),
            (lambda g: g["graph"]["nodes"]["fallback"].update(next="match"), "cycle"),
            (lambda g: g["graph"]["nodes"]["enabled"].update(**{"else": "match"}), "every path"),
            (lambda g: g["graph"]["nodes"]["fallback"].update(type="shell"), "Unsupported step"),
            (lambda g: g["graph"]["nodes"]["read"].update(path=".ssh/config"), "protected"),
            (lambda g: g["graph"]["nodes"]["read"].update(path="../sample.txt"), "relative"),
            (lambda g: g["graph"]["nodes"]["reviews"].update(times=True), "times"),
            (lambda g: g.update(max_steps=8), "exceeding max_steps"),
            (lambda g: g.update(version=True), "schema version"),
        ):
            with self.subTest(description=description):
                definition = copy.deepcopy(GRAPH)
                change(definition)
                with self.assertRaisesRegex(ValueError, description):
                    validate_definition(definition, self.root)
        self.path.write_text('{"version": 1, "version": 2}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Duplicate JSON key"):
            load_workflow(self.path)

    def test_revisions_pin_queued_runs_and_replay_checks_current_evidence(self):
        job_id = json.loads(self.cli("add", str(self.path), "--approve"))["id"]
        original = self.cli("run", job_id)
        updated = copy.deepcopy(GRAPH)
        updated["graph"]["nodes"]["done"]["message"] = "Revision two."
        self.path.write_text(json.dumps(updated), encoding="utf-8")
        plan = json.loads(self.cli("revise", job_id, str(self.path)))
        self.assertEqual(plan["revision"], 2)
        self.assertFalse(plan["approved"])
        self.assertEqual(len(json.loads(self.cli("revisions", job_id))), 1)
        self.cli("revise", job_id, str(self.path), "--approve")
        additions = [line[1:].strip() for line in self.cli("diff", job_id, "1", "2").splitlines()
                     if line.startswith("+")]
        self.assertIn('"message": "Revision two.",', additions)
        self.cli("work-once")
        replayed = self.cli("replay", original, "--verify")
        self.cli("work-once")
        self.source.write_text("READY: modified fixture", encoding="utf-8")
        changed = self.cli("replay", original, "--verify")
        self.cli("work-once")
        latest = self.cli("run", job_id)
        self.cli("work-once")
        history = {run["id"]: run for run in json.loads(self.cli("history", job_id))}
        for run_id in (original, replayed):
            self.assertEqual(history[run_id]["revision"], 1)
            self.assertEqual(history[run_id]["steps"][-1]["detail"], "Review complete.")
        self.assertEqual(history[changed]["replay_of"], original)
        self.assertEqual(history[changed]["status"], "failed")
        self.assertIn("Replay input changed", history[changed]["detail"])
        self.assertFalse(any(event["kind"] == "report" for event in history[changed]["steps"]))
        self.assertEqual(history[latest]["revision"], 2)
        self.assertEqual(history[latest]["steps"][-1]["detail"], "Revision two.")
        self.cli("revert", job_id, "1", "--approve")
        revisions = json.loads(self.cli("revisions", job_id))
        self.assertEqual([rev["revision"] for rev in revisions], [3, 2, 1])
        self.assertEqual(revisions[0]["source_revision"], 1)
        self.assertEqual(self.cli("export", job_id), self.cli("export", job_id, "--revision", "1"))

    def test_cron_handles_gap_fold_and_coalescing(self):
        cron = Cron("30 2 * * *", "America/New_York")
        next_at = cron.next(parse_schedule("2024-03-09T02:30:00-05:00"))
        self.assertEqual(utc_string(next_at), "2024-03-11T06:30:00+00:00")
        self.assertEqual(utc_string(cron.latest(next_at - 1)), "2024-03-09T07:30:00+00:00")
        with self.assertRaisesRegex(ValueError, "cannot match"):
            Cron("0 0 30 2 *", "UTC")
        with self.assertRaisesRegex(ValueError, "IANA timezone"):
            Cron("0 0 * * *", "Not/Real")

        now = parse_schedule("2024-11-01T00:00:00-04:00")
        with patch("quark.jobs.time.time", return_value=now):
            preview = json.loads(self.cli(
                "add", str(self.path), "--cron", "30 1 * * *", "--timezone", "America/New_York", "--approve",
            ))
        job_id = preview["id"]
        self.assertEqual(preview["next_at"], "2024-11-01T05:30:00+00:00")
        self.cli("pause", job_id)
        first = parse_schedule("2024-11-03T01:35:00-04:00")
        with patch("quark.jobs.time.time", return_value=first):
            self.cli("work-once")
            self.assertEqual(json.loads(self.cli("history", job_id)), [])
            self.cli("resume", job_id)
            self.cli("work-once")
            self.cli("work-once")
        second = parse_schedule("2024-11-03T01:35:00-05:00")
        with patch("quark.jobs.time.time", return_value=second):
            self.cli("work-once")
            self.cli("work-once")
        self.assertEqual([run["scheduled_at"] for run in json.loads(self.cli("history", job_id))], [
            "2024-11-03T06:30:00+00:00", "2024-11-03T05:30:00+00:00",
        ])
        preview_only = json.loads(self.cli("reschedule", job_id, "--manual"))
        self.assertEqual(preview_only["trigger"], {"type": "manual"})
        self.assertEqual(json.loads(self.cli("list"))[0]["trigger"]["type"], "cron")
        self.cli("reschedule", job_id, "--manual", "--approve")
        self.assertFalse(json.loads(self.cli("list"))[0]["enabled"])

    def test_cancel_running_and_global_stop_persist_at_step_boundaries(self):
        jobs = Jobs(Sessions(self.state))
        job_id = jobs.add(load_workflow(self.path), None, None)
        active = jobs.enqueue(job_id, 1)
        later = jobs.enqueue(job_id, 2)

        def stop_on_read(root, relative):
            Jobs(Sessions(self.state)).set_stopped(True)
            return read_file(root, relative)

        with patch("quark.workflows.read_file", side_effect=stop_on_read):
            self.assertTrue(jobs.work_once())
        restarted = Jobs(Sessions(self.state))
        self.assertFalse(restarted.work_once())
        history = {run["id"]: run for run in restarted.history(job_id)}
        self.assertEqual(history[active]["status"], "cancelled")
        self.assertEqual(history[active]["detail"], "Scheduler stopped.")
        self.assertEqual([event["kind"] for event in history[active]["steps"]], ["branch", "read"])
        self.assertEqual(history[later]["status"], "queued")
        restarted.set_stopped(False)
        run_id, _ = restarted.claim_next(3)
        self.assertEqual(run_id, later)
        restarted.cancel(run_id)
        restarted.recover()
        self.assertEqual(restarted.history(job_id)[0]["status"], "cancelled")
        queued = restarted.enqueue(job_id, 4)
        restarted.archive(job_id)
        self.assertEqual(restarted.history(job_id)[0]["id"], queued)
        self.assertEqual(restarted.history(job_id)[0]["status"], "cancelled")
        self.assertFalse(restarted.work_once())
        with self.assertRaisesRegex(ValueError, "archived"):
            restarted.enqueue(job_id, 5)

    def test_atomic_claim_serializes_each_job_and_does_not_reissue_occurrence(self):
        jobs = Jobs(Sessions(self.state))
        job_id = jobs.add(load_workflow(self.path), 100, None)
        gate = Barrier(2)

        def claim():
            worker = Jobs(Sessions(self.state))
            gate.wait(timeout=5)
            return worker.claim_next(100)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(claim) for _ in range(2)]
            claim_a, claim_b = [future.result(timeout=10) for future in futures]
        claim_result, = [run for run in (claim_a, claim_b) if run is not None]
        run_id, _ = claim_result
        manual_id = jobs.enqueue(job_id, 100)
        self.assertIsNone(jobs.claim_next(100))
        jobs.recover()
        jobs.reschedule(job_id, 100, None)
        self.assertTrue(jobs.work_once())
        self.assertFalse(jobs.work_once())
        history = {run["id"]: run for run in jobs.history(job_id)}
        self.assertEqual(set(history), {run_id, manual_id})
        self.assertEqual(history[run_id]["status"], "interrupted")
        self.assertEqual(history[manual_id]["status"], "done")

    def test_migrates_existing_flat_data_without_replacing_history(self):
        sessions = Sessions(self.state)
        workflow = json.dumps({
            "name": "Old routine", "workspace": str(self.workspace),
            "steps": [{"type": "report", "message": "Still works."}],
        })
        with sessions.connect() as connection:
            connection.executescript("""
                CREATE TABLE jobs (
                    id TEXT PRIMARY KEY, workflow TEXT NOT NULL, next_at INTEGER,
                    interval_seconds INTEGER, enabled INTEGER NOT NULL
                );
                CREATE TABLE job_runs (
                    id TEXT PRIMARY KEY, job_id TEXT NOT NULL, scheduled_at INTEGER NOT NULL,
                    started_at INTEGER, finished_at INTEGER, status TEXT NOT NULL, detail TEXT
                );
                CREATE TABLE job_events (
                    run_id TEXT NOT NULL, step INTEGER NOT NULL, kind TEXT NOT NULL, detail TEXT,
                    PRIMARY KEY (run_id, step)
                );
                INSERT INTO job_runs VALUES ('old', 'job', 1, 1, 1, 'done', NULL);
                INSERT INTO job_events VALUES ('old', 1, 'report', 'Original event.');
                INSERT INTO job_runs VALUES ('queued', 'job', 2, NULL, NULL, 'queued', NULL);
            """)
            connection.execute("INSERT INTO jobs VALUES ('job', ?, NULL, NULL, 0)", (workflow,))
        jobs = Jobs(sessions)
        self.assertTrue(jobs.work_once())
        queued, old = jobs.history("job")
        self.assertEqual(queued["revision"], 1)
        self.assertEqual(queued["steps"][-1]["detail"], "Still works.")
        self.assertEqual(old["steps"], [{"step": 1, "kind": "report", "detail": "Original event."}])


if __name__ == "__main__":
    unittest.main()
