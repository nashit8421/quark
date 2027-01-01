"""Offline proof and recovery for explicitly approved Kweo checkpoint steps."""

import json

from .kweo import PROVENANCE, api_id
from .kweo_workflow_step import KWEO_WORKFLOW_STEP, encode_json, kweo_workflow_scope, require_approval
from .workflows import execute_workflow


RECEIPT_FIELDS = PROVENANCE.keys() | {
    "schedule_owner", "approval_sha256", "workflow_id", "run_id", "provider_status", "status",
}


def ensure_checkpoint_kweo_table(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS workflow_checkpoint_kweo_intents (
            run_id TEXT NOT NULL, step INTEGER NOT NULL, node TEXT NOT NULL,
            PRIMARY KEY (run_id, step), UNIQUE (run_id, node)
        )
    """)


def mark_checkpoint_kweo_intent(connection, run_id, step, node):
    """Commit this intent before any call to the Kweo dispatcher."""
    inserted = connection.execute("""
        INSERT INTO workflow_checkpoint_kweo_intents (run_id, step, node)
        SELECT id, ?, ? FROM job_runs WHERE id = ?
            AND (origin = 'manual' OR (origin = 'schedule' AND kweo_schedule_generation IS NOT NULL))
            AND status = 'running' AND cancel_requested = 0 AND recorded_step = ?
        ON CONFLICT DO NOTHING
    """, (step, node, run_id, step - 1))
    return bool(inserted.rowcount)


def confirmed_kweo_receipt(step, evidence, receipt_id, approved_scopes, *, schedule_owner="Kweo"):
    """Validate the bounded journal entry for a particular pinned, approved step.

    The journal's approval hash includes all pinned version fields. The Kweo
    dispatcher checked those fields before dispatch; Kweo's start endpoint has
    no atomic version precondition. For a name selector the resolved workflow
    ID is the one stored by that preflight, not a fresh name lookup.
    """
    expected = kweo_workflow_scope(step)
    expected_json = encode_json(expected)
    approval = next((scope for scope in approved_scopes if encode_json(scope) == expected_json), None)
    approval_hash = require_approval(expected, approval)
    evidence = _terminal_receipt(evidence, receipt_id, schedule_owner)
    if evidence["approval_sha256"] != approval_hash:
        raise ValueError("The Kweo checkpoint receipt belongs to a different approval scope.")
    if "id" in step["workflow"] and evidence["workflow_id"] != step["workflow"]["id"]:
        raise ValueError("The Kweo checkpoint receipt belongs to a different workflow.")
    return evidence.copy()


def _terminal_receipt(evidence, receipt_id, schedule_owner):
    if (not isinstance(evidence, dict) or evidence.keys() != RECEIPT_FIELDS
            or any(evidence[key] != value for key, value in PROVENANCE.items())
            or evidence["schedule_owner"] != schedule_owner
            or evidence["status"] != "done" or evidence["provider_status"] != "done"):
        raise ValueError("A Kweo step may have started without a confirmed successful outcome.")
    if api_id(receipt_id, "recorded Kweo run ID") != api_id(evidence["run_id"], "Kweo run ID"):
        raise ValueError("The Kweo checkpoint receipt has a different run ID.")
    api_id(evidence["workflow_id"], "Kweo workflow ID")
    return evidence


def prepare_checkpoint_kweo(connection, run, workflow, prefix, *, checkpoint_effect=None, deferred_nodes=()):
    """Return (prefix, offline verifier) from the original run's durable proof.

    The caller first verifies the run fingerprint and loads the contiguous
    recorded prefix. Generic effect starts still prohibit checkpoint resumption.
    Use a transaction when queuing an interrupted run: a single confirmed tail
    receipt can be recovered and recorded here before the queue status commits.
    """
    if run["effect_started"]:
        raise ValueError("Cannot resume after a notification or connector may have started.")
    if len(prefix) != run["recorded_step"]:
        raise ValueError("Checkpoint evidence is incomplete.")
    if not any(kind == "checkpoint" for kind, _, _ in prefix):
        raise ValueError("The interrupted run has no recorded checkpoint.")
    intents = connection.execute("""
        SELECT step, node FROM workflow_checkpoint_kweo_intents
        WHERE run_id = ? ORDER BY step
    """, (run["id"],)).fetchall()
    attempts = {
        row["node"]: (row["state"], row["receipt_id"]) for row in connection.execute("""
            SELECT node, state, receipt_id FROM workflow_kweo_attempts WHERE run_id = ?
        """, (run["id"],))
        if row["node"] not in deferred_nodes
    }
    recorded = {
        index: (node, result) for index, (kind, node, result) in enumerate(prefix, 1)
        if kind == KWEO_WORKFLOW_STEP
    }
    if not intents and not attempts and not recorded:
        return prefix, None
    approved_origin = run["origin"] == "manual" or (
        run["origin"] == "schedule" and isinstance(run["kweo_schedule_generation"], str)
        and bool(run["kweo_schedule_generation"])
    )
    if not approved_origin or {row["node"] for row in intents} != attempts.keys():
        raise ValueError("A Kweo step may have started without a matching checkpoint intent and receipt.")
    schedule_owner = "Quark" if run["origin"] == "schedule" else "Kweo"
    present = {row["step"] for row in intents if row["step"] <= len(prefix)}
    if present != recorded.keys():
        raise ValueError("Kweo checkpoint evidence is incomplete or has an unexpected step.")

    approval = connection.execute("""
        SELECT scopes FROM workflow_kweo_approvals WHERE job_id = ? AND revision = ?
    """, (run["job_id"], run["revision"])).fetchone()
    scopes = json.loads(approval["scopes"]) if approval is not None else None
    if not isinstance(scopes, list):
        raise ValueError("This pinned revision does not have approved Kweo workflow scopes.")

    proofs = {}
    provider_ids = set()
    missing = None
    for intent in intents:
        index, node = intent["step"], intent["node"]
        stored, receipt_id = attempts[node]
        evidence = _terminal_receipt(json.loads(stored), receipt_id, schedule_owner)
        if receipt_id in provider_ids:
            raise ValueError("Multiple Kweo checkpoint intents claim the same run ID.")
        provider_ids.add(receipt_id)
        proofs[index] = (node, evidence, receipt_id)
        if index in recorded:
            recorded_node, recorded_result = recorded[index]
            if node != recorded_node or encode_json(evidence) != encode_json(recorded_result):
                raise ValueError("The recorded Kweo step does not match its checkpoint receipt.")
        elif index == len(prefix) + 1 and index <= workflow.get("max_steps", 100):
            missing = (KWEO_WORKFLOW_STEP, node, evidence)
        else:
            raise ValueError("Kweo checkpoint evidence has a gap.")

    def reconstruct(index, node, step):
        proof = proofs.get(index)
        if proof is None or proof[0] != node:
            raise ValueError("There is no confirmed Kweo receipt for this checkpoint step.")
        _, evidence, receipt_id = proof
        return confirmed_kweo_receipt(step, evidence, receipt_id, scopes, schedule_owner=schedule_owner)

    if missing is not None:
        prefix = _recover_kweo_event(connection, run, workflow, prefix, missing, reconstruct, checkpoint_effect)
    elif run["status"] == "interrupted":
        _verify_kweo_prefix(run, workflow, prefix, reconstruct, checkpoint_effect)
    return prefix, reconstruct


def parallel_receipt_verifier(connection, run, nodes):
    if not nodes:
        return None
    approval = connection.execute("""
        SELECT scopes FROM workflow_kweo_approvals WHERE job_id = ? AND revision = ?
    """, (run["job_id"], run["revision"])).fetchone()
    scopes = json.loads(approval["scopes"]) if approval is not None else None
    if not isinstance(scopes, list) or run["origin"] not in {"manual", "schedule"}:
        raise ValueError("No pinned Kweo approval is available for the saved branches.")
    owner = "Quark" if run["origin"] == "schedule" else "Kweo"
    rows = connection.execute("""
        SELECT node, state, receipt_id FROM workflow_kweo_attempts WHERE run_id = ?
    """, (run["id"],)).fetchall()
    identifiers = [row["receipt_id"] for row in rows if row["receipt_id"] is not None]
    if len(identifiers) != len(set(identifiers)):
        raise ValueError("Multiple Kweo steps claim the same run ID.")
    attempts = {
        row["node"]: (json.loads(row["state"]), row["receipt_id"]) for row in rows if row["node"] in nodes
    }
    if attempts.keys() != nodes:
        raise ValueError("The saved parallel Kweo attempts are incomplete.")

    def verify(node, step):
        evidence, receipt = attempts[node]
        return confirmed_kweo_receipt(step, evidence, receipt, scopes, schedule_owner=owner)

    return verify


def _verify_kweo_prefix(run, workflow, prefix, reconstruct, checkpoint_effect):
    def unexpected_record(*_):
        raise ValueError("Checkpoint verification tried to execute an unrecorded step.")

    execute_workflow(
        workflow, json.loads(run["inputs"]), unexpected_record, lambda: False,
        checkpoint_prefix=prefix, checkpoint_kweo=reconstruct, checkpoint_effect=checkpoint_effect,
        checkpoint_only=True,
    )


def _recover_kweo_event(connection, run, workflow, prefix, missing, reconstruct, checkpoint_effect):
    if run["status"] != "interrupted":
        raise ValueError("Recovering a Kweo step requires an interrupted run.")
    extended = (*prefix, missing)
    _verify_kweo_prefix(run, workflow, extended, reconstruct, checkpoint_effect)
    index = len(extended)
    updated = connection.execute("""
        UPDATE job_runs SET recorded_step = ?
        WHERE id = ? AND status = 'interrupted' AND recorded_step = ? AND cancel_requested = 0
    """, (index, run["id"], index - 1))
    if not updated.rowcount:
        raise ValueError("Could not durably recover the Kweo checkpoint step.")
    kind, node, evidence = missing
    event = {"node": node, "status": "done", "result": evidence}
    connection.execute("""
        INSERT INTO job_events (run_id, step, kind, detail, evidence) VALUES (?, ?, ?, ?, ?)
    """, (run["id"], index, kind, "Kweo workflow finished.", encode_json(event).decode("ascii")))
    return extended
