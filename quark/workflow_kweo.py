"""Durable approval and dispatch receipts for Kweo graph steps."""

import json
import time
from typing import Callable
from uuid import uuid4

from .kweo_workflow_step import (
    KWEO_WORKFLOW_STEP, kweo_workflow_scope, run_kweo_workflow_step, validate_scheduled_step,
)
from .sessions import Sessions
from .workflow_composition import iter_steps


def kweo_scopes(workflow: dict) -> list[dict]:
    scopes = []
    for step in iter_steps(workflow):
        if step["type"] == KWEO_WORKFLOW_STEP:
            scope = kweo_workflow_scope(step)
            if scope not in scopes:
                scopes.append(scope)
    return scopes


def ensure_tables(connection) -> None:
    connection.execute("""
        CREATE TABLE IF NOT EXISTS workflow_kweo_approvals (
            job_id TEXT NOT NULL, revision INTEGER NOT NULL, scopes TEXT NOT NULL,
            PRIMARY KEY (job_id, revision)
        )
    """)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS workflow_kweo_attempts (
            run_id TEXT NOT NULL, node TEXT NOT NULL, state TEXT NOT NULL, receipt_id TEXT,
            PRIMARY KEY (run_id, node)
        )
    """)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS workflow_kweo_acknowledgements (
            run_id TEXT PRIMARY KEY, acknowledged_at INTEGER NOT NULL
        )
    """)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS workflow_kweo_schedules (
            job_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, generation TEXT NOT NULL,
            anchor INTEGER NOT NULL, interval_seconds INTEGER, cron TEXT, zone TEXT,
            expires_at INTEGER NOT NULL, max_occurrences INTEGER NOT NULL,
            remaining INTEGER NOT NULL, workflow_ids TEXT NOT NULL
        )
    """)


def schedule_approval(scopes, *, at, interval, cron, watch, maximum, expires_at):
    if not scopes or at is None:
        if maximum is not None or expires_at is not None:
            raise ValueError("Kweo schedule limits apply only to a timed job with Kweo steps.")
        if scopes and watch is not None:
            raise ValueError("Kweo steps cannot run from a file watch.")
        return None
    for scope in scopes:
        validate_scheduled_step(scope)
    recurring = interval is not None or cron is not None
    if not recurring and maximum is None:
        maximum = 1
    if type(maximum) is not int or not 1 <= maximum <= (1000 if recurring else 1):
        raise ValueError("Set --kweo-max-occurrences to 1–1000 for recurring schedules (1 for one-time schedules).")
    if type(expires_at) is not int or expires_at <= at:
        raise ValueError("Approve a timed Kweo schedule with --kweo-expires-at after its first occurrence.")
    return {"max_occurrences": maximum, "expires_at": expires_at}


def save_schedule(connection, job_id, revision, definition, *, at, interval, cron, zone, approval):
    connection.execute("DELETE FROM workflow_kweo_schedules WHERE job_id = ?", (job_id,))
    if approval is None:
        return
    expires_at = approval["expires_at"]
    if expires_at <= int(time.time()):
        raise ValueError("The Kweo schedule approval has already expired.")
    workflow_ids = sorted({scope["workflow"]["id"] for scope in kweo_scopes(definition)})
    identifiers = json.dumps(workflow_ids)
    if connection.execute("""
        SELECT 1 FROM workflow_kweo_schedules s JOIN jobs j ON j.id = s.job_id
        WHERE j.archived = 0 AND j.next_at IS NOT NULL AND s.expires_at > ? AND s.remaining > 0
          AND EXISTS (
              SELECT 1 FROM json_each(s.workflow_ids) current
              JOIN json_each(?) requested ON current.value = requested.value
          )
    """, (int(time.time()), identifiers)).fetchone():
        raise ValueError("Another Quark job already has a schedule for this Kweo workflow.")
    maximum = approval["max_occurrences"]
    connection.execute("""
        INSERT INTO workflow_kweo_schedules
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (job_id, revision, str(uuid4()), at, interval, cron, zone, expires_at, maximum, maximum, identifiers))


def require_schedule_run(connection, job_id, revision, run_id, generation):
    # The worker checks the current approval again at the durable pre-POST
    # claim, including when a running occurrence outlives its schedule.
    valid = connection.execute("""
        SELECT 1 FROM workflow_kweo_schedules s JOIN jobs j ON j.id = s.job_id
        JOIN job_runs r ON r.job_id = j.id
        WHERE s.job_id = ? AND s.revision = ? AND s.generation = ?
          AND s.anchor = j.anchor AND s.interval_seconds IS j.interval_seconds
          AND s.cron IS j.cron AND s.zone IS j.zone AND j.revision = s.revision AND j.archived = 0
          AND r.id = ? AND r.kweo_schedule_generation = s.generation AND r.revision = s.revision
          AND r.origin = 'schedule' AND r.status = 'running' AND r.cancel_requested = 0
          AND r.scheduled_at >= s.anchor AND r.scheduled_at < s.expires_at AND s.expires_at > ?
    """, (job_id, revision, generation, run_id, int(time.time()))).fetchone()
    if valid is None:
        raise ValueError("The scheduled Kweo occurrence no longer has current, unexpired approval.")


def save_approval(connection, job_id: str, revision: int, definition: dict, approved: bool) -> None:
    scopes = kweo_scopes(definition)
    if not scopes:
        return
    if not approved:
        raise ValueError("Kweo workflow scopes require explicit approval for this revision.")
    connection.execute(
        "INSERT INTO workflow_kweo_approvals VALUES (?, ?, ?)", (job_id, revision, json.dumps(scopes)),
    )


def attempts_for_run(connection, run_id: str, *, finished: bool) -> list[dict]:
    attempts = []
    for row in connection.execute(
        "SELECT node, state, receipt_id FROM workflow_kweo_attempts WHERE run_id = ? ORDER BY rowid", (run_id,),
    ):
        state = json.loads(row["state"])
        if row["receipt_id"] and not state["run_id"]:
            state["run_id"] = row["receipt_id"]
        if finished and state["status"] in {"dispatching", "active"}:
            state.update(status="unknown", reason="worker_exit_before_terminal_status")
        attempts.append({"node": row["node"], **state})
    return attempts


def check_launch(connection, job_id: str, acknowledged: set[str]) -> None:
    active = connection.execute("""
        SELECT 1 FROM job_runs WHERE job_id = ? AND status IN ('queued', 'running') LIMIT 1
    """, (job_id,)).fetchone()
    if active is not None:
        raise ValueError("This Kweo job already has a queued or running occurrence.")
    unresolved = set()
    for row in connection.execute("""
        SELECT k.run_id, k.state FROM workflow_kweo_attempts k
        JOIN job_runs r ON r.id = k.run_id WHERE r.job_id = ?
        AND NOT EXISTS (SELECT 1 FROM workflow_kweo_acknowledgements a WHERE a.run_id = k.run_id)
    """, (job_id,)):
        if json.loads(row["state"])["status"] not in {"done", "failed", "stopped"}:
            unresolved.add(row["run_id"])
    if unresolved - acknowledged:
        identifiers = ", ".join(sorted(unresolved - acknowledged))
        raise ValueError(
            f"Prior Kweo outcomes are unconfirmed for Quark runs {identifiers}. "
            "Inspect their receipts before explicitly acknowledging those runs."
        )
    if acknowledged - unresolved:
        raise ValueError("An acknowledged run was not an unresolved Kweo occurrence for this job.")
    if acknowledged:
        connection.executemany(
            "INSERT INTO workflow_kweo_acknowledgements VALUES (?, ?)",
            ((identifier, int(time.time())) for identifier in sorted(acknowledged)),
        )


def kweo_runner(
    sessions: Sessions, job_id: str, revision: int, run_id: str, cancelled: Callable[[], bool],
    *, resume_count: int, schedule_generation: str | None = None,
) -> Callable[[str, dict], tuple[str, str, dict]]:
    def run_node(node: str, step: dict) -> tuple[str, str, dict]:
        parameters = (run_id, node)
        expected = kweo_workflow_scope(step)
        with sessions.connect() as connection:
            if schedule_generation is not None:
                require_schedule_run(connection, job_id, revision, run_id, schedule_generation)
            row = connection.execute("""
                SELECT scopes FROM workflow_kweo_approvals WHERE job_id = ? AND revision = ?
            """, (job_id, revision)).fetchone()
        if row is None or expected not in json.loads(row["scopes"]):
            raise ValueError("This pinned revision does not have an approved Kweo workflow scope.")

        def load_attempt() -> dict | None:
            with sessions.connect() as connection:
                row = connection.execute("""
                    SELECT state, receipt_id FROM workflow_kweo_attempts WHERE run_id = ? AND node = ?
                """, parameters).fetchone()
            if row is None:
                return None
            evidence = json.loads(row["state"])
            if not evidence["run_id"]:
                evidence["run_id"] = row["receipt_id"]
            return evidence

        def claim_attempt(evidence: dict) -> bool:
            with sessions.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                if connection.execute("""
                    SELECT 1 FROM job_runs
                    WHERE id = ? AND status = 'running' AND cancel_requested = 0 AND resume_count = ?
                """, (run_id, resume_count)).fetchone() is None:
                    raise ValueError("The Kweo dispatch no longer belongs to the active execution.")
                if schedule_generation is not None:
                    require_schedule_run(connection, job_id, revision, run_id, schedule_generation)
                if connection.execute("""
                    SELECT 1 FROM workflow_kweo_attempts k
                    WHERE NOT (k.run_id = ? AND k.node = ?)
                      AND json_extract(k.state, '$.workflow_id') = ?
                      AND json_extract(k.state, '$.status') NOT IN ('done', 'failed', 'stopped')
                      AND NOT EXISTS (
                          SELECT 1 FROM workflow_kweo_acknowledgements a WHERE a.run_id = k.run_id
                      )
                    LIMIT 1
                """, (*parameters, evidence["workflow_id"])).fetchone():
                    raise ValueError("A prior attempt for this Kweo workflow has an unconfirmed outcome.")
                inserted = connection.execute("""
                    INSERT OR IGNORE INTO workflow_kweo_attempts (run_id, node, state) VALUES (?, ?, ?)
                """, (*parameters, json.dumps(evidence)))
                return bool(inserted.rowcount)

        def record_attempt(evidence: dict) -> None:
            provider_id = evidence["run_id"]
            with sessions.connect() as connection:
                updated = connection.execute("""
                    UPDATE workflow_kweo_attempts SET state = ?, receipt_id = COALESCE(receipt_id, ?)
                    WHERE run_id = ? AND node = ? AND (receipt_id IS NULL OR receipt_id = ?)
                """, (json.dumps(evidence), provider_id, *parameters, provider_id))
                if not updated.rowcount:
                    raise ValueError("Could not persist matching Kweo run evidence.")

        return run_kweo_workflow_step(
            step, approved_scope=expected, load_attempt=load_attempt, claim_attempt=claim_attempt,
            record_attempt=record_attempt, cancelled=cancelled,
            scheduled=schedule_generation is not None,
        )

    return run_node
