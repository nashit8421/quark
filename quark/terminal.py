import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from .sessions import session_id


def terminal_text(value: str) -> str:
    return "".join(char for char in value if char.isprintable() or char in "\n\t")


def claude(
    workspace: Path, resume: str | None, task: str | None, api_billing: bool,
    *, headless: bool = False, model: str | None = None, effort: str | None = None,
) -> int:
    if headless and not task:
        raise ValueError("Claude Code headless mode requires a task.")
    executable = shutil.which("claude")
    if executable is None:
        raise ValueError("Claude Code is not on PATH. Install and authenticate via the official CLI.")
    identifier = session_id(resume) if resume is not None else str(uuid4())
    environment = os.environ.copy()
    if not api_billing:
        # An inherited key or custom endpoint/route can override official sign-in.
        for name in tuple(environment):
            if (
                name.startswith(("ANTHROPIC_", "CLAUDE_CODE_USE_"))
                or name in {"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_FILE"}
            ):
                environment.pop(name)
        try:
            probe = subprocess.run(
                [executable, "auth", "status", "--json"], cwd=workspace, env=environment,
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
            )
            status = json.loads(probe.stdout)
        except (subprocess.TimeoutExpired, ValueError):
            status = None
        if not (
            isinstance(status, dict) and probe.returncode == 0
            and status.get("loggedIn") is True and status.get("authMethod") == "claude.ai"
            and status.get("apiProvider") == "firstParty" and status.get("subscriptionType")
        ):
            raise ValueError(
                "Claude Code did not confirm first-party subscription sign-in. "
                "Use its official login, or pass --allow-api-billing to use the configured authentication."
            )
    print(f"Claude Code session: {identifier}", file=sys.stderr, flush=True)
    if api_billing:
        print("Billing: configured by Claude Code; API charges may apply.", file=sys.stderr, flush=True)
    else:
        print("Authentication: Claude Code reports first-party subscription sign-in.", file=sys.stderr, flush=True)
    arguments = [executable, "--resume" if resume else "--session-id", identifier]
    if headless:
        arguments.extend(["--print", "--output-format", "stream-json", "--verbose"])
    if model:
        arguments.extend(["--model", model])
    if effort:
        arguments.extend(["--effort", effort])
    if task:
        arguments.extend(["--", task])
    return subprocess.call(arguments, env=environment, cwd=workspace)


def codex(
    workspace: Path, resume: str | None, task: str | None, api_billing: bool,
    *, headless: bool, model: str | None, effort: str | None, permissions: str,
) -> int:
    executable = shutil.which("codex")
    if executable is None:
        raise ValueError("Codex is not on PATH. Install and authenticate through the official CLI.")
    if headless and (not task or permissions == "ask"):
        raise ValueError("Headless Codex requires a task and a noninteractive permission mode.")
    identifier = session_id(resume) if resume is not None else None
    environment = os.environ.copy()
    arguments = [executable, "--no-daemon"]
    if not api_billing:
        for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_ORG_ID", "OPENAI_PROJECT_ID", "CODEX_API_KEY"):
            environment.pop(key, None)
        try:
            probe = subprocess.run(
                [executable, "login", "status"], cwd=workspace, env=environment,
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ValueError("The official Codex login status check timed out.") from exc
        result = (probe.stdout + "\n" + probe.stderr).strip()
        if probe.returncode != 0 or not re.fullmatch(
            r"Logged in using ChatGPT", result, re.IGNORECASE,
        ):
            raise ValueError(
                "Codex did not confirm ChatGPT sign-in. Use its official login or explicitly allow API billing."
            )
        arguments.extend(["-c", 'model_provider="openai"'])
    else:
        print("Billing: configured by Codex; API charges may apply.", file=sys.stderr)
    if headless:
        arguments.extend(["exec", "--json"])
    elif identifier is not None:
        arguments.append("resume")
    sandbox = "read-only" if permissions == "read-only" else "workspace-write"
    arguments.extend(["--sandbox", sandbox])
    if not headless:
        arguments.extend(["--ask-for-approval", "on-request" if permissions != "read-only" else "never"])
    if model:
        arguments.extend(["--model", model])
    if effort:
        if headless:
            arguments.extend(["--effort", effort])
        else:
            arguments.extend(["-c", f'model_reasoning_effort="{effort}"'])
    if headless and identifier is not None:
        arguments.append("resume")
    if identifier is not None:
        arguments.append(identifier)
    if task:
        arguments.extend(["--", task])
    return subprocess.call(arguments, env=environment, cwd=workspace)


def ssh_destination(host: str) -> str:
    if not re.fullmatch(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9_][A-Za-z0-9_.-]*", host):
        raise ValueError("Expected an OpenSSH alias or user@hostname.")
    return host


def ssh_arguments(config: str | None = None, *, batch: bool = False) -> list[str]:
    arguments = ["ssh"]
    if config:
        arguments.extend(["-F", config])
    for option in (
        "ForwardAgent=no", "ForwardX11=no", "ClearAllForwardings=yes", "Tunnel=no",
        "StrictHostKeyChecking=ask", "VerifyHostKeyDNS=no", "UpdateHostKeys=no",
        "ControlMaster=no", "ControlPath=none", "PermitLocalCommand=no", "RemoteCommand=none",
        "SessionType=default",
        "ConnectTimeout=10", "ConnectionAttempts=1", "ServerAliveInterval=10", "ServerAliveCountMax=2",
        "BatchMode=yes" if batch else "BatchMode=no",
    ):
        arguments.extend(["-o", option])
    return arguments


def ssh(host: str, persistent: str | None) -> int:
    ssh_destination(host)
    arguments = ssh_arguments()
    if persistent is None:
        print("Raw SSH has no Quark persistence; processes may stop on disconnect.", file=sys.stderr)
        return subprocess.call([*arguments, host])
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,48}", persistent):
        raise ValueError("tmux session names must contain only letters, numbers, underscores, or hyphens.")
    return subprocess.call([*arguments, "-t", host, "tmux", "new-session", "-A", "-s", persistent])


def mux_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="quark mux", description="Manage detachable Quark terminals in tmux.")
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start", help="Start a detachable Quark terminal.")
    start.add_argument("name")
    start.add_argument("options", nargs=argparse.REMAINDER, help="Pass Quark options after --.")
    commands.add_parser("attach").add_argument("name")
    commands.add_parser("list")
    args = parser.parse_args(argv)
    tmux = shutil.which("tmux")
    if tmux is None:
        raise ValueError("Install tmux to use detachable local terminals.")
    command = [tmux, "-L", "quark"]
    if args.command == "list":
        return subprocess.call([*command, "list-sessions", "-F", "#{session_name}  attached=#{session_attached}"])
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,48}", args.name):
        raise ValueError("Terminal names must contain only letters, numbers, underscores, or hyphens.")
    if args.command == "attach":
        return subprocess.call([*command, "attach-session", "-t", f"={args.name}"])
    options = args.options
    if options[:1] == ["--"]:
        options = options[1:]
    if not options or options[0] in {"mux", "jobs"}:
        raise ValueError("Pass options for a native, Claude Code, or SSH terminal.")
    return subprocess.call([
        *command, "new-session", "-s", args.name, "-c", str(Path.cwd()),
        "--", sys.executable, "-m", "quark", *options,
    ])
