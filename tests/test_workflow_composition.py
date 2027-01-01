import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from threading import Barrier, Event, Lock, get_ident
from unittest.mock import patch

from quark.checkpoint_effects import checkpoint_effect_mode, checkpoint_effect_result, dispatch_checkpoint_effect
from quark.checkpoint_executor import execute as execute_detached_sandbox
from quark.jobs import Jobs, jobs_cli
from quark.workflow_capabilities import workflow_capabilities
from quark.workflow_kweo import kweo_scopes
from quark.workflows import WorkflowCancelled, execute_workflow, resolve_inputs, validate_definition
from quark.workspace import read_file


def graph(entry, **nodes):
    return {"entry": entry, "nodes": nodes}


def call(name, **options):
    return {"type": "subflow", "name": name, "inputs": {}, **options}


def report(message):
    return {"type": "report", "message": message}


def read(path, **options):
    return {"type": "read", "path": path, "as": "content", **options}


def parallel(branches, **options):
    return {"type": "parallel", "branches": branches, **options}


def events_for(workflow, **options):
    events = []
    execute_workflow(workflow, resolve_inputs(workflow), lambda *event: events.append(event), lambda: False, **options)
    return events


class WorkflowCompositionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state = self.root / "state"
        self.path = self.root / "workflow.json"
        self.source = self.root / "source.txt"
        self.source.write_text("original fixture", encoding="utf-8")

    def workflow(self, main, *, subflows=None, **options):
        return {"version": 1, "name": "Composition", "workspace": str(self.root), "graph": main,
                "subflows": subflows or {}, **options}

    def cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(jobs_cli(list(args), self.state), 0)
        return out.getvalue().strip()

    def test_opt_in_connectors_overlap_and_commit_in_branch_order(self):
        rendezvous = Barrier(2, timeout=3)
        guards = []

        def connector(_workspace, _kind, step, _values):
            rendezvous.wait()
            return step["command"], "checked", {"exit_code": 0}

        branches = {}
        for name in ("zeta", "alpha"):
            branches[name] = graph("check", check={
                "type": "sandbox_check", "backend": "macos", "command": name, "as": "output",
            })
        definition = self.workflow(
            graph("start", start={"type": "checkpoint", "next": "fan"},
                  fan=parallel(branches, allow_effects=True)),
            max_sandbox_checks=2,
        )
        self.path.write_text(json.dumps(definition), encoding="utf-8")
        plan = json.loads(self.cli("add", str(self.path)))
        self.assertIn("run_approved_connectors_concurrently", plan["permissions"])
        identifier = json.loads(self.cli("add", str(self.path), "--approve"))["id"]
        run = self.cli("run", identifier)
        with patch("quark.workflows.run_connector", side_effect=connector):
            events = events_for(validate_definition(definition), before_effect=lambda: guards.append(True))
            self.assertEqual(len(guards), 2)
            self.assertEqual([event[3]["node"] for event in events[-2:]], ["fan{alpha}/check", "fan{zeta}/check"])

        with patch("quark.workflows.run_connector", side_effect=SystemExit(91)):
            with self.assertRaises(SystemExit):
                self.cli("work-once")
        with self.assertRaisesRegex(ValueError, "connector may have started"):
            self.cli("resume-run", run)

    @patch.dict(os.environ, {"QUARK_PARALLEL_FIXTURE_KEY": "test-only"})
    @patch("quark.kweo_workflow_step.local_request")
    @patch("quark.workflows.run_connector")
    def test_confirmed_parallel_receipts_resume_without_repeating_effects(self, connector, request):
        rendezvous = Barrier(2, timeout=3)
        private = "Private sandbox text."

        def run_connector(*_):
            rendezvous.wait()
            return private, "sandbox diagnostics", {"exit_code": 0}

        def kweo(_client, path, _deadline, body=None):
            if body is None:
                return {"workflow": {"id": "parallel-fixture", "revision": 2}}
            rendezvous.wait()
            return {"run": {"id": "confirmed-parallel-receipt", "status": "done"}}

        connector.side_effect = run_connector
        request.side_effect = kweo
        definition = self.workflow(
            graph("start", start={"type": "checkpoint", "next": "fan"},
                  fan=parallel({
                      "browser": graph("run", run={
                          "type": "kweo_workflow", "workflow": {"id": "parallel-fixture"}, "expected_revision": 2,
                          "credential_env": "QUARK_PARALLEL_FIXTURE_KEY", "as": "browser_status",
                      }),
                      "sandbox": graph("input", input=read("source.txt", next="run"), run={
                          "type": "sandbox_check", "backend": "macos", "command": "fixture", "as": "output",
                          "checkpoint_output": "text", "next": "verify",
                      }, verify={"type": "require_text", "from": "output", "contains": "Private sandbox"}),
                  }, allow_effects=True, checkpoint_effects=True, next="done"),
                  done=report("Continued.")),
            max_sandbox_checks=1, max_kweo_runs=1,
        )
        self.path.write_text(json.dumps(definition), encoding="utf-8")
        job = json.loads(self.cli("add", str(self.path), "--approve"))["id"]
        run_id = self.cli("run", job, "--approve-kweo")
        with patch.object(Jobs, "record_parallel_checkpoint", side_effect=SystemExit(91)):
            with self.assertRaises(SystemExit):
                self.cli("work-once")
        before, = json.loads(self.cli("history", job))
        self.assertEqual([step["kind"] for step in before["steps"]], ["checkpoint", "parallel"])
        self.source.write_text("changed", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Checkpoint evidence changed"):
            self.cli("resume-run", run_id)
        unchanged, = json.loads(self.cli("history", job))
        self.assertEqual(unchanged["steps"], before["steps"])
        self.source.write_text("original fixture", encoding="utf-8")
        self.assertEqual(self.cli("resume-run", run_id), run_id)
        self.cli("work-once")
        done, = json.loads(self.cli("history", job))
        self.assertEqual(done["status"], "done")
        self.assertEqual([step["kind"] for step in done["steps"]],
                         ["checkpoint", "parallel", "kweo_workflow", "read", "sandbox_check", "require_text", "report"])
        self.assertNotIn(private, json.dumps(done))
        self.assertEqual(request.call_count, 2)
        connector.assert_called_once()

    def test_parallel_dispatch_without_committed_group_blocks_resume(self):
        definition = self.workflow(
            graph("start", start={"type": "checkpoint", "next": "fan"},
                  fan=parallel({
                      "alpha": graph("notify", notify={"type": "notify", "message": "Sent once."}),
                      "beta": graph("done", done=report("Finished.")),
                  }, allow_effects=True, checkpoint_effects=True)),
        )
        self.path.write_text(json.dumps(definition), encoding="utf-8")
        job = json.loads(self.cli("add", str(self.path), "--approve"))["id"]
        run_id = self.cli("run", job)
        with patch("quark.workflows.dispatch_checkpoint_effect", side_effect=SystemExit(91)):
            with self.assertRaises(SystemExit):
                self.cli("work-once")
        with self.assertRaisesRegex(ValueError, "without a complete checkpoint"):
            self.cli("resume-run", run_id)
        run, = json.loads(self.cli("history", job))
        self.assertEqual([step["kind"] for step in run["steps"]], ["checkpoint", "parallel"])

    def test_partial_parallel_resume_starts_only_the_branch_without_dispatch(self):
        def branch(name):
            return graph("check", check={"type": "sandbox_check", "backend": "macos", "command": name,
                                         "as": "output", "checkpoint_output": "exit_status"})

        definition = self.workflow(
            graph("start", start={"type": "checkpoint", "next": "fan"},
                  fan=parallel({"alpha": branch("alpha"), "beta": branch("beta")},
                               allow_effects=True, checkpoint_effects=True)),
            max_sandbox_checks=2,
        )
        self.path.write_text(json.dumps(definition), encoding="utf-8")
        job = json.loads(self.cli("add", str(self.path), "--approve"))["id"]
        run_id = self.cli("run", job)

        def interrupt(branches, values, run_branch, consume, _):
            consume(run_branch("alpha", branches["alpha"], values, Event()))
            raise SystemExit(91)

        with patch("quark.workflows.run_connector", return_value=("", "done", {"exit_code": 0})) as connector:
            with patch("quark.workflows.parallel_branches", side_effect=interrupt), self.assertRaises(SystemExit):
                self.cli("work-once")
            self.assertEqual(self.cli("resume-run", run_id), run_id)
            self.cli("work-once")
            self.assertEqual([call.args[2]["command"] for call in connector.call_args_list], ["alpha", "beta"])
        done, = json.loads(self.cli("history", job))
        self.assertEqual(done["status"], "done")
        self.assertEqual([item["evidence"]["node"] for item in done["steps"]],
                         ["start", "fan", "fan{alpha}/check", "fan{beta}/check"])

    def test_parallel_unclaimed_sandbox_is_reauthorized_without_reusing_its_token(self):
        definition = self.workflow(
            graph("start", start={"type": "checkpoint", "next": "fan"},
                  fan=parallel({
                      "alpha": graph("check", check={"type": "sandbox_check", "backend": "macos",
                          "command": "fixture", "as": "output", "checkpoint_output": "exit_status",
                          "detached_checkpoint": True}),
                      "beta": graph("done", done=report("Finished.")),
                  }, allow_effects=True, checkpoint_effects=True)),
            max_sandbox_checks=1,
        )
        self.path.write_text(json.dumps(definition), encoding="utf-8")
        job = json.loads(self.cli("add", str(self.path), "--approve"))["id"]
        run_id = self.cli("run", job)
        old_token = None

        def launch(sessions, identifier, index, path, *, parent, branch):
            nonlocal old_token
            with sessions.connect() as connection:
                token = connection.execute("""
                    SELECT executor_token FROM workflow_parallel_dispatches
                    WHERE run_id = ? AND step = ? AND branch = ?
                """, (identifier, index, branch)).fetchone()[0]
            if old_token is None:
                old_token = token
                raise SystemExit(92)
            self.assertNotEqual(token, old_token)
            with self.assertRaisesRegex(ValueError, "no unclaimed dispatch"):
                execute_detached_sandbox(sessions, identifier, index, path, parent, branch, token=old_token)
            execute_detached_sandbox(sessions, identifier, index, path, parent, branch, token=token)
            with sessions.connect() as connection:
                stored = connection.execute("""
                    SELECT executor_receipt FROM workflow_parallel_dispatches
                    WHERE run_id = ? AND step = ? AND branch = ?
                """, (identifier, index, branch)).fetchone()[0]
            mode, receipt = json.loads(stored)
            return checkpoint_effect_result(mode, receipt), (mode, receipt)

        with (patch("quark.jobs.launch_checkpoint_executor", side_effect=launch),
              patch("quark.checkpoint_executor.run_connector", return_value=("", "", {"exit_code": 0})) as dispatch):
            with self.assertRaises(SystemExit):
                self.cli("work-once")
            self.assertEqual(self.cli("resume-run", run_id), run_id)
            self.cli("work-once")
            dispatch.assert_called_once()
        self.assertEqual(json.loads(self.cli("history", job))[0]["status"], "done")

    @patch.dict(os.environ, {"QUARK_PARALLEL_FIXTURE_KEY": "test-only"})
    @patch("quark.kweo_workflow_step.local_request")
    def test_parallel_kweo_unknown_outcome_can_be_refreshed_without_redispatch(self, request):
        request.side_effect = [
            {"workflow": {"id": "fixture", "revision": 2}},
            {"run": {"id": "parallel-provider-id", "status": "unexpected"}},
            {"run": {"id": "parallel-provider-id", "status": "done"}},
        ]
        definition = self.workflow(
            graph("start", start={"type": "checkpoint", "next": "fan"},
                  fan=parallel({
                      "alpha": graph("launch", launch={
                          "type": "kweo_workflow", "workflow": {"id": "fixture"}, "expected_revision": 2,
                          "credential_env": "QUARK_PARALLEL_FIXTURE_KEY", "as": "status", "next": "checked",
                      }, checked={"type": "require_text", "from": "status", "contains": "done"}),
                      "beta": graph("done", done=report("Finished.")),
                  }, allow_effects=True, checkpoint_effects=True)),
            max_kweo_runs=1,
        )
        self.path.write_text(json.dumps(definition), encoding="utf-8")
        job = json.loads(self.cli("add", str(self.path), "--approve"))["id"]
        run_id = self.cli("run", job, "--approve-kweo")
        self.cli("work-once")
        self.assertEqual(json.loads(self.cli("history", job))[0]["status"], "failed")
        self.assertEqual(self.cli("resume-run", run_id, "--refresh-kweo"), run_id)
        self.cli("work-once")
        done, = json.loads(self.cli("history", job))
        self.assertEqual(done["status"], "done")
        self.assertEqual(request.call_count, 3)
        self.assertEqual(request.call_args.args[1], "/workflow-runs/parallel-provider-id")
        self.assertEqual(len(request.call_args.args), 3)

    def test_parallel_receipt_survives_exit_before_branch_completion(self):
        definition = self.workflow(
            graph("start", start={"type": "checkpoint", "next": "fan"},
                  fan=parallel({
                      "alpha": graph("check", check={
                          "type": "sandbox_check", "backend": "macos", "command": "fixture", "as": "output",
                          "checkpoint_output": "text", "next": "verify",
                      }, verify={"type": "require_text", "from": "output", "contains": "expected"}),
                      "beta": graph("done", done=report("Finished.")),
                  }, allow_effects=True, checkpoint_effects=True)), max_sandbox_checks=1,
        )
        self.path.write_text(json.dumps(definition), encoding="utf-8")
        job = json.loads(self.cli("add", str(self.path), "--approve"))["id"]
        run_id = self.cli("run", job)
        with patch("quark.workflows.run_connector", return_value=("expected", "done", {"exit_code": 0})) as connector:
            with patch("quark.workflows.matches", side_effect=SystemExit(91)), self.assertRaises(SystemExit):
                self.cli("work-once")
            self.assertEqual(self.cli("resume-run", run_id), run_id)
            self.cli("work-once")
            connector.assert_called_once()
        done, = json.loads(self.cli("history", job))
        self.assertEqual(done["status"], "done")

    def test_cli_pins_subflow_bodies_and_replays_nested_reads(self):
        workflow = self.workflow(
            graph("first",
                  first=call("review", inputs={"count": {"from": "value"}}, outputs={"total": "initial"}, next="fan"),
                  fan=parallel({
                      "zeta": graph("review", review=call("review")),
                      "alpha": graph("review", review=call("review", inputs={"count": {"value": 2}})),
                  }, next="last"),
                  last={"type": "report_value", "from": "initial"}),
            inputs={"value": {"type": "integer", "default": 3}},
            subflows={"review": {
                "inputs": {"count": {"type": "integer", "default": 1}},
                "outputs": {"total": {"type": "integer", "from": "count"}},
                "graph": graph("source", source=read("source.txt", next="say"), say=report("Revision one.")),
            }},
        )
        self.path.write_text(json.dumps(workflow), encoding="utf-8")
        identifier = json.loads(self.cli("add", str(self.path), "--approve"))["id"]
        original = self.cli("run", identifier)
        workflow["subflows"]["review"]["graph"]["nodes"]["say"] = report("Revision two.")
        self.path.write_text(json.dumps(workflow), encoding="utf-8")
        self.cli("revise", identifier, str(self.path), "--approve")
        latest = self.cli("run", identifier)
        self.cli("work-once")
        self.cli("work-once")
        replayed = self.cli("replay", original, "--verify")
        self.cli("work-once")
        self.source.write_text("different fixture", encoding="utf-8")
        changed = self.cli("replay", original, "--verify")
        self.cli("work-once")

        history = {run["id"]: run for run in json.loads(self.cli("history", identifier))}
        nodes = ["first", "first@review/source", "first@review/say", "fan",
                 "fan{alpha}/review", "fan{alpha}/review@review/source", "fan{alpha}/review@review/say",
                 "fan{zeta}/review", "fan{zeta}/review@review/source", "fan{zeta}/review@review/say", "last"]
        for run, revision in ((original, 1), (latest, 2), (replayed, 1)):
            self.assertEqual((history[run]["revision"], history[run]["status"]), (revision, "done"))
            steps = history[run]["steps"]
            self.assertEqual([event["evidence"]["node"] for event in steps], nodes)
            self.assertEqual([event["step"] for event in steps], list(range(1, len(nodes) + 1)))
            self.assertEqual([event["detail"] for event in steps if event["kind"] == "report"],
                             [f"Revision {'one' if revision == 1 else 'two'}."] * 3)
            self.assertEqual(steps[-1]["detail"], "3")
        self.assertEqual(history[changed]["status"], "failed")
        self.assertIn("Replay input changed at first@review/source", history[changed]["detail"])

    def test_parallel_bound_and_isolation_with_out_of_order_completion(self):
        branches = {name: graph("read", read=read(name, next="report"),
                                report={"type": "report_value", "from": "content"})
                    for name in reversed("abcdef")}
        definition = validate_definition(self.workflow(
            graph("fan", fan=parallel(branches, next="done"), done={"type": "report_value", "from": "label"}),
            inputs={"label": {"type": "text", "default": "parent"}},
        ))
        first_wave = Barrier(4)
        last_branch = Event()
        thread_ids = set()
        completed = []
        lock = Lock()
        coordinator = get_ident()

        def fake_read(_, path):
            with lock:
                thread_ids.add(get_ident())
            if path in "abcd":
                first_wave.wait(timeout=5)
            if path == "a":
                self.assertTrue(last_branch.wait(timeout=5))
            with lock:
                completed.append(path)
            if path == "f":
                last_branch.set()
            return path

        events = []

        def record(*event):
            self.assertEqual(get_ident(), coordinator)
            events.append(event)

        with patch("quark.workflows.read_file", side_effect=fake_read):
            execute_workflow(definition, resolve_inputs(definition), record, lambda: False)
        self.assertEqual(len(thread_ids), 4)
        self.assertLess(completed.index("f"), completed.index("a"))
        self.assertEqual([event[2] for event in events if event[1] == "report_value"], [*"abcdef", "parent"])

    def test_parallel_checkpoint_verification_is_lazy_and_resumes_at_exact_ordinal(self):
        definition = validate_definition(self.workflow(graph("fan", fan=parallel({
            "second": graph("read", read=read("source.txt")),
            "first": graph("loop", loop={"type": "repeat", "times": 2, "body": graph("use", use=call("review"))}),
        }, next="done"), done=report("Joined.")), subflows={
            "review": {"graph": graph("mark", mark={"type": "checkpoint", "next": "read"},
                                      read=read("source.txt"))},
        }))
        original = events_for(definition)
        boundary = 7
        self.assertEqual(original[boundary - 1][3]["node"], "fan{first}/loop[2]/use@review/mark")
        prefix = [(kind, evidence["node"], evidence["result"]) for _, kind, _, evidence in original[:boundary]]
        with patch("quark.workflows.read_file", wraps=read_file) as observed:
            self.assertEqual(events_for(definition, checkpoint_prefix=prefix, checkpoint_only=True), [])
            self.assertEqual(observed.call_count, 1)
        resumed = events_for(definition, checkpoint_prefix=prefix)
        self.assertEqual([(index, kind, evidence["node"]) for index, kind, _, evidence in resumed],
                         [(index, kind, evidence["node"]) for index, kind, _, evidence in original[boundary:]])

    def test_sequential_subflow_restores_journaled_effect_output(self):
        definition = validate_definition(self.workflow(
            graph("test", test=call("check", outputs={"code": "code"}, next="done"),
                  done={"type": "report_value", "from": "code"}),
            subflows={"check": {
                "outputs": {"code": {"type": "text", "from": "output"}},
                "graph": graph("sandbox", sandbox={
                    "type": "sandbox_check", "backend": "macos", "command": "true", "as": "output",
                    "checkpoint_output": "exit_status", "next": "mark",
                }, mark={"type": "checkpoint"}),
            }},
            max_sandbox_checks=1,
        ))
        receipts = {}

        def journal(index, node, step, dispatch):
            outcome = dispatch_checkpoint_effect(step, dispatch, None)
            receipts[index, node] = outcome[2]
            return outcome

        def reconstruct(index, node, step):
            return checkpoint_effect_result(checkpoint_effect_mode(step), receipts[index, node])

        def unexpected_effect():
            self.fail("A journaled effect should not use the generic guard.")

        with patch("quark.workflows.run_connector", return_value=("private output", "Done", {"exit_code": 0})) as run:
            original = events_for(definition, run_checkpoint_effect=journal, before_effect=unexpected_effect)
            prefix = [(kind, evidence["node"], evidence["result"]) for _, kind, _, evidence in original[:-1]]
            resumed = events_for(definition, checkpoint_prefix=prefix, checkpoint_effect=reconstruct,
                                 before_effect=unexpected_effect)
            run.assert_called_once()
        self.assertEqual(receipts, {(2, "test@check/sandbox"): {"exit_code": 0}})
        self.assertEqual([(index, kind, detail) for index, kind, detail, _ in resumed], [(4, "report_value", "0")])
        self.assertNotIn("private output", json.dumps(original))

    def test_parallel_failure_records_only_the_first_branch_failure_in_name_order(self):
        definition = validate_definition(self.workflow(graph("fan", fan=parallel({
            "later": graph("read", read=read("later")),
            "earlier": graph("read", read=read("earlier")),
        }, next="done"), done=report("Not reached."))))
        later_failed = Event()

        def fail_read(_, name):
            if name == "later":
                later_failed.set()
            else:
                self.assertTrue(later_failed.wait(timeout=5))
            raise OSError(f"Missing {name}.")

        events = []
        with patch("quark.workflows.read_file", side_effect=fail_read):
            with self.assertRaisesRegex(OSError, "Missing earlier"):
                execute_workflow(definition, {}, lambda *event: events.append(event), lambda: False)
        self.assertEqual([(event[3]["node"], event[3]["status"]) for event in events],
                         [("fan", "done"), ("fan{earlier}/read", "failed")])

    def test_parallel_cancellation_does_not_commit_buffered_evidence(self):
        definition = validate_definition(self.workflow(graph("fan", fan=parallel({
            "second": graph("read", read=read("source.txt")),
            "first": graph("read", read=read("source.txt")),
        }, next="done"), done=report("Not reached."))))
        stopped = Event()
        events = []

        def stop_on_read(path, name):
            stopped.set()
            return read_file(path, name)

        with patch("quark.workflows.read_file", side_effect=stop_on_read):
            with self.assertRaises(WorkflowCancelled):
                execute_workflow(definition, {}, lambda *event: events.append(event), stopped.is_set)
        self.assertEqual([event[3]["node"] for event in events], ["fan"])

    def test_validation_rejects_wrong_bindings_exports_and_cross_branch_values(self):
        identity = {"inputs": {"flag": {"type": "boolean"}},
                    "outputs": {"flag": {"type": "boolean", "from": "flag"}},
                    "graph": graph("ok", ok=report("Done."))}
        for bindings, message in (({}, "missing input"), ({"flag": {"value": 1}}, "matching literal"),
                                  ({"flag": {"from": "flag"}}, "available on every path"),
                                  ({"flag": {"value": True, "from": "flag"}}, "matching literal"),
                                  ({"wrong": {"value": True}}, "unknown input")):
            definition = self.workflow(graph("use", use=call("identity", inputs=bindings)),
                                       subflows={"identity": identity})
            with self.subTest(bindings=bindings), self.assertRaisesRegex(ValueError, message):
                validate_definition(definition)
        incomplete = {
            **identity,
            "outputs": {"text": {"type": "text", "from": "content"}},
            "graph": graph("choose", choose={"type": "branch", "condition": {"from": "flag", "equals": True},
                                            "then": "read", "else": None},
                           read=read("source.txt")),
        }
        with self.assertRaisesRegex(ValueError, "every exit path"):
            validate_definition(self.workflow(graph("done", done=report("Done.")), subflows={"test": incomplete}))
        for branches, follow in (
            ({"a": graph("read", read=read("source.txt")), "b": graph("ok", ok=report("OK"))},
             {"type": "report_value", "from": "content"}),
            ({"a": graph("read", read=read("source.txt")),
              "b": graph("report", report={"type": "report_value", "from": "content"})}, report("OK")),
        ):
            with self.assertRaisesRegex(ValueError, "available on every path"):
                validate_definition(self.workflow(graph("fan", fan=parallel(branches, next="follow"), follow=follow)))

    def test_validation_bounds_recursion_depth_total_steps_and_effects(self):
        with self.assertRaisesRegex(ValueError, "Recursive subflow"):
            validate_definition(self.workflow(graph("done", done=report("Done.")), subflows={
                "a": {"graph": graph("b", b=call("b"))},
                "b": {"graph": graph("a", a=call("a"))},
            }))
        deep = {name: {"graph": graph("next", next=call(target))} for name, target in zip("abc", "bcd")}
        deep["d"] = {"graph": graph("done", done=report("Done."))}
        with self.assertRaisesRegex(ValueError, "four levels"):
            validate_definition(self.workflow(graph("use", use=call("a")), subflows=deep))
        fan = graph("fan", fan=parallel({"a": graph("one", one=report("One.")),
                                         "b": graph("two", two=report("Two."))}))
        with self.assertRaisesRegex(ValueError, "3 steps, exceeding max_steps"):
            validate_definition(self.workflow(fan, max_steps=2))

        root = graph("fan", fan=parallel({"a": graph("use", use=call("effect")),
                                          "b": graph("done", done=report("Done."))}))
        for effect in (
            {"type": "notify", "message": "External effect."},
            {"type": "sandbox_check", "backend": "macos", "command": "true", "as": "status",
             "checkpoint_output": "exit_status"},
            {"type": "kweo_workflow", "as": "status", "workflow": {"id": "wf_external"},
             "credential_env": "QUARK_TEST_KWEO_KEY", "expected_version": 1},
        ):
            nested = {"effect": {"graph": graph("loop", loop={"type": "repeat", "times": 1,
                                                              "body": graph("effect", effect=effect)})}}
            with self.subTest(effect=effect), self.assertRaisesRegex(ValueError, "Parallel branches cannot contain"):
                validate_definition(self.workflow(root, subflows=nested))

    def test_connector_budgets_and_kweo_approval_only_include_invoked_definitions(self):
        def kweo(identifier):
            return {"type": "kweo_workflow", "as": "status", "workflow": {"id": identifier},
                    "credential_env": "QUARK_TEST_KWEO_KEY", "expected_version": 1}

        main = graph("twice", twice={"type": "repeat", "times": 2, "body": graph("use", use=call("used"))})
        definitions = {"used": {"graph": graph("dispatch", dispatch=kweo("wf_used"))},
                       "unused": {"graph": graph("dispatch", dispatch=kweo("wf_unused"))}}
        with self.assertRaisesRegex(ValueError, "max_kweo_runs budget"):
            validate_definition(self.workflow(main, subflows=definitions, max_kweo_runs=1))
        definition = validate_definition(self.workflow(main, subflows=definitions, max_kweo_runs=2))
        self.assertEqual(workflow_capabilities(definition)["maximum_kweo_runs"], 2)
        self.assertEqual([scope["workflow"]["id"] for scope in kweo_scopes(definition)], ["wf_used"])
        calls = []

        def dispatch(node, step):
            calls.append((node, step["workflow"]["id"]))
            return "done", "Mock dispatch.", {"status": "done"}

        events_for(definition, external_kweo=dispatch)
        self.assertEqual(calls, [(f"twice[{iteration}]/use@used/dispatch", "wf_used") for iteration in (1, 2)])


if __name__ == "__main__":
    unittest.main()
