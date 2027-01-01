"""OpenSSH destinations and durable references to remote tmux sessions."""

import argparse
import glob
import json
import os
import re
import selectors
import shlex
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

from .remote_worker import TMUX_SOCKET, WORKER_ERRORS, WorkerSpec, decode_reply, valid_path
from .sessions import Sessions, session_id
from .terminal import ssh_arguments, ssh_destination


DEFAULT_SOCKET = TMUX_SOCKET
STATUS_PREFIX = "quark-session-v1 "
OBSERVED_STATES = {"attached", "detached", "missing"}
ERROR_MESSAGES = {
    "ssh_unavailable": "Could not launch the OpenSSH client.",
    "timeout": "SSH did not complete before Quark's deadline.",
    "host_key": "OpenSSH did not verify the host key. Review OpenSSH's interactive diagnostic.",
    "authentication": "OpenSSH authentication did not succeed. Review credentials or prompts in interactive SSH.",
    "transport": "OpenSSH reported a network or connection failure.",
    "ssh_error": "OpenSSH or a configured proxy failed. Use interactive SSH for diagnostics.",
    "tmux_unavailable": "tmux is unavailable on the remote PATH.",
    "remote_path": "Could not enter the remote working directory.",
    "remote_error": "The remote command failed without confirming the tmux session state.",
    "unexpected_output": "The remote tmux listing could not be verified.",
    "interactive_error": "Interactive SSH or tmux exited unsuccessfully. See the terminal output.",
    **WORKER_ERRORS,
}


def discover_aliases(config: Path, ssh_home: Path) -> tuple[list[str], list[str]]:
    """Enumerate literal Host candidates; OpenSSH decides which directives apply."""
    aliases = {}
    visited = set()
    warnings = []

    def read(path: Path, ancestors: tuple[Path, ...]) -> None:
        try:
            resolved = path.resolve()
            if resolved in ancestors or len(ancestors) >= 16:
                warnings.append(f"Skipping recursive or deeply nested Include: {path}")
                return
            if resolved in visited:
                return
            visited.add(resolved)
            if not path.is_file():
                warnings.append(f"SSH config is missing or not a regular file: {path}")
                return
            lines = path.read_text().splitlines()
        except (OSError, UnicodeError, RuntimeError):
            warnings.append(f"Could not read SSH config: {path}")
            return

        for number, line in enumerate(lines, 1):
            directive = re.match(r"^\s*(host|include)(?=\s|=|$)\s*=?\s*", line, re.IGNORECASE)
            if not directive:
                continue
            try:
                arguments = shlex.split(line[directive.end():], comments=True)
            except ValueError:
                warnings.append(f"Could not parse SSH directive: {path}:{number}")
                continue
            if directive[1].lower() == "host":
                exclusions = [
                    re.escape(item[1:].lower()).replace(r"\*", ".*").replace(r"\?", ".")
                    for item in arguments if item.startswith("!")
                ]
                for alias in arguments:
                    if (
                        re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", alias)
                        and not any(re.fullmatch(pattern, alias.lower()) for pattern in exclusions)
                    ):
                        aliases.setdefault(alias.lower(), alias)
                continue
            for pattern in arguments:
                try:
                    # Host-dependent expansion belongs to OpenSSH; there is no host at import time.
                    def expand_token(match: re.Match) -> str:
                        if match[0] == "%%":
                            return "%"
                        if match[0] == "%d":
                            return str(ssh_home.parent)
                        if match[0].startswith("${"):
                            return os.environ[match[0][2:-1]]
                        raise ValueError

                    expanded = re.sub(r"%.?|\$\{[^}]+\}", expand_token, pattern)
                    if expanded.startswith("~/"):
                        expanded = str(ssh_home.parent / expanded[2:])
                    include = Path(expanded).expanduser()
                    if not include.is_absolute():
                        include = ssh_home / include
                    for filename in sorted(glob.glob(str(include))):
                        read(Path(filename), (*ancestors, resolved))
                except (KeyError, OSError, RuntimeError, ValueError):
                    warnings.append(f"Could not expand SSH Include: {path}:{number}")

    read(config, ())
    return [aliases[key] for key in sorted(aliases)], warnings


def require_path(path: str | None) -> str | None:
    if path is not None and (not path.startswith("/") or not path.isprintable()):
        raise ValueError("The remote path must be an absolute POSIX path without control characters.")
    return path


def require_label(value: str) -> str:
    if not value.strip() or len(value) > 120 or not value.isprintable():
        raise ValueError("Expected a printable name of 1–120 characters.")
    return value


class Hosts:
    def __init__(self, directory: Path):
        self.sessions = Sessions(directory)
        with self.sessions.connect() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS ssh_aliases (
                    alias TEXT NOT NULL COLLATE NOCASE, config TEXT NOT NULL,
                    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (alias, config)
                );
                CREATE TABLE IF NOT EXISTS ssh_profiles (
                    name TEXT PRIMARY KEY, host TEXT NOT NULL, config TEXT NOT NULL,
                    path TEXT, host_group TEXT, favorite INTEGER NOT NULL, engine TEXT, project TEXT
                );
                CREATE TABLE IF NOT EXISTS ssh_sessions (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, host TEXT NOT NULL, config TEXT NOT NULL,
                    path TEXT, profile TEXT, engine TEXT, project TEXT, backend TEXT NOT NULL,
                    backend_id TEXT NOT NULL UNIQUE, archived INTEGER NOT NULL DEFAULT 0,
                    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, checked TEXT, last_seen TEXT,
                    state TEXT NOT NULL DEFAULT 'unknown', error TEXT, last_seen_state TEXT,
                    observed_ns INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS ssh_native_workers (
                    id TEXT PRIMARY KEY REFERENCES ssh_sessions(id), executable TEXT NOT NULL,
                    spec TEXT NOT NULL, observation TEXT, checked TEXT, error TEXT,
                    observed_ns INTEGER NOT NULL DEFAULT 0
                );
            """)

    def import_aliases(self, config: str) -> dict:
        ssh_home = Path.home() / ".ssh"
        path = Path(config) if config else ssh_home / "config"
        aliases, warnings = discover_aliases(path, ssh_home)
        with self.sessions.connect() as connection:
            # A partial read must not erase the last successful import.
            if not warnings:
                connection.execute("DELETE FROM ssh_aliases WHERE config = ?", (config,))
            connection.executemany("""
                INSERT INTO ssh_aliases (alias, config) VALUES (?, ?)
                ON CONFLICT (alias, config) DO UPDATE SET
                    alias = excluded.alias, imported_at = CURRENT_TIMESTAMP
            """, ((alias, config) for alias in aliases))
        return {"aliases": aliases, "warnings": warnings}

    def list_aliases(self) -> list[dict]:
        with self.sessions.connect() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT * FROM ssh_aliases ORDER BY alias, config"
            )]

    def save_profile(self, args: argparse.Namespace, config: str) -> dict:
        require_label(args.name)
        ssh_destination(args.host)
        require_path(args.path)
        with self.sessions.connect() as connection:
            connection.execute("""
                INSERT INTO ssh_profiles VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (name) DO UPDATE SET host = excluded.host, config = excluded.config,
                    path = excluded.path, host_group = excluded.host_group, favorite = excluded.favorite,
                    engine = excluded.engine, project = excluded.project
            """, (args.name, args.host, config, args.path, args.group, args.favorite, args.engine, args.project))
        return self.get_profile(args.name)

    def get_profile(self, name: str) -> dict:
        with self.sessions.connect() as connection:
            row = connection.execute("SELECT * FROM ssh_profiles WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise ValueError(f"No SSH profile named {name}.")
        return dict(row) | {"favorite": bool(row["favorite"])}

    def list_profiles(self) -> list[dict]:
        with self.sessions.connect() as connection:
            return [dict(row) | {"favorite": bool(row["favorite"])} for row in connection.execute(
                "SELECT * FROM ssh_profiles ORDER BY favorite DESC, host_group, name"
            )]

    def create(
        self, target: dict, name: str | None, *, worker: tuple[str, WorkerSpec] | None = None,
    ) -> str:
        identifier = str(uuid4())
        name = require_label(name) if name is not None else target["profile"] or target["host"]
        with self.sessions.connect() as connection:
            connection.execute("""
                INSERT INTO ssh_sessions (id, name, host, config, path, profile, engine, project, backend, backend_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'tmux', ?)
            """, (
                identifier, name, target["host"], target["config"], target["path"],
                target["profile"], target["engine"], target["project"], f"quark-{identifier}",
            ))
            if worker:
                executable, spec = worker
                connection.execute(
                    "INSERT INTO ssh_native_workers (id, executable, spec) VALUES (?, ?, ?)",
                    (identifier, executable, json.dumps(vars(spec))),
                )
        return identifier

    SESSION_QUERY = """
        SELECT s.*, w.executable, w.spec, w.observation AS worker_observation,
            w.checked AS worker_checked, w.error AS worker_error
        FROM ssh_sessions s LEFT JOIN ssh_native_workers w ON s.id = w.id
    """

    def get(self, identifier: str) -> dict:
        with self.sessions.connect() as connection:
            row = connection.execute(self.SESSION_QUERY + " WHERE s.id = ?", (identifier,)).fetchone()
        if row is None:
            raise ValueError(f"No SSH session with ID {identifier}.")
        return self.session_record(row)

    @staticmethod
    def session_record(row) -> dict:
        result = dict(row)
        del result["observed_ns"]
        executable, spec = result.pop("executable"), result.pop("spec")
        observation, checked, error = (
            result.pop("worker_observation"), result.pop("worker_checked"), result.pop("worker_error"),
        )
        if executable is not None:
            last = json.loads(observation) if observation else None
            result["worker"] = {
                "executable": executable, "request": json.loads(spec), "checked": checked,
                "observation": last if error is None else None, "last_observed": last,
                "error": error_detail(error) if error else None,
            }
        result["archived"] = bool(result["archived"])
        if result["error"]:
            result["error"] = error_detail(result["error"])
        return result

    def list_sessions(self, *, archived: bool = False, search: str = "") -> list[dict]:
        with self.sessions.connect() as connection:
            return [self.session_record(row) for row in connection.execute(self.SESSION_QUERY + """
                WHERE (s.archived = 0 OR ?) AND instr(
                    lower(name || ' ' || host || ' ' || ifnull(path, '') || ' ' || ifnull(project, '')), lower(?)
                ) > 0
                ORDER BY s.created DESC, s.id
            """, (archived, search))]

    def observe_worker(self, identifier: str, started: int, observation: dict | None, error: str | None) -> None:
        with self.sessions.connect() as connection:
            connection.execute("""
                UPDATE ssh_native_workers SET observed_ns = ?, checked = CURRENT_TIMESTAMP, error = ?,
                    observation = coalesce(?, observation)
                WHERE id = ? AND observed_ns <= ?
            """, (started, error, json.dumps(observation) if observation is not None else None, identifier, started))

    def observe(self, identifier: str, started: int, state: str, error: str | None) -> None:
        seen = state in {"attached", "detached"}
        with self.sessions.connect() as connection:
            connection.execute("""
                UPDATE ssh_sessions SET observed_ns = ?, state = ?, error = ?, checked = CURRENT_TIMESTAMP,
                    last_seen = CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE last_seen END,
                    last_seen_state = CASE WHEN ? THEN ? ELSE last_seen_state END
                WHERE id = ? AND observed_ns <= ?
            """, (started, state, error, seen, seen, state, identifier, started))

    def rename(self, identifier: str, name: str) -> None:
        with self.sessions.connect() as connection:
            connection.execute("UPDATE ssh_sessions SET name = ? WHERE id = ?", (require_label(name), identifier))

    def archive(self, identifier: str) -> None:
        with self.sessions.connect() as connection:
            connection.execute("UPDATE ssh_sessions SET archived = 1 WHERE id = ?", (identifier,))


def error_detail(code: str) -> dict:
    return {"code": code, "message": ERROR_MESSAGES[code]}


def ssh_error(result: subprocess.CompletedProcess) -> tuple[str, str]:
    error = result.stderr.lower()
    if result.returncode == 255:
        if any(text in error for text in ("host key verification failed", "remote host identification has changed",
                                          "no matching host key type found")):
            return "unknown", "host_key"
        if any(text in error for text in ("permission denied", "authentication failed", "too many authentication")):
            return "unknown", "authentication"
        if any(text in error for text in (
            "connection refused", "connection reset", "connection timed out", "operation timed out",
            "connection closed", "no route to host", "network is unreachable", "could not resolve hostname",
            "broken pipe",
        )):
            return "disconnected", "transport"
        return "unknown", "ssh_error"
    return "unknown", {69: "tmux_unavailable", 72: "remote_path"}.get(result.returncode, "remote_error")


def bounded_ssh(command: list[str], environment: dict, batch: bool) -> subprocess.CompletedProcess:
    """Read worker protocol over SSH without allowing a command to flood the client."""
    timeout = 30 if batch else 90
    deadline = time.monotonic() + timeout
    with subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=environment, start_new_session=batch,
    ) as process, selectors.DefaultSelector() as channels:
        output = {process.stdout: bytearray(), process.stderr: bytearray()}
        for pipe in output:
            channels.register(pipe, selectors.EVENT_READ)
        try:
            while channels.get_map():
                events = channels.select(max(0, deadline - time.monotonic()))
                if time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(command, timeout)
                for key, _ in events:
                    pipe = key.fileobj
                    data = os.read(pipe.fileno(), 8192)
                    if not data:
                        channels.unregister(pipe)
                        continue
                    output[pipe].extend(data)
                    if len(output[pipe]) > 64 * 1024:
                        raise ValueError("Worker SSH output exceeded the protocol limit")
            code = process.wait(timeout=max(0, deadline - time.monotonic()))
        except BaseException:
            process.kill()
            raise
    return subprocess.CompletedProcess(command, code, *(
        output[pipe].decode("utf-8", errors="replace") for pipe in (process.stdout, process.stderr)
    ))


def remote_command(
    target: dict, script: str, *, batch: bool, bounded: bool = False,
) -> tuple[subprocess.CompletedProcess | None, str | None]:
    command = [*ssh_arguments(target["config"], batch=batch), "-T", target["host"],
               shlex.join(["/bin/sh", "-c", script])]
    environment = os.environ | {"LC_ALL": "C"}
    if batch:
        # ProxyJump starts its own SSH process with its own configuration. Prevent
        # prompts through the controlling terminal or a graphical askpass helper.
        environment["SSH_ASKPASS_REQUIRE"] = "never"
        for name in ("SSH_ASKPASS", "DISPLAY", "WAYLAND_DISPLAY"):
            environment.pop(name, None)
    try:
        if bounded:
            return bounded_ssh(command, environment, batch), None
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
            timeout=30 if batch else None, env=environment, start_new_session=batch,
        )
        return result, None
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except OSError:
        return None, "ssh_unavailable"
    except ValueError:
        return None, "worker_protocol"


def tmux_command(*arguments: str) -> str:
    return shlex.join(["tmux", "-L", DEFAULT_SOCKET, *arguments])


TMUX_CHECK = "export LC_ALL=C; command -v tmux >/dev/null 2>&1 || exit 69; "
TMUX_FORMAT = STATUS_PREFIX + "#{session_name} #{session_attached}"
TMUX_LIST = tmux_command("list-sessions", "-F", TMUX_FORMAT)


def remote_directory(path: str | None) -> str:
    return f"cd {shlex.quote(path)} || exit 72; " if path is not None else ""


def parse_listing(output: str) -> dict[str, str] | None:
    listing = {}
    for line in output.splitlines():
        match = re.fullmatch(rf"{STATUS_PREFIX}(.*) ([0-9]+)", line)
        if match is None:
            return None
        listing[match[1]] = "detached" if not match[2].strip("0") else "attached"
    return listing or None


def start_session(hosts: Hosts, session: dict) -> int:
    identifier, backend = session["id"], session["backend_id"]
    has_session = tmux_command("has-session", "-t", f"={backend}")
    start = tmux_command("new-session", "-d", "-s", backend, "-P", "-F", TMUX_FORMAT)
    script = (
        f"{TMUX_CHECK}if {has_session} >/dev/null 2>&1; then exec {TMUX_LIST}; fi; "
        f"{remote_directory(session['path'])}exec {start}"
    )
    started = time.time_ns()
    result, failure = remote_command(session, script, batch=False)
    if failure:
        state, error = "unknown", failure
    elif result.returncode != 0:
        state, error = ssh_error(result)
    else:
        listing = parse_listing(result.stdout)
        if listing is None or backend not in listing:
            state, error = "unknown", "unexpected_output"
        else:
            state, error = listing[backend], None
    hosts.observe(identifier, started, state, error)
    return int(error is not None)


def observe_native_worker(hosts: Hosts, session: dict, *, start: bool = False) -> int:
    worker = session.get("worker")
    if not worker:
        raise ValueError("This SSH session is not a native worker.")
    identifier = session["id"]
    arguments = [
        worker["executable"], "-I", "-m", "quark.remote_worker", "start" if start else "status", identifier,
    ]
    if start:
        arguments.extend(["--request", json.dumps(worker["request"], ensure_ascii=False)])
    started = time.time_ns()
    result, error = remote_command(session, "exec " + shlex.join(arguments), batch=not start, bounded=True)
    observation, state = None, "unknown"
    if error is None:
        if result.returncode in (126, 127):
            error = "worker_executable"
        elif result.returncode != 0:
            state, error = ssh_error(result)
            if result.returncode != 255:
                error = "worker_protocol"
        else:
            try:
                observation = decode_reply(result.stdout, identifier)
            except (ValueError, KeyError, TypeError, RecursionError):
                error = "worker_protocol"
    hosts.observe_worker(identifier, started, None if observation is None else observation["worker"] | {
        "operation_error": error_detail(observation["error"]) if observation["error"] else None,
    }, error)
    if observation is None:
        hosts.observe(identifier, started, state, error)
        return 1
    attachment, status = observation["attachment"], observation["worker"]
    hosts.observe(identifier, started, attachment["state"], attachment["error"])
    if observation["error"]:
        return 1
    return int(start and (status["state"] == "failed" or status["exit_code"] not in (None, 0)))


def probe(target: dict) -> tuple[dict[str, str] | None, str, str | None]:
    result, failure = remote_command(target, TMUX_CHECK + "exec " + TMUX_LIST, batch=True)
    if failure:
        # A deadline alone cannot tell us whether the network, proxy, or remote command stalled.
        return None, "unknown", failure
    if result.returncode == 1 and re.fullmatch(
        r"(?:no server running on .+|error connecting to .+ \(No such file or directory\))",
        result.stderr.strip(),
    ):
        return {}, "missing", None
    if result.returncode != 0:
        state, error = ssh_error(result)
        return None, state, error
    listing = parse_listing(result.stdout)
    if listing is None:
        return None, "unknown", "unexpected_output"
    return listing, "missing", None


def refresh_sessions(hosts: Hosts, sessions: list[dict]) -> list[dict]:
    observations = {}
    for session in sessions:
        target = session["host"], session["config"]
        if target not in observations:
            started = time.time_ns()
            observations[target] = started, probe(session)
        started, (listing, state, error) = observations[target]
        if listing is not None:
            state = listing.get(session["backend_id"], "missing")
        hosts.observe(session["id"], started, state, error)
    return [hosts.get(session["id"]) for session in sessions]


def interactive_ssh(target: dict, script: str | None = None) -> int:
    arguments = [*ssh_arguments(target["config"]), "-tt", target["host"]]
    if script:
        arguments.append(shlex.join(["/bin/sh", "-c", script]))
    try:
        code = subprocess.call(arguments)
    except OSError:
        code, error = 1, "ssh_unavailable"
    else:
        error = "interactive_error"
    if code:
        print(json.dumps({"error": error_detail(error), "exit_status": code}), file=sys.stderr)
    return 128 - code if code < 0 else code


def connection_target(hosts: Hosts, args: argparse.Namespace, config: str) -> dict:
    if not args.host and not args.profile:
        raise ValueError("Pass a destination or --profile.")
    if args.profile:
        if config:
            raise ValueError("SSH config selection is saved with the profile.")
        profile = hosts.get_profile(args.profile)
        return {**profile, "profile": args.profile, "path": require_path(args.path) or profile["path"]}
    return {"host": ssh_destination(args.host), "config": config, "path": require_path(args.path),
            "profile": None, "engine": None, "project": None}


def add_connection_selection(parser: argparse.ArgumentParser) -> None:
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("host", nargs="?")
    selection.add_argument("--profile", help="Use a saved local SSH connection profile.")
    parser.add_argument("--path", help="Override the initial remote working directory.")


def hosts_cli(argv: list[str], default_state: Path) -> int:
    parser = argparse.ArgumentParser(prog="quark hosts", description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=default_state)
    parser.add_argument("--ssh-config", type=Path, help="Use this OpenSSH user config for import or new connections.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("import", help="Discover literal aliases in OpenSSH user config.")
    commands.add_parser("list", help="List imported aliases and saved profiles.")
    profiles = commands.add_parser("profile", help="Manage reusable SSH connection profiles.")
    actions = profiles.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    save = actions.add_parser("set", help="Save or replace a named SSH profile.")
    save.add_argument("name")
    save.add_argument("host")
    save.add_argument("--path")
    save.add_argument("--group")
    save.add_argument("--favorite", action="store_true")
    save.add_argument("--engine", help="Record the preferred engine (does not launch it).")
    save.add_argument("--project")
    for command, help_text in (("shell", "Open a raw SSH terminal."), ("start", "Create a detached tmux session.")):
        target = commands.add_parser(command, help=help_text)
        add_connection_selection(target)
        if command == "start":
            target.add_argument("--name", help="Display name for the session.")
    workers = commands.add_parser("worker", help="Launch and observe an installed remote native Quark worker.")
    worker_actions = workers.add_subparsers(dest="action", required=True)
    launch = worker_actions.add_parser("start", help="Explicitly authorize launching a remote native session.")
    add_connection_selection(launch)
    launch.add_argument("--name")
    launch.add_argument("--remote-python", required=True, help="Absolute remote Python path with Quark installed.")
    launch.add_argument("--remote-profile", required=True, help="Named profile in the remote Quark config.")
    launch.add_argument("--remote-config", help="Absolute remote TOML path; defaults to the remote Quark config.")
    launch.add_argument("--permissions", choices=("read-only", "ask", "scoped"), default="read-only")
    launch.add_argument("--max-calls", type=int, default=8, help="Model call limit per turn.")
    isolation = launch.add_mutually_exclusive_group(required=True)
    isolation.add_argument("--worktree", action="store_true", help="Create a detached Git worktree from repository HEAD.")
    isolation.add_argument("--allow-shared-workspace", action="store_true", help="Allow edits to the specified checkout.")
    worker_actions.add_parser("status", help="Observe a remote worker and its bounded usage summary.").add_argument("id")
    sessions = commands.add_parser("sessions", help="List saved SSH sessions without connecting.")
    sessions.add_argument("--archived", action="store_true", help="Include archived sessions.")
    sessions.add_argument("--search", default="", help="Search names, hosts, paths, and projects.")
    commands.add_parser("status", help="Observe one or all active tmux sessions.").add_argument("id", nargs="?")
    commands.add_parser("attach", help="Attach to existing tmux; detach with its configured key binding.").add_argument("id")
    commands.add_parser("retry", help="Retry an unconfirmed start using its saved backend ID.").add_argument("id")
    commands.add_parser("archive", help="Hide a local session record without stopping tmux.").add_argument("id")
    rename = commands.add_parser("rename", help="Rename the local session label.")
    rename.add_argument("id")
    rename.add_argument("name")
    args = parser.parse_args(argv)
    config = str(args.ssh_config.expanduser().absolute()) if args.ssh_config else ""
    worker_start = args.command == "worker" and args.action == "start"
    if config and not (
        args.command in ("import", "start", "shell") or (args.command == "profile" and args.action == "set") or worker_start
    ):
        parser.error("--ssh-config selects the config for alias import or a new connection.")
    hosts = Hosts(args.state_dir)
    result_code = 0
    if args.command == "import":
        result = hosts.import_aliases(config)
        result_code = int(bool(result["warnings"]))
    elif args.command == "list":
        result = {"aliases": hosts.list_aliases(), "profiles": hosts.list_profiles()}
    elif args.command == "profile":
        result = hosts.save_profile(args, config) if args.action == "set" else hosts.list_profiles()
    elif worker_start:
        target = connection_target(hosts, args, config)
        if not valid_path(args.remote_python):
            raise ValueError("--remote-python must be an absolute remote executable path.")
        isolation_mode = "worktree" if args.worktree else "shared"
        spec = WorkerSpec(target["path"], args.remote_profile, args.remote_config,
                          args.permissions, args.max_calls, isolation_mode)
        identifier = hosts.create(target | {"engine": "native"}, args.name, worker=(args.remote_python, spec))
        print(f"SSH worker session: {identifier}", file=sys.stderr, flush=True)
        with hosts.sessions.claim(identifier):
            result_code = observe_native_worker(hosts, hosts.get(identifier), start=True)
        result = hosts.get(identifier)
    elif args.command == "worker":
        identifier = session_id(args.id)
        result_code = observe_native_worker(hosts, hosts.get(identifier))
        result = hosts.get(identifier)
    elif args.command in {"shell", "start"}:
        target = connection_target(hosts, args, config)
        if args.command == "shell":
            print("Raw SSH has no Quark persistence; processes may stop on disconnect.", file=sys.stderr)
            script = remote_directory(target["path"]) + 'exec "${SHELL:-/bin/sh}" -l' if target["path"] else None
            return interactive_ssh(target, script)
        identifier = hosts.create(target, args.name)
        print(f"SSH session: {identifier}", file=sys.stderr, flush=True)
        with hosts.sessions.claim(identifier):
            result_code = start_session(hosts, hosts.get(identifier))
        result = hosts.get(identifier)
    elif args.command == "sessions":
        result = hosts.list_sessions(archived=args.archived, search=args.search)
    elif args.command == "status":
        if args.id:
            result, = refresh_sessions(hosts, [hosts.get(session_id(args.id))])
        else:
            result = refresh_sessions(hosts, hosts.list_sessions())
    else:
        identifier = session_id(args.id)
        with hosts.sessions.claim(identifier):
            session = hosts.get(identifier)
            if args.command in {"attach", "retry"} and session["archived"]:
                raise ValueError("This SSH session is archived.")
            if args.command == "attach":
                try:
                    return interactive_ssh(
                        session, "exec " + tmux_command("attach-session", "-t", f"={session['backend_id']}")
                    )
                finally:
                    refresh_sessions(hosts, [session])
            if args.command == "retry":
                if session.get("worker"):
                    result_code = observe_native_worker(hosts, session, start=True)
                elif session["last_seen"]:
                    raise ValueError("This tmux session has already been observed. Use attach or start a new session.")
                else:
                    result_code = start_session(hosts, session)
            elif args.command == "archive":
                hosts.archive(identifier)
            else:
                hosts.rename(identifier, args.name)
        result = hosts.get(identifier)
    print(json.dumps(result, indent=2))
    return result_code
