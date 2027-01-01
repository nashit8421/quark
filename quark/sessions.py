import fcntl
import hashlib
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import UUID, uuid4


def session_id(value: str) -> str:
    return str(UUID(value))


class Sessions:
    def __init__(self, directory: Path):
        self.directory = directory
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
            raise ValueError("Quark state directory must be owned by you and private (mode 0700).")
        with self.connect() as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    workspace TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    model TEXT NOT NULL,
                    messages TEXT NOT NULL,
                    updated TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS native_preferences (
                    id TEXT PRIMARY KEY, settings TEXT NOT NULL
                )
            """)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.directory / "sessions.sqlite3")) as connection, connection:
            connection.row_factory = sqlite3.Row
            yield connection

    def create(self, workspace: Path, endpoint: str, model: str, preferences: dict | None = None) -> str:
        identifier = str(uuid4())
        with self.connect() as connection:
            connection.execute(
                "INSERT INTO sessions (id, workspace, endpoint, model, messages) VALUES (?, ?, ?, ?, '[]')",
                (identifier, str(workspace), endpoint, model),
            )
            if preferences:
                connection.execute("INSERT INTO native_preferences VALUES (?, ?)", (identifier, json.dumps(preferences)))
        return identifier

    def get(self, identifier: str) -> sqlite3.Row:
        with self.connect() as connection:
            session = connection.execute("SELECT * FROM sessions WHERE id = ?", (identifier,)).fetchone()
        if session is None:
            raise ValueError(f"No native session with ID {identifier}.")
        return session

    def list_sessions(self) -> list[sqlite3.Row]:
        with self.connect() as connection:
            return connection.execute(
                "SELECT id, workspace, endpoint, model, updated FROM sessions ORDER BY updated DESC, id"
            ).fetchall()

    def preferences(self, identifier: str) -> dict:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT settings FROM native_preferences WHERE id = ?", (identifier,),
            ).fetchone()
        return json.loads(row["settings"]) if row is not None else {}

    def save(self, identifier: str, messages: list[dict], model: str, preferences: dict | None = None) -> None:
        with self.connect() as connection:
            connection.execute(
                "UPDATE sessions SET messages = ?, model = ?, updated = CURRENT_TIMESTAMP WHERE id = ?",
                (json.dumps(messages), model, identifier),
            )
            if preferences is not None:
                connection.execute("""
                    INSERT INTO native_preferences (id, settings) VALUES (?, ?)
                    ON CONFLICT(id) DO UPDATE SET settings = excluded.settings
                """, (identifier, json.dumps(preferences)))

    @contextmanager
    def claim(self, identifier: str, conflict: str = "This session is attached to another terminal."):
        lock = self.directory / f"{identifier}.lock"
        with lock.open("a") as file:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError(conflict) from exc
            yield

    def claim_workspace(self, workspace: Path):
        fingerprint = hashlib.sha256(os.fsencode(workspace)).hexdigest()
        return self.claim(f"workspace-{fingerprint}", "Another Quark turn is editing this workspace.")
