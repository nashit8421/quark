"""Opt-in signed localhost job triggers with durable event deduplication."""

import argparse
import hashlib
import hmac
import json
import os
import re
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from uuid import uuid4

from .sessions import Sessions, session_id
from .workflow_capabilities import workflow_capabilities
from .workflows import parse_object, resolve_inputs


NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}\Z")
ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
MAX_BODY = 16_384
MAX_CLOCK_SKEW = 300


class HookFailure(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Hooks:
    def __init__(self, sessions: Sessions):
        from .jobs import Jobs

        self.sessions = sessions
        Jobs(sessions)
        with sessions.connect() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS job_webhooks (
                    name TEXT PRIMARY KEY, job_id TEXT NOT NULL, secret_env TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS webhook_receipts (
                    webhook TEXT NOT NULL, event_id TEXT NOT NULL, run_id TEXT NOT NULL, received_at INTEGER NOT NULL,
                    PRIMARY KEY (webhook, event_id)
                );
            """)

    @staticmethod
    def secret(name: str) -> bytes:
        value = os.environ.get(name, "").encode()
        if not 32 <= len(value) <= 1024:
            raise HookFailure(503, "The webhook signing secret is missing or outside the allowed size.")
        return value

    def add(self, name: str, identifier: str, secret_env: str, approve: bool) -> dict:
        if not NAME.fullmatch(name) or not ENV.fullmatch(secret_env):
            raise ValueError("Choose a valid webhook name and signing-secret environment variable.")
        with self.sessions.connect() as connection:
            if approve:
                connection.execute("BEGIN IMMEDIATE")
            job = connection.execute("SELECT workflow FROM jobs WHERE id = ? AND archived = 0", (identifier,)).fetchone()
            if job is None:
                raise ValueError("Job not found or archived.")
            capabilities = workflow_capabilities(json.loads(job["workflow"]))
            if capabilities["maximum_model_calls"] or capabilities["maximum_kweo_runs"]:
                raise ValueError("Webhook schedules cannot invoke model or Kweo steps.")
            if approve:
                self.secret(secret_env)
                result = connection.execute(
                    "INSERT OR IGNORE INTO job_webhooks (name, job_id, secret_env) VALUES (?, ?, ?)",
                    (name, identifier, secret_env),
                )
                if not result.rowcount:
                    raise ValueError("That webhook name already exists; choose another name.")
        return {"name": name, "job": identifier, "signature_env": secret_env,
                "path": f"/hooks/{name}", "enabled": approve, "maximum_clock_skew_seconds": MAX_CLOCK_SKEW}

    def list(self) -> list[dict]:
        with self.sessions.connect() as connection:
            return [dict(row) for row in connection.execute("SELECT * FROM job_webhooks ORDER BY name")]

    def disable(self, name: str) -> None:
        with self.sessions.connect() as connection:
            result = connection.execute("UPDATE job_webhooks SET enabled = 0 WHERE name = ?", (name,))
            if not result.rowcount:
                raise ValueError("Webhook not found.")

    def accept(self, name: str, body: bytes, timestamp: str, signature: str) -> str:
        if not NAME.fullmatch(name) or len(body) > MAX_BODY:
            raise HookFailure(400, "Invalid webhook request.")
        now = int(time.time())
        if not re.fullmatch(r"[0-9]{1,12}", timestamp) or abs(now - int(timestamp)) > MAX_CLOCK_SKEW:
            raise HookFailure(401, "The webhook timestamp is missing, invalid, or stale.")
        if not re.fullmatch(r"[a-f0-9]{64}", signature):
            raise HookFailure(401, "The webhook signature is missing or invalid.")
        with self.sessions.connect() as connection:
            hook = connection.execute("""
                SELECT h.secret_env, j.id
                FROM job_webhooks h JOIN jobs j ON j.id = h.job_id
                WHERE h.name = ? AND h.enabled = 1 AND j.archived = 0
            """, (name,)).fetchone()
        if hook is None:
            raise HookFailure(404, "Webhook not found.")
        signed = f"{name}.{timestamp}.".encode() + body
        expected = hmac.new(self.secret(hook["secret_env"]), signed, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise HookFailure(401, "The webhook signature is invalid.")
        try:
            payload = parse_object(body)
            if not {"event_id"} <= payload.keys() <= {"event_id", "inputs"}:
                raise ValueError
            event = session_id(payload["event_id"])
            supplied = payload.get("inputs", {})
            if not isinstance(supplied, dict):
                raise ValueError
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise HookFailure(400, "Webhook body needs a UUID event_id and an optional inputs object.") from exc
        run_id = str(uuid4())
        with self.sessions.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute("""
                SELECT j.* FROM job_webhooks h JOIN jobs j ON j.id = h.job_id
                WHERE h.name = ? AND h.enabled = 1 AND h.secret_env = ? AND j.archived = 0
            """, (name, hook["secret_env"])).fetchone()
            if job is None:
                raise HookFailure(404, "Webhook not found.")
            definition = json.loads(job["workflow"])
            capabilities = workflow_capabilities(definition)
            if capabilities["maximum_model_calls"] or capabilities["maximum_kweo_runs"]:
                raise HookFailure(409, "The current revision is not eligible for webhook triggering.")
            try:
                inputs = resolve_inputs(definition, {**json.loads(job["inputs"]), **supplied})
            except ValueError as exc:
                raise HookFailure(400, str(exc)) from exc
            result = connection.execute(
                "INSERT OR IGNORE INTO webhook_receipts VALUES (?, ?, ?, ?)", (name, event, run_id, now),
            )
            if not result.rowcount:
                raise HookFailure(409, "This webhook event was already accepted.")
            connection.execute("""
                INSERT INTO job_runs (id, job_id, scheduled_at, status, revision, inputs, origin)
                VALUES (?, ?, ?, 'queued', ?, ?, 'webhook')
            """, (run_id, job["id"], now, job["revision"], json.dumps(inputs)))
        return run_id

    def serve(self, port: int) -> None:
        hooks = self

        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                self.request.settimeout(5)
                super().setup()

            def log_message(self, format, *args):
                pass

            def do_POST(self):
                try:
                    if not self.path.startswith("/hooks/"):
                        raise HookFailure(404, "Route not found.")
                    size = self.headers.get("Content-Length", "")
                    if not re.fullmatch(r"[0-9]{1,6}", size) or not 1 <= int(size) <= MAX_BODY:
                        raise HookFailure(413, "Webhook request exceeds the size limit or lacks a content length.")
                    body = self.rfile.read(int(size))
                    if len(body) != int(size):
                        raise HookFailure(400, "Incomplete webhook body.")
                    run_id = hooks.accept(
                        self.path.removeprefix("/hooks/"), body,
                        self.headers.get("X-Quark-Timestamp", ""), self.headers.get("X-Quark-Signature", ""),
                    )
                    status, reply = 202, {"run_id": run_id}
                except HookFailure as exc:
                    status, reply = exc.status, {"error": str(exc)}
                except OSError:
                    return
                data = json.dumps(reply).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        with HTTPServer(("127.0.0.1", port), Handler) as server:
            print(f"Quark webhooks listening on http://127.0.0.1:{server.server_port}/hooks/", flush=True)
            server.serve_forever()


def webhooks_cli(argv: list[str], default_state: Path) -> int:
    parser = argparse.ArgumentParser(prog="quark webhook", description="Manage signed localhost workflow triggers.")
    parser.add_argument("--state-dir", type=Path, default=default_state)
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add")
    add.add_argument("name")
    add.add_argument("job")
    add.add_argument("--secret-env", required=True)
    add.add_argument("--approve", action="store_true")
    disable = commands.add_parser("disable")
    disable.add_argument("name")
    commands.add_parser("list")
    worker = commands.add_parser("serve")
    worker.add_argument("--port", type=int, default=7424)
    args = parser.parse_args(argv)
    hooks = Hooks(Sessions(args.state_dir))
    if args.command == "add":
        print(json.dumps(hooks.add(args.name, session_id(args.job), args.secret_env, args.approve), indent=2))
    elif args.command == "disable":
        hooks.disable(args.name)
    elif args.command == "list":
        print(json.dumps(hooks.list(), indent=2))
    else:
        if not 1 <= args.port <= 65535:
            raise ValueError("Choose a webhook port from 1 to 65535.")
        hooks.serve(args.port)
    return 0
