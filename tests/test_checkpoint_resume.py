import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from uuid import uuid4


WORKFLOW = {
    "version": 1,
    "name": "Checkpoint fixture",
    "workspace": "workspace",
    "inputs": {"enabled": {"type": "boolean", "default": False}, "label": {"type": "text", "default": "default"}},
    "graph": {
        "entry": "choose",
        "nodes": {
            "choose": {"type": "branch", "condition": {"from": "enabled", "equals": True},
                       "then": "read", "else": "fallback"},
            "fallback": {"type": "report", "message": "Skipped."},
            "read": {"type": "read", "path": "source.txt", "as": "content", "next": "outer"},
            "outer": {"type": "repeat", "times": 2, "next": "done", "body": {
                "entry": "inner",
                "nodes": {
                    "inner": {"type": "repeat", "times": 2, "next": "complete", "body": {
                        "entry": "verify",
                        "nodes": {
                            "verify": {"type": "require_text", "from": "content", "contains": "READY", "next": "mark"},
                            "mark": {"type": "checkpoint", "next": "show"},
                            "show": {"type": "report_value", "from": "label"},
                        },
                    }},
                    "complete": {"type": "report", "message": "Iteration complete."},
                },
            }},
            "done": {"type": "notify", "message": "Original revision finished."},
        },
    },
}


CRASH_WORKER = """
import os
import runpy
import sys
from pathlib import Path
from quark import jobs, workflows

boundary, attempted_path, *arguments = sys.argv[1:]
execute = jobs.execute_workflow

def exit_after_record(workflow, inputs, record, *args, **kwargs):
    def crash_record(step, kind, detail, evidence):
        record(step, kind, detail, evidence)
        if evidence["node"] == boundary:
            os._exit(91)
    return execute(workflow, inputs, crash_record, *args, **kwargs)

def model_call(*args):
    with Path(attempted_path).open("a") as attempted:
        attempted.write("attempt\\n")
    if boundary == "during-model":
        os._exit(91)
    return "unverifiable", "Model finished.", {"model_call_attempted": True}

jobs.execute_workflow = exit_after_record
workflows.run_connector = model_call
sys.argv = ["quark", *arguments]
runpy.run_module("quark", run_name="__main__")
"""


class CheckpointResumeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.source = self.workspace / "source.txt"
        self.source.write_text("READY confidential fixture", encoding="utf-8")
        self.state = self.root / "state"
        self.db = self.state / "sessions.sqlite3"
        self.definition = self.root / "workflow.json"
        self.definition.write_text(json.dumps(WORKFLOW), encoding="utf-8")
        self.attempts = self.root / "attempted"

    def invoke(self, *args, runner=("-m", "quark")):
        return subprocess.run(
            [sys.executable, *runner, "jobs", "--state-dir", str(self.state), *args],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=10,
        )

    def cli(self, *args):
        completed = self.invoke(*args)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return completed.stdout.strip()

    def add_run(self):
        job = json.loads(self.cli("add", str(self.definition), "--approve"))["id"]
        run = self.cli("run", job, "--inputs", '{"enabled": true, "label": "original input"}')
        return job, run

    def crash(self, node):
        completed = self.invoke("work-once", runner=("-c", CRASH_WORKER, node, str(self.attempts)))
        self.assertEqual(completed.returncode, 91, completed.stderr)

    def history(self, job):
        record, = json.loads(self.cli("history", job))
        return record

    def test_resume_pins_run_and_reconstructs_nested_branch_and_loop_position(self):
        job, run = self.add_run()
        self.crash("outer[1]/inner[2]/show")
        self.assertEqual(self.cli("work-once"), "")
        interrupted = self.history(job)
        self.assertEqual(interrupted["status"], "interrupted")
        self.assertEqual(interrupted["steps"][-1]["evidence"]["node"], "outer[1]/inner[2]/show")

        revised = json.loads(self.definition.read_text(encoding="utf-8"))
        revised["inputs"]["label"]["default"] = "new default"
        revised["graph"]["nodes"]["done"]["message"] = "New revision finished."
        self.definition.write_text(json.dumps(revised), encoding="utf-8")
        self.cli("revise", job, str(self.definition), "--approve")
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.invoke, "resume-run", run)
            second = pool.submit(self.invoke, "resume-run", run)
            results = [first.result(), second.result()]
        self.assertEqual(sorted(result.returncode for result in results), [0, 1])
        self.assertEqual(next(result.stdout.strip() for result in results if result.returncode == 0), run)

        self.assertEqual(self.cli("work-once"), f"Workflow {run}: Original revision finished.")
        self.assertEqual(self.cli("work-once"), "")
        finished = self.history(job)
        self.assertEqual(finished["status"], "done")
        self.assertEqual(finished["id"], run)
        self.assertEqual(finished["resume_count"], 1)
        self.assertEqual(finished["revision"], 1)
        self.assertEqual(finished["scheduled_at"], interrupted["scheduled_at"])
        self.assertEqual(finished["started_at"], interrupted["started_at"])
        self.assertEqual(finished["inputs"], {"enabled": True, "label": "original input"})
        self.assertEqual(finished["steps"][:len(interrupted["steps"])], interrupted["steps"])
        self.assertEqual([step["evidence"]["node"] for step in finished["steps"][len(interrupted["steps"]):]], [
            "outer[1]/complete", "outer[2]/inner", "outer[2]/inner[1]/verify", "outer[2]/inner[1]/mark",
            "outer[2]/inner[1]/show", "outer[2]/inner[2]/verify", "outer[2]/inner[2]/mark",
            "outer[2]/inner[2]/show", "outer[2]/complete", "done",
        ])
        self.assertEqual([step["detail"] for step in finished["steps"] if step["kind"] == "report_value"],
                         ["original input"] * 4)
        self.assertNotIn(b"confidential fixture", self.db.read_bytes())
        self.assertNotIn("confidential fixture", json.dumps(finished))
        self.assertNotEqual(self.invoke("resume-run", run).returncode, 0)

    def test_worker_fails_closed_when_prerequisite_changes_after_resume_is_queued(self):
        job, run = self.add_run()
        self.crash("outer[1]/inner[1]/mark")
        # The resume command can recover a dead worker without dispatching anything.
        self.assertEqual(self.cli("resume-run", run), run)
        queued = self.history(job)
        self.assertEqual(queued["status"], "queued")
        self.source.write_text("READY different content, same branch", encoding="utf-8")
        self.assertEqual(self.cli("work-once"), "")
        failed = self.history(job)
        self.assertEqual(failed["status"], "failed")
        self.assertIn("Checkpoint evidence changed at read", failed["detail"])
        self.assertEqual(failed["steps"], queued["steps"])

    def test_interruption_during_continuation_again_requires_explicit_resume(self):
        job, run = self.add_run()
        self.crash("outer[1]/inner[1]/mark")
        self.cli("resume-run", run)
        self.crash("outer[2]/inner[1]/mark")
        self.assertEqual(self.cli("work-once"), "")
        interrupted = self.history(job)
        self.assertEqual(interrupted["status"], "interrupted")
        self.assertEqual(interrupted["resume_count"], 1)
        self.assertEqual(interrupted["steps"][-1]["evidence"]["node"], "outer[2]/inner[1]/mark")
        self.cli("resume-run", run)
        self.assertEqual(self.cli("work-once"), f"Workflow {run}: Original revision finished.")
        completed = self.history(job)
        self.assertEqual(completed["resume_count"], 2)
        self.assertEqual(completed["status"], "done")
        self.assertEqual(completed["steps"][:len(interrupted["steps"])], interrupted["steps"])

    def test_refuses_missing_checkpoint_and_missing_tail_evidence(self):
        job, run = self.add_run()
        self.crash("read")
        denied = self.invoke("resume-run", run)
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("no recorded checkpoint", denied.stderr)

        later = self.cli("run", job, "--inputs", '{"enabled": true}')
        self.crash("outer[1]/inner[1]/show")
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("DELETE FROM job_events WHERE run_id = ? AND kind = 'report_value'", (later,))
        denied = self.invoke("resume-run", later)
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("evidence is incomplete", denied.stderr)

    def test_refuses_changed_pinned_inputs(self):
        _, run = self.add_run()
        self.crash("outer[1]/inner[1]/mark")
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("UPDATE job_runs SET inputs = ? WHERE id = ?",
                               ('{"enabled": true, "label": "substituted"}', run))
        denied = self.invoke("resume-run", run)
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("pinned revision or inputs", denied.stderr)

    def test_refuses_resume_after_completed_or_unrecorded_connector_dispatch(self):
        model = {"type": "local_model", "endpoint": "http://127.0.0.1:8080", "model": "fixture",
                 "instruction": "Summarize the fixture.", "from": "label", "as": "output", "next": "after"}
        self.definition.write_text(json.dumps({
            **WORKFLOW, "max_model_calls": 1,
            "graph": {"entry": "before", "nodes": {
                "before": {"type": "checkpoint", "next": "model"},
                "model": model,
                "after": {"type": "checkpoint", "next": "done"},
                "done": {"type": "notify", "message": "This must not be sent."},
            }},
        }), encoding="utf-8")
        for boundary, expected_kinds in (
            ("during-model", ["checkpoint"]), ("after", ["checkpoint", "local_model", "checkpoint"]),
        ):
            with self.subTest(boundary=boundary):
                job, run = self.add_run()
                self.attempts.unlink(missing_ok=True)
                self.crash(boundary)
                denied = self.invoke("resume-run", run)
                self.assertNotEqual(denied.returncode, 0)
                self.assertIn("connector may have started", denied.stderr)
                self.assertEqual(self.cli("work-once"), "")
                interrupted = self.history(job)
                self.assertEqual(interrupted["status"], "interrupted")
                self.assertEqual([step["kind"] for step in interrupted["steps"]], expected_kinds)
                self.assertEqual(self.attempts.read_text(), "attempt\n")

    def test_migrates_legacy_database_without_treating_old_events_as_proof(self):
        self.state.mkdir(mode=0o700)
        job, run = str(uuid4()), str(uuid4())
        with closing(sqlite3.connect(self.db)) as connection, connection:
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
            """)
            workflow = {"name": "Old flat workflow", "workspace": str(self.workspace),
                        "steps": [{"type": "report", "message": "Still runnable."}]}
            connection.execute("INSERT INTO jobs VALUES (?, ?, NULL, NULL, 0)", (job, json.dumps(workflow)))
            connection.execute("INSERT INTO job_runs VALUES (?, ?, 1, 1, 2, 'interrupted', NULL)", (run, job))
            connection.execute("INSERT INTO job_events VALUES (?, 1, 'report', 'Old evidence.')", (run,))
        denied = self.invoke("resume-run", run)
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("predates durable checkpoint evidence", denied.stderr)
        fresh = self.cli("run", job)
        self.assertEqual(self.cli("work-once"), "")
        history = {entry["id"]: entry for entry in json.loads(self.cli("history", job))}
        self.assertEqual(history[run]["steps"], [{"step": 1, "kind": "report", "detail": "Old evidence."}])
        self.assertEqual(history[fresh]["status"], "done")
        self.assertEqual(history[fresh]["steps"][0]["detail"], "Still runnable.")


if __name__ == "__main__":
    unittest.main()
