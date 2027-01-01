"""Validation and execution of Quark's bounded workflow formats."""

import hashlib
import json
import re
from pathlib import Path
from threading import Lock
from time import monotonic

from .checkpoint_effects import checkpoint_effect_mode, checkpoint_effect_result, dispatch_checkpoint_effect
from .kweo_workflow_step import KWEO_WORKFLOW_STEP, KweoWorkflowFailure
from .workflow_capabilities import (
    CONNECTOR_BUDGETS, CONNECTOR_OPTIONAL, CONNECTOR_STEPS, ConnectorFailure, run_connector,
    validate_connector,
)
from .workflow_composition import (
    COMPOSITION_STEPS, MAX_PARALLEL_BRANCHES, Subflows, parallel_branches, step_counts, subflow_values,
)
from .workspace import READ_LIMIT, list_directory, read_file, read_snapshot, validated_parts


MAX_BYTES = 65_536
VALUE_TYPES = {"text": str, "integer": int, "boolean": bool}
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
CHECKPOINT_SAFE_STEPS = frozenset({
    "read", "assert_snapshot", "assert_listing", "require_text", "report", "report_value",
    "checkpoint", "branch", "repeat", *COMPOSITION_STEPS,
})


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}.")
        result[key] = value
    return result


def parse_object(text):
    try:
        value = json.loads(text, object_pairs_hook=unique_keys)
    except RecursionError as exc:
        raise ValueError("JSON nesting is too deep.") from exc
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object.")
    return value


def load_workflow(path: Path) -> dict:
    with path.open("rb") as source:
        data = source.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("Workflow definition exceeds 64 KiB.")
    return validate_definition(parse_object(data), path.absolute().parent)


def text(value):
    return isinstance(value, str) and bool(value) and "\0" not in value


def named(value):
    return isinstance(value, str) and IDENTIFIER.fullmatch(value) is not None


def fields(value, required, optional=()):
    return isinstance(value, dict) and set(required) <= value.keys() <= set(required) | set(optional)


def validate_legacy(steps):
    if not isinstance(steps, list) or not 1 <= len(steps) <= 12:
        raise ValueError("Expected 1–12 workflow steps.")
    reads = set()
    for step in steps:
        if not isinstance(step, dict) or not all(text(value) for value in step.values()):
            raise ValueError("Workflow steps must be objects with nonempty string values.")
        kind = step.get("type")
        if kind == "read" and step.keys() == {"type", "path", "as"}:
            if not validated_parts(step["path"]) or step["as"] in reads:
                raise ValueError("A read needs a relative file path and a unique output name.")
            reads.add(step["as"])
        elif kind == "require_text" and step.keys() == {"type", "from", "contains"}:
            if step["from"] not in reads:
                raise ValueError("require_text must reference an earlier read step.")
        elif kind != "report" or step.keys() != {"type", "message"}:
            raise ValueError("Supported steps are read, require_text, and report.")


def input_types(schema):
    if not isinstance(schema, dict) or len(schema) > 32:
        raise ValueError("Workflow inputs must be an object with at most 32 entries.")
    result = {}
    for name, spec in schema.items():
        if not named(name) or not fields(spec, {"type"}, {"default"}):
            raise ValueError("Each input requires an identifier and a type, with an optional default.")
        kind = spec["type"]
        if not isinstance(kind, str) or kind not in VALUE_TYPES:
            raise ValueError(f"Invalid type for input {name}.")
        result[name] = VALUE_TYPES[kind]
        if "default" in spec and type(spec["default"]) is not result[name]:
            raise ValueError(f"Default value for input {name} must be of type {kind}.")
    return result


def resolve_inputs(workflow, supplied=None):
    schema = workflow.get("inputs", {})
    supplied = {} if supplied is None else supplied
    if not isinstance(supplied, dict) or supplied.keys() - schema.keys():
        raise ValueError("Unknown workflow input or invalid input object.")
    result = {}
    for name, spec in schema.items():
        if name not in supplied and "default" not in spec:
            raise ValueError(f"Missing required workflow input: {name}.")
        value = supplied.get(name, spec.get("default"))
        if type(value) is not VALUE_TYPES[spec["type"]]:
            raise ValueError(f"Input {name} must be of type {spec['type']}.")
        result[name] = value
    if len(json.dumps(result)) > MAX_BYTES:
        raise ValueError("Workflow inputs exceed 64 KiB.")
    return result


def validate_definition(workflow: dict, base: Path | None = None) -> dict:
    if not isinstance(workflow, dict):
        raise ValueError("Expected a JSON workflow object.")
    if "version" not in workflow:
        if workflow.keys() != {"name", "workspace", "steps"}:
            raise ValueError("Expected a workflow with name, workspace, and steps.")
        validate_legacy(workflow["steps"])
    else:
        if not fields(workflow, {"version", "name", "workspace", "graph"},
                      {"inputs", "max_steps", "subflows"} | {budget for budget, _ in CONNECTOR_BUDGETS.values()}):
            raise ValueError("Expected a versioned workflow with name, workspace, and graph.")
        if type(workflow["version"]) is not int or workflow["version"] != 1:
            raise ValueError("Unsupported workflow schema version.")
        limit = workflow.get("max_steps", 100)
        if type(limit) is not int or not 1 <= limit <= 250:
            raise ValueError("max_steps must be an integer from 1 to 250.")
        subflows = Subflows(workflow.get("subflows", {}), input_types, VALUE_TYPES, validate_graph, named, fields)
        for name in subflows.definitions:
            subflows.validate(name, 1)
        maximum = validate_graph(workflow["graph"], input_types(workflow.get("inputs", {})), 1, subflows=subflows)
        if maximum > limit:
            raise ValueError(f"Graph can visit {maximum} steps, exceeding max_steps ({limit}).")
        counts = step_counts(workflow, CONNECTOR_STEPS)
        for kind, (budget, ceiling) in CONNECTOR_BUDGETS.items():
            cap = workflow.get(budget, 0)
            if type(cap) is not int or not 0 <= cap <= ceiling:
                raise ValueError(f"{budget} must be an integer from 0 to {ceiling}.")
            if counts[kind] > cap:
                raise ValueError(f"The graph exceeds its explicit {budget} budget.")
    if not text(workflow.get("name")) or not workflow["name"].strip() or len(workflow["name"]) > 120:
        raise ValueError("Workflow name must have 1–120 characters.")
    if not text(workflow.get("workspace")):
        raise ValueError("Workflow requires a workspace directory.")
    if len(json.dumps(workflow, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_BYTES:
        raise ValueError("Workflow definition exceeds 64 KiB.")
    root = ((base or Path.cwd()) / Path(workflow["workspace"]).expanduser()).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Workflow workspace must be a directory.")
    return {**workflow, "workspace": str(root)}


def validate_recorded_path(path, *, directory):
    if not text(path) or not path.isprintable() or len(path.encode("utf-8")) > 512:
        raise ValueError("Expected a printable workspace path of at most 512 UTF-8 bytes.")
    parts = validated_parts(path)
    if not directory and not parts:
        raise ValueError("Expected a relative file path.")
    # Recording a selector persists it even though the result itself is discarded.
    for part in parts:
        words = re.split(r"[^a-z0-9]+", part.casefold())
        if set(words) & {"credentials", "credential", "password", "passwords", "secret", "secrets", "token", "tokens"}:
            raise ValueError("That selector appears to identify secret material.")
    return "/".join(parts) or "."


def validate_range(start, end):
    if type(start) is not int or not 1 <= start <= 1_000_000 or (
        end is not None and (type(end) is not int or not start <= end <= 1_000_000)
    ):
        raise ValueError("Expected an inclusive line range within lines 1–1,000,000.")


def observation_evidence(kind, result):
    if result.get("truncated") is not False:
        raise ValueError("A complete result is required to verify a recorded action.")
    if kind == "assert_snapshot":
        content = result.get("text")
        if not isinstance(content, str):
            raise ValueError("Expected a text snapshot.")
        payload = content.encode("utf-8")
        if len(payload) > READ_LIMIT:
            raise ValueError("Snapshot exceeds the observation limit.")
        return {"sha256": hashlib.sha256(payload).hexdigest(), "bytes": len(payload)}
    if kind == "assert_listing":
        entries = result.get("entries")
        if not isinstance(entries, list) or len(entries) > 200 or not all(
            isinstance(item, str) and len(item) <= 256 for item in entries
        ):
            raise ValueError("Expected a bounded directory listing.")
        payload = json.dumps(sorted(entries), separators=(",", ":")).encode("ascii")
        return {"sha256": hashlib.sha256(payload).hexdigest(), "entries": len(entries)}
    raise ValueError("Unknown observation type.")


STEP_FIELDS = {
    "read": {"path", "as"},
    "assert_snapshot": {"path", "start_line", "end_line", "sha256"},
    "assert_listing": {"path", "sha256"},
    "require_text": {"from", "contains"},
    "report": {"message"},
    "notify": {"message"},
    "report_value": {"from"},
    "checkpoint": set(),
    "branch": {"condition", "then", "else"},
    "repeat": {"times", "body"},
    **COMPOSITION_STEPS,
    **CONNECTOR_STEPS,
}


def check_parallel_step(parallel, kind, step, node):
    if not parallel:
        return
    if step.get("detached_checkpoint") and parallel != "checkpoint":
        raise ValueError(f"Detached connector {node} needs a parallel group with checkpoint_effects.")
    if kind == "parallel" and step.get("allow_effects", False):
        raise ValueError(f"An effectful parallel group must be outside other parallel groups ({node}).")
    if kind in CHECKPOINT_SAFE_STEPS:
        return
    if parallel not in {"effects", "checkpoint"} or (kind not in CONNECTOR_STEPS and kind != "notify"):
        raise ValueError(f"Parallel branches cannot contain effects ({kind} at {node}).")
    if parallel == "checkpoint":
        if kind not in {KWEO_WORKFLOW_STEP, "notify"} and checkpoint_effect_mode(step) is None:
            raise ValueError(f"Parallel connector {node} needs an explicit checkpoint_output.")
    elif "checkpoint_output" in step:
        raise ValueError(f"Parallel connector {node} cannot request per-step checkpoint output.")


def parallel_mode(step):
    if step.get("checkpoint_effects"):
        return "checkpoint"
    return "effects" if step.get("allow_effects") else "safe"


def targets(step):
    if step["type"] == "branch":
        return tuple(target for target in (step["then"], step["else"]) if target is not None)
    successor = step.get("next")
    return () if successor is None else (successor,)


def validate_graph(graph, inherited, depth, *, subflows=None, parallel=False, exports=None):
    if depth > 4:
        raise ValueError("Workflow graphs can nest at most four levels.")
    if not fields(graph, {"entry", "nodes"}):
        raise ValueError("A workflow graph requires entry and nodes.")
    nodes = graph["nodes"]
    entry = graph["entry"]
    if not isinstance(nodes, dict) or not 1 <= len(nodes) <= 64 or not all(map(named, nodes)):
        raise ValueError("A graph requires 1–64 nodes with valid identifiers.")
    if not named(entry) or entry not in nodes:
        raise ValueError("Graph entry must identify an existing node.")
    declared = set(inherited)
    for name, step in nodes.items():
        kind = step.get("type") if isinstance(step, dict) else None
        if not isinstance(kind, str) or kind not in STEP_FIELDS:
            raise ValueError(f"Unsupported step type at node {name}.")
        optional = set() if kind == "branch" else {"next"} | CONNECTOR_OPTIONAL.get(kind, set())
        if kind == "subflow":
            optional.add("outputs")
        if kind == "parallel":
            optional.update({"allow_effects", "checkpoint_effects"})
        if not fields(step, {"type"} | STEP_FIELDS[kind], optional):
            raise ValueError(f"Invalid fields for {kind} node {name}.")
        if any(not named(target) or target not in nodes for target in targets(step)):
            raise ValueError(f"Node {name} has an unknown successor.")
        if kind == "parallel":
            if any(type(step.get(key, False)) is not bool for key in ("allow_effects", "checkpoint_effects")):
                raise ValueError(f"Parallel {name} requires boolean allow_effects and checkpoint_effects flags.")
            if step.get("checkpoint_effects") and not step.get("allow_effects"):
                raise ValueError(f"Parallel {name} needs allow_effects to enable checkpoint_effects.")
        check_parallel_step(parallel, kind, step, name)
        if kind == "read" or kind in CONNECTOR_STEPS:
            output = step["as"]
            if kind == "read" and (not text(step["path"]) or not validated_parts(step["path"])):
                raise ValueError(f"Read {name} requires a relative file path.")
            if not named(output) or output in declared:
                raise ValueError(f"Node {name} requires a unique output identifier.")
            declared.add(output)
            if kind in CONNECTOR_STEPS:
                validate_connector(kind, step)
        elif kind == "subflow":
            if subflows is None:
                raise ValueError(f"Node {name} requires a pinned subflow definition.")
            subflows.declare_call(step, name, declared)
        elif kind in {"assert_snapshot", "assert_listing"}:
            validate_recorded_path(step["path"], directory=kind == "assert_listing")
            digest = step["sha256"]
            if not isinstance(digest, str) or not SHA256.fullmatch(digest):
                raise ValueError(f"Node {name} requires a lowercase SHA-256 digest.")
            if kind == "assert_snapshot":
                validate_range(step["start_line"], step["end_line"])

    visiting, visited, order = set(), set(), []

    def visit(name):
        if name in visiting:
            raise ValueError(f"Graph cycle at {name}; use a bounded repeat node.")
        if name not in visited:
            visiting.add(name)
            for target in targets(nodes[name]):
                visit(target)
            visiting.remove(name)
            visited.add(name)
            order.append(name)

    visit(entry)
    if visited != nodes.keys():
        raise ValueError(f"Unreachable graph nodes: {', '.join(sorted(nodes.keys() - visited))}.")

    available = {entry: dict(inherited)}
    costs = {}
    for name in reversed(order):
        values = dict(available[name])
        step = nodes[name]
        kind = step["type"]
        cost = 1
        if kind == "read":
            values[step["as"]] = str
        elif kind in CONNECTOR_STEPS:
            if kind == "local_model" and (not named(step["from"]) or values.get(step["from"]) is not str):
                raise ValueError(f"Model node {name} requires a text input available on every path.")
            values[step["as"]] = str
        elif kind == "require_text":
            validate_condition({"from": step["from"], "contains": step["contains"]}, values, name)
        elif kind == "branch":
            validate_condition(step["condition"], values, name)
        elif kind in {"report", "notify"} and (not text(step["message"]) or len(step["message"]) > 2048):
            raise ValueError(f"{kind.capitalize()} {name} requires a nonempty message of at most 2048 characters.")
        elif kind == "report_value" and (not named(step["from"]) or step["from"] not in values):
            raise ValueError(f"Report node {name} requires an input available on every path.")
        elif kind == "repeat":
            times = step["times"]
            if type(times) is not int or not 1 <= times <= 20:
                raise ValueError(f"Repeat {name} requires times from 1 to 20.")
            cost += times * validate_graph(step["body"], values, depth + 1, subflows=subflows, parallel=parallel)
        elif kind == "subflow":
            cost += subflows.validate_call(step, name, values, depth + 1, parallel)
        elif kind == "parallel":
            branches = step["branches"]
            if (not isinstance(branches, dict) or not 2 <= len(branches) <= MAX_PARALLEL_BRANCHES
                    or not all(map(named, branches))):
                raise ValueError(f"Parallel {name} requires 2–{MAX_PARALLEL_BRANCHES} named branches.")
            branch_mode = parallel_mode(step)
            cost += sum(validate_graph(branches[branch], values, depth + 1, subflows=subflows, parallel=branch_mode)
                        for branch in sorted(branches))
        if exports and (None in (step["then"], step["else"]) if kind == "branch" else step.get("next") is None):
            for source, expected in exports.items():
                if values.get(source) is not expected:
                    raise ValueError(f"Subflow output {source} requires its declared type on every exit path.")
        costs[name] = cost
        for target in targets(step):
            if target not in available:
                available[target] = values.copy()
            else:
                available[target] = {
                    key: value for key, value in available[target].items() if key in values
                }
    for name in order:
        costs[name] += max((costs[target] for target in targets(nodes[name])), default=0)
    return costs[entry]


def validate_condition(condition, values, name):
    if fields(condition, {"from", "contains"}):
        operator = "contains"
    elif fields(condition, {"from", "equals"}):
        operator = "equals"
    else:
        raise ValueError(f"Node {name} requires a contains or equals condition.")
    source = condition["from"]
    if not named(source) or source not in values:
        raise ValueError(f"Condition at {name} needs an input or an output available on every path.")
    expected = values[source]
    if operator == "contains":
        if expected is not str or not text(condition[operator]):
            raise ValueError(f"Condition at {name} requires text source and nonempty text match.")
    elif type(condition[operator]) is not expected:
        raise ValueError(f"Condition at {name} must compare values of the same type.")


def matches(condition, values):
    value = values[condition["from"]]
    if "contains" in condition:
        return condition["contains"] in value
    return value == condition["equals"]


class WorkflowCancelled(Exception):
    pass


class _CheckpointVerified(Exception):
    pass


def execute_workflow(workflow, inputs, record, cancelled, expected_reads=None, *,
                     checkpoint_prefix=(), before_effect=None, external_kweo=None,
                     before_kweo_effect=None, checkpoint_kweo=None, checkpoint_only=False,
                     run_checkpoint_effect=None, checkpoint_effect=None, publish_parallel_notification=None,
                     begin_parallel_effect=None, stage_parallel_branch=None, record_parallel_checkpoint=None,
                     complete_parallel_effect=None, run_detached_parallel=None,
                     pending_parallel=None, parallel_receipt=None):
    """Verify recorded steps without dispatching effects, then continue the same traversal.

    checkpoint_kweo and checkpoint_effect supply offline receipts for an exact
    ordinal and node. checkpoint_only stops at the prefix boundary without recording steps.
    """
    if checkpoint_only and (not checkpoint_prefix or expected_reads is not None):
        raise ValueError("Checkpoint-only verification requires a recorded prefix.")
    workspace = Path(workflow["workspace"])
    if checkpoint_prefix:
        try:
            current_workspace = workspace.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError("The pinned checkpoint workspace is unavailable.") from exc
        if current_workspace != workspace:
            raise ValueError("The pinned checkpoint workspace has changed.")
    maximum = workflow.get("max_steps", 100)
    index = 0
    observed_reads = 0
    connector_counts = dict.fromkeys(CONNECTOR_STEPS, 0)
    connector_lock = Lock()
    notification_lock = Lock()
    subflows = workflow.get("subflows", {})

    def check_cancelled():
        if cancelled():
            raise WorkflowCancelled

    def start_step(kind, node, effect_mode, *, dispatched=False):
        nonlocal index
        check_cancelled()
        index += 1
        if index > maximum:
            raise ValueError("Workflow exceeded its step limit.")
        if index <= len(checkpoint_prefix):
            recorded_kind, recorded_node, _ = checkpoint_prefix[index - 1]
            verifiable = (kind in CHECKPOINT_SAFE_STEPS
                          or (kind == KWEO_WORKFLOW_STEP and checkpoint_kweo is not None)
                          or (effect_mode is not None and checkpoint_effect is not None))
            if not verifiable or (kind, node) != (recorded_kind, recorded_node):
                raise ValueError(f"Checkpoint path could not be verified at {node}.")
        elif dispatched:
            return
        elif kind == KWEO_WORKFLOW_STEP and before_kweo_effect is not None:
            before_kweo_effect(index, node)
        elif (kind not in CHECKPOINT_SAFE_STEPS and before_effect is not None
              and (effect_mode is None or run_checkpoint_effect is None)):
            before_effect()

    def evaluate_step(step, node, values, *, effect_mode=None, verifying=False, concurrent=False, retain=None,
                      reuse=None):
        kind = step["type"]
        started = monotonic()
        detail = "Checkpoint reached."
        result = None
        failure = None
        try:
            if kind == "read":
                content = read_file(workspace, step["path"])
                data = content.encode("utf-8")
                result = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                values[step["as"]] = content
                detail = step["path"]
            elif kind in {"assert_snapshot", "assert_listing"}:
                if kind == "assert_snapshot":
                    observation = read_snapshot(workspace, step["path"], step["start_line"], step["end_line"])
                else:
                    observation = list_directory(workspace, step["path"])
                result = observation_evidence(kind, observation)
                if result["sha256"] != step["sha256"]:
                    raise ValueError(f"Recorded observation changed at {node}.")
                detail = step["path"]
            elif kind == "require_text":
                if not matches(step, values):
                    raise ValueError(f"Required text was absent at step {node}.")
                detail, result = "Text matched.", True
            elif kind == "notify" and reuse is not None:
                _, detail, result = reuse()
            elif kind == "notify" and concurrent:
                with notification_lock:
                    if retain is None:
                        _, detail, result = dispatch_checkpoint_effect(step, None, publish_parallel_notification)
                    else:
                        (_, detail, result), receipt = dispatch_checkpoint_effect(
                            step, None, publish_parallel_notification, return_receipt=True,
                        )
                        retain("notification", receipt)
            elif kind == "notify" and (verifying or run_checkpoint_effect is not None):
                if verifying:
                    _, detail, result = checkpoint_effect(index, node, step)
                else:
                    _, detail, result = run_checkpoint_effect(index, node, step, None)
            elif kind in {"report", "notify"}:
                detail, result = step["message"], step["message"]
            elif kind == "report_value":
                detail = result = display_report(values[step["from"]])
            elif kind in CONNECTOR_STEPS:
                budget, _ = CONNECTOR_BUDGETS[kind]
                with connector_lock:
                    connector_counts[kind] += 1
                    if connector_counts[kind] > workflow.get(budget, 0):
                        raise ValueError(f"Workflow exceeded its {budget} budget.")
                validate_connector(kind, step)
                if reuse is not None:
                    value, detail, result = reuse()
                elif kind == KWEO_WORKFLOW_STEP:
                    if verifying:
                        result = checkpoint_kweo(index, node, step)
                        if (not isinstance(result, dict) or result.get("status") != "done"
                                or result.get("provider_status") != "done"):
                            raise ValueError("The Kweo checkpoint outcome is not confirmed successful.")
                        value = "done"
                    elif external_kweo is None:
                        raise ValueError("No approved Kweo dispatcher is available for this run.")
                    else:
                        value, detail, result = external_kweo(node, step)
                elif effect_mode is not None and verifying:
                    value, detail, result = checkpoint_effect(index, node, step)
                elif effect_mode is not None:
                    def dispatch():
                        return run_connector(workspace, kind, step, values)

                    if retain is not None:
                        (value, detail, result), receipt = dispatch_checkpoint_effect(
                            step, dispatch, None, return_receipt=True,
                        )
                        retain(effect_mode, receipt)
                    elif run_checkpoint_effect is not None:
                        detached_input = {"input_text": values[step["from"]]} if (
                            kind == "local_model" and step.get("detached_checkpoint")
                        ) else {}
                        value, detail, result = run_checkpoint_effect(index, node, step, dispatch, **detached_input)
                    elif step.get("detached_checkpoint"):
                        raise ValueError("Detached connector execution requires the durable workflow scheduler.")
                    else:
                        value, detail, result = dispatch_checkpoint_effect(step, dispatch, None)
                else:
                    value, detail, result = run_connector(workspace, kind, step, values)
                if kind == "sandbox_check" and result["exit_code"] != 0:
                    raise ValueError(detail)
                values[step["as"]] = value
            elif kind == "branch":
                result = matches(step["condition"], values)
                detail = "Then branch." if result else "Else branch."
            elif kind == "repeat":
                result = step["times"]
                detail = f"Entering {result} iteration(s)."
            elif kind == "subflow":
                result = step["name"]
                detail = f"Entering subflow {result}."
            elif kind == "parallel":
                result = sorted(step["branches"])
                detail = f"Entering {len(result)} parallel branches."
            elif kind != "checkpoint":
                raise ValueError(f"Unsupported step type at {node}.")
        except (ValueError, OSError) as exc:
            if isinstance(exc, (ConnectorFailure, KweoWorkflowFailure)):
                result = exc.evidence
            failure = exc
            detail = str(exc)
        return detail, result, failure, round((monotonic() - started) * 1000, 3)

    def finish_step(kind, node, outcome):
        nonlocal observed_reads
        detail, result, failure, duration = outcome
        if kind == "read" and failure is None:
            if expected_reads is not None and (
                observed_reads >= len(expected_reads) or expected_reads[observed_reads] != (node, result)
            ):
                detail = f"Replay input changed at {node}."
                failure = ValueError(detail)
            observed_reads += 1
        if index <= len(checkpoint_prefix):
            if failure is not None:
                raise ValueError(f"Checkpoint prerequisite could not be verified at {node}.") from failure
            _, _, recorded_result = checkpoint_prefix[index - 1]
            if json.dumps(recorded_result, sort_keys=True) != json.dumps(result, sort_keys=True):
                raise ValueError(f"Checkpoint evidence changed at {node}.")
            if checkpoint_only and index == len(checkpoint_prefix):
                raise _CheckpointVerified
        else:
            evidence = {
                "node": node, "status": "failed" if failure else "done",
                "duration_ms": duration, "result": result,
            }
            record(index, kind, detail, evidence)
        if failure is not None:
            raise failure
        return result

    def run_step(step, node, values):
        kind = step["type"]
        effect_mode = checkpoint_effect_mode(step)
        start_step(kind, node, effect_mode)
        outcome = evaluate_step(step, node, values, effect_mode=effect_mode, verifying=index <= len(checkpoint_prefix))
        return finish_step(kind, node, outcome)

    def run_parallel(branches, values, node, branch_mode):
        group_index = index
        checkpointed = branch_mode == "checkpoint"
        committed_events = []
        if checkpointed and any(callback is None for callback in (
            begin_parallel_effect, stage_parallel_branch, record_parallel_checkpoint, complete_parallel_effect,
        )):
            raise ValueError("Effectful parallel checkpoints need the durable workflow scheduler.")
        saved = {}
        partial = {}
        if pending_parallel is not None and group_index == pending_parallel[0]:
            _, parent, saved, partial = pending_parallel
            if not checkpointed or node != parent or (saved.keys() | partial.keys()) - branches.keys():
                raise ValueError("The resumed parallel group does not match its pinned definition.")

        def verify_branch(name, events, *, complete):
            observed = 0
            snapshots = {}

            def verify(step, path, branch_values):
                nonlocal observed
                kind = step["type"]
                if observed >= len(events) or (kind, path) != tuple(events[observed][:2]):
                    raise ValueError(f"Saved parallel path changed at {path}.")
                _, _, (_, expected, _, _), receipt = events[observed]
                observed += 1

                def reuse():
                    if kind == KWEO_WORKFLOW_STEP and parallel_receipt is not None:
                        return "done", "Kweo workflow finished.", parallel_receipt(path, step)
                    mode = checkpoint_effect_mode(step)
                    if mode is None or receipt is None or receipt[0] != mode:
                        raise ValueError(f"Saved parallel receipt is missing at {path}.")
                    return checkpoint_effect_result(mode, receipt[1])

                outcome = evaluate_step(
                    step, path, branch_values, reuse=reuse if kind not in CHECKPOINT_SAFE_STEPS else None,
                )
                if outcome[2] is not None or json.dumps(outcome[1], sort_keys=True) != json.dumps(expected, sort_keys=True):
                    raise ValueError(f"Saved parallel evidence changed at {path}.")
                if not complete:
                    snapshots[path] = (outcome[1], branch_values.copy())
                    if observed == len(events):
                        raise _CheckpointVerified
                return outcome[1]

            try:
                run_graph(branches[name], values.copy(), f"{node}{{{name}}}/", verify, parallel=branch_mode)
            except _CheckpointVerified:
                pass
            if observed != len(events):
                raise ValueError(f"Saved parallel branch {name} ended before all evidence was verified.")
            return snapshots

        for name, events in saved.items():
            check_cancelled()
            verify_branch(name, events, complete=True)
        snapshots = {}
        for name, events in partial.items():
            check_cancelled()
            snapshots[name] = verify_branch(name, events, complete=False)

        def run_branch(name, graph, snapshot, stop):
            if name in saved:
                return saved[name], None
            events = list(partial.get(name, ()))
            verified = snapshots.get(name, {}).copy()

            def buffer(step, path, branch_values):
                if stop.is_set():
                    raise WorkflowCancelled
                if path in verified:
                    result, observed_values = verified.pop(path)
                    branch_values.clear()
                    branch_values.update(observed_values)
                    return result
                if verified:
                    raise ValueError(f"The resumed parallel path diverged at {path}.")
                if len(events) >= maximum:
                    raise ValueError("Workflow exceeded its step limit.")
                kind = step["type"]
                external = kind not in CHECKPOINT_SAFE_STEPS
                if external:
                    check_cancelled()
                    if checkpointed:
                        begin_parallel_effect(group_index, node, name, path, step, events)
                    elif before_effect is not None:
                        before_effect()
                receipt = None

                def retain(mode, result):
                    nonlocal receipt
                    receipt = (mode, result)

                def detached():
                    if run_detached_parallel is None:
                        raise ValueError("Detached connector execution requires the durable workflow scheduler.")
                    detached_input = {"input_text": branch_values[step["from"]]} if kind == "local_model" else {}
                    outcome, stored = run_detached_parallel(group_index, node, name, path, **detached_input)
                    retain(*stored)
                    return outcome

                outcome = evaluate_step(
                    step, path, branch_values, concurrent=True,
                    effect_mode=checkpoint_effect_mode(step) if checkpointed else None,
                    retain=retain if checkpointed else None,
                    reuse=detached if step.get("detached_checkpoint") else None,
                )
                events.append((kind, path, outcome, receipt))
                if outcome[2] is not None:
                    raise outcome[2]
                if external and checkpointed:
                    complete_parallel_effect(group_index, node, name, path, events)
                return outcome[1]

            try:
                run_graph(graph, dict(snapshot), f"{node}{{{name}}}/", buffer, parallel=branch_mode)
            except (ValueError, OSError) as exc:
                return events, exc
            if checkpointed:
                stage_parallel_branch(group_index, node, name, events)
            return events, None

        def consume(branch):
            events, failure = branch
            if checkpointed:
                if failure is not None:
                    raise failure
                committed_events.extend(events)
                return
            for kind, path, outcome, _ in events:
                start_step(kind, path, None, dispatched=kind not in CHECKPOINT_SAFE_STEPS)
                finish_step(kind, path, outcome)
            if failure is not None:
                raise failure

        parallel_branches(branches, values, run_branch, consume, check_cancelled)
        if checkpointed:
            for kind, path, _, _ in committed_events:
                start_step(kind, path, None, dispatched=True)
            record_parallel_checkpoint(group_index, node)

    def run_graph(graph, values, prefix="", perform=run_step, *, parallel=False):
        name = graph["entry"]
        while name is not None:
            step = graph["nodes"][name]
            node = prefix + name
            kind = step["type"]
            check_parallel_step(parallel, kind, step, node)
            result = perform(step, node, values)
            name = step.get("next")
            if kind == "branch":
                name = step["then" if result else "else"]
            elif kind == "repeat":
                for iteration in range(1, step["times"] + 1):
                    run_graph(step["body"], values.copy(), f"{node}[{iteration}]/", perform, parallel=parallel)
            elif kind == "subflow":
                spec = subflows[step["name"]]
                passed = subflow_values(spec, step["inputs"], values)
                run_graph(spec["graph"], passed, f"{node}@{step['name']}/", perform, parallel=parallel)
                for output, destination in step.get("outputs", {}).items():
                    values[destination] = passed[spec["outputs"][output]["from"]]
            elif kind == "parallel":
                branches = step["branches"]
                branch_mode = parallel_mode(step)
                # Nested groups share the enclosing worker. Verification visits only the
                # evidence needed and never speculatively observes a later branch.
                if parallel or index < len(checkpoint_prefix) or expected_reads is not None:
                    for branch in sorted(branches):
                        run_graph(branches[branch], values.copy(), f"{node}{{{branch}}}/", perform,
                                  parallel=branch_mode)
                else:
                    run_parallel(branches, values, node, branch_mode)

    try:
        if "version" in workflow:
            if type(workflow["version"]) is not int or workflow["version"] != 1:
                raise ValueError("Unsupported workflow schema version.")
            run_graph(workflow["graph"], dict(inputs))
        else:
            values = {}
            for number, step in enumerate(workflow["steps"], 1):
                run_step(step, str(number), values)
    except _CheckpointVerified:
        return
    if index < len(checkpoint_prefix):
        raise ValueError("Workflow ended before all checkpoint evidence was verified.")
    if expected_reads is not None and observed_reads != len(expected_reads):
        raise ValueError("Replay ended before all recorded inputs were observed.")


def display_report(value) -> str:
    return value[:2048] if isinstance(value, str) else json.dumps(value)
