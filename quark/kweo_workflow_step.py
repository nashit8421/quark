"""Run an already saved Kweo workflow through its local developer API."""

import hashlib
import json
import re
from time import monotonic, sleep
from uuid import uuid4

from .credentials import resolve_key
from .kweo import Kweo, PROVENANCE, RESPONSE_LIMIT, api_id, object_field, workflow_ref


KWEO_WORKFLOW_STEP = "kweo_workflow"
KWEO_WORKFLOW_REQUIRED = {"workflow", "as"}
KWEO_WORKFLOW_OPTIONAL = {
    "credential_env", "credential_ref", "expected_revision", "expected_version", "params", "wait_seconds",
}
TERMINAL = {"done", "failed", "stopped"}
PROVIDER_STATUSES = TERMINAL | {"queued", "running", "waiting"}
VERSION_FIELDS = ("revision", "version")


class KweoWorkflowFailure(ValueError):
    """A known failure or an unknown outcome, with safe evidence for the graph."""

    def __init__(self, message: str, evidence: dict):
        super().__init__(message)
        self.evidence = evidence


def valid_version(value) -> bool:
    return (type(value) is int and 0 <= value <= 2**63 - 1) or (
        isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}", value) is not None
    )


def encode_json(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")


def validate_kweo_workflow_step(step: dict) -> None:
    required = KWEO_WORKFLOW_REQUIRED | {"type"}
    if not isinstance(step, dict) or not required <= step.keys() <= required | KWEO_WORKFLOW_OPTIONAL | {"next"}:
        raise ValueError("Invalid fields for a Kweo workflow step.")
    if step["type"] != KWEO_WORKFLOW_STEP:
        raise ValueError("Expected a Kweo workflow step.")
    if not isinstance(step["as"], str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,63}", step["as"]):
        raise ValueError("A Kweo workflow step needs a graph output identifier.")
    workflow = step["workflow"]
    if not isinstance(workflow, dict) or workflow.keys() not in ({"id"}, {"name"}):
        raise ValueError("Select a saved Kweo workflow by explicit public ID or exact name.")
    if "id" in workflow:
        api_id(workflow["id"], "workflow ID")
    else:
        workflow_ref(workflow["name"])

    credential_fields = {"credential_env", "credential_ref"} & step.keys()
    if len(credential_fields) != 1:
        raise ValueError("Choose one Kweo credential environment variable or reference.")
    source = f"env:{step['credential_env']}" if "credential_env" in step else step["credential_ref"]
    if ("credential_env" in step and not isinstance(step["credential_env"], str)) or not isinstance(source, str):
        raise ValueError("Invalid Kweo credential reference.")
    kind, _, target = source.partition(":")
    if not ((kind == "env" and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", target))
            or (kind == "keychain" and 0 < len(target) <= 200 and target.isprintable())):
        raise ValueError("Kweo credential references use env:VARIABLE or keychain:SERVICE.")
    for field in VERSION_FIELDS:
        key = f"expected_{field}"
        if key in step and not valid_version(step[key]):
            raise ValueError(f"Invalid expected Kweo workflow {field}.")
    wait = step.get("wait_seconds", 30)
    if type(wait) is not int or not 1 <= wait <= 120:
        raise ValueError("Kweo wait_seconds must be an integer from 1 to 120.")
    params = step.get("params", {})
    if not isinstance(params, dict) or len(params) > 32:
        raise ValueError("Kweo parameters must be an object with at most 32 entries.")
    for key, value in params.items():
        if (not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,63}", key)
                or type(value) not in {str, bool, int, type(None)}
                or (type(value) is int and abs(value) > 2**63 - 1)
                or (isinstance(value, str) and (len(value) > 4096 or "\0" in value))):
            raise ValueError("Kweo parameters must be named, bounded public literals.")
    if len(encode_json(params)) > 8192:
        raise ValueError("Kweo parameters exceed 8 KiB.")


def kweo_workflow_scope(step: dict) -> dict:
    """Offline approval descriptor; store it only after trusted import or activation."""
    validate_kweo_workflow_step(step)
    params = step.get("params", {})
    return {
        **PROVENANCE,
        "action": "run_saved_kweo_workflow",
        "schedule_owner": "Kweo",
        "workflow": dict(step["workflow"]),
        "credential": step.get("credential_ref", f"env:{step.get('credential_env')}"),
        **{key: step[key] for key in ("expected_revision", "expected_version") if key in step},
        "wait_seconds": step.get("wait_seconds", 30),
        "parameter_names": sorted(params),
        "parameters_sha256": hashlib.sha256(encode_json(params)).hexdigest(),
    }


def require_approval(expected: dict, approved_scope: dict) -> str:
    if not isinstance(approved_scope, dict) or encode_json(approved_scope) != encode_json(expected):
        raise ValueError("Explicit approval for this Kweo workflow scope is required.")
    return hashlib.sha256(encode_json(expected)).hexdigest()


def local_request(client: Kweo, route: str, deadline: float, body: dict | None = None) -> dict:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("Kweo workflow wait expired.")
    # Use Quark's fixed loopback transport, with redirects and proxies disabled.
    with client._response(route, body, timeout=min(remaining, 5)) as response:
        raw = response.read(RESPONSE_LIMIT + 1)
    if len(raw) > RESPONSE_LIMIT:
        raise ValueError("Kweo workflow response exceeded the size limit.")
    try:
        result = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("Kweo returned an invalid workflow response.") from None
    if not isinstance(result, dict) or result.get("ok") is False or result.get("error"):
        raise ValueError("Kweo did not confirm the workflow request.")
    return result


def validate_scheduled_step(step: dict) -> None:
    if "id" not in step["workflow"] or not any(f"expected_{field}" in step for field in VERSION_FIELDS):
        raise ValueError("Scheduled Kweo steps need an explicit workflow ID and pinned revision or version.")


def require_inactive_automation(workflow: dict) -> None:
    # https://kweo.ai/developers documents a cron string or {cron, enabled,
    # timezone}, and configurations for webhook/file-watch/page-condition
    # triggers. A missing key is not a documented assertion of inactivity.
    if not {"schedule", "trigger"} <= workflow.keys():
        raise ValueError("Kweo did not confirm the saved workflow's schedule and trigger state.")
    schedule, trigger = workflow["schedule"], workflow["trigger"]
    if schedule is not None and not (
        isinstance(schedule, dict) and schedule.get("enabled") is False
        and isinstance(schedule.get("cron"), str) and schedule["cron"].strip()
    ):
        raise ValueError("The Kweo schedule is enabled or could not be confirmed inactive.")
    if trigger is not None:
        raise ValueError("The Kweo trigger is configured or could not be confirmed inactive.")


def resolve_workflow(client: Kweo, step: dict, deadline: float, *, scheduled: bool = False) -> tuple[str, bool]:
    selector = step["workflow"]
    target = selector.get("id", selector.get("name"))
    response = local_request(client, f"/workflows/{workflow_ref(target)}", deadline)
    workflow = object_field(response, "workflow")
    workflow_id = api_id(workflow.get("id"), "workflow ID")
    if ("id" in selector and workflow_id != selector["id"]) or (
        "name" in selector and workflow.get("name") != selector["name"]
    ):
        raise ValueError("Kweo did not return the explicitly selected workflow.")
    for field in VERSION_FIELDS:
        key = f"expected_{field}"
        if key in step:
            actual = workflow.get(field)
            if type(actual) is not type(step[key]) or actual != step[key]:
                raise ValueError(f"Kweo workflow {field} changed or is unavailable; review and reapprove the definition.")
    for field in VERSION_FIELDS:
        if workflow.get(field) is not None:
            if f"expected_{field}" not in step:
                raise ValueError(f"Kweo reports a workflow {field}; pin the expected value before running it.")
            if not scheduled:
                break
    if scheduled:
        require_inactive_automation(workflow)
    return workflow_id, response.get("requested_run_id") is True


def run_info(response: dict, expected_id: str | None = None) -> tuple[str, str | None]:
    run = response.get("run")
    if run is None and isinstance(response.get("runs"), list) and len(response["runs"]) == 1:
        run = response["runs"][0]
    if not isinstance(run, dict):
        raise ValueError("Kweo returned no workflow run.")
    run_id = api_id(run.get("id") or run.get("task"), "run ID")
    if expected_id is not None and run_id != expected_id:
        raise ValueError("Kweo returned a different workflow run.")
    status = run.get("status")
    return run_id, status if isinstance(status, str) and status in PROVIDER_STATUSES else None


def workflow_result(evidence: dict) -> tuple[str, str, dict]:
    status = evidence["status"]
    if status == "done":
        return status, "Kweo workflow finished.", evidence
    if status in TERMINAL:
        raise KweoWorkflowFailure(f"Kweo workflow ended with status {status}.", evidence)
    if evidence["run_id"] is None:
        message = "Kweo workflow start is unconfirmed and no run ID was received; inspect Kweo before any new attempt."
        reason = evidence.get("reason", "start_unconfirmed")
    else:
        message = f"Kweo workflow outcome is unknown; inspect run {evidence['run_id']} before any new attempt."
        reason = evidence.get("reason", "status_unconfirmed")
    raise KweoWorkflowFailure(message, {**evidence, "status": "unknown", "reason": reason})


def refresh_checkpoint_receipt(evidence, receipt_id, approved_scopes):
    """Look up an existing run with the pinned credential; never send a launch."""
    run_id = api_id(receipt_id, "stored Kweo run ID")
    if evidence.get("run_id") not in (None, run_id):
        raise ValueError("The stored Kweo run IDs disagree.")
    matches = [
        scope for scope in approved_scopes
        if hashlib.sha256(encode_json(scope)).hexdigest() == evidence.get("approval_sha256")
        and scope["workflow"].get("id", evidence.get("workflow_id")) == evidence.get("workflow_id")
    ]
    if len(matches) != 1:
        raise ValueError("The Kweo receipt does not match an approved workflow scope.")
    client = Kweo(resolve_key(reference=matches[0]["credential"]))
    response = local_request(client, f"/workflow-runs/{run_id}", monotonic() + 5)
    _, status = run_info(response, run_id)
    if "requested_run_id" in evidence:
        verify_requested_run(response, evidence, run_id)
    if status != "done":
        raise ValueError("Kweo has not confirmed this recorded run completed successfully.")
    return {key: value for key, value in {
        **evidence, "run_id": run_id, "status": "done", "provider_status": "done",
    }.items() if key not in {"reason", "requested_run_id"}}


def verify_requested_run(response, evidence, run_id):
    if (evidence.get("requested_run_id") != run_id or re.fullmatch(r"quark_[0-9a-f]{32}", run_id) is None
            or object_field(object_field(response, "run"), "workflow").get("id") != evidence["workflow_id"]):
        raise ValueError("Kweo did not confirm the requested run ID and workflow.")


def run_kweo_workflow_step(
    step: dict, *, approved_scope: dict, load_attempt, claim_attempt, record_attempt, cancelled, on_launch_receipt=None,
    scheduled: bool = False,
) -> tuple[str, str, dict]:
    """Run once for an occurrence. Callbacks use a stable per-run/per-node key.

    claim_attempt(state) atomically inserts an absent row and returns whether it
    won; record_attempt(state) durably updates that row. load_attempt() returns
    its latest state or None. Never delete a claim on failure or reuse a key for
    a different activation. on_launch_receipt(run_id) runs once after Kweo
    confirms the ID, before the first poll, even for an immediately terminal run.

    Errors before a claim do not start a run. An unconfirmed start after a claim
    has status "unknown", reason "start_unconfirmed", and no run ID. Unknown
    outcomes after receipt retain that ID. Neither case authorizes another POST.
    Success exports only the status; run outputs are discarded.
    """
    scope = kweo_workflow_scope(step)
    if scheduled:
        validate_scheduled_step(step)
    step = {**step, "workflow": scope["workflow"], "params": dict(step.get("params", {}))}
    approval_hash = require_approval(scope, approved_scope)
    evidence = {
        **PROVENANCE, "schedule_owner": "Quark" if scheduled else "Kweo", "approval_sha256": approval_hash,
        "run_id": None, "provider_status": None, "status": "dispatching",
    }
    previous = load_attempt()
    if previous is not None:
        if previous.get("approval_sha256") != approval_hash:
            raise ValueError("The stored Kweo attempt belongs to a different approval scope.")
        return workflow_result(previous)

    client = Kweo(resolve_key(reference=scope["credential"]))
    deadline = monotonic() + scope["wait_seconds"]
    workflow_id, supports_requested_id = resolve_workflow(client, step, deadline, scheduled=scheduled)
    evidence["workflow_id"] = workflow_id
    if supports_requested_id:
        evidence["requested_run_id"] = f"quark_{uuid4().hex}"
    if cancelled():
        raise ValueError("Quark cancelled before starting a Kweo workflow.")
    if monotonic() >= deadline:
        raise ValueError("Kweo workflow wait expired before dispatch.")
    if not claim_attempt(evidence.copy()):
        previous = load_attempt()
        if previous is not None and previous.get("approval_sha256") == approval_hash:
            return workflow_result(previous)
        return workflow_result(evidence)

    # An older provider cannot silently ignore the ID on this distinct route.
    # Neither route supports an atomic revision precondition.
    body = {"params": step["params"]}
    route = f"/workflows/{workflow_id}/run"
    if supports_requested_id:
        body["run_id"] = evidence["requested_run_id"]
        route += "-with-id"
    try:
        result = local_request(client, route, deadline, body)
        run_id, status = run_info(result)
        if supports_requested_id:
            verify_requested_run(result, evidence, run_id)
    except (ValueError, OSError):
        evidence.update(status="unknown", reason="start_unconfirmed")
        record_attempt(evidence.copy())
        return workflow_result(evidence)

    evidence.pop("requested_run_id", None)
    evidence.update(run_id=run_id, provider_status=status, status=status if status in TERMINAL else "active")
    try:
        if on_launch_receipt is not None:
            on_launch_receipt(run_id)
        record_attempt(evidence.copy())
    except Exception:
        # Still try to retain the run ID if the external receipt sink failed.
        # An already confirmed terminal provider status is preserved separately.
        evidence.update(status="unknown", reason="receipt_record_failed")
        try:
            record_attempt(evidence.copy())
        except Exception:
            pass
        return workflow_result(evidence)
    while status not in TERMINAL:
        remaining = deadline - monotonic()
        if status is None or remaining <= 0 or cancelled():
            reason = "unrecognized_status" if status is None else ("timeout" if remaining <= 0 else "local_cancelled")
            evidence.update(status="unknown", reason=reason)
            break
        sleep(min(1, remaining))
        try:
            _, status = run_info(local_request(client, f"/workflow-runs/{run_id}", deadline), run_id)
        except (ValueError, OSError) as exc:
            timed_out = isinstance(exc, TimeoutError) or getattr(exc, "kind", None) == "timeout"
            evidence.update(status="unknown", reason="timeout" if timed_out else "status_unavailable")
            break
        if status is not None:
            evidence.update(provider_status=status, status=status if status in TERMINAL else "active")
            record_attempt(evidence.copy())
    if evidence["status"] == "unknown":
        record_attempt(evidence.copy())
    return workflow_result(evidence)


def kweo_stop_scope(step: dict, attempt: dict) -> dict:
    """Separate approval for stopping exactly the run recorded by this connector."""
    scope = kweo_workflow_scope(step)
    if attempt.get("approval_sha256") != hashlib.sha256(encode_json(scope)).hexdigest():
        raise ValueError("The stored Kweo attempt belongs to a different approval scope.")
    return {
        **PROVENANCE, "action": "stop_kweo_workflow_run",
        "workflow_id": api_id(attempt.get("workflow_id"), "workflow ID"),
        "run_id": api_id(attempt.get("run_id"), "run ID"), "credential": scope["credential"],
    }


def stop_kweo_workflow_run(step: dict, attempt: dict, *, approved_scope: dict) -> dict:
    """Issue the documented stop once, only with an explicit run-specific approval."""
    scope = kweo_stop_scope(step, attempt)
    require_approval(scope, approved_scope)
    if attempt.get("status") in TERMINAL:
        return attempt.copy()
    client = Kweo(resolve_key(reference=scope["credential"]))
    run_id = scope["run_id"]
    try:
        _, status = run_info(local_request(client, f"/workflow-runs/{run_id}/stop", monotonic() + 5, {}), run_id)
    except (ValueError, OSError):
        status = None
    evidence = attempt.copy()
    evidence.pop("reason", None)
    if status in TERMINAL:
        return {**evidence, "status": status, "provider_status": status}
    return {**evidence, "status": "unknown", "reason": "stop_unconfirmed",
            "provider_status": status or evidence.get("provider_status")}
