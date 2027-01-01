"""A private local supervisor for detachable terminal sessions."""

import argparse
import base64
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

from .sessions import Sessions, session_id


MAX_REQUEST = 32_768
MAX_RESPONSE = 1_048_576
BOOTSTRAP = (
    "import sys; sys.path.insert(0, sys.argv.pop(1)); "
    "from quark.__main__ import main; raise SystemExit(main())"
)
LAUNCH = (
    "import base64,json,os,sys; "
    "location,argv=json.loads(base64.urlsafe_b64decode(sys.argv[1])); "
    "os.chdir(location); os.execv(argv[0],argv)"
)


class Supervisor:
    def __init__(self, state: Sessions):
        self.state = state
        executable = shutil.which("tmux")
        if executable is None:
            raise ValueError("The supervisor requires tmux.")
        self.tmux = [executable, "-f", "/dev/null", "-S", str(state.directory / "terminals.sock")]
        with state.connect() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS terminals (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, cwd TEXT NOT NULL,
                    status TEXT NOT NULL, exit_code INTEGER, updated TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS terminal_events (
                    sequence INTEGER PRIMARY KEY, terminal_id TEXT NOT NULL,
                    status TEXT NOT NULL, exit_code INTEGER, at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
            """)

    def get(self, identifier: str) -> dict:
        with self.state.connect() as connection:
            row = connection.execute("SELECT * FROM terminals WHERE id = ?", (identifier,)).fetchone()
        if row is None:
            raise ValueError(f"Unknown terminal: {identifier}")
        return dict(row)

    def remembered(self) -> list[dict]:
        with self.state.connect() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT * FROM terminals ORDER BY updated DESC, id"
            )]

    def update(self, identifier: str, status: str, code: int | None = None) -> None:
        with self.state.connect() as connection:
            result = connection.execute("""
                UPDATE terminals SET status = ?, exit_code = ?, updated = CURRENT_TIMESTAMP
                WHERE id = ? AND (status != ? OR exit_code IS NOT ?)
            """, (status, code, identifier, status, code))
            if result.rowcount:
                connection.execute("""
                    INSERT INTO terminal_events (terminal_id, status, exit_code) VALUES (?, ?, ?)
                """, (identifier, status, code))

    def call_tmux(self, *arguments: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                [*self.tmux, *arguments], capture_output=True, text=True, errors="replace",
                stdin=subprocess.DEVNULL, timeout=8, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ValueError("The local tmux operation timed out; check session status before retrying.") from exc

    def refresh(self) -> list[dict]:
        result = self.call_tmux("list-panes", "-a", "-F",
                                "#{session_name}\t#{window_index}.#{pane_index}\t"
                                "#{session_attached}\t#{pane_dead}\t#{pane_dead_status}")
        panes = {}
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                fields = line.split("\t")
                if len(fields) == 5 and fields[1] == "0.0":
                    panes[fields[0]] = fields[2:]
        elif "no server running" not in result.stderr and "No such file or directory" not in result.stderr:
            raise ValueError("Could not verify terminal state through tmux.")

        for row in self.remembered():
            identifier = row["id"]
            if row["status"] in {"cancelled", "failed to start"}:
                continue
            pane = panes.get(identifier)
            if pane is None:
                if row["status"] not in {"done", "failed", "exited", "disconnected"}:
                    self.update(identifier, "disconnected")
                continue
            attached, dead, exit_code = pane
            if dead == "1":
                code = int(exit_code) if exit_code.isdecimal() else None
                self.update(identifier, "done" if code == 0 else "failed" if code is not None else "exited", code)
            else:
                self.update(identifier, "attached" if attached != "0" else "detached")
        return self.remembered()

    def start(self, request: dict) -> dict:
        identifier = session_id(request["id"])
        name, kind, arguments = request["name"], request["kind"], request["arguments"]
        if not isinstance(name, str) or not name.strip() or len(name) > 120:
            raise ValueError("Terminal name must have 1–120 characters.")
        if kind not in {"native", "claude-code", "codex", "ssh", "terminal", "inference"}:
            raise ValueError("Unknown terminal engine.")
        if not isinstance(arguments, list) or not all(
            isinstance(argument, str) and "\0" not in argument for argument in arguments
        ):
            raise ValueError("Terminal arguments must be separate strings.")
        root = Path(request["cwd"]).resolve(strict=True)
        if not root.is_dir():
            raise ValueError("Terminal working directory must be a directory.")
        if kind == "terminal":
            if arguments:
                raise ValueError("Raw terminals start a login shell and accept no agent arguments.")
            shell = os.environ.get("SHELL", "/bin/sh")
            if not Path(shell).is_absolute() or not os.access(shell, os.X_OK):
                raise ValueError("Set SHELL to an executable absolute path before starting the supervisor.")
            child = [shell, "-l"]
        else:
            if arguments and arguments[0] in {"jobs", "mux", "supervisor", "hosts", "browser", "models", "worktree", "benchmark", "usage"}:
                raise ValueError("Pass agent options rather than another workstation command.")
            if any(value == "--engine" or value.startswith("--engine=") for value in arguments):
                raise ValueError("Select the engine using the supervisor's --kind option.")
            code_root = str(Path(__file__).resolve().parent.parent)
            if kind == "inference":
                if not arguments or arguments[0] != "serve":
                    raise ValueError("Provide 'serve RUNTIME' for a managed inference service.")
                engine_options = ["models", *arguments]
            else:
                engine_options = ["--engine", kind, *arguments]
            child = [sys.executable, "-c", BOOTSTRAP, code_root, *engine_options]
            if kind == "native" and not arguments:
                raise ValueError("Provide native chat or task options after --.")

        with self.state.connect() as connection:
            result = connection.execute("""
                INSERT OR IGNORE INTO terminals (id, name, kind, cwd, status)
                VALUES (?, ?, ?, ?, 'starting')
            """, (identifier, name, kind, str(root)))
            created = bool(result.rowcount)
            if created:
                connection.execute("""
                    INSERT INTO terminal_events (terminal_id, status) VALUES (?, 'starting')
                """, (identifier,))
        if not created:
            return self.get(identifier)

        pane = f"{identifier}:0.0"
        encoded = base64.urlsafe_b64encode(json.dumps([str(root), child]).encode()).decode("ascii")
        result = self.call_tmux(
            "new-session", "-d", "-s", identifier, "--", "/bin/sleep", "30", ";",
            "set-option", "-w", "-t", f"{identifier}:0", "remain-on-exit", "on", ";",
            "respawn-pane", "-k", "-t", pane, "--", sys.executable, "-c", LAUNCH, encoded,
        )
        if result.returncode:
            self.call_tmux("kill-session", "-t", f"={identifier}")
            self.update(identifier, "failed to start")
            raise ValueError(f"tmux could not start terminal {identifier}: {result.stderr.strip()}")
        self.refresh()
        return self.get(identifier)

    def respond(self, request: dict) -> dict:
        operation = request["operation"]
        if operation == "ping":
            return {"status": "reachable"}
        if operation == "list":
            return {"terminals": self.refresh()}
        if operation == "start":
            return self.start(request)
        if operation not in {"status", "events", "attach", "capture", "cancel"}:
            raise ValueError("Unknown supervisor operation.")
        identifier = session_id(request["id"])
        self.refresh()
        row = self.get(identifier)
        if operation == "status":
            return row
        if operation == "events":
            with self.state.connect() as connection:
                return {"events": [dict(event) for event in connection.execute("""
                    SELECT * FROM (
                        SELECT sequence, status, exit_code, at FROM terminal_events
                        WHERE terminal_id = ? ORDER BY sequence DESC LIMIT 200
                    ) ORDER BY sequence
                """, (identifier,))]}
        if operation == "attach":
            if row["status"] not in {"attached", "detached", "done", "failed", "exited"}:
                raise ValueError(f"Terminal is {row['status']}.")
            return {"argv": [*self.tmux, "attach-session", "-t", f"={identifier}"]}
        if operation == "capture":
            result = self.call_tmux("capture-pane", "-p", "-S", "-100", "-t", f"{identifier}:0.0")
            if result.returncode != 0:
                raise ValueError("The terminal buffer is no longer available.")
            return {"output": result.stdout[-24_000:]}
        if not request.get("confirm"):
            raise ValueError("Cancelling a terminal requires --confirm.")
        if row["status"] not in {"attached", "detached"}:
            raise ValueError(f"Cannot cancel a terminal that is {row['status']}.")
        result = self.call_tmux("kill-session", "-t", f"={identifier}")
        if result.returncode != 0:
            raise ValueError("tmux did not confirm cancellation; check the terminal status.")
        self.update(identifier, "cancelled")
        return self.get(identifier)

    def serve(self) -> None:
        address = self.state.directory / "supervisor.sock"
        with self.state.claim("terminal-worker", "The supervisor is already running."), socket.socket(
            socket.AF_UNIX
        ) as server:
            if address.is_socket():
                address.unlink()
            server.bind(str(address))
            try:
                address.chmod(0o600)
                server.listen(8)
                print(f"Quark supervisor listening at {address}", flush=True)
                while True:
                    peer, _ = server.accept()
                    with peer:
                        peer.settimeout(5)
                        try:
                            with peer.makefile("rb") as stream:
                                raw = stream.readline(MAX_REQUEST + 1)
                            if len(raw) > MAX_REQUEST:
                                raise ValueError("Supervisor request is too large.")
                            request = json.loads(raw)
                            if not isinstance(request, dict):
                                raise ValueError("Expected a supervisor request object.")
                            reply = self.respond(request)
                        except (ValueError, TypeError, KeyError, OSError, sqlite3.Error, RecursionError) as exc:
                            reply = {"error": str(exc)}
                        try:
                            peer.sendall(json.dumps(reply).encode() + b"\n")
                        except OSError:
                            continue
            finally:
                address.unlink(missing_ok=True)


def send(state: Path, request: dict, *, timeout: float = 35) -> dict:
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(timeout)
        try:
            client.connect(str(state / "supervisor.sock"))
        except (FileNotFoundError, ConnectionRefusedError) as exc:
            raise ValueError("No local supervisor is reachable. Start it with quark supervisor serve.") from exc
        client.sendall(json.dumps(request).encode() + b"\n")
        with client.makefile("rb") as stream:
            response = stream.readline(MAX_RESPONSE + 1)
    if len(response) > MAX_RESPONSE:
        raise ValueError("Supervisor response is too large.")
    reply = json.loads(response)
    if "error" in reply:
        raise ValueError(reply["error"])
    return reply


def supervisor_cli(argv: list[str], default_state: Path) -> int:
    parser = argparse.ArgumentParser(prog="quark supervisor", description="Manage persistent local terminals.")
    parser.add_argument("--state-dir", type=Path, default=default_state)
    subcommands = parser.add_subparsers(dest="operation", required=True)
    subcommands.add_parser("serve")
    subcommands.add_parser("ping")
    subcommands.add_parser("list")
    for operation in ("status", "events", "attach", "capture", "cancel"):
        command = subcommands.add_parser(operation)
        command.add_argument("id")
        if operation == "cancel":
            command.add_argument("--confirm", action="store_true")
        if operation == "events":
            command.add_argument("--follow", action="store_true", help="Stream new state changes until interrupted.")
    start = subcommands.add_parser("start")
    start.add_argument("--kind", choices=("native", "claude-code", "codex", "ssh", "terminal", "inference"), default="native")
    start.add_argument("--cwd", type=Path, default=Path.cwd())
    start.add_argument("name")
    start.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.operation == "serve":
        Supervisor(Sessions(args.state_dir)).serve()
        return 0
    request = {"operation": args.operation}
    if args.operation == "start":
        request.update({
            "id": str(uuid4()), "name": args.name, "kind": args.kind,
            "cwd": str(args.cwd.resolve()), "arguments": args.arguments[1:]
            if args.arguments[:1] == ["--"] else args.arguments,
        })
        print(f"Terminal ID: {request['id']}", file=sys.stderr, flush=True)
    elif hasattr(args, "id"):
        request["id"] = session_id(args.id)
        request["confirm"] = getattr(args, "confirm", False)
    if args.operation == "events" and args.follow:
        last_sequence = 0
        while True:
            for event in send(args.state_dir, request)["events"]:
                if event["sequence"] > last_sequence:
                    print(json.dumps(event), flush=True)
                    last_sequence = event["sequence"]
            time.sleep(1)
    reply = send(args.state_dir, request)
    if args.operation == "attach":
        return subprocess.call(reply["argv"])
    print(json.dumps(reply, indent=2))
    return 0
