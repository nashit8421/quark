"""Explicit Git worktrees for isolated local coding sessions."""

import argparse
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from .sessions import Sessions


NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}")


def git(root: Path, *arguments: str) -> str:
    executable = shutil.which("git")
    if executable is None:
        raise ValueError("Git is required to manage worktrees.")
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update({"GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"})
    try:
        result = subprocess.run(
            [executable, "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *arguments],
            cwd=root, env=environment, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, errors="replace", timeout=30, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Git did not finish before the worktree operation deadline.") from exc
    if result.returncode:
        raise ValueError(result.stderr.strip() or f"Git returned exit status {result.returncode}.")
    return result.stdout


def repo_root(path: Path) -> Path:
    root = path.expanduser().resolve(strict=True)
    if not root.is_dir() or Path(git(root, "rev-parse", "--show-toplevel").rstrip("\n")).resolve() != root:
        raise ValueError("Choose the root of a Git working tree.")
    return root


def add_worktree(state_dir: Path, repository: Path, name: str, base: str = "HEAD") -> Path:
    if not NAME.fullmatch(name):
        raise ValueError("Use a worktree name of 1–48 letters, numbers, underscores, or hyphens.")
    root = repo_root(repository)
    if not base or base.startswith("-") or "\0" in base:
        raise ValueError("Choose a Git commit, tag, or branch as the worktree base.")
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit := git(
        root, "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}",
    ).strip()):
        raise ValueError("Git did not resolve a commit for the worktree base.")
    sessions = Sessions(state_dir)
    directory = sessions.directory / "worktrees"
    directory.mkdir(mode=0o700, exist_ok=True)
    if (directory.is_symlink() or not directory.is_dir() or directory.stat().st_uid != os.getuid()
            or directory.stat().st_mode & 0o077):
        raise ValueError("The Quark worktree directory is not a private local directory.")
    target = directory.resolve() / name
    with sessions.claim("worktrees", "Another Quark terminal is managing worktrees."):
        if target.exists() or target.is_symlink():
            raise ValueError(f"A Quark worktree already exists at {target}. Choose a different name.")
        git(root, "worktree", "add", "-b", f"quark/{name}", str(target), commit)
    return target


def list_worktrees(root: Path) -> list[dict[str, str]]:
    entries = []
    for item in git(root, "worktree", "list", "--porcelain", "-z").split("\0\0"):
        fields = {}
        for entry in item.strip("\0").split("\0"):
            key, separator, value = entry.partition(" ")
            if key:
                fields[key] = value if separator else "yes"
        if fields:
            entries.append(fields)
    return entries


def workspace_diff(root: Path) -> str:
    return git(repo_root(root), "diff", "--no-ext-diff", "--no-textconv", "--color=never", "HEAD", "--")


def worktrees_cli(argv: list[str], default_state: Path) -> int:
    parser = argparse.ArgumentParser(prog="quark worktree", description="Create isolated Git worktrees.")
    parser.add_argument("--state-dir", type=Path, default=default_state)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add")
    add.add_argument("name")
    add.add_argument("--base", default="HEAD")
    commands.add_parser("list")
    commands.add_parser("diff")
    args = parser.parse_args(argv)
    if args.command == "add":
        root = add_worktree(args.state_dir, args.repo, args.name, args.base)
        print(json.dumps({"workspace": str(root), "branch": f"quark/{args.name}"}, indent=2))
    elif args.command == "list":
        print(json.dumps(list_worktrees(repo_root(args.repo)), indent=2))
    else:
        print(workspace_diff(args.repo), end="")
    return 0
