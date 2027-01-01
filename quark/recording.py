"""Explicit, scoped recording of native workspace observations."""

import json
import time
from pathlib import Path
from uuid import uuid4

from .sessions import Sessions
from .workflows import (
    observation_evidence, parse_object, text, validate_definition, validate_range, validate_recorded_path,
)


MAX_ACTIONS = 48
SUPPORTED = {"read": "assert_snapshot", "list": "assert_listing"}


class Recordings:
    def __init__(self, sessions: Sessions):
        self.sessions = sessions
        with sessions.connect() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS workflow_recordings (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, workspace TEXT NOT NULL,
                    selectors TEXT NOT NULL, started_at INTEGER NOT NULL,
                    stopped_at INTEGER, problem TEXT
                );
                CREATE TABLE IF NOT EXISTS workflow_recorded_actions (
                    recording_id TEXT NOT NULL, position INTEGER NOT NULL, kind TEXT NOT NULL,
                    selector TEXT NOT NULL, evidence TEXT NOT NULL, observed_at INTEGER NOT NULL,
                    PRIMARY KEY (recording_id, position)
                );
            """)

    @staticmethod
    def plan(name: str, workspace: Path, *, reads=(), lists=()) -> dict:
        if not text(name) or not name.strip() or not name.isprintable() or len(name) > 120:
            raise ValueError("Recording name must have 1–120 printable characters.")
        root = workspace.expanduser().resolve(strict=True)
        if not root.is_dir():
            raise ValueError("Recording workspace must be a directory.")
        selectors = {
            "read": sorted({validate_recorded_path(path, directory=False) for path in reads}),
            "list": sorted({validate_recorded_path(path, directory=True) for path in lists}),
        }
        count = sum(map(len, selectors.values()))
        if not 1 <= count <= MAX_ACTIONS:
            raise ValueError(f"Select 1–{MAX_ACTIONS} explicit read or list paths for the recording.")
        return {
            "name": name, "workspace": str(root), "selectors": selectors, "max_actions": MAX_ACTIONS,
        }

    def start(self, name: str, workspace: Path, *, reads=(), lists=()) -> str:
        plan = self.plan(name, workspace, reads=reads, lists=lists)
        identifier = str(uuid4())
        with self.sessions.connect() as connection:
            connection.execute("""
                INSERT INTO workflow_recordings (id, name, workspace, selectors, started_at)
                VALUES (?, ?, ?, ?, ?)
            """, (identifier, name, plan["workspace"], json.dumps(plan["selectors"]), int(time.time())))
        return identifier

    @staticmethod
    def get_recording(connection, identifier):
        row = connection.execute("SELECT * FROM workflow_recordings WHERE id = ?", (identifier,)).fetchone()
        if row is None:
            raise ValueError("Recording not found.")
        return row

    def check_active(self, identifier: str, root: Path) -> None:
        """Validate an explicitly selected recording before launching a native turn."""
        with self.sessions.connect() as connection:
            row = self.get_recording(connection, identifier)
        if row["workspace"] != str(root.absolute()):
            raise ValueError("Recording is bound to a different workspace.")
        if row["stopped_at"] is not None or row["problem"]:
            raise ValueError("Recording is no longer active.")

    def observe(self, identifier: str, root: Path, call: dict, result: dict) -> bool:
        """Accept one real native-tool result; never dispatch a tool or store its raw output."""
        if not isinstance(result, dict) or "error" in result or not isinstance(call, dict):
            return False
        function = call.get("function")
        if not isinstance(function, dict):
            return False
        name = function.get("name")
        raw_arguments = function.get("arguments")
        if not isinstance(name, str) or name not in SUPPORTED:
            return False
        if not isinstance(raw_arguments, str) or len(raw_arguments) > 4096:
            return False
        try:
            arguments = parse_object(raw_arguments)
            allowed = {"path", "start_line", "end_line"} if name == "read" else {"path"}
            if arguments.keys() - allowed:
                return False
            path = validate_recorded_path(arguments.get("path"), directory=name == "list")
            selector = {"path": path}
            if name == "read":
                start, end = arguments.get("start_line", 1), arguments.get("end_line")
                validate_range(start, end)
                selector.update(start_line=start, end_line=end)
        except ValueError:
            return False
        kind = SUPPORTED[name]
        with self.sessions.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self.get_recording(connection, identifier)
            if row["workspace"] != str(root.absolute()):
                raise ValueError("Recording is bound to a different workspace.")
            if row["stopped_at"] is not None or row["problem"]:
                return False
            if path not in json.loads(row["selectors"])[name]:
                return False
            position = connection.execute("""
                SELECT coalesce(max(position), 0) + 1 FROM workflow_recorded_actions WHERE recording_id = ?
            """, (identifier,)).fetchone()[0]
            problem = None
            if position > MAX_ACTIONS:
                problem = "Recording action limit exceeded."
            else:
                try:
                    evidence = observation_evidence(kind, result)
                except ValueError:
                    problem = "A selected action did not produce a complete, replayable observation."
            if problem:
                connection.execute("UPDATE workflow_recordings SET problem = ? WHERE id = ?", (problem, identifier))
                return False
            connection.execute("""
                INSERT INTO workflow_recorded_actions (recording_id, position, kind, selector, evidence, observed_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (identifier, position, kind, json.dumps(selector), json.dumps(evidence), int(time.time())))
        return True

    def stop(self, identifier: str) -> None:
        with self.sessions.connect() as connection:
            row = connection.execute("""
                UPDATE workflow_recordings SET stopped_at = coalesce(stopped_at, ?) WHERE id = ?
            """, (int(time.time()), identifier))
            if not row.rowcount:
                raise ValueError("Recording not found.")

    @staticmethod
    def actions(connection, identifier):
        rows = connection.execute("""
            SELECT position, kind, selector, evidence, observed_at
            FROM workflow_recorded_actions WHERE recording_id = ? ORDER BY position
        """, (identifier,))
        return [{
            **dict(row), "selector": json.loads(row["selector"]), "evidence": json.loads(row["evidence"]),
        } for row in rows]

    def show(self, identifier: str) -> dict:
        with self.sessions.connect() as connection:
            row = self.get_recording(connection, identifier)
            return {
                **dict(row), "selectors": json.loads(row["selectors"]), "actions": self.actions(connection, identifier),
            }

    def export(self, identifier: str) -> dict:
        record = self.show(identifier)
        if record["stopped_at"] is None:
            raise ValueError("Stop the recording before exporting it.")
        if record["problem"]:
            raise ValueError(record["problem"])
        actions = record["actions"]
        if not actions:
            raise ValueError("No replayable workspace actions were recorded.")
        nodes = {}
        for action in actions:
            position = action["position"]
            step = {"type": action["kind"], **action["selector"], "sha256": action["evidence"]["sha256"]}
            if position < len(actions):
                step["next"] = f"action_{position + 1}"
            nodes[f"action_{position}"] = step
        workflow = validate_definition({
            "version": 1, "name": record["name"], "workspace": record["workspace"], "max_steps": len(actions),
            "graph": {"entry": "action_1", "nodes": nodes},
        })
        if workflow["workspace"] != record["workspace"]:
            raise ValueError("The recording workspace now resolves to a different directory.")
        return workflow
