"""Durable, deterministic local workflows and their scheduler."""

import argparse
import difflib
import hashlib
import json
import socket
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .checkpoint_effects import (
    CHECKPOINT_EFFECT_KINDS, CHECKPOINT_EFFECT_MODES, checkpoint_effect_result, complete_checkpoint_effect,
    dispatch_checkpoint_effect,
    ensure_checkpoint_effects_table, mark_checkpoint_effect_intent, prepare_checkpoint_effects,
    recover_checkpoint_effect,
)
from .checkpoint_executor import launch as launch_checkpoint_executor
from .checkpoint_kweo import (
    ensure_checkpoint_kweo_table, mark_checkpoint_kweo_intent, parallel_receipt_verifier, prepare_checkpoint_kweo,
)
from .kweo_workflow_step import KWEO_WORKFLOW_STEP, refresh_checkpoint_receipt
from .recording import Recordings
from .sessions import Sessions, session_id
from .usage import summarize
from .workflow_capabilities import workflow_capabilities
from .workflow_kweo import (
    attempts_for_run, check_launch, ensure_tables, kweo_runner, kweo_scopes, save_approval,
    save_schedule, schedule_approval,
)
from .workflows import (
    CHECKPOINT_SAFE_STEPS, WorkflowCancelled, execute_workflow, load_workflow, parse_object, resolve_inputs,
    validate_definition, validate_recorded_path,
)
from .workflows_schedule import FILE_POLL_SECONDS, cron_schedule, debounce_observation, file_signature


def utc_string(timestamp: int | None) -> str | None:
    return None if timestamp is None else datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def parse_schedule(value: str) -> int:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Use an ISO 8601 time with an explicit UTC offset.")
    return round(parsed.timestamp())


def encoded(value):
    return json.dumps(value, sort_keys=True)


def execution_fingerprint(run, workflow):
    specification = [
        "checkpoint-v1", run["id"], run["job_id"], run["revision"], workflow,
        run["inputs"], run["replay_of"], run["verify"],
    ]
    if run["kweo_schedule_generation"] is not None:
        specification.append(run["kweo_schedule_generation"])
    return hashlib.sha256(encoded(specification).encode("ascii")).hexdigest()


def schedule_details(at, interval, cron, zone, fixed_at, watch=None):
    if watch is not None:
        trigger = {
            "type": "file_change", "path": watch["path"],
            "debounce_seconds": watch["debounce"], "poll_seconds": FILE_POLL_SECONDS,
        }
    elif cron is not None:
        trigger = {"type": "cron", "expression": cron, "timezone": zone}
    elif interval is not None:
        trigger = {"type": "interval", "seconds": interval, "anchor": utc_string(fixed_at)}
    elif fixed_at is not None:
        trigger = {"type": "once", "at": utc_string(fixed_at)}
    else:
        trigger = {"type": "manual"}
    return {
        "trigger": trigger, "timezone": zone or "UTC", "next_at": utc_string(at),
        "interval_seconds": interval, "missed_occurrences": "coalesce", "overlap": "serial",
        "host": "local", "model_calls": 0, "budget_usd": 0,
    }


def check_schedule(at, interval, cron, zone):
    if at is not None:
        if type(at) is not int:
            raise ValueError("Schedule timestamp must be an integer.")
        utc_string(at)
    if interval is not None and (type(interval) is not int or not 1 <= interval <= 31_536_000 or at is None):
        raise ValueError("An interval requires a first occurrence and 1–31,536,000 seconds.")
    if cron is not None:
        if interval is not None or at is None:
            raise ValueError("A cron schedule requires its first occurrence and cannot use an interval.")
        cron_schedule(cron, zone)
    elif zone is not None:
        raise ValueError("A timezone name applies only to a cron schedule.")


def watch_spec(path, debounce, *, at=None, interval=None, cron=None):
    if path is None:
        if debounce is not None:
            raise ValueError("Debounce requires a file watch.")
        return None
    if at is not None or interval is not None or cron is not None:
        raise ValueError("A file watch cannot be combined with a time schedule.")
    debounce = 4 if debounce is None else debounce
    if type(debounce) is not int or not 2 <= debounce <= 300:
        raise ValueError("File watch debounce must be 2–300 seconds.")
    return {"path": validate_recorded_path(path, directory=False), "debounce": debounce}


def connector_plan(definition, interval=None, cron=None, watch=None, *, at=None,
                   kweo_max_occurrences=None, kweo_expires_at=None):
    plan = workflow_capabilities(definition)
    calls = plan["maximum_model_calls"]
    if calls and (interval is not None or cron is not None or watch is not None):
        raise ValueError("Workflow model calls require a manual or one-time run; recurring model budgets are unavailable.")
    scopes = kweo_scopes(definition) if plan["maximum_kweo_runs"] else []
    approval = schedule_approval(
        scopes, at=at, interval=interval, cron=cron, watch=watch,
        maximum=kweo_max_occurrences, expires_at=kweo_expires_at,
    )
    if scopes:
        plan["kweo_approval_scopes"] = scopes
    if approval is not None:
        plan["kweo_schedule_approval"] = {
            **approval, "expires_at": utc_string(approval["expires_at"]), "schedule_owner": "Quark",
            "max_kweo_invocations": approval["max_occurrences"] * plan["maximum_kweo_runs"],
        }
    if watch:
        plan["permissions"].append("watch_workspace_file")
    return {**plan, "model_calls": calls, "budget_usd": None if calls else 0}


class Jobs:
    def __init__(self, sessions: Sessions):
        self.sessions = sessions
        with sessions.connect() as connection:
            connection.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, workflow TEXT NOT NULL,
                    next_at INTEGER, interval_seconds INTEGER, enabled INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS job_runs (
                    id TEXT PRIMARY KEY, job_id TEXT NOT NULL,
                    scheduled_at INTEGER NOT NULL, started_at INTEGER,
                    finished_at INTEGER, status TEXT NOT NULL, detail TEXT
                );
                CREATE TABLE IF NOT EXISTS job_events (
                    run_id TEXT NOT NULL, step INTEGER NOT NULL, kind TEXT NOT NULL, detail TEXT,
                    PRIMARY KEY (run_id, step)
                );
                CREATE TABLE IF NOT EXISTS workflow_revisions (
                    job_id TEXT NOT NULL, revision INTEGER NOT NULL,
                    workflow TEXT NOT NULL, created_at INTEGER NOT NULL, source_revision INTEGER,
                    inputs TEXT NOT NULL DEFAULT '{}',
                    PRIMARY KEY (job_id, revision)
                );
                CREATE TABLE IF NOT EXISTS scheduler_control (
                    id INTEGER PRIMARY KEY CHECK (id = 1), stopped INTEGER NOT NULL
                );
                INSERT OR IGNORE INTO scheduler_control VALUES (1, 0);
                CREATE TABLE IF NOT EXISTS job_file_watches (
                    job_id TEXT PRIMARY KEY, generation TEXT NOT NULL,
                    workspace TEXT NOT NULL, path TEXT NOT NULL, debounce INTEGER NOT NULL,
                    next_poll INTEGER NOT NULL, baseline TEXT NOT NULL,
                    candidate TEXT, changed_at INTEGER, problem TEXT
                );
                CREATE TABLE IF NOT EXISTS workflow_parallel_branches (
                    run_id TEXT NOT NULL, step INTEGER NOT NULL, parent TEXT NOT NULL, branch TEXT NOT NULL,
                    events TEXT NOT NULL, PRIMARY KEY (run_id, step, branch)
                );
                CREATE TABLE IF NOT EXISTS workflow_parallel_dispatches (
                    run_id TEXT NOT NULL, step INTEGER NOT NULL, parent TEXT NOT NULL, branch TEXT NOT NULL,
                    path TEXT, kind TEXT, prefix TEXT,
                    executor_spec TEXT, executor_claimed INTEGER NOT NULL DEFAULT 0, executor_receipt TEXT,
                    executor_token TEXT,
                    PRIMARY KEY (run_id, step, branch)
                );
            """)
            self.migrate(connection)
            ensure_tables(connection)
            ensure_checkpoint_kweo_table(connection)
            ensure_checkpoint_effects_table(connection)

    @staticmethod
    def migrate(connection):
        additions = {
            "jobs": {
                "revision": "INTEGER NOT NULL DEFAULT 1", "inputs": "TEXT NOT NULL DEFAULT '{}'",
                "cron": "TEXT", "zone": "TEXT", "archived": "INTEGER NOT NULL DEFAULT 0",
                "anchor": "INTEGER",
            },
            "job_runs": {
                "revision": "INTEGER NOT NULL DEFAULT 1", "inputs": "TEXT NOT NULL DEFAULT '{}'",
                "origin": "TEXT NOT NULL DEFAULT 'legacy'", "replay_of": "TEXT",
                "verify": "INTEGER NOT NULL DEFAULT 0", "cancel_requested": "INTEGER NOT NULL DEFAULT 0",
                "execution_fingerprint": "TEXT", "recorded_step": "INTEGER NOT NULL DEFAULT 0",
                "effect_started": "INTEGER NOT NULL DEFAULT 0", "resume_count": "INTEGER NOT NULL DEFAULT 0",
                "kweo_schedule_generation": "TEXT", "parallel_checkpoint_pending": "TEXT",
            },
            "job_events": {"evidence": "TEXT"},
            "workflow_revisions": {"inputs": "TEXT NOT NULL DEFAULT '{}'"},
            "workflow_parallel_dispatches": {
                "path": "TEXT", "kind": "TEXT", "prefix": "TEXT", "executor_spec": "TEXT",
                "executor_claimed": "INTEGER NOT NULL DEFAULT 0", "executor_receipt": "TEXT",
                "executor_token": "TEXT",
            },
        }
        missing_anchor = False
        for table, columns in additions.items():
            existing = {column["name"] for column in connection.execute(f"PRAGMA table_info({table})")}
            for name, declaration in columns.items():
                if name not in existing:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
                    missing_anchor |= table == "jobs" and name == "anchor"
        if missing_anchor:
            connection.execute("UPDATE jobs SET anchor = next_at")
            connection.execute("""
                INSERT OR IGNORE INTO workflow_revisions (job_id, revision, workflow, created_at, inputs)
                SELECT id, revision, workflow, ?, inputs FROM jobs
            """, (int(time.time()),))
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS scheduled_job_occurrence
            ON job_runs(job_id, scheduled_at) WHERE origin = 'schedule'
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS jobs_in_flight ON job_runs(job_id, status)
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS jobs_due ON jobs(enabled, next_at)
        """)

    def add(self, definition: dict, at: int | None, interval: int | None, *,
            cron: str | None = None, zone: str | None = None, inputs: dict | None = None,
            watch_path: str | None = None, debounce: int | None = None, approve_external=False,
            kweo_max_occurrences: int | None = None, kweo_expires_at: int | None = None) -> str:
        definition = validate_definition(definition)
        inputs = resolve_inputs(definition, inputs)
        check_schedule(at, interval, cron, zone)
        watch = watch_spec(watch_path, debounce, at=at, interval=interval, cron=cron)
        plan = connector_plan(definition, interval, cron, watch, at=at,
                              kweo_max_occurrences=kweo_max_occurrences, kweo_expires_at=kweo_expires_at)
        baseline = file_signature(Path(definition["workspace"]), watch["path"]) if watch else None
        identifier = str(uuid4())
        with self.sessions.connect() as connection:
            workflow = encoded(definition)
            connection.execute("""
                INSERT INTO jobs (id, workflow, next_at, interval_seconds, enabled, inputs, cron, zone, anchor)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (identifier, workflow, at, interval, int(at is not None or watch is not None),
                  encoded(inputs), cron, zone, at))
            connection.execute("""
                INSERT INTO workflow_revisions (job_id, revision, workflow, created_at, inputs)
                VALUES (?, 1, ?, ?, ?)
            """, (identifier, workflow, int(time.time()), encoded(inputs)))
            save_approval(connection, identifier, 1, definition, approve_external)
            if "kweo_schedule_approval" in plan:
                save_schedule(connection, identifier, 1, definition, at=at, interval=interval, cron=cron, zone=zone,
                              approval={**plan["kweo_schedule_approval"], "expires_at": kweo_expires_at})
            if watch is not None:
                self.save_watch(connection, identifier, definition["workspace"], watch, baseline)
        return identifier

    @staticmethod
    def save_watch(connection, identifier, workspace, watch, baseline):
        connection.execute("""
            INSERT INTO job_file_watches (job_id, generation, workspace, path, debounce, next_poll, baseline)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (identifier, str(uuid4()), workspace, watch["path"], watch["debounce"], int(time.time()), baseline))

    def list_jobs(self) -> list[dict]:
        with self.sessions.connect() as connection:
            jobs = connection.execute("""
                SELECT j.*, f.path, f.debounce, f.problem, f.next_poll,
                    s.max_occurrences, s.remaining, s.expires_at,
                    (SELECT max(r.started_at) FROM job_runs r WHERE r.job_id = j.id) AS last_run
                FROM jobs j LEFT JOIN job_file_watches f ON f.job_id = j.id
                LEFT JOIN workflow_kweo_schedules s ON s.job_id = j.id ORDER BY j.next_at, j.id
            """).fetchall()
        return [{
            "id": job["id"], "name": json.loads(job["workflow"])["name"], "revision": job["revision"],
            "enabled": bool(job["enabled"]), "archived": bool(job["archived"]),
            "last_run": utc_string(job["last_run"]),
            **({"watch_error": job["problem"], "next_poll_at": utc_string(job["next_poll"])} if job["path"] else {}),
            **schedule_details(job["next_at"], job["interval_seconds"], job["cron"], job["zone"], job["anchor"],
                               job if job["path"] else None),
            **connector_plan(json.loads(job["workflow"]), job["interval_seconds"], job["cron"],
                             job if job["path"] else None, at=job["anchor"] if job["max_occurrences"] else None,
                             kweo_max_occurrences=job["max_occurrences"], kweo_expires_at=job["expires_at"]),
            **({"kweo_schedule_remaining": job["remaining"]} if job["max_occurrences"] else {}),
        } for job in jobs]

    def enable(self, identifier: str, enabled: bool) -> None:
        with self.sessions.connect() as connection:
            result = connection.execute("""
                UPDATE jobs SET enabled = ?
                WHERE id = ? AND archived = 0 AND (
                    next_at IS NOT NULL OR ? = 0 OR EXISTS (
                        SELECT 1 FROM job_file_watches f WHERE f.job_id = jobs.id
                    )
                )
            """, (enabled, identifier, enabled))
            if not result.rowcount:
                raise ValueError("Job not found, archived, or has no remaining schedule.")

    @staticmethod
    def request_cancellation(connection, predicate, parameters, reason):
        # The predicate is a fixed SQL fragment at each internal call site.
        return connection.execute(f"""
            UPDATE job_runs SET
                status = CASE status WHEN 'queued' THEN 'cancelled' ELSE status END,
                finished_at = CASE status WHEN 'queued' THEN ? ELSE finished_at END,
                detail = ?, cancel_requested = 1
            WHERE ({predicate}) AND status IN ('queued', 'running') AND cancel_requested = 0
        """, (int(time.time()), reason, *parameters)).rowcount

    def archive(self, identifier: str) -> None:
        with self.sessions.connect() as connection:
            result = connection.execute("UPDATE jobs SET archived = 1, enabled = 0 WHERE id = ?", (identifier,))
            if not result.rowcount:
                raise ValueError("Job not found.")
            self.request_cancellation(connection, "job_id = ?", (identifier,), "Job archived.")

    def set_stopped(self, stopped: bool) -> None:
        with self.sessions.connect() as connection:
            connection.execute("UPDATE scheduler_control SET stopped = ? WHERE id = 1", (int(stopped),))
            if stopped:
                self.request_cancellation(connection, "status = 'running'", (), "Scheduler stopped.")

    def scheduler_status(self) -> dict:
        with self.sessions.connect() as connection:
            control = connection.execute("SELECT stopped FROM scheduler_control WHERE id = 1").fetchone()
            counts = connection.execute("""
                SELECT status, count(*) AS count FROM job_runs
                WHERE status IN ('queued', 'running') GROUP BY status
            """)
            return {"stopped": bool(control["stopped"]), **{row["status"]: row["count"] for row in counts}}

    def reschedule(self, identifier, at, interval, *, cron=None, zone=None, watch_path=None, debounce=None,
                   approve_external=False, kweo_max_occurrences=None, kweo_expires_at=None):
        check_schedule(at, interval, cron, zone)
        watch = watch_spec(watch_path, debounce, at=at, interval=interval, cron=cron)
        with self.sessions.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute(
                "SELECT workflow, revision FROM jobs WHERE id = ? AND archived = 0", (identifier,),
            ).fetchone()
            if job is None:
                raise ValueError("Job not found or archived.")
            definition = json.loads(job["workflow"])
            plan = connector_plan(definition, interval, cron, watch, at=at,
                                  kweo_max_occurrences=kweo_max_occurrences, kweo_expires_at=kweo_expires_at)
            approval = plan.get("kweo_schedule_approval")
            if approval is not None and not approve_external:
                raise ValueError("Changing a timed Kweo schedule requires explicit approval.")
            self.replace_kweo_schedule(
                connection, identifier, job["revision"], definition, plan, at, interval, cron, zone, kweo_expires_at,
            )
            result = connection.execute("""
                UPDATE jobs SET next_at = ?, interval_seconds = ?, enabled = ?, cron = ?, zone = ?, anchor = ?
                WHERE id = ? AND archived = 0
            """, (at, interval, int(at is not None or watch is not None), cron, zone, at, identifier))
            if not result.rowcount:
                raise ValueError("Job not found or archived.")
            connection.execute("DELETE FROM job_file_watches WHERE job_id = ?", (identifier,))
            self.request_cancellation(
                connection, "job_id = ? AND origin = 'file' AND status = 'queued'", (identifier,), "File watch changed.",
            )
            if watch is not None:
                workspace = definition["workspace"]
                baseline = file_signature(Path(workspace), watch["path"])
                self.save_watch(connection, identifier, workspace, watch, baseline)

    def replace_kweo_schedule(self, connection, identifier, revision, definition, plan,
                              anchor, interval, cron, zone, expires_at):
        approval = plan.get("kweo_schedule_approval")
        if approval is not None:
            approval = {**approval, "expires_at": expires_at}
        self.request_cancellation(connection, "job_id = ? AND kweo_schedule_generation IS NOT NULL",
                                  (identifier,), "Kweo schedule approval changed.")
        save_schedule(connection, identifier, revision, definition, at=anchor, interval=interval,
                      cron=cron, zone=zone, approval=approval)
    def revision(self, identifier, revision=None):
        with self.sessions.connect() as connection:
            row = connection.execute("""
                SELECT v.workflow FROM workflow_revisions v JOIN jobs j ON v.job_id = j.id
                WHERE j.id = ? AND v.revision = coalesce(?, j.revision)
            """, (identifier, revision)).fetchone()
            if row is None:
                raise ValueError("Workflow revision not found.")
            return json.loads(row["workflow"])

    def revisions(self, identifier):
        with self.sessions.connect() as connection:
            rows = connection.execute("""
                SELECT v.*, v.revision = j.revision AS current
                FROM workflow_revisions v JOIN jobs j ON v.job_id = j.id
                WHERE j.id = ? ORDER BY v.revision DESC
            """, (identifier,)).fetchall()
        if not rows:
            raise ValueError("Job not found.")
        return [{
            "revision": row["revision"], "name": json.loads(row["workflow"])["name"],
            "created_at": utc_string(row["created_at"]), "source_revision": row["source_revision"],
            "current": bool(row["current"]),
        } for row in rows]

    def change_revision(self, identifier, *, definition=None, source_revision=None, inputs=None, approve=False,
                        kweo_max_occurrences=None, kweo_expires_at=None):
        if (definition is None) == (source_revision is None):
            raise ValueError("Provide a new workflow definition or a revision to restore.")
        if definition is not None:
            definition = validate_definition(definition)
        with self.sessions.connect() as connection:
            if approve:
                connection.execute("BEGIN IMMEDIATE")
            job = connection.execute("SELECT * FROM jobs WHERE id = ? AND archived = 0", (identifier,)).fetchone()
            if job is None:
                raise ValueError("Job not found or archived.")
            if source_revision is not None:
                row = connection.execute("""
                    SELECT workflow, inputs FROM workflow_revisions WHERE job_id = ? AND revision = ?
                """, (identifier, source_revision)).fetchone()
                if row is None:
                    raise ValueError("Workflow revision not found.")
                definition = json.loads(row["workflow"])
                if inputs is None:
                    inputs = json.loads(row["inputs"])
            if inputs is None:
                schema = definition.get("inputs", {})
                inputs = {key: value for key, value in json.loads(job["inputs"]).items() if key in schema}
            inputs = resolve_inputs(definition, inputs)
            watch = connection.execute("SELECT * FROM job_file_watches WHERE job_id = ?", (identifier,)).fetchone()
            if watch is not None and watch["workspace"] != definition["workspace"]:
                raise ValueError("Remove the file watch before changing the workflow workspace.")
            plan = connector_plan(definition, job["interval_seconds"], job["cron"], watch, at=job["next_at"],
                                  kweo_max_occurrences=kweo_max_occurrences, kweo_expires_at=kweo_expires_at)
            revision = job["revision"] + 1
            if approve:
                workflow = encoded(definition)
                connection.execute("""
                    INSERT INTO workflow_revisions (job_id, revision, workflow, created_at, source_revision, inputs)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (identifier, revision, workflow, int(time.time()), source_revision, encoded(inputs)))
                save_approval(connection, identifier, revision, definition, approved=True)
                self.replace_kweo_schedule(
                    connection, identifier, revision, definition, plan, job["anchor"], job["interval_seconds"],
                    job["cron"], job["zone"], kweo_expires_at,
                )
                connection.execute("""
                    UPDATE jobs SET revision = ?, workflow = ?, inputs = ? WHERE id = ?
                """, (revision, workflow, encoded(inputs), identifier))
            return {
                "id": identifier, "revision": revision, "source_revision": source_revision,
                "workflow": definition, "inputs": inputs, "approved": approve, "enabled": bool(job["enabled"]),
                **schedule_details(
                    job["next_at"], job["interval_seconds"], job["cron"], job["zone"], job["anchor"], watch,
                ),
                **plan,
            }

    def enqueue(self, identifier: str, now: int, inputs: dict | None = None, *,
                approve_kweo: bool = False, acknowledge_kweo: tuple[str, ...] = ()) -> str:
        if inputs is not None and not isinstance(inputs, dict):
            raise ValueError("Expected an input object.")
        run_id = str(uuid4())
        with self.sessions.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute("SELECT * FROM jobs WHERE id = ? AND archived = 0", (identifier,)).fetchone()
            if job is None:
                raise ValueError("Job not found or archived.")
            workflow = json.loads(job["workflow"])
            if workflow_capabilities(workflow)["maximum_kweo_runs"]:
                if not approve_kweo:
                    raise ValueError("Use --approve-kweo to queue a new external workflow occurrence.")
                check_launch(connection, identifier, set(acknowledge_kweo))
            elif acknowledge_kweo:
                raise ValueError("Kweo acknowledgements apply only to jobs that launch Kweo workflows.")
            fixed = json.loads(job["inputs"])
            run_inputs = resolve_inputs(workflow, fixed if inputs is None else {**fixed, **inputs})
            connection.execute("""
                INSERT INTO job_runs (id, job_id, scheduled_at, status, revision, inputs, origin)
                VALUES (?, ?, ?, 'queued', ?, ?, 'manual')
            """, (run_id, identifier, now, job["revision"], encoded(run_inputs)))
        return run_id

    def replay(self, source_id, now, *, verify=False):
        run_id = str(uuid4())
        with self.sessions.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            source = connection.execute("""
                SELECT r.* FROM job_runs r JOIN jobs j ON r.job_id = j.id
                WHERE r.id = ? AND j.archived = 0
            """, (source_id,)).fetchone()
            if source is None or source["status"] in {"queued", "running"}:
                raise ValueError("Replay requires a finished run from an active job.")
            revision = connection.execute("""
                SELECT workflow FROM workflow_revisions WHERE job_id = ? AND revision = ?
            """, (source["job_id"], source["revision"])).fetchone()
            if revision is not None and workflow_capabilities(json.loads(revision["workflow"]))["maximum_kweo_runs"]:
                raise ValueError("Kweo runs are not replayed. Inspect the receipts and approve a new manual occurrence.")
            if verify and source["status"] != "done":
                raise ValueError("Verified replay requires a successful source run.")
            if verify:
                self.read_evidence(connection, source_id)
            connection.execute("""
                INSERT INTO job_runs (id, job_id, scheduled_at, status, revision, inputs, origin, replay_of, verify)
                VALUES (?, ?, ?, 'queued', ?, ?, 'replay', ?, ?)
            """, (run_id, source["job_id"], now, source["revision"], source["inputs"], source_id, int(verify)))
        return run_id

    def resume_run(self, identifier, *, refresh_kweo=False):
        with self.sessions.connect() as connection:
            run = connection.execute("SELECT status FROM job_runs WHERE id = ?", (identifier,)).fetchone()
        if run is not None and run["status"] == "running":
            with self.sessions.claim("job-worker", "The scheduler is active; only interrupted runs can resume."):
                self.recover(identifier)

        with self.sessions.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            run = connection.execute("""
                SELECT r.*, v.workflow FROM job_runs r JOIN jobs j ON r.job_id = j.id
                LEFT JOIN workflow_revisions v ON v.job_id = r.job_id AND v.revision = r.revision
                WHERE r.id = ? AND j.archived = 0
            """, (identifier,)).fetchone()
            eligible = {"interrupted", "failed"} if refresh_kweo else {"interrupted"}
            if run is None or run["status"] not in eligible or run["cancel_requested"]:
                raise ValueError("Resume requires an interrupted run from an active job.")
            workflow = json.loads(run["workflow"]) if run["workflow"] is not None else None
            if refresh_kweo and run["parallel_checkpoint_pending"] is None:
                self.refresh_kweo_checkpoint(connection, run, workflow)
                run = connection.execute("SELECT * FROM job_runs WHERE id = ?", (identifier,)).fetchone()
            if run["parallel_checkpoint_pending"] is not None:
                if (run["effect_started"] or workflow is None
                        or run["execution_fingerprint"] != execution_fingerprint(run, workflow)):
                    raise ValueError("The pending parallel checkpoint does not match the pinned workflow.")
                if run["status"] == "failed" and refresh_kweo:
                    connection.execute("UPDATE job_runs SET status = 'interrupted' WHERE id = ?", (identifier,))
                    run = connection.execute("SELECT * FROM job_runs WHERE id = ?", (identifier,)).fetchone()
                saved, branches, _, _ = self.pending_parallel_checkpoint(connection, run, settle=True,
                                                                      refresh_kweo=refresh_kweo)
                if saved.keys() == set(branches):
                    self.finish_parallel_checkpoint(
                        connection, identifier, run["recorded_step"], run["parallel_checkpoint_pending"],
                        status="interrupted",
                    )
                run = connection.execute("SELECT * FROM job_runs WHERE id = ?", (identifier,)).fetchone()
            else:
                # Without a dispatch marker, any unfinished branch evidence came
                # from read-only work. The continued worker observes it afresh.
                connection.execute("DELETE FROM workflow_parallel_branches WHERE run_id = ?", (identifier,))
                # The connector must durably claim the attempt before its POST.
                # An interrupted tail with only an intent never reached that boundary.
                connection.execute("""
                    DELETE FROM workflow_checkpoint_kweo_intents
                    WHERE run_id = ? AND step = ? AND NOT EXISTS (
                        SELECT 1 FROM workflow_kweo_attempts a
                        WHERE a.run_id = workflow_checkpoint_kweo_intents.run_id
                          AND a.node = workflow_checkpoint_kweo_intents.node
                    )
                """, (identifier, run["recorded_step"] + 1))
                connection.execute("""
                    DELETE FROM workflow_checkpoint_effects
                    WHERE run_id = ? AND step = ? AND executor_token IS NOT NULL
                      AND executor_claimed = 0 AND receipt IS NULL
                """, (identifier, run["recorded_step"] + 1))
            self.checkpoint_prefix(connection, run, workflow)
            connection.execute("""
                UPDATE job_runs SET status = 'queued', finished_at = NULL, detail = NULL,
                    resume_count = resume_count + 1 WHERE id = ?
            """, (identifier,))
        return identifier

    @staticmethod
    def refresh_kweo_checkpoint(connection, run, workflow):
        # This read-only provider lookup shares the bounded resume transaction.
        # If the receipt or subsequent offline prefix check fails, nothing is queued.
        if (run["effect_started"] or workflow is None
                or run["execution_fingerprint"] != execution_fingerprint(run, workflow)):
            raise ValueError("The pinned workflow does not have a verifiable Kweo checkpoint.")
        failed = run["status"] == "failed"
        index = run["recorded_step"] + (0 if failed else 1)
        row = connection.execute("""
            SELECT i.node, a.state, a.receipt_id, p.scopes
            FROM workflow_checkpoint_kweo_intents i
            JOIN workflow_kweo_attempts a USING (run_id, node)
            JOIN workflow_kweo_approvals p ON p.job_id = ? AND p.revision = ?
            WHERE i.run_id = ? AND i.step = ?
        """, (run["job_id"], run["revision"], run["id"], index)).fetchone()
        if row is None:
            raise ValueError("There is no durable Kweo run ID for the checkpoint tail.")
        evidence = json.loads(row["state"])
        receipt_id = row["receipt_id"] or evidence.get("run_id") or evidence.get("requested_run_id")
        if not receipt_id:
            raise ValueError("There is no durable Kweo run ID for the checkpoint tail.")
        if evidence.get("status") not in {"active", "dispatching", "unknown"}:
            raise ValueError("The recorded Kweo outcome is not awaiting verification.")
        if failed:
            event = connection.execute("""
                SELECT kind, evidence FROM job_events WHERE run_id = ? AND step = ?
            """, (run["id"], index)).fetchone()
            detail = json.loads(event["evidence"]) if event and event["evidence"] else {}
            if (event is None or event["kind"] != KWEO_WORKFLOW_STEP or detail.get("node") != row["node"]
                    or detail.get("status") != "failed" or detail.get("result") != evidence):
                raise ValueError("Only a failed tail matching the unresolved Kweo attempt can be refreshed.")
        confirmed = refresh_checkpoint_receipt(evidence, receipt_id, json.loads(row["scopes"]))
        connection.execute("""
            UPDATE workflow_kweo_attempts SET state = ?, receipt_id = ? WHERE run_id = ? AND node = ?
        """, (encoded(confirmed), receipt_id, run["id"], row["node"]))
        if failed:
            # Preserve the ordinal and attempt identity; replace the failed observation
            # only after a fresh matching provider result and offline verification.
            connection.execute("""
                UPDATE job_events SET detail = ?, evidence = ? WHERE run_id = ? AND step = ?
            """, ("Kweo confirmed success on receipt refresh.",
                  encoded({"node": row["node"], "status": "done", "result": confirmed}), run["id"], index))
            connection.execute("UPDATE job_runs SET status = 'interrupted' WHERE id = ?", (run["id"],))

    @staticmethod
    def checkpoint_prefix(connection, run, workflow):
        if run["execution_fingerprint"] is None:
            raise ValueError("The run predates durable checkpoint evidence or never started execution.")
        if workflow is None or run["execution_fingerprint"] != execution_fingerprint(run, workflow):
            raise ValueError("The checkpoint's pinned revision or inputs could not be verified.")
        if run["effect_started"]:
            raise ValueError("Cannot resume after a notification or connector may have started.")
        deferred_kweo = ()
        if run["parallel_checkpoint_pending"] is not None:
            _, _, deferred_kweo, _ = Jobs.pending_parallel_checkpoint(connection, run)
        maximum = workflow.get("max_steps", 100)
        if type(run["recorded_step"]) is not int or not 0 <= run["recorded_step"] <= maximum:
            raise ValueError("Checkpoint evidence has an invalid step count.")
        prefix = []
        for row in connection.execute("""
            SELECT step, kind, evidence FROM job_events WHERE run_id = ? ORDER BY step LIMIT ?
        """, (run["id"], maximum + 1)):
            event = json.loads(row["evidence"]) if row["evidence"] is not None else None
            if (row["step"] != len(prefix) + 1
                    or row["kind"] not in CHECKPOINT_SAFE_STEPS | CHECKPOINT_EFFECT_KINDS | {KWEO_WORKFLOW_STEP}
                    or not isinstance(event, dict) or not isinstance(event.get("node"), str)
                    or event.get("status") != "done" or "result" not in event):
                raise ValueError("Checkpoint evidence is incomplete or contains an unverifiable step.")
            prefix.append((row["kind"], event["node"], event["result"]))
        if len(prefix) != run["recorded_step"]:
            raise ValueError("Checkpoint evidence is incomplete.")
        if not any(kind == "checkpoint" for kind, _, _ in prefix):
            raise ValueError("The interrupted run has no recorded checkpoint.")
        checkpoint_effect, missing = prepare_checkpoint_effects(connection, run, workflow, prefix)
        recorded = len(prefix)
        prefix, checkpoint_kweo = prepare_checkpoint_kweo(
            connection, run, workflow, prefix, checkpoint_effect=checkpoint_effect, deferred_nodes=deferred_kweo,
        )
        if missing is not None:
            if len(prefix) != recorded or run["status"] != "interrupted":
                raise ValueError("Unexpected tail receipts in workflow checkpoint evidence.")
            prefix = (*prefix, missing)
        if missing is not None or (checkpoint_effect is not None and checkpoint_kweo is None
                                   and run["status"] == "interrupted"):
            def unexpected_record(*_):
                raise ValueError("Checkpoint verification tried to execute an unrecorded step.")

            execute_workflow(
                workflow, json.loads(run["inputs"]), unexpected_record, lambda: False,
                checkpoint_prefix=prefix, checkpoint_kweo=checkpoint_kweo,
                checkpoint_effect=checkpoint_effect, checkpoint_only=True,
            )
        if missing is not None:
            recover_checkpoint_effect(connection, run, len(prefix), missing, "Recovered workflow effect receipt.")
        return prefix, checkpoint_kweo, checkpoint_effect

    @staticmethod
    def pending_parallel_checkpoint(connection, run, *, settle=False, refresh_kweo=False):
        index, node = run["recorded_step"], run["parallel_checkpoint_pending"]
        saved, branches = Jobs.saved_parallel_branches(connection, run["id"], index, node)
        rows = connection.execute("""
            SELECT branch, path, kind, prefix, executor_claimed, executor_receipt, executor_token
            FROM workflow_parallel_dispatches
            WHERE run_id = ? AND step = ? AND parent = ? ORDER BY branch
        """, (run["id"], index, node)).fetchall()
        if saved.keys() != set(branches) and not rows:
            raise ValueError("A parallel group may have dispatched effects without a complete checkpoint.")
        partial = {}
        retired = 0
        for row in rows:
            branch = row["branch"]
            if branch in saved:
                continue
            if branch not in branches or row["prefix"] is None:
                raise ValueError("A parallel group may have dispatched effects without a complete checkpoint.")
            evidence = json.loads(row["prefix"])
            scope = f"{node}{{{branch}}}/"
            if any(not event[1].startswith(scope) for event in evidence):
                raise ValueError("A saved effect does not belong to the recorded parallel branch.")
            if row["path"] is not None:
                if not settle or not row["path"].startswith(scope):
                    raise ValueError("A parallel group may have dispatched effects without a complete checkpoint.")
                unclaimed_executor = row["executor_token"] is not None and not row["executor_claimed"]
                unclaimed_kweo = row["kind"] == KWEO_WORKFLOW_STEP and connection.execute("""
                    SELECT 1 FROM workflow_kweo_attempts WHERE run_id = ? AND node = ?
                """, (run["id"], row["path"])).fetchone() is None
                if unclaimed_executor or unclaimed_kweo:
                    # Revoke any executor token and retry only the unclaimed action.
                    if not any(event[0] not in CHECKPOINT_SAFE_STEPS for event in evidence):
                        connection.execute("""
                            DELETE FROM workflow_parallel_dispatches WHERE run_id = ? AND step = ? AND branch = ?
                        """, (run["id"], index, branch))
                        retired += 1
                        continue
                    connection.execute("""
                        UPDATE workflow_parallel_dispatches
                        SET path = NULL, kind = NULL, executor_spec = NULL, executor_token = NULL
                        WHERE run_id = ? AND step = ? AND branch = ?
                    """, (run["id"], index, branch))
                    partial[branch] = evidence
                    continue
                if row["kind"] == KWEO_WORKFLOW_STEP:
                    evidence.append(Jobs.confirm_parallel_kweo(connection, run, row["path"], refresh_kweo))
                elif row["kind"] in CHECKPOINT_EFFECT_MODES and row["executor_claimed"] and row["executor_receipt"] is not None:
                    mode, receipt = json.loads(row["executor_receipt"])
                    if mode not in {CHECKPOINT_EFFECT_MODES[row["kind"]], "text"}:
                        raise ValueError("The detached connector receipt has an invalid output mode.")
                    _, detail, result = checkpoint_effect_result(mode, receipt)
                    evidence.append((row["kind"], row["path"], (detail, result, None, None), (mode, receipt)))
                else:
                    raise ValueError("A parallel group may have dispatched effects without a complete checkpoint.")
                connection.execute("""
                    UPDATE workflow_parallel_dispatches SET path = NULL, kind = NULL, prefix = ?,
                        executor_spec = NULL, executor_claimed = 0, executor_receipt = NULL, executor_token = NULL
                    WHERE run_id = ? AND step = ? AND branch = ?
                """, (encoded(evidence), run["id"], index, branch))
            if not any(event[0] not in CHECKPOINT_SAFE_STEPS for event in evidence):
                raise ValueError("A parallel group may have dispatched effects without a complete checkpoint.")
            partial[branch] = evidence
        if retired and retired == len(rows) and not any(
            event[0] not in CHECKPOINT_SAFE_STEPS for events in saved.values() for event in events
        ):
            connection.execute("UPDATE job_runs SET parallel_checkpoint_pending = NULL WHERE id = ?", (run["id"],))
        kweo_nodes = {
            path for events in (*saved.values(), *partial.values())
            for kind, path, _, _ in events if kind == KWEO_WORKFLOW_STEP
        }
        return saved, branches, kweo_nodes, partial

    @staticmethod
    def confirm_parallel_kweo(connection, run, path, refresh):
        row = connection.execute("""
            SELECT a.state, a.receipt_id, p.scopes FROM workflow_kweo_attempts a
            JOIN workflow_kweo_approvals p ON p.job_id = ? AND p.revision = ?
            WHERE a.run_id = ? AND a.node = ?
        """, (run["job_id"], run["revision"], run["id"], path)).fetchone()
        if row is None:
            raise ValueError("The parallel Kweo step has no recorded provider run.")
        evidence = json.loads(row["state"])
        receipt = row["receipt_id"] or evidence.get("run_id") or evidence.get("requested_run_id")
        if not receipt or evidence.get("run_id") not in (None, receipt):
            raise ValueError("The parallel Kweo step has no verifiable provider run ID.")
        if evidence.get("status") != "done" or evidence.get("provider_status") != "done":
            if not refresh or evidence.get("status") not in {"active", "dispatching", "unknown"}:
                raise ValueError("The parallel Kweo outcome is unresolved; use --refresh-kweo for a status lookup.")
            evidence = refresh_checkpoint_receipt(evidence, receipt, json.loads(row["scopes"]))
        connection.execute("""
            UPDATE workflow_kweo_attempts SET state = ?, receipt_id = ? WHERE run_id = ? AND node = ?
        """, (encoded(evidence), receipt, run["id"], path))
        return KWEO_WORKFLOW_STEP, path, ("Kweo workflow finished.", evidence, None, None), None

    @staticmethod
    def read_evidence(connection, identifier):
        reads = []
        for row in connection.execute("""
            SELECT evidence FROM job_events WHERE run_id = ? AND kind = 'read' ORDER BY step
        """, (identifier,)):
            if row["evidence"] is None:
                raise ValueError("The source run predates read verification evidence.")
            event = json.loads(row["evidence"])
            reads.append((event["node"], event["result"]))
        return reads

    def cancel(self, run_id: str) -> None:
        with self.sessions.connect() as connection:
            if not self.request_cancellation(connection, "id = ?", (run_id,), "Cancellation requested."):
                raise ValueError("Only queued or running runs can be cancelled.")

    def history(self, identifier: str) -> list[dict]:
        with self.sessions.connect() as connection:
            runs = connection.execute("""
                SELECT * FROM job_runs WHERE job_id = ?
                ORDER BY scheduled_at DESC, rowid DESC LIMIT 50
            """, (identifier,)).fetchall()
            result = []
            for run in runs:
                steps = []
                model_records = []
                for row in connection.execute("""
                    SELECT step, kind, detail, evidence FROM job_events WHERE run_id = ? ORDER BY step
                """, (run["id"],)):
                    event = dict(row)
                    evidence = event.pop("evidence")
                    if evidence is not None:
                        event["evidence"] = json.loads(evidence)
                        observed = event["evidence"].get("result")
                        if event["kind"] == "local_model" and isinstance(observed, dict) and observed.get("model_call_attempted"):
                            model_records.append({
                                "status": "ok" if event["evidence"]["status"] == "done" else "error",
                                "usage": observed.get("usage"),
                            })
                    steps.append(event)
                external = attempts_for_run(connection, run["id"], finished=run["status"] != "running")
                acknowledged = connection.execute(
                    "SELECT acknowledged_at FROM workflow_kweo_acknowledgements WHERE run_id = ?", (run["id"],),
                ).fetchone() if external else None
                result.append({
                    "id": run["id"], "status": run["status"], "scheduled_at": utc_string(run["scheduled_at"]),
                    "started_at": utc_string(run["started_at"]), "finished_at": utc_string(run["finished_at"]),
                    "revision": run["revision"], "inputs": json.loads(run["inputs"]), "origin": run["origin"],
                    "replay_of": run["replay_of"], "verify": bool(run["verify"]), "resume_count": run["resume_count"],
                    "model_calls": len(model_records), "cost_usd": None if model_records else 0,
                    **({"usage": summarize(model_records)} if model_records else {}),
                    **({"kweo_attempts": external} if external else {}),
                    **({"kweo_acknowledged_at": utc_string(acknowledged["acknowledged_at"])} if acknowledged else {}),
                    "detail": run["detail"], "steps": steps,
                })
            return result

    def recover(self, identifier=None) -> None:
        """Reconcile abandoned runs while the caller holds the process-wide worker lock."""
        with self.sessions.connect() as connection:
            connection.execute("""
                UPDATE job_runs SET finished_at = ?,
                    status = CASE cancel_requested WHEN 1 THEN 'cancelled' ELSE 'interrupted' END,
                    detail = CASE cancel_requested WHEN 1 THEN detail
                             ELSE 'Previous worker exited; this occurrence was not replayed.' END
                WHERE status = 'running' AND (? IS NULL OR id = ?)
            """, (int(time.time()), identifier, identifier))

    def poll_file_watches(self, now: int) -> None:
        with self.sessions.connect() as connection:
            watches = connection.execute("""
                SELECT f.* FROM job_file_watches f JOIN jobs j ON j.id = f.job_id
                WHERE f.next_poll <= ? AND j.enabled = 1 AND j.archived = 0
                    AND (SELECT stopped FROM scheduler_control WHERE id = 1) = 0
                ORDER BY f.next_poll, f.job_id LIMIT 32
            """, (now,)).fetchall()
        for watch in watches:
            problem = None
            try:
                signature = file_signature(Path(watch["workspace"]), watch["path"])
            except (OSError, ValueError):
                signature, problem = None, "Watch path is unavailable or unsafe."
            baseline, candidate, changed_at, fired = debounce_observation(watch, signature, now)
            with self.sessions.connect() as connection:
                updated = connection.execute("""
                    UPDATE job_file_watches
                    SET baseline = ?, candidate = ?, changed_at = ?, next_poll = ?, problem = ?
                    WHERE job_id = ? AND generation = ? AND next_poll = ?
                        AND EXISTS (
                            SELECT 1 FROM jobs j WHERE j.id = job_file_watches.job_id
                            AND j.enabled = 1 AND j.archived = 0
                        )
                        AND (SELECT stopped FROM scheduler_control WHERE id = 1) = 0
                """, (baseline, candidate, changed_at, now + FILE_POLL_SECONDS, problem,
                      watch["job_id"], watch["generation"], watch["next_poll"]))
                if updated.rowcount and fired:
                    connection.execute("""
                        INSERT INTO job_runs (id, job_id, scheduled_at, status, revision, inputs, origin)
                        SELECT ?, j.id, ?, 'queued', j.revision, j.inputs, 'file' FROM jobs j WHERE j.id = ?
                        AND NOT EXISTS (
                            SELECT 1 FROM job_runs r WHERE r.job_id = j.id AND r.origin = 'file' AND r.status = 'queued'
                        )
                    """, (str(uuid4()), now, watch["job_id"]))

    def claim_next(self, now: int) -> tuple[str, dict | None] | None:
        self.poll_file_watches(now)
        with self.sessions.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT stopped FROM scheduler_control WHERE id = 1").fetchone()["stopped"]:
                return None
            connection.execute("""
                UPDATE jobs SET enabled = 0, next_at = NULL
                WHERE next_at IS NOT NULL AND EXISTS (
                    SELECT 1 FROM workflow_kweo_schedules s WHERE s.job_id = jobs.id
                      AND (s.remaining <= 0 OR s.expires_at <= max(?, jobs.next_at))
                )
            """, (now,))
            queued = connection.execute("""
                SELECT r.id, r.scheduled_at, v.workflow FROM job_runs r JOIN jobs j ON r.job_id = j.id
                LEFT JOIN workflow_revisions v ON v.job_id = r.job_id AND v.revision = r.revision
                WHERE r.status = 'queued' AND j.archived = 0
                AND (v.workflow IS NOT NULL OR r.resume_count > 0)
                AND (r.origin != 'file' OR j.enabled = 1 OR r.resume_count > 0) AND NOT EXISTS (
                    SELECT 1 FROM job_runs running WHERE running.job_id = r.job_id AND running.status = 'running'
                )
                ORDER BY r.scheduled_at, r.rowid LIMIT 1
            """).fetchone()
            due = connection.execute("""
                SELECT j.*, s.generation, s.expires_at, s.remaining FROM jobs j
                LEFT JOIN workflow_kweo_schedules s ON s.job_id = j.id
                WHERE j.enabled = 1 AND j.archived = 0 AND j.next_at <= ?
                AND NOT EXISTS (
                    SELECT 1 FROM job_runs running WHERE running.job_id = j.id AND running.status = 'running'
                )
                AND (s.generation IS NULL OR (
                    s.revision = j.revision AND s.anchor = j.anchor AND s.interval_seconds IS j.interval_seconds
                    AND s.cron IS j.cron AND s.zone IS j.zone
                    AND NOT EXISTS (
                        SELECT 1 FROM job_runs r WHERE r.job_id = j.id AND r.status = 'queued'
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM workflow_kweo_attempts k JOIN job_runs r ON r.id = k.run_id
                        WHERE (r.job_id = j.id OR json_extract(k.state, '$.workflow_id') IN (
                            SELECT value FROM json_each(s.workflow_ids)
                        ))
                        AND json_extract(k.state, '$.status') NOT IN ('done', 'failed', 'stopped')
                        AND NOT EXISTS (
                            SELECT 1 FROM workflow_kweo_acknowledgements a WHERE a.run_id = k.run_id
                        )
                    )
                ))
                ORDER BY j.next_at, j.id LIMIT 1
            """, (now,)).fetchone()
            if queued and (due is None or queued["scheduled_at"] <= due["next_at"]):
                connection.execute(
                    "UPDATE job_runs SET started_at = coalesce(started_at, ?), status = 'running' WHERE id = ?",
                    (now, queued["id"]),
                )
                return queued["id"], json.loads(queued["workflow"]) if queued["workflow"] is not None else None
            if due is None:
                return None
            start, interval = due["next_at"], due["interval_seconds"]
            if due["cron"] is not None:
                cron = cron_schedule(due["cron"], due["zone"])
                scheduled, next_at = cron.latest(now), cron.next(now)
            elif interval:
                scheduled = start + (now - start) // interval * interval
                next_at = scheduled + interval
            else:
                scheduled, next_at = start, None
            run_id = None
            if scheduled >= start:
                candidate = str(uuid4())
                inserted = connection.execute("""
                    INSERT INTO job_runs (
                        id, job_id, scheduled_at, started_at, status, revision, inputs, origin, kweo_schedule_generation
                    )
                    VALUES (?, ?, ?, ?, 'running', ?, ?, 'schedule', ?)
                    ON CONFLICT(job_id, scheduled_at) WHERE origin = 'schedule' DO NOTHING
                """, (candidate, due["id"], scheduled, now, due["revision"], due["inputs"], due["generation"]))
                if inserted.rowcount:
                    run_id = candidate
            if due["generation"] is not None:
                remaining = due["remaining"] - int(run_id is not None)
                connection.execute("UPDATE workflow_kweo_schedules SET remaining = ? WHERE job_id = ?",
                                   (remaining, due["id"]))
                if remaining == 0 or (next_at is not None and next_at >= due["expires_at"]):
                    next_at = None
            connection.execute("UPDATE jobs SET next_at = ?, enabled = ? WHERE id = ?",
                               (next_at, int(next_at is not None), due["id"]))
            if run_id is not None:
                return run_id, json.loads(due["workflow"])
            return None

    def work_once(self, *, notifications: bool = False, chime: bool = False) -> bool:
        claimed = self.claim_next(int(time.time()))
        if claimed is None:
            return False
        identifier, workflow = claimed

        def record(step, kind, detail, evidence):
            with self.sessions.connect() as connection:
                updated = connection.execute("""
                    UPDATE job_runs SET recorded_step = ?
                    WHERE id = ? AND status = 'running' AND recorded_step = ?
                """, (step, identifier, step - 1))
                if not updated.rowcount:
                    raise ValueError("Could not durably record the workflow step.")
                connection.execute("""
                    INSERT INTO job_events (run_id, step, kind, detail, evidence) VALUES (?, ?, ?, ?, ?)
                """, (identifier, step, kind, detail, encoded(evidence)))

        def publish_notification(detail):
            message = "".join(char for char in detail if char.isprintable() or char in "\n\t")
            line = f"Workflow {identifier}: {message}\n"
            if chime and sys.stdout.isatty():
                line += "\a"
            if sys.stdout.write(line) != len(line):
                raise OSError("Could not write the workflow notification to stdout.")
            sys.stdout.flush()

        def cancelled():
            with self.sessions.connect() as connection:
                run = connection.execute(
                    "SELECT status, cancel_requested FROM job_runs WHERE id = ?", (identifier,),
                ).fetchone()
                return run["status"] != "running" or bool(run["cancel_requested"])

        def before_effect():
            # Commit before dispatch. A crash before completion must not make the action eligible for retry.
            with self.sessions.connect() as connection:
                updated = connection.execute("""
                    UPDATE job_runs SET effect_started = 1
                    WHERE id = ? AND status = 'running' AND cancel_requested = 0
                """, (identifier,))
                if not updated.rowcount:
                    raise WorkflowCancelled

        def before_kweo_effect(step, node):
            with self.sessions.connect() as connection:
                if not mark_checkpoint_kweo_intent(connection, identifier, step, node):
                    raise ValueError("Could not record the Kweo checkpoint dispatch intent.")

        def begin_parallel_effect(index, node, branch, path, step, events):
            spec = encoded([workflow["workspace"], step]) if step.get("detached_checkpoint") else None
            token = uuid4().hex if spec is not None else None
            with self.sessions.connect() as connection:
                updated = connection.execute("""
                    UPDATE job_runs SET parallel_checkpoint_pending = ?
                    WHERE id = ? AND status = 'running' AND cancel_requested = 0 AND recorded_step = ?
                    AND (parallel_checkpoint_pending IS NULL OR parallel_checkpoint_pending = ?)
                """, (node, identifier, index, node))
                if not updated.rowcount:
                    raise WorkflowCancelled
                intent = connection.execute("""
                    INSERT INTO workflow_parallel_dispatches
                    (run_id, step, parent, branch, path, kind, prefix, executor_spec, executor_token)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (run_id, step, branch) DO UPDATE
                    SET path = excluded.path, kind = excluded.kind, prefix = excluded.prefix,
                        executor_spec = excluded.executor_spec, executor_claimed = 0, executor_receipt = NULL,
                        executor_token = excluded.executor_token
                    WHERE workflow_parallel_dispatches.path IS NULL AND workflow_parallel_dispatches.parent = excluded.parent
                """, (identifier, index, node, branch, path, step["type"], encoded(events), spec, token))
                if not intent.rowcount:
                    raise ValueError("The parallel branch already has an unresolved dispatch.")

        def complete_parallel_effect(index, node, branch, path, events):
            with self.sessions.connect() as connection:
                completed = connection.execute("""
                    UPDATE workflow_parallel_dispatches SET path = NULL, kind = NULL, prefix = ?,
                        executor_spec = NULL, executor_claimed = 0, executor_receipt = NULL, executor_token = NULL
                    WHERE run_id = ? AND step = ? AND parent = ? AND branch = ? AND path = ?
                      AND EXISTS (SELECT 1 FROM job_runs WHERE id = ? AND status = 'running' AND recorded_step = ?)
                """, (encoded(events), identifier, index, node, branch, path, identifier, index))
                if not completed.rowcount:
                    raise ValueError("Could not durably record the parallel effect receipt.")

        def stage_parallel_branch(index, node, branch, events):
            with self.sessions.connect() as connection:
                stored = connection.execute("""
                    INSERT INTO workflow_parallel_branches (run_id, step, parent, branch, events)
                    SELECT id, ?, ?, ?, ? FROM job_runs
                    WHERE id = ? AND status = 'running' AND cancel_requested = 0 AND recorded_step = ?
                    AND (parallel_checkpoint_pending IS NULL OR parallel_checkpoint_pending = ?)
                    ON CONFLICT (run_id, step, branch) DO UPDATE SET events = excluded.events
                    WHERE workflow_parallel_branches.parent = excluded.parent
                """, (index, node, branch, encoded(events), identifier, index, node))
                if not stored.rowcount:
                    raise WorkflowCancelled

        def record_parallel_checkpoint(index, node):
            self.record_parallel_checkpoint(identifier, index, node)

        def run_checkpoint_effect(index, node, step, dispatch, *, input_text=None):
            spec = encoded([workflow["workspace"], step]) if step.get("detached_checkpoint") else None
            with self.sessions.connect() as connection:
                if not mark_checkpoint_effect_intent(connection, identifier, index, node, step, executor_spec=spec):
                    raise ValueError("Could not record the workflow checkpoint dispatch intent.")
            if spec is not None:
                if input_text is None:
                    return launch_checkpoint_executor(self.sessions, identifier, index, node)
                return launch_checkpoint_executor(self.sessions, identifier, index, node, input_text=input_text)
            outcome, receipt = dispatch_checkpoint_effect(
                step, dispatch, publish_notification if notifications else None, return_receipt=True,
            )
            with self.sessions.connect() as connection:
                complete_checkpoint_effect(connection, identifier, index, node, step, receipt)
            return outcome

        def run_detached_parallel(index, node, branch, path, *, input_text=None):
            options = {} if input_text is None else {"input_text": input_text}
            return launch_checkpoint_executor(
                self.sessions, identifier, index, path, parent=node, branch=branch, **options,
            )

        try:
            with self.sessions.connect() as connection:
                run = connection.execute("SELECT * FROM job_runs WHERE id = ?", (identifier,)).fetchone()
                reads = self.read_evidence(connection, run["replay_of"]) if run["verify"] else None
                if run["resume_count"]:
                    prefix, checkpoint_kweo, checkpoint_effect = self.checkpoint_prefix(connection, run, workflow)
                else:
                    prefix, checkpoint_kweo, checkpoint_effect = (), None, None
                    connection.execute("""
                        UPDATE job_runs SET execution_fingerprint = ? WHERE id = ?
                    """, (execution_fingerprint(run, workflow), identifier))
                pending = None
                parallel_receipt = None
                if run["parallel_checkpoint_pending"] is not None:
                    saved, _, kweo_nodes, partial = self.pending_parallel_checkpoint(connection, run)
                    pending = run["recorded_step"], run["parallel_checkpoint_pending"], saved, partial
                    parallel_receipt = parallel_receipt_verifier(connection, run, kweo_nodes)
            external = None
            if workflow_capabilities(workflow)["maximum_kweo_runs"]:
                generation = run["kweo_schedule_generation"]
                if run["origin"] != "manual" and not (run["origin"] == "schedule" and generation):
                    raise ValueError("Kweo workflows require an explicitly approved manual or timed occurrence.")
                external = kweo_runner(self.sessions, run["job_id"], run["revision"], identifier, cancelled,
                                        resume_count=run["resume_count"], schedule_generation=generation)
            execute_workflow(
                workflow, json.loads(run["inputs"]), record, cancelled, reads,
                checkpoint_prefix=prefix, before_effect=before_effect, external_kweo=external,
                before_kweo_effect=before_kweo_effect, checkpoint_kweo=checkpoint_kweo,
                run_checkpoint_effect=run_checkpoint_effect, checkpoint_effect=checkpoint_effect,
                publish_parallel_notification=publish_notification if notifications else None,
                begin_parallel_effect=begin_parallel_effect, record_parallel_checkpoint=record_parallel_checkpoint,
                stage_parallel_branch=stage_parallel_branch, complete_parallel_effect=complete_parallel_effect,
                run_detached_parallel=run_detached_parallel,
                pending_parallel=pending, parallel_receipt=parallel_receipt,
            )
        except WorkflowCancelled:
            self.finish(identifier, "cancelled", None)
        except (ValueError, OSError) as exc:
            self.finish(identifier, "failed", str(exc))
        except KeyboardInterrupt:
            self.finish(identifier, "interrupted", "Worker interrupted.")
            raise
        else:
            self.finish(identifier, "done", None)
        return True

    def record_parallel_checkpoint(self, identifier, index, node):
        with self.sessions.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self.finish_parallel_checkpoint(connection, identifier, index, node)

    @staticmethod
    def saved_parallel_branches(connection, identifier, index, node):
        header = connection.execute("""
            SELECT evidence FROM job_events WHERE run_id = ? AND step = ? AND kind = 'parallel'
        """, (identifier, index)).fetchone()
        evidence = json.loads(header["evidence"]) if header is not None and header["evidence"] else {}
        branches = evidence.get("result")
        rows = connection.execute("""
            SELECT branch, events FROM workflow_parallel_branches
            WHERE run_id = ? AND step = ? AND parent = ? ORDER BY branch
        """, (identifier, index, node)).fetchall()
        if (evidence.get("status") != "done" or evidence.get("node") != node or not isinstance(branches, list)
                or len(branches) < 2 or any(row["branch"] not in branches for row in rows)):
            raise ValueError("The pending parallel group does not match its recorded branch list.")
        saved = {}
        for row in rows:
            branch = json.loads(row["events"])
            if not branch or any(not item[1].startswith(f"{node}{{{row['branch']}}}/") for item in branch):
                raise ValueError("The saved parallel steps do not belong to their pinned branch.")
            saved[row["branch"]] = branch
        return saved, branches

    @staticmethod
    def finish_parallel_checkpoint(connection, identifier, index, node, *, status="running"):
        """Publish all durable branch evidence together, or leave the group pending."""
        saved, branches = Jobs.saved_parallel_branches(connection, identifier, index, node)
        if saved.keys() != set(branches):
            raise ValueError("A parallel group may have dispatched effects without a complete checkpoint.")
        events = [event for branch in branches for event in saved[branch]]
        dispatched = any(kind not in CHECKPOINT_SAFE_STEPS for kind, _, _, _ in events)
        changed = connection.execute("""
            UPDATE job_runs SET recorded_step = ?, parallel_checkpoint_pending = NULL
            WHERE id = ? AND status = ? AND cancel_requested = 0 AND recorded_step = ?
            AND parallel_checkpoint_pending IS ?
        """, (index + len(events), identifier, status, index, node if dispatched else None))
        if not changed.rowcount:
            raise WorkflowCancelled
        for ordinal, (kind, path, outcome, receipt) in enumerate(events, index + 1):
            detail, result, failure, duration = outcome
            if failure is not None:
                raise ValueError("A failed branch cannot be committed as a parallel checkpoint.")
            if kind == KWEO_WORKFLOW_STEP:
                attempt = connection.execute("""
                    SELECT state, receipt_id FROM workflow_kweo_attempts WHERE run_id = ? AND node = ?
                """, (identifier, path)).fetchone()
                if (attempt is None or result.get("status") != "done" or not attempt["receipt_id"]
                        or result.get("run_id") != attempt["receipt_id"] or json.loads(attempt["state"]) != result):
                    raise ValueError("The parallel Kweo step has no confirmed successful receipt.")
                connection.execute("""
                    INSERT INTO workflow_checkpoint_kweo_intents (run_id, step, node) VALUES (?, ?, ?)
                """, (identifier, ordinal, path))
            elif kind in CHECKPOINT_EFFECT_KINDS:
                if receipt is None:
                    raise ValueError("A parallel checkpoint effect has no successful receipt.")
                mode, stored = receipt
                connection.execute("""
                    INSERT INTO workflow_checkpoint_effects (run_id, step, node, kind, mode, receipt)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (identifier, ordinal, path, kind, mode, encoded(stored)))
            evidence = {"node": path, "status": "done", "result": result, "duration_ms": duration}
            connection.execute("""
                INSERT INTO job_events (run_id, step, kind, detail, evidence) VALUES (?, ?, ?, ?, ?)
            """, (identifier, ordinal, kind, detail, encoded(evidence)))
        connection.execute("DELETE FROM workflow_parallel_branches WHERE run_id = ? AND step = ?", (identifier, index))
        connection.execute("DELETE FROM workflow_parallel_dispatches WHERE run_id = ? AND step = ?", (identifier, index))

    def finish(self, identifier: str, status: str, detail: str | None) -> None:
        with self.sessions.connect() as connection:
            connection.execute("""
                UPDATE job_runs SET finished_at = ?,
                    status = CASE cancel_requested WHEN 1 THEN 'cancelled' ELSE ? END,
                    detail = CASE cancel_requested WHEN 1 THEN detail ELSE ? END
                WHERE id = ? AND status = 'running'
            """, (int(time.time()), status, detail, identifier))

    def serve(self, *, chime: bool = False) -> None:
        address = self.sessions.directory / "worker.sock"
        with self.sessions.claim("job-worker", "A scheduler is already running."), socket.socket(socket.AF_UNIX) as server:
            self.recover()
            if address.is_socket():
                address.unlink()
            server.bind(str(address))
            try:
                address.chmod(0o600)
                server.listen(4)
                server.settimeout(1)
                print(f"Quark scheduler listening at {address}", flush=True)
                while True:
                    try:
                        client, _ = server.accept()
                    except socket.timeout:
                        pass
                    else:
                        with client:
                            client.settimeout(1)
                            try:
                                client.sendall(b"quark scheduler\n")
                            except OSError:
                                pass
                    self.work_once(notifications=True, chime=chime)
            finally:
                address.unlink(missing_ok=True)


def schedule_options(parser, *, editing=False):
    schedule = parser.add_mutually_exclusive_group(required=editing)
    schedule.add_argument("--at", help="ISO 8601 timestamp with a UTC offset.")
    schedule.add_argument("--every", type=int, metavar="SECONDS")
    schedule.add_argument("--cron", metavar="EXPRESSION", help="Five-field numeric cron expression.")
    schedule.add_argument("--watch-file", metavar="PATH", help="Watch a regular file relative to the workspace.")
    if editing:
        schedule.add_argument("--manual", action="store_true", help="Remove the active schedule.")
    parser.add_argument("--timezone", help="IANA timezone name for --cron (default: UTC).")
    parser.add_argument("--debounce", type=int, metavar="SECONDS", help="File watch debounce (default: 4).")
    kweo_schedule_options(parser)


def kweo_schedule_options(parser):
    parser.add_argument("--kweo-max-occurrences", type=int, metavar="COUNT",
                        help="Maximum approved scheduled occurrences (required for recurring Kweo jobs).")
    parser.add_argument("--kweo-expires-at", metavar="ISO_TIME",
                        help="Kweo schedule approval deadline as an ISO 8601 timestamp with a UTC offset.")


def kweo_schedule_limits(args):
    return {
        "kweo_max_occurrences": args.kweo_max_occurrences,
        "kweo_expires_at": parse_schedule(args.kweo_expires_at) if args.kweo_expires_at is not None else None,
    }


def requested_schedule(args, now):
    if args.every is not None and not 5 <= args.every <= 31_536_000:
        raise ValueError("Interval must be between 5 and 31,536,000 seconds.")
    if args.timezone is not None and args.cron is None:
        raise ValueError("--timezone requires --cron.")
    zone = None
    if args.cron is not None:
        zone = args.timezone if args.timezone is not None else "UTC"
        at = cron_schedule(args.cron, zone).next(now)
    elif args.at is not None:
        at = parse_schedule(args.at)
    else:
        at = now + args.every if args.every is not None else None
    return at, zone


def cli_inputs(value):
    if value is None:
        return None
    if len(value) > 65_536:
        raise ValueError("Workflow inputs exceed 64 KiB.")
    return parse_object(value)


def recording_options(commands):
    record = commands.add_parser("record", help="Record explicitly scoped native workspace reads and listings.")
    actions = record.add_subparsers(dest="record_command", required=True)
    start = actions.add_parser("start", help="Preview or activate a recording.")
    start.add_argument("name")
    start.add_argument("--workspace", required=True, type=Path)
    start.add_argument("--read", action="append", default=[], metavar="PATH")
    start.add_argument("--list", action="append", default=[], metavar="PATH")
    start.add_argument("--approve", action="store_true")
    for command in ("stop", "show", "export"):
        actions.add_parser(command).add_argument("id")


def recording_cli(args):
    if args.record_command == "start":
        plan = Recordings.plan(args.name, args.workspace, reads=args.read, lists=args.list)
        if args.approve:
            recordings = Recordings(Sessions(args.state_dir))
            plan["id"] = recordings.start(args.name, Path(plan["workspace"]), reads=args.read, lists=args.list)
        print(json.dumps(plan, indent=2))
        return 0
    recordings = Recordings(Sessions(args.state_dir))
    identifier = session_id(args.id)
    if args.record_command == "stop":
        recordings.stop(identifier)
    else:
        result = recordings.export(identifier) if args.record_command == "export" else recordings.show(identifier)
        print(json.dumps(result, indent=2))
    return 0


def jobs_cli(argv: list[str], default_state: Path) -> int:
    parser = argparse.ArgumentParser(prog="quark jobs", description="Replay and schedule local workflows.")
    parser.add_argument("--state-dir", type=Path, default=default_state)
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add", help="Preview or save a JSON workflow.")
    add.add_argument("workflow", type=Path)
    schedule_options(add)
    add.add_argument("--inputs", metavar="JSON")
    add.add_argument("--approve", action="store_true")
    job_commands = {
        "pause": "Pause automatic occurrences.", "resume": "Resume automatic occurrences.",
        "cancel": "Cancel a queued run or stop a running one between steps.",
        "history": "Show recent runs and their step evidence.", "archive": "Archive a job and cancel its active runs.",
        "revisions": "List saved workflow revisions.",
    }
    for command, description in job_commands.items():
        commands.add_parser(command, help=description).add_argument("id")
    worker_commands = {
        "list": "List jobs and schedules.", "serve": "Start the local scheduler.",
        "work-once": "Process at most one occurrence.", "ping": "Check if the scheduler is reachable.",
        "status": "Show dispatch state and pending run counts.", "stop": "Disable dispatch and stop active runs.",
        "start": "Re-enable dispatch.",
    }
    for command, description in worker_commands.items():
        worker = commands.add_parser(command, help=description)
        if command in {"serve", "work-once"}:
            worker.add_argument("--chime", action="store_true", help="Ring the terminal bell for declared notification steps.")
    run = commands.add_parser("run", help="Queue the current revision.")
    run.add_argument("id")
    run.add_argument("--inputs", metavar="JSON")
    run.add_argument("--approve-kweo", action="store_true", help="Approve a new Kweo occurrence for the current revision.")
    run.add_argument("--acknowledge-kweo-attempt", action="append", default=[], metavar="RUN_ID",
                     help="Acknowledge a previously inspected Quark run with an unconfirmed Kweo outcome.")
    replay = commands.add_parser("replay", help="Queue a finished run's pinned revision and inputs.")
    replay.add_argument("id", metavar="RUN_ID")
    replay.add_argument("--verify", action="store_true", help="Fail if current file reads differ from the source run.")
    resume_run = commands.add_parser(
        "resume-run", help="Queue an interrupted run in place from a verified checkpoint.",
        description="Continue the same run with its pinned revision and inputs. The worker verifies all "
                    "recorded steps, including those after the latest checkpoint, before continuing. "
                    "Kweo, notifications and connectors with a bounded checkpoint_output can only be "
                    "reconstructed from durable receipts. Uncertain effects block resume.",
        epilog="Use a running scheduler or jobs work-once to dispatch the queued continuation. "
               "Interrupted runs are never queued automatically.",
    )
    resume_run.add_argument("id", metavar="RUN_ID")
    resume_run.add_argument("--refresh-kweo", action="store_true",
                            help="Read the status of the recorded Kweo run ID before attempting resume.")
    export = commands.add_parser("export", help="Print a reusable JSON workflow definition.")
    export.add_argument("id")
    export.add_argument("--revision", type=int)
    diff = commands.add_parser("diff", help="Diff two workflow definitions.")
    diff.add_argument("id")
    diff.add_argument("older", type=int)
    diff.add_argument("newer", type=int)
    for command in ("revise", "revert"):
        edit = commands.add_parser(command)
        edit.add_argument("id")
        if command == "revise":
            edit.add_argument("workflow", type=Path)
        else:
            edit.add_argument("revision", type=int)
        edit.add_argument("--inputs", metavar="JSON")
        edit.add_argument("--approve", action="store_true")
        kweo_schedule_options(edit)
    reschedule = commands.add_parser("reschedule")
    reschedule.add_argument("id")
    reschedule.add_argument("--approve", action="store_true")
    schedule_options(reschedule, editing=True)
    recording_options(commands)
    args = parser.parse_args(argv)

    if args.command == "record":
        return recording_cli(args)

    if args.command == "add":
        definition = load_workflow(args.workflow)
        now = int(time.time())
        at, zone = requested_schedule(args, now)
        watch = watch_spec(args.watch_file, args.debounce, at=at, interval=args.every, cron=args.cron)
        inputs = resolve_inputs(definition, cli_inputs(args.inputs))
        limits = kweo_schedule_limits(args)
        plan = {
            **definition, "input_values": inputs,
            **schedule_details(at, args.every, args.cron, zone, at, watch),
            **connector_plan(definition, args.every, args.cron, watch, at=at, **limits),
        }
        if args.approve:
            jobs = Jobs(Sessions(args.state_dir))
            plan["id"] = jobs.add(definition, at, args.every, cron=args.cron, zone=zone, inputs=inputs,
                                   watch_path=args.watch_file, debounce=args.debounce, approve_external=True, **limits)
        print(json.dumps(plan, indent=2))
        return 0

    sessions = Sessions(args.state_dir)
    jobs = Jobs(sessions)
    identifier = session_id(args.id) if hasattr(args, "id") else None
    if args.command == "serve":
        jobs.serve(chime=args.chime)
    elif args.command == "ping":
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(2)
            client.connect(str(sessions.directory / "worker.sock"))
            with client.makefile("rb") as stream:
                if stream.readline(128) != b"quark scheduler\n":
                    raise ValueError("The scheduler did not return a valid status response.")
            print("Quark scheduler is reachable.")
    elif args.command == "work-once":
        with sessions.claim("job-worker", "A scheduler is already running."):
            jobs.recover()
            jobs.work_once(notifications=True, chime=args.chime)
    elif args.command == "list":
        print(json.dumps(jobs.list_jobs(), indent=2))
    elif args.command == "status":
        print(json.dumps(jobs.scheduler_status(), indent=2))
    elif args.command in {"stop", "start"}:
        jobs.set_stopped(args.command == "stop")
    elif args.command == "history":
        print(json.dumps(jobs.history(identifier), indent=2))
    elif args.command == "run":
        acknowledgements = tuple(session_id(value) for value in args.acknowledge_kweo_attempt)
        print(jobs.enqueue(identifier, int(time.time()), cli_inputs(args.inputs),
                           approve_kweo=args.approve_kweo, acknowledge_kweo=acknowledgements))
    elif args.command == "cancel":
        jobs.cancel(identifier)
    elif args.command == "archive":
        jobs.archive(identifier)
    elif args.command == "replay":
        print(jobs.replay(identifier, int(time.time()), verify=args.verify))
    elif args.command == "resume-run":
        print(jobs.resume_run(identifier, refresh_kweo=args.refresh_kweo))
    elif args.command == "revisions":
        print(json.dumps(jobs.revisions(identifier), indent=2))
    elif args.command == "export":
        print(json.dumps(jobs.revision(identifier, args.revision), indent=2))
    elif args.command == "diff":
        older = json.dumps(jobs.revision(identifier, args.older), indent=2, sort_keys=True)
        newer = json.dumps(jobs.revision(identifier, args.newer), indent=2, sort_keys=True)
        lines = difflib.unified_diff(older.splitlines(), newer.splitlines(),
                                     fromfile=str(args.older), tofile=str(args.newer), lineterm="")
        for line in lines:
            print(line)
    elif args.command in {"revise", "revert"}:
        definition = load_workflow(args.workflow) if args.command == "revise" else None
        plan = jobs.change_revision(identifier, definition=definition, source_revision=getattr(args, "revision", None),
                                     inputs=cli_inputs(args.inputs), approve=args.approve, **kweo_schedule_limits(args))
        print(json.dumps(plan, indent=2))
    elif args.command == "reschedule":
        definition = jobs.revision(identifier)
        at, zone = requested_schedule(args, int(time.time()))
        watch = watch_spec(args.watch_file, args.debounce, at=at, interval=args.every, cron=args.cron)
        limits = kweo_schedule_limits(args)
        plan = connector_plan(definition, args.every, args.cron, watch, at=at, **limits)
        if args.approve:
            jobs.reschedule(identifier, at, args.every, cron=args.cron, zone=zone,
                            watch_path=args.watch_file, debounce=args.debounce, approve_external=True, **limits)
        print(json.dumps({
            "id": identifier, "workflow": definition, "approved": args.approve,
            **schedule_details(at, args.every, args.cron, zone, at, watch), **plan,
        }, indent=2))
    else:
        jobs.enable(identifier, args.command == "resume")
    return 0
