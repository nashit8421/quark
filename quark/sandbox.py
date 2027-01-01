"""Run an approved command against a disposable, filtered workspace copy."""

import os
import selectors
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from .workspace import DIRECTORY_FLAGS, private_name


BASH_TOOL = {
    "type": "function",
    "function": {
        "name": "bash",
        "description": "Run an approved Bash command in an isolated Linux copy of the workspace.",
        "parameters": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
            "additionalProperties": False,
        },
    },
}

MACOS_BASH_TOOL = {
    **BASH_TOOL,
    "function": {
        **BASH_TOOL["function"],
        "description": (
            "Run an approved Bash command in a disposable macOS workspace copy. "
            "Bash builtins work; replace Bash with a supported system utility using exec. "
            "Pipelines, background jobs and other subprocesses are unavailable."
        ),
    },
}

MAX_FILES = 4000
MAX_BYTES = 32 * 1024 * 1024
MAX_OUTPUT = 16_384
COMMAND_TIMEOUT = 30
SKIP_NAMES = {
    "node_modules", ".venv", "venv", "__pycache__", ".quark", ".docker", ".kube", ".config",
    ".azure", "keychains",
}
MACOS_STAGING_PREFIX = ".quark-bash-"

MACOS_SANDBOX = "/usr/bin/sandbox-exec"
MACOS_BASH = "/bin/bash"

# macOS dyld opens the root directory during startup. Only that directory, the
# listed system binaries, and metadata for the staging ancestors are allowed
# by the file rules outside the copy. The root itself can be listed; its
# descendants receive no access from the literal root rule.
MACOS_PROFILE = """
(version 1)
(deny default)
(deny network* mach-lookup mach-register process-fork file-link file-clone)
(allow file-read* (literal "/"))
(allow file-read-metadata (path-ancestors (param "STAGING")))
(allow file-read* (subpath (param "STAGING")))
(allow file-write-create file-write-data file-write-unlink
       (subpath (param "WORKSPACE")) (subpath (param "SCRATCH")))
(allow process-exec file-read* file-map-executable
       (literal "/bin/bash" "/bin/cat" "/bin/ls" "/usr/bin/awk" "/usr/bin/cmp"
                "/usr/bin/cut" "/usr/bin/diff" "/usr/bin/find" "/usr/bin/grep"
                "/usr/bin/head" "/usr/bin/sed" "/usr/bin/sort" "/usr/bin/tail"
                "/usr/bin/tr" "/usr/bin/uniq" "/usr/bin/wc"))
"""

MACOS_START_MARKER = b"quark-sandbox-ready\n"
MACOS_BOOTSTRAP = """
if { : < "$2"; } 2>&- || { : >> "$2"; } 2>&-; then
    exit 125
fi
ulimit -c 0 && ulimit -f 65536 || exit 125
printf 'quark-sandbox-ready\\n'
exec /bin/bash --noprofile --norc -c "$1"
"""


def archive_workspace(root: Path, destination) -> None:
    remaining = MAX_BYTES
    entries_seen = 0
    with tarfile.open(fileobj=destination, mode="w") as archive:
        def copy_directory(directory: int, prefix: str, depth: int, device: int) -> None:
            nonlocal remaining, entries_seen
            if depth > 32:
                raise ValueError("Workspace is too deeply nested for a sandbox snapshot.")
            with os.scandir(directory) as entries:
                for entry in entries:
                    entries_seen += 1
                    if entries_seen > MAX_FILES:
                        raise ValueError("Workspace has too many entries for a sandbox snapshot.")
                    folded_name = entry.name.casefold()
                    if (private_name(entry.name) or folded_name in SKIP_NAMES
                            or folded_name.startswith(MACOS_STAGING_PREFIX) or entry.is_symlink()):
                        continue
                    name = prefix + entry.name
                    if entry.is_dir(follow_symlinks=False):
                        child = os.open(entry.name, DIRECTORY_FLAGS, dir_fd=directory)
                        try:
                            if os.fstat(child).st_dev != device:
                                continue
                            info = tarfile.TarInfo(name)
                            info.type = tarfile.DIRTYPE
                            info.mode = 0o755
                            archive.addfile(info)
                            copy_directory(child, name + "/", depth + 1, device)
                        finally:
                            os.close(child)
                    elif entry.is_file(follow_symlinks=False):
                        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                        with os.fdopen(os.open(entry.name, flags, dir_fd=directory), "rb") as source:
                            current = os.fstat(source.fileno())
                            if not stat.S_ISREG(current.st_mode) or current.st_nlink != 1 or current.st_dev != device:
                                continue
                            remaining -= current.st_size
                            if remaining < 0:
                                raise ValueError("Workspace exceeds the sandbox snapshot size limit.")
                            info = tarfile.TarInfo(name)
                            info.mode = 0o644 | (current.st_mode & 0o111)
                            info.size = current.st_size
                            archive.addfile(info, source)

        directory = os.open(root, DIRECTORY_FLAGS)
        try:
            copy_directory(directory, "", 0, os.fstat(directory).st_dev)
        finally:
            os.close(directory)
    destination.seek(0)


def _validate_command(command: str) -> None:
    if not command.strip() or len(command) > 8192 or "\0" in command:
        raise ValueError("Expected a nonempty command of at most 8192 characters.")


def _capture(process: subprocess.Popen, limit: int = MAX_OUTPUT) -> tuple[int, bytes]:
    output = bytearray()
    deadline = time.monotonic() + COMMAND_TIMEOUT
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while selector.select(max(0, deadline - time.monotonic())):
                chunk = os.read(process.stdout.fileno(), 4096)
                if not chunk:
                    break
                output.extend(chunk)
                if len(output) > limit:
                    raise ValueError("Command stopped at the output limit.")
                if time.monotonic() >= deadline:
                    raise ValueError("Command stopped at the time limit.")
            else:
                raise ValueError("Command stopped at the time limit.")
        return process.wait(timeout=max(0, deadline - time.monotonic())), bytes(output)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Command stopped at the time limit.") from exc


def macos_sandbox_available() -> bool:
    """Return whether the macOS launcher prerequisites exist; enforcement is checked at launch."""
    return sys.platform == "darwin" and os.access(MACOS_SANDBOX, os.X_OK) and os.access(MACOS_BASH, os.X_OK)


def run_macos_bash(root: Path, command: str) -> dict:
    """Run an already approved command under macOS Seatbelt, without subprocesses."""
    _validate_command(command)
    if not macos_sandbox_available():
        raise ValueError("The macOS sandbox launcher is unavailable.")
    with tempfile.TemporaryDirectory(prefix=MACOS_STAGING_PREFIX) as directory:
        base = Path(directory).resolve(strict=True)
        staging = base / "sandbox"
        workspace = staging / "workspace"
        scratch = staging / "tmp"
        workspace.mkdir(parents=True, mode=0o700)
        scratch.mkdir(mode=0o700)
        canary = base / "outside"
        canary.touch(mode=0o600)
        with tempfile.TemporaryFile() as snapshot:
            archive_workspace(root, snapshot)
            with tarfile.open(fileobj=snapshot) as archive:
                # Older Python 3.11 versions lack the filter API. The archive
                # above contains only regular files/directories from scandir.
                if hasattr(tarfile, "data_filter"):
                    archive.extractall(workspace, filter="data")
                else:
                    archive.extractall(workspace)
        arguments = [
            MACOS_SANDBOX, "-p", MACOS_PROFILE,
            "-D", f"STAGING={staging}", "-D", f"WORKSPACE={workspace}", "-D", f"SCRATCH={scratch}",
            MACOS_BASH, "--noprofile", "--norc", "-c", MACOS_BOOTSTRAP, "quark", command, str(canary),
        ]
        environment = {"PATH": "/bin:/usr/bin", "HOME": str(scratch), "TMPDIR": str(scratch), "LC_ALL": "C"}
        with subprocess.Popen(arguments, cwd=workspace, env=environment, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True) as process:
            try:
                code, output = _capture(process, MAX_OUTPUT + len(MACOS_START_MARKER))
            finally:
                if process.poll() is None:
                    process.kill()
        if not output.startswith(MACOS_START_MARKER):
            raise ValueError("The macOS sandbox could not verify workspace isolation.")
        output = output[len(MACOS_START_MARKER):]
        return {"exit_code": code, "output": output.decode("utf-8", errors="replace")}


def run_bash(root: Path, image: str, command: str) -> dict:
    docker = shutil.which("docker")
    if docker is None:
        raise ValueError("Docker is unavailable.")
    _validate_command(command)
    sockets = [Path.home() / ".docker/run/docker.sock", Path("/var/run/docker.sock")]
    for candidate in sockets:
        if candidate.is_socket():
            with socket.socket(socket.AF_UNIX) as connection:
                connection.settimeout(1)
                try:
                    connection.connect(str(candidate))
                except OSError:
                    continue
                break
    else:
        raise ValueError("No local Docker daemon is available.")
    endpoint = [docker, "--host", "unix://" + str(candidate)]
    environment = {key: value for key, value in os.environ.items() if not key.startswith("DOCKER_")}
    name = f"quark-{uuid4().hex}"
    arguments = [
        *endpoint, "run", "--rm", "--interactive", "--name", name,
        "--pull", "never", "--network", "none", "--read-only",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--pids-limit", "64", "--memory", "512m", "--cpus", "1",
        "--log-driver", "none", "--user", "65534:65534",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m,mode=1777",
        "--entrypoint", "/bin/bash", "--", image,
        "-c", 'set -e; mkdir /tmp/workspace; cd /tmp/workspace; tar -xf -; exec </dev/null; exec /bin/bash -c "$1"',
        "quark", command,
    ]
    with tempfile.TemporaryFile() as snapshot:
        archive_workspace(root, snapshot)
        with subprocess.Popen(arguments, env=environment, stdin=snapshot, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT) as process:
            completed = False
            try:
                code, output = _capture(process)
                completed = True
            finally:
                if not completed:
                    if process.poll() is None:
                        process.kill()
                    try:
                        subprocess.run([*endpoint, "rm", "-f", name], env=environment, timeout=5, check=False,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
    return {"exit_code": code, "output": output.decode("utf-8", errors="replace")}
