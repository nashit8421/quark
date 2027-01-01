"""Durable local effect receipts with bounded, reconstructible workflow state."""

import hashlib
import json
from uuid import uuid4


CHECKPOINT_EFFECT_MODES = {"sandbox_check": "exit_status", "local_model": "boolean"}
CHECKPOINT_EFFECT_KINDS = {"notify", *CHECKPOINT_EFFECT_MODES}
MAX_CHECKPOINT_TEXT_BYTES = 16_384


def checkpoint_effect_mode(step):
    kind = step["type"]
    if kind == "notify":
        return "notification"
    mode = CHECKPOINT_EFFECT_MODES.get(kind)
    selected = step.get("checkpoint_output")
    return selected if mode is not None and selected in (mode, "text") else None


def ensure_checkpoint_effects_table(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS workflow_checkpoint_effects (
            run_id TEXT NOT NULL, step INTEGER NOT NULL, node TEXT NOT NULL, kind TEXT NOT NULL,
            mode TEXT NOT NULL, receipt TEXT, executor_spec TEXT, executor_claimed INTEGER NOT NULL DEFAULT 0,
            executor_token TEXT,
            PRIMARY KEY (run_id, step)
        )
    """)
    columns = {row[1] for row in connection.execute("PRAGMA table_info(workflow_checkpoint_effects)")}
    if "executor_spec" not in columns:
        connection.execute("ALTER TABLE workflow_checkpoint_effects ADD COLUMN executor_spec TEXT")
    if "executor_claimed" not in columns:
        connection.execute("""
            ALTER TABLE workflow_checkpoint_effects ADD COLUMN executor_claimed INTEGER NOT NULL DEFAULT 0
        """)
    if "executor_token" not in columns:
        connection.execute("ALTER TABLE workflow_checkpoint_effects ADD COLUMN executor_token TEXT")


def mark_checkpoint_effect_intent(connection, run_id, index, node, step, *, executor_spec=None):
    """The caller must commit before allowing dispatch."""
    mode = checkpoint_effect_mode(step)
    if mode is None:
        raise ValueError("This workflow step has no bounded checkpoint output mode.")
    inserted = connection.execute("""
        INSERT INTO workflow_checkpoint_effects (run_id, step, node, kind, mode, executor_spec, executor_token)
        SELECT id, ?, ?, ?, ?, ?, ? FROM job_runs WHERE id = ?
            AND status = 'running' AND cancel_requested = 0 AND recorded_step = ?
        ON CONFLICT DO NOTHING
    """, (index, node, step["type"], mode, executor_spec, uuid4().hex if executor_spec is not None else None,
          run_id, index - 1))
    return bool(inserted.rowcount)


def complete_checkpoint_effect(connection, run_id, index, node, step, result, *, detached=False):
    """Persist only the bounded receipt, committed independently of the event."""
    mode = checkpoint_effect_mode(step)
    checkpoint_effect_result(mode, result)
    updated = connection.execute("""
        UPDATE workflow_checkpoint_effects SET receipt = ?
        WHERE run_id = ? AND step = ? AND node = ? AND kind = ? AND mode = ? AND receipt IS NULL
            AND ((? = 1 AND executor_spec IS NOT NULL AND executor_claimed = 1)
              OR (? = 0 AND executor_spec IS NULL))
            AND EXISTS (SELECT 1 FROM job_runs WHERE id = ?
                        AND (status = 'running' OR (? = 1 AND status = 'interrupted'))
                        AND (? = 0 OR cancel_requested = 0) AND recorded_step = ?)
    """, (json.dumps(result, sort_keys=True), run_id, index, node, step["type"], mode, detached, detached,
          run_id, detached, detached, index - 1))
    if not updated.rowcount:
        raise ValueError("Could not durably record the workflow checkpoint effect receipt.")


def checkpoint_effect_result(mode, result):
    """Decode a private receipt and project its public history evidence."""
    if isinstance(result, dict):
        if mode == "notification" and result.keys() == {"notification"}:
            if result["notification"] == "stdout_flushed":
                return None, "Notification written and flushed to worker stdout.", result
            if result["notification"] == "disabled":
                return None, "Worker notifications disabled.", result
        if mode == "exit_status" and result.keys() == {"exit_code"}:
            if type(result["exit_code"]) is int and result["exit_code"] == 0:
                return "0", "Sandbox exited with status 0.", result
        if mode == "boolean" and result.keys() == {"boolean", "model_call_attempted"}:
            if type(result["boolean"]) is bool and result["model_call_attempted"] is True:
                value = "true" if result["boolean"] else "false"
                return value, "Local model returned a boolean result.", result
        if mode == "text" and result.keys() in ({"text", "exit_code"}, {"text", "model_call_attempted"}):
            value = result["text"]
            if isinstance(value, str):
                data = value.encode("utf-8")
                if len(data) <= MAX_CHECKPOINT_TEXT_BYTES:
                    summary = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                    if type(result.get("exit_code")) is int and result["exit_code"] == 0:
                        return value, "Sandbox text saved for checkpoint recovery.", {**summary, "exit_code": 0}
                    if result.get("model_call_attempted") is True:
                        return value, "Local model text saved for checkpoint recovery.", {
                            **summary, "model_call_attempted": True,
                        }
    raise ValueError("A workflow checkpoint effect does not have a valid successful receipt.")


def dispatch_checkpoint_effect(step, dispatch, publish_notification, *, return_receipt=False):
    """Run a journaled effect once and project its result into its declared output mode.

    A notification receipt attests only to the worker publisher returning after
    writing and flushing stdout (including the optional terminal bell), or to
    notifications being disabled. It does not attest to human delivery.
    """
    mode = checkpoint_effect_mode(step)
    if mode is None:
        raise ValueError("This workflow step has no bounded checkpoint output mode.")
    if mode == "notification":
        status = "disabled"
        if publish_notification is not None:
            publish_notification(step["message"])
            status = "stdout_flushed"
        receipt = {"notification": status}
    else:
        try:
            value, _, evidence = dispatch()
        except (ValueError, OSError):
            # A connector error may contain raw text or provider diagnostics.
            raise ValueError(f"The {step['type']} checkpoint effect failed.") from None
        if step["type"] == "sandbox_check":
            if type(evidence.get("exit_code")) is not int or evidence["exit_code"] != 0:
                raise ValueError("The sandbox checkpoint effect did not exit successfully.")
            receipt = {"exit_code": 0}
        elif mode == "text":
            receipt = {"model_call_attempted": True}
        else:
            value = value.strip(" \t\r\n")
            if value not in ("true", "false"):
                raise ValueError("The local model checkpoint output must be true or false.")
            receipt = {"boolean": value == "true", "model_call_attempted": True}
        if mode == "text":
            receipt["text"] = value
    outcome = checkpoint_effect_result(mode, receipt)
    return (outcome, receipt) if return_receipt else outcome


def prepare_checkpoint_effects(connection, run, workflow, prefix):
    """Load offline receipts and identify a single event missing after a crash.

    A caller may recover the returned tail only after replaying the exact pinned
    path, with this verifier, through the tail in checkpoint-only mode.
    """
    proofs = {}
    missing = None
    recorded = {
        index for index, (kind, _, _) in enumerate(prefix, 1)
        if kind in CHECKPOINT_EFFECT_KINDS
    }
    for row in connection.execute("""
        SELECT step, node, kind, mode, receipt, executor_spec, executor_claimed FROM workflow_checkpoint_effects
        WHERE run_id = ? ORDER BY step
    """, (run["id"],)):
        index, node, kind, mode, stored, executor, claimed = row
        if stored is None:
            if executor is not None and claimed:
                raise ValueError("The detached connector has no successful receipt yet; retry resume after it finishes.")
            raise ValueError("A notification or connector may have started without a successful checkpoint receipt.")
        result = json.loads(stored)
        _, _, evidence = checkpoint_effect_result(mode, result)
        proofs[index] = (node, kind, mode, result)
        event = (kind, node, evidence)
        if index in recorded:
            if json.dumps(prefix[index - 1], sort_keys=True) != json.dumps(event, sort_keys=True):
                raise ValueError("The recorded workflow effect does not match its checkpoint receipt.")
            recorded.remove(index)
        elif index == len(prefix) + 1 and index <= workflow.get("max_steps", 100):
            missing = event
        else:
            raise ValueError("Workflow checkpoint effect evidence has a gap or an unexpected step.")
    if recorded:
        raise ValueError("Workflow checkpoint effect evidence is incomplete.")

    def reconstruct(index, node, step):
        proof = proofs.get(index)
        mode = checkpoint_effect_mode(step)
        if proof is None or proof[:3] != (node, step["type"], mode):
            raise ValueError("There is no matching successful receipt for this workflow checkpoint effect.")
        return checkpoint_effect_result(mode, proof[3].copy())

    return (reconstruct if proofs else None), missing


def recover_checkpoint_effect(connection, run, index, event, detail):
    """Record an already verified tail in the transaction that queues the run."""
    updated = connection.execute("""
        UPDATE job_runs SET recorded_step = ?
        WHERE id = ? AND status = 'interrupted' AND recorded_step = ? AND cancel_requested = 0
    """, (index, run["id"], index - 1))
    if not updated.rowcount:
        raise ValueError("Could not durably recover the workflow checkpoint effect.")
    kind, node, result = event
    evidence = {"node": node, "status": "done", "result": result}
    connection.execute("""
        INSERT INTO job_events (run_id, step, kind, detail, evidence) VALUES (?, ?, ?, ?, ?)
    """, (run["id"], index, kind, detail, json.dumps(evidence, sort_keys=True)))
