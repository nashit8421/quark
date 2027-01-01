"""SSH-invoked native workers. Run in an installed remote Quark Python environment."""

import argparse
import fcntl
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import tomllib
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from .sessions import session_id


PROTOCOL = "quark-worker-v1"
TMUX_SOCKET = "quark"
PHASES = {"not_found", "preparing", "prepared", "starting", "running", "exited", "failed", "unknown"}
ATTACHMENT_STATES = {"attached", "detached", "missing", "unknown"}
WORKER_ERRORS = {
    "worker_state": "The remote worker record is unavailable or invalid.",
    "worker_workspace": "The remote workspace is unavailable.",
    "worker_profile": "The selected remote native configuration is unavailable.",
    "worker_worktree": "Git could not prepare a detached worktree from the selected repository's HEAD.",
    "worker_conflict": "The worker ID already belongs to a different launch request.",
    "worker_tmux": "Remote tmux did not confirm the requested operation.",
    "worker_interrupted": "The worker lease is gone without a recorded exit.",
    "worker_launch": "The remote native Quark process could not be launched.",
    "worker_protocol": "The installed remote executable did not provide a compatible worker reply.",
    "worker_executable": "The selected remote Python interpreter could not be executed.",
}
TOKEN_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens", "cached_tokens")
USAGE_COUNTERS = ("model_calls", "failed_model_calls", "tool_calls")
MAX_USAGE_BYTES = 8 * 1024 * 1024
MAX_USAGE_FILES = 256
MAX_USAGE_LINE = 64 * 1024


def valid_path(value: str) -> bool:
    return isinstance(value, str) and value.startswith("/") and value.isprintable() and len(value) <= 4096


@dataclass(frozen=True)
class WorkerSpec:
    workspace: str
    profile: str
    config: str | None
    permissions: str
    max_calls: int
    isolation: str

    def __post_init__(self):
        if not valid_path(self.workspace) or (self.config is not None and not valid_path(self.config)):
            raise ValueError("Worker workspace and config paths must be absolute remote paths.")
        if not isinstance(self.profile, str) or not (
            self.profile.strip() and self.profile.isprintable() and len(self.profile) <= 120
        ):
            raise ValueError("Expected a nonempty remote profile name of at most 120 characters.")
        if self.permissions not in ("read-only", "ask", "scoped"):
            raise ValueError("Invalid worker permissions.")
        if type(self.max_calls) is not int or not 1 <= self.max_calls <= 100:
            raise ValueError("Worker --max-calls must be between 1 and 100 per turn.")
        if self.isolation not in ("worktree", "shared"):
            raise ValueError("Invalid worker isolation mode.")


class WorkerError(Exception):
    def __init__(self, code: str):
        super().__init__(WORKER_ERRORS[code])
        self.code = code


def checked_directory(path: Path, *, create: bool) -> Path:
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise WorkerError("worker_state")
    return path


def private_open(path: Path, flags: int):
    descriptor = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(descriptor)
    if (
        not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
        or info.st_mode & 0o077 or info.st_nlink != 1
    ):
        os.close(descriptor)
        raise WorkerError("worker_state")
    return os.fdopen(descriptor, "rb")


@contextmanager
def lock(directory: Path, name: str, *, blocking: bool = True):
    with private_open(directory / name, os.O_RDONLY | os.O_CREAT) as file:
        fcntl.flock(file, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield


def worker_directory(identifier: str, *, create: bool) -> Path:
    root = checked_directory(Path.home() / ".local/state/quark/remote-workers", create=create)
    return checked_directory(root / session_id(identifier), create=create)


def read_record(directory: Path) -> dict | None:
    try:
        with private_open(directory / "worker.json", os.O_RDONLY) as file:
            record = json.loads(file.read(64 * 1024))
    except FileNotFoundError:
        return None
    if not isinstance(record, dict) or record.get("phase") not in PHASES:
        raise WorkerError("worker_state")
    return record


def write_record(directory: Path, record: dict) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump(record, file)
            file.flush()
            os.fsync(file.fileno())
            os.replace(temporary, directory / "worker.json")
        finally:
            temporary.unlink(missing_ok=True)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fixed_command(arguments: list[str], *, timeout: int = 10, env: dict | None = None):
    return subprocess.run(
        arguments, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
        timeout=timeout, env=env,
    )


def attachment(identifier: str) -> dict:
    try:
        result = fixed_command(["tmux", "-L", TMUX_SOCKET, "list-sessions", "-F",
                                "#{session_name} #{session_attached}"], env=os.environ | {"LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired):
        return {"state": "unknown", "error": "worker_tmux"}
    if result.returncode == 1 and re.fullmatch(
        r"(?:no server running on .+|error connecting to .+ \(No such file or directory\))", result.stderr.strip()
    ):
        return {"state": "missing", "error": None}
    if result.returncode != 0:
        return {"state": "unknown", "error": "worker_tmux"}
    target = f"quark-{identifier}"
    for line in result.stdout.splitlines():
        match = re.fullmatch(r"(.+) ([0-9]+)", line)
        if match is None:
            return {"state": "unknown", "error": "worker_tmux"}
        if match[1] == target:
            return {"state": "attached" if match[2].strip("0") else "detached", "error": None}
    return {"state": "missing", "error": None}


def prepare_workspace(directory: Path, spec: WorkerSpec) -> Path:
    try:
        source = Path(spec.workspace).resolve(strict=True)
        if not source.is_dir() or not valid_path(str(source)):
            raise WorkerError("worker_workspace")
    except (OSError, RuntimeError) as exc:
        raise WorkerError("worker_workspace") from exc
    if spec.isolation != "worktree":
        return source

    destination = directory / "worktree"
    if destination.resolve().is_relative_to(source):
        raise WorkerError("worker_worktree")
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    git = ["git", "-C", str(source), "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
    try:
        root = fixed_command([*git, "rev-parse", "--show-toplevel"], env=env)
        if root.returncode != 0 or Path(root.stdout.rstrip("\n")).resolve() != source:
            raise WorkerError("worker_worktree")
        result = fixed_command(
            [*git, "worktree", "add", "--detach", "--", str(destination), "HEAD"], timeout=45, env=env,
        )
        if result.returncode != 0 or not destination.is_dir():
            raise WorkerError("worker_worktree")
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        raise WorkerError("worker_worktree") from exc
    return destination


def require_profile(spec: WorkerSpec) -> None:
    path = Path(spec.config) if spec.config else Path.home() / ".config/quark/config.toml"
    try:
        if path.is_file():
            with path.open("rb") as file:
                content = file.read(1024 * 1024 + 1)
            if len(content) <= 1024 * 1024:
                profiles = tomllib.loads(content.decode()).get("profiles")
                if isinstance(profiles, dict) and isinstance(profiles.get(spec.profile), dict):
                    return
    except (OSError, ValueError):
        pass
    raise WorkerError("worker_profile")


def start_worker(directory: Path, identifier: str, spec: WorkerSpec) -> None:
    with lock(directory, "control.lock"):
        record = read_record(directory)
        if record is not None:
            if record.get("spec") != asdict(spec):
                raise WorkerError("worker_conflict")
            if record["phase"] in {"running", "exited", "failed"}:
                return
            if record["phase"] == "preparing":
                # A prior interrupted Git checkout may have registered the worktree.
                # Do not delete, overwrite, or adopt unknown on-disk state.
                raise WorkerError("worker_interrupted")
        else:
            require_profile(spec)
            if attachment(identifier)["state"] != "missing":
                raise WorkerError("worker_tmux")
            record = {"spec": asdict(spec), "phase": "preparing"}
            write_record(directory, record)
            try:
                workspace = prepare_workspace(directory, spec)
                checked_directory(directory / "usage", create=True)
            except WorkerError as exc:
                write_record(directory, record | {"phase": "failed", "error": exc.code})
                raise
            record.update(phase="prepared", workspace=str(workspace))
            write_record(directory, record)

        current = attachment(identifier)
        if current["state"] in {"attached", "detached"} and record["phase"] == "starting":
            return
        if current["state"] != "missing":
            raise WorkerError("worker_tmux")
        record["phase"] = "starting"
        write_record(directory, record)
        try:
            result = fixed_command([
                "tmux", "-L", TMUX_SOCKET, "new-session", "-d", "-s", f"quark-{identifier}",
                "--", sys.executable, "-I", "-m", "quark.remote_worker", "launch", identifier,
            ], timeout=15)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WorkerError("worker_tmux") from exc
        if result.returncode != 0:
            raise WorkerError("worker_tmux")


def launch_worker(directory: Path, identifier: str) -> int:
    with lock(directory, "worker.lock", blocking=False):
        with lock(directory, "control.lock"):
            record = read_record(directory)
            if record is None or record["phase"] != "starting":
                raise WorkerError("worker_state")
            spec = WorkerSpec(**record["spec"])
            workspace = record["workspace"]
            usage = checked_directory(directory / "usage", create=False)
            record.update(phase="running", started_at=utc_now())
            write_record(directory, record)
        args = [
            sys.executable, "-I", "-m", "quark", "--engine", "native", "--chat",
            f"--profile={spec.profile}", f"--workspace={workspace}", f"--permissions={spec.permissions}",
            f"--max-calls={spec.max_calls}", f"--usage-dir={usage}",
        ]
        if spec.config:
            args.append(f"--config={spec.config}")
        try:
            returncode = subprocess.call(args, cwd=workspace)
        except OSError as exc:
            write_record(directory, record | {"phase": "failed", "error": "worker_launch", "finished_at": utc_now()})
            raise WorkerError("worker_launch") from exc
        write_record(directory, record | {"phase": "exited", "exit_code": returncode, "finished_at": utc_now()})
        return 128 - returncode if returncode < 0 else returncode


def usage_summary(directory: Path) -> dict:
    totals = dict.fromkeys(USAGE_COUNTERS, 0)
    tokens = {field: {"reported_total": None, "calls_reporting": 0} for field in TOKEN_FIELDS}
    partial, bytes_left = False, MAX_USAGE_BYTES
    try:
        checked_directory(directory, create=False)
        with os.scandir(directory) as files:
            for index, file in enumerate(files):
                if index >= MAX_USAGE_FILES or bytes_left <= 0:
                    partial = True
                    break
                if not file.name.endswith(".jsonl"):
                    continue
                try:
                    with private_open(Path(file.path), os.O_RDONLY) as log:
                        while bytes_left > 0:
                            line = log.readline(min(MAX_USAGE_LINE, bytes_left))
                            if not line:
                                break
                            bytes_left -= len(line)
                            if not line.endswith(b"\n"):
                                partial = True
                                break
                            try:
                                event = json.loads(line)
                            except (ValueError, RecursionError):
                                partial = True
                                continue
                            if not isinstance(event, dict):
                                partial = True
                            elif event.get("event") == "tool":
                                totals["tool_calls"] += 1
                            elif event.get("event") == "model":
                                totals["model_calls"] += 1
                                totals["failed_model_calls"] += event.get("status") != "ok"
                                usage = event.get("usage")
                                if not isinstance(usage, dict):
                                    continue
                                for field, token in tokens.items():
                                    details = usage.get("prompt_tokens_details")
                                    source = details if field == "cached_tokens" and isinstance(details, dict) else usage
                                    amount = source.get(field)
                                    if type(amount) is int and 0 <= amount <= 10**12:
                                        token["calls_reporting"] += 1
                                        token["reported_total"] = (token["reported_total"] or 0) + amount
                except (OSError, WorkerError):
                    partial = True
    except (OSError, WorkerError):
        return {"state": "unavailable"}
    state = "partial" if partial or bytes_left <= 0 else "reported" if any(totals.values()) else "not_recorded"
    return {"state": state, **totals, "tokens": tokens, "billed_cost": None}


def worker_status(directory: Path, identifier: str, operation_error: str | None = None) -> dict:
    record = read_record(directory)
    if record and record["phase"] == "running":
        try:
            with lock(directory, "worker.lock", blocking=False):
                record = read_record(directory)
                if record["phase"] == "running":
                    record.update(phase="unknown", error="worker_interrupted")
        except BlockingIOError:
            pass
    return reply(identifier, record, operation_error, usage_summary(directory / "usage"))


def reply(identifier: str, record: dict | None, operation_error: str | None, usage: dict) -> dict:
    record = record or {"phase": "not_found"}
    terminal = attachment(identifier)
    if record["phase"] == "starting" and terminal["state"] == "missing":
        # A lost pane cannot establish whether the child ever launched.
        record = record | {"phase": "unknown", "error": "worker_interrupted"}
    return {
        "protocol": PROTOCOL, "id": identifier, "error": operation_error,
        "attachment": terminal,
        "worker": {
            "state": record["phase"], "error": record.get("error"),
            "remote_host": socket.gethostname(), "engine": "native", "workspace": record.get("workspace"),
            "started_at": record.get("started_at"), "finished_at": record.get("finished_at"),
            "exit_code": record.get("exit_code"), "usage": usage,
        },
    }


def decode_reply(output: str, identifier: str) -> dict:
    """Validate and project the bounded wire reply before storing it locally."""
    def code(value):
        if value is None or isinstance(value, str) and value in WORKER_ERRORS:
            return value
        raise ValueError("Invalid worker error")

    def string(value, limit: int):
        if value is None or isinstance(value, str) and 0 < len(value) <= limit and value.isprintable():
            return value
        raise ValueError("Invalid worker text")

    def integer(value, minimum: int = 0):
        if type(value) is int and minimum <= value <= 10**18:
            return value
        raise ValueError("Invalid worker number")

    data = json.loads(output)
    if data["protocol"] != PROTOCOL or data["id"] != identifier:
        raise ValueError("Wrong worker protocol or ID")
    worker, terminal, usage = data["worker"], data["attachment"], data["worker"]["usage"]
    if (
        worker["state"] not in PHASES or worker["engine"] != "native"
        or terminal["state"] not in ATTACHMENT_STATES
        or usage["state"] not in {"unavailable", "not_recorded", "reported", "partial"}
        or worker["workspace"] is not None and not valid_path(worker["workspace"])
    ):
        raise ValueError("Invalid worker status")
    totals = {"state": usage["state"]}
    if usage["state"] != "unavailable":
        totals.update({field: integer(usage[field]) for field in USAGE_COUNTERS})
        totals["billed_cost"] = None
        totals["tokens"] = {
            field: {
                "reported_total": None if usage["tokens"][field]["reported_total"] is None
                else integer(usage["tokens"][field]["reported_total"]),
                "calls_reporting": integer(usage["tokens"][field]["calls_reporting"]),
            } for field in TOKEN_FIELDS
        }
    return {
        "error": code(data["error"]),
        "attachment": {"state": terminal["state"], "error": code(terminal["error"])},
        "worker": {
            "state": worker["state"], "error": code(worker["error"]), "engine": "native",
            "remote_host": string(worker["remote_host"], 256), "workspace": worker["workspace"],
            "started_at": string(worker["started_at"], 64), "finished_at": string(worker["finished_at"], 64),
            "exit_code": None if worker["exit_code"] is None else integer(worker["exit_code"], -128),
            "usage": totals,
        },
    }


def remote_worker_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m quark.remote_worker")
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("start", "launch", "status"):
        command = actions.add_parser(action)
        command.add_argument("id", type=session_id)
        if action == "start":
            command.add_argument("--request", required=True)
    args = parser.parse_args(argv)
    try:
        directory = worker_directory(args.id, create=args.action == "start")
        if args.action == "launch":
            return launch_worker(directory, args.id)
        error = None
        if args.action == "start":
            try:
                start_worker(directory, args.id, WorkerSpec(**json.loads(args.request)))
            except WorkerError as exc:
                error = exc.code
        result = worker_status(directory, args.id, error)
    except (OSError, WorkerError, ValueError, TypeError, RecursionError) as exc:
        error = exc.code if isinstance(exc, WorkerError) else "worker_state"
        if args.action == "launch":
            print(f"quark remote worker: {WORKER_ERRORS[error]}", file=sys.stderr)
            return 1
        missing = args.action == "status" and isinstance(exc, FileNotFoundError)
        result = reply(args.id, None if missing else {"phase": "unknown", "error": error},
                       None if missing else error, {"state": "unavailable"})
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    sys.exit(remote_worker_cli(sys.argv[1:]))
