import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from quark.jobs import Jobs
from quark.sessions import Sessions
from quark.workflows import validate_definition


def workflow(root):
    return {
        "version": 1, "name": "Run and inspect fixture", "workspace": str(root),
        "max_model_calls": 1, "max_sandbox_checks": 1,
        "graph": {
            "entry": "check",
            "nodes": {
                "check": {"type": "sandbox_check", "backend": "macos", "command": "exec /bin/cat fixture",
                          "as": "observed", "next": "model"},
                "model": {"type": "local_model", "endpoint": "http://127.0.0.1:8000/v1",
                          "instruction": "Return the fixture marker.", "model": "fixture", "from": "observed",
                          "as": "answer", "next": "verify"},
                "verify": {"type": "require_text", "from": "answer", "contains": "DEMO", "next": "notify"},
                "notify": {"type": "notify", "message": "Fixture verified."},
            },
        },
    }


class WorkflowCapabilityTests(unittest.TestCase):
    @patch("quark.workflow_capabilities.request_completion")
    @patch("quark.workflow_capabilities.run_macos_bash")
    def test_scoped_job_passes_sandbox_result_to_loopback_and_keeps_actual_usage(self, shell, model):
        shell.return_value = {"exit_code": 0, "output": "DEMO source"}
        model.return_value = {
            "choices": [{"message": {"content": "DEMO"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3},
        }
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()) as notices:
            root = Path(directory)
            jobs = Jobs(Sessions(root / "state"))
            identifier = jobs.add(workflow(root), None, None)
            jobs.enqueue(identifier, 0)
            self.assertTrue(jobs.work_once(notifications=True))
            row, = jobs.history(identifier)
            self.assertEqual(row["status"], "done")
            self.assertEqual(row["model_calls"], 1)
            self.assertIsNone(row["cost_usd"])
            self.assertEqual(row["usage"]["tokens"]["prompt_tokens"]["reported_total"], 5)
            self.assertIn("Fixture verified.", notices.getvalue())
            self.assertEqual(model.call_args.args[2]["messages"][-1]["content"], "DEMO source")
            self.assertNotIn("tools", model.call_args.args[2])

    def test_workflow_model_requires_loopback_budget_and_nonrecurring_authorization(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            definition = workflow(root)
            model = definition["graph"]["nodes"]["model"]
            model["endpoint"] = "https://example.invalid/v1"
            with self.assertRaisesRegex(ValueError, "loopback"):
                validate_definition(definition)
            model["endpoint"] = "http://127.0.0.1:8000/v1"
            with self.assertRaisesRegex(ValueError, "max_model_calls"):
                validate_definition({**definition, "max_model_calls": 0})
            jobs = Jobs(Sessions(root / "state"))
            with self.assertRaisesRegex(ValueError, "recurring model"):
                jobs.add(definition, 60, 60)
            identifier = jobs.add(definition, None, None)
            with self.assertRaisesRegex(ValueError, "recurring model"):
                jobs.reschedule(identifier, 60, 60)
