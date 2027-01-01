"""Endpoint health checks and foreground management for installed local runtimes."""

import argparse
import json
import os
import shutil
import time
from pathlib import Path

from .credentials import resolve_key
from .native import discover_models


RUNTIMES = {"ollama": "ollama", "llama.cpp": "llama-server", "vllm": "vllm"}


def runtime_command(runtime: str, model: Path | None, port: int) -> tuple[list[str], dict[str, str]]:
    executable = shutil.which(RUNTIMES[runtime])
    if executable is None:
        raise ValueError(f"Install {RUNTIMES[runtime]} before starting this runtime.")
    if not 1 <= port <= 65535:
        raise ValueError("Port must be between 1 and 65535.")
    environment = os.environ.copy()
    if runtime == "ollama":
        if model is not None:
            raise ValueError("Ollama serves models already installed in its local library; omit --model-path.")
        environment["OLLAMA_HOST"] = f"127.0.0.1:{port}"
        return [executable, "serve"], environment
    if model is None:
        raise ValueError("Specify an existing local --model-path.")
    model = model.expanduser().resolve(strict=True)
    bind = ["--host", "127.0.0.1", "--port", str(port)]
    if runtime == "llama.cpp":
        if not model.is_file() or model.suffix.lower() != ".gguf":
            raise ValueError("llama.cpp requires a local .gguf file.")
        return [executable, "--model", str(model), *bind], environment
    if not model.is_dir():
        raise ValueError("vLLM requires a local model directory.")
    environment.update({"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"})
    return [executable, "serve", str(model), *bind], environment


def models_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="quark models", description="Inspect endpoints and manage local inference.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("runtimes", help="List runtime executables found on PATH.")
    health = commands.add_parser("health", help="Probe advertised models and endpoint latency without generating.")
    health.add_argument("endpoint")
    health.add_argument("--api-key-env")
    health.add_argument("--api-key-ref")
    serve = commands.add_parser("serve", help="Run an installed runtime in the foreground on loopback.")
    serve.add_argument("runtime", choices=tuple(RUNTIMES))
    serve.add_argument("--port", type=int)
    serve.add_argument("--model-path", type=Path)
    args = parser.parse_args(argv)
    if args.command == "runtimes":
        print(json.dumps({name: shutil.which(binary) for name, binary in RUNTIMES.items()}, indent=2))
    elif args.command == "health":
        key = resolve_key(args.api_key_env, args.api_key_ref)
        started = time.monotonic()
        models = discover_models(args.endpoint, key)
        print(json.dumps({"reachable": True, "models": models,
                          "discovery_ms": round((time.monotonic() - started) * 1000)}, indent=2))
    else:
        port = args.port if args.port is not None else 11434 if args.runtime == "ollama" else 8000
        command, environment = runtime_command(args.runtime, args.model_path, port)
        os.execve(command[0], command, environment)
    return 0
