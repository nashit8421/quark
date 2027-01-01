"""Collect native and independently executed Pi runs for owner-supplied tasks."""

import argparse
import hashlib
import json
import os
import re
import stat
import statistics
import sys
import tarfile
import tempfile
import time
from pathlib import Path

from .credentials import resolve_key
from .native import RunError, completion_url, run
from .sandbox import archive_workspace


ENGINES = ("native", "pi")
TOKEN_FIELDS = {
    "native": ("prompt_tokens", "completion_tokens", "total_tokens", "cached_tokens"),
    "pi": ("input", "output", "totalTokens", "cacheRead", "cacheWrite"),
}
PI_LOG_LIMIT = 32 * 1024 * 1024


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def snapshot(workspace: Path, path: Path) -> str:
    with path.open("w+b") as archive:
        archive_workspace(workspace, archive)
    return digest(path)


def prepare(manifest: Path, output: Path, repeats: int | None) -> dict:
    manifest = manifest.resolve(strict=True)
    data = read_json(manifest)
    if not isinstance(data, dict) or not {"tasks"} <= data.keys() <= {"tasks", "repeats"}:
        raise ValueError("Manifest needs tasks and may specify repeats.")
    tasks = data["tasks"]
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("Manifest tasks must be a nonempty list.")
    repeats = data.get("repeats", 3) if repeats is None else repeats
    if type(repeats) is not int or repeats < 1:
        raise ValueError("Repeats must be a positive integer.")

    output = output.resolve()
    fixtures = {}
    for task in tasks:
        if not isinstance(task, dict) or task.keys() != {"id", "prompt", "fixture"}:
            raise ValueError("Each task must contain only id, prompt, and fixture.")
        task_id, prompt, fixture = (task[field] for field in ("id", "prompt", "fixture"))
        if not isinstance(task_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", task_id):
            raise ValueError("Task ids must be lowercase slugs of up to 64 characters.")
        if task_id in fixtures:
            raise ValueError(f"Duplicate task id: {task_id}")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError(f"Task {task_id} needs a nonempty prompt.")
        if not isinstance(fixture, str) or not fixture.strip():
            raise ValueError(f"Task {task_id} needs a public fixture directory.")
        relative = Path(fixture)
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise ValueError(f"Task {task_id} needs a fixture subdirectory relative to the manifest.")
        workspace = manifest.parent / relative
        if workspace.resolve(strict=True) != workspace or not workspace.is_dir():
            raise ValueError(f"Task {task_id} needs a real fixture subdirectory beneath the manifest directory.")
        if output.is_relative_to(workspace) or manifest.is_relative_to(workspace):
            raise ValueError("Benchmark results and the manifest must stay outside model-visible fixtures.")
        fixtures[task_id] = (prompt, workspace)

    output.mkdir(mode=0o700)
    (output / "runs").mkdir()
    frozen = output / "fixtures"
    frozen.mkdir()
    planned = []
    for task_id, (prompt, workspace) in fixtures.items():
        task_dir = frozen / task_id
        task_dir.mkdir()
        fixture_sha = snapshot(workspace, task_dir / "workspace.tar")
        prompt_file = task_dir / "prompt.txt"
        prompt_file.write_text(prompt, encoding="utf-8")
        prompt_sha = digest(prompt_file)
        for repeat in range(1, repeats + 1):
            for engine in ENGINES:
                planned.append({
                    "run_id": f"{task_id}.{engine}.{repeat}", "task_id": task_id, "engine": engine,
                    "repeat": repeat, "fixture_sha256": fixture_sha, "prompt_sha256": prompt_sha,
                })
    plan = {"version": 1, "repeats": repeats, "runs": planned}
    write_json(output / "plan.json", plan)
    return plan


def selected_runs(results: Path, engine: str, run_id: str | None) -> list[dict]:
    planned = [
        entry for entry in read_json(results / "plan.json")["runs"]
        if entry["engine"] == engine and (run_id is None or entry["run_id"] == run_id)
    ]
    if not planned:
        raise ValueError(f"No matching {engine} run in the benchmark plan.")
    return planned


def restore(results: Path, planned: dict, workspace: Path) -> str:
    task_dir = results / "fixtures" / planned["task_id"]
    prompt_file, archive = task_dir / "prompt.txt", task_dir / "workspace.tar"
    if digest(prompt_file) != planned["prompt_sha256"] or digest(archive) != planned["fixture_sha256"]:
        raise ValueError("Frozen benchmark inputs differ from the plan.")
    workspace.mkdir()
    with tarfile.open(archive, "r:") as source:
        source.extractall(workspace, filter="data")
    return prompt_file.read_bytes().decode("utf-8")


def export_pi(results: Path, run_id: str, output: Path) -> None:
    planned, = selected_runs(results, "pi", run_id)
    if output.resolve().is_relative_to(results.resolve()):
        raise ValueError("Export Pi inputs to a directory outside the benchmark results.")
    output.mkdir(mode=0o700)
    prompt = restore(results, planned, output / "workspace")
    (output / "prompt.txt").write_text(prompt, encoding="utf-8")


def store_run(directory: Path, planned: dict, workspace: Path, answer: str | None, **metadata) -> dict:
    submission = snapshot(workspace, directory / "submission.tar")
    if answer is not None:
        (directory / "answer.txt").write_text(answer, encoding="utf-8")
    result = {**planned, **metadata, "submission_sha256": submission}
    # This file is the completion marker; a partial write must not appear as a finished run.
    write_json(directory / ".result.json", result)
    (directory / ".result.json").replace(directory / "result.json")
    return result


def run_native(
    results: Path, run_id: str | None, endpoint: str, model: str, api_key: str | None,
    max_calls: int, sandbox_image: str | None,
) -> list[dict]:
    if max_calls < 1:
        raise ValueError("Max calls must be positive.")
    url = completion_url(endpoint)
    measured = []
    for planned in selected_runs(results, "native", run_id):
        directory = results / "runs" / planned["run_id"]
        if directory.exists():
            if run_id is not None:
                raise ValueError(f"Run {run_id} already has an attempt.")
            continue
        with tempfile.TemporaryDirectory(prefix="quark-benchmark-") as temporary:
            workspace = Path(temporary) / "workspace"
            prompt = restore(results, planned, workspace)
            try:
                directory.mkdir(mode=0o700)
            except FileExistsError:
                if run_id is not None:
                    raise ValueError(f"Run {run_id} already has an attempt.") from None
                continue
            answer, error = None, None
            status = "ok"
            with (directory / "usage.jsonl").open("x", encoding="utf-8") as log:
                started = time.monotonic()
                try:
                    answer = run(
                        prompt, workspace, url, model, api_key, max_calls, log,
                        permissions="scoped", image=sandbox_image,
                        approve=lambda name, _: name == "bash" and sandbox_image is not None,
                    )
                except RunError as exc:
                    status, error = "error", str(exc)
                except KeyboardInterrupt:
                    status = "interrupted"
                elapsed_ms = round((time.monotonic() - started) * 1000)
            measured.append(store_run(
                directory, planned, workspace, answer, status=status, error=error, elapsed_ms=elapsed_ms,
                model=model, max_calls=max_calls, sandbox_image=sandbox_image,
                timing_source="quark_native_turn",
            ))
            if status == "interrupted":
                raise KeyboardInterrupt
    return measured


def parse_pi(events: Path) -> tuple[bytes, list[dict], dict | None, bool]:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(events, flags), "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("The Pi event log must be a regular file.")
        raw = source.read(PI_LOG_LIMIT + 1)
    if len(raw) > PI_LOG_LIMIT:
        raise ValueError("The Pi event log exceeds the 32 MiB limit.")

    records = []
    call = 0
    final = None
    settled = False
    for number, line in enumerate(raw.split(b"\n"), 1):
        if not line.strip():
            continue
        event = json.loads(line)
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            raise ValueError(f"Invalid Pi event on line {number}.")
        kind = event["type"]
        if kind == "agent_start":
            settled = False
        elif kind in {"agent_settled", "agent_end"}:
            settled = kind == "agent_settled" or not event.get("willRetry")
        elif kind == "message_end":
            message = event.get("message")
            if not isinstance(message, dict):
                raise ValueError(f"Invalid Pi message on line {number}.")
            if message.get("role") != "assistant":
                continue
            call += 1
            final = message
            records.append({
                "event": "model", "call": call, "model": message.get("model"),
                "provider": message.get("provider"), "usage": message.get("usage"),
                "status": "ok" if message.get("stopReason") in ("stop", "toolUse") else "error",
            })
        elif kind == "tool_execution_end":
            records.append({
                "event": "tool", "call": call, "name": event.get("toolName"),
                "status": "error" if event.get("isError") else "ok",
            })
    return raw, records, final, settled


def import_pi(
    results: Path, run_id: str, events: Path, workspace: Path, exit_code: int, elapsed_ms: int | None,
) -> dict:
    planned, = selected_runs(results, "pi", run_id)
    if workspace.is_symlink() or not workspace.is_dir():
        raise ValueError("The Pi submission must be a real workspace directory.")
    results_root = results.resolve()
    resolved_workspace = workspace.resolve(strict=True)
    if resolved_workspace.is_relative_to(results_root) or results_root.is_relative_to(resolved_workspace):
        raise ValueError("The Pi submission workspace and benchmark results must be separate.")
    if elapsed_ms is not None and elapsed_ms < 0:
        raise ValueError("Elapsed milliseconds cannot be negative.")
    raw, records, final, settled = parse_pi(events)
    content = final.get("content") if final else None
    answer = "\n".join(
        block["text"] for block in content
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    ) if isinstance(content, list) else None
    status = "ok" if exit_code == 0 and settled and final and final.get("stopReason") == "stop" else "error"
    directory = results / "runs" / run_id
    directory.mkdir(mode=0o700)
    (directory / "pi-events.jsonl").write_bytes(raw)
    with (directory / "usage.jsonl").open("x", encoding="utf-8") as log:
        for record in records:
            log.write(json.dumps(record) + "\n")
    return store_run(
        directory, planned, workspace, answer, status=status, exit_code=exit_code,
        elapsed_ms=elapsed_ms, timing_source="operator" if elapsed_ms is not None else None,
        stop_reason=final.get("stopReason") if final else None, settled=settled,
        model=final.get("model") if final else None, provider=final.get("provider") if final else None,
    )


def token_value(engine: str, usage, field: str) -> int | None:
    if not isinstance(usage, dict):
        return None
    # Pi's event stream may emit zero-initialized counters without provider usage.
    if engine == "pi" and not any(type(usage.get(key)) is int and usage[key] > 0 for key in TOKEN_FIELDS[engine]):
        return None
    details = usage.get("prompt_tokens_details")
    value = details.get(field) if field == "cached_tokens" and isinstance(details, dict) else usage.get(field)
    return value if type(value) is int and value >= 0 else None


def metrics(engine: str, records: list[dict]) -> dict:
    calls = [record for record in records if record["event"] == "model"]
    tools = [record for record in records if record["event"] == "tool"]
    tokens = {}
    for field in TOKEN_FIELDS[engine]:
        known = [
            value for call in calls
            if (value := token_value(engine, call.get("usage"), field)) is not None
        ]
        tokens[field] = {"reported_sum": sum(known) if known else None, "calls_reporting": len(known)}
    return {
        "observed_model_events": len(calls), "failed_model_events": sum(call["status"] != "ok" for call in calls),
        "observed_tool_events": len(tools), "failed_tool_events": sum(tool["status"] != "ok" for tool in tools),
        "tokens": tokens, "billed_cost": None,
    }


def report(results: Path, grades_path: Path | None) -> dict:
    planned = read_json(results / "plan.json")["runs"]
    grades = {}
    if grades_path is not None:
        entries = read_json(grades_path)
        if not isinstance(entries, list):
            raise ValueError("The grades file must be a JSON array.")
        for grade in entries:
            if (
                not isinstance(grade, dict) or grade.keys() != {"run_id", "submission_sha256", "passed"}
                or not isinstance(grade["run_id"], str) or not isinstance(grade["submission_sha256"], str)
                or type(grade["passed"]) is not bool or grade["run_id"] in grades
            ):
                raise ValueError("Each grade needs a unique run_id, submission_sha256, and boolean passed.")
            grades[grade["run_id"]] = grade

    runs = []
    by_engine = {engine: [] for engine in ENGINES}
    graded = set()
    for entry in planned:
        run_id = entry["run_id"]
        directory = results / "runs" / run_id
        if not (directory / "result.json").is_file():
            runs.append({**entry, "status": "incomplete" if directory.exists() else "pending"})
            continue
        result = read_json(directory / "result.json")
        grade = grades.get(run_id)
        if grade is not None:
            submission = grade["submission_sha256"]
            if submission != result["submission_sha256"] or submission != digest(directory / "submission.tar"):
                raise ValueError(f"Grade does not match the submitted workspace for {run_id}.")
            graded.add(run_id)
        with (directory / "usage.jsonl").open(encoding="utf-8") as log:
            records = [json.loads(line) for line in log]
        engine = entry["engine"]
        by_engine[engine].extend(records)
        runs.append({**result, "metrics": metrics(engine, records), "passed": grade["passed"] if grade else None})
    if set(grades) != graded:
        raise ValueError(f"Grades reference unrecorded runs: {', '.join(sorted(set(grades) - graded))}")

    engines = {}
    for engine, records in by_engine.items():
        observed = [entry for entry in runs if entry["engine"] == engine]
        scores = [entry["passed"] for entry in observed if entry.get("passed") is not None]
        timings = [entry["elapsed_ms"] for entry in observed if entry.get("elapsed_ms") is not None]
        status_counts = {status: sum(entry["status"] == status for entry in observed)
                         for status in ("ok", "error", "interrupted", "incomplete", "pending")}
        engines[engine] = {
            "planned_runs": len(observed), "status_counts": status_counts,
            "graded_runs": len(scores), "passed_runs": sum(scores) if scores else None,
            "timed_runs": len(timings), "median_elapsed_ms": statistics.median(timings) if timings else None,
            **metrics(engine, records),
        }
    return {
        "engines": engines, "runs": runs,
        "measurement_notes": {
            "configuration": "Engine summaries pool all recorded runs. Use separate plans for different configurations.",
            "native": "Usage is recorded for each observed request in Quark's native loop.",
            "pi": "Usage comes from completed assistant messages; provider attempts outside those events "
                  "are not counted. All-zero usage is treated as unknown.",
            "tokens": "Each sum covers only the events reporting that field. Field semantics can differ by engine.",
            "timing": "Native timing covers the model/tool loop. Pi timing is optional and operator-supplied.",
            "grading": "Grades are external and bound to workspace archives by SHA-256.",
        },
    }


def benchmark_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="quark benchmark", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("prepare", help="Freeze public task inputs and plan repeat runs for both engines.")
    plan.add_argument("manifest", type=Path)
    plan.add_argument("--output", type=Path, required=True)
    plan.add_argument("--repeats", type=int, help="Override the manifest repeat count (default: 3).")
    native = commands.add_parser("run-native", help="Run a planned native invocation or all unattempted native runs.")
    native.add_argument("results", type=Path)
    native.add_argument("--run-id")
    native.add_argument("--endpoint", required=True, help="OpenAI-compatible base URL.")
    native.add_argument("--model", required=True)
    keys = native.add_mutually_exclusive_group()
    keys.add_argument("--api-key-env")
    keys.add_argument("--api-key-ref")
    native.add_argument("--max-calls", type=int, default=8)
    native.add_argument("--sandbox-image", help="Explicitly allow Bash in Quark's sandbox using this trusted local image.")
    export = commands.add_parser("export-pi", help="Create a fresh public fixture for an independently isolated Pi run.")
    export.add_argument("results", type=Path)
    export.add_argument("run_id")
    export.add_argument("--output", type=Path, required=True)
    imported = commands.add_parser("import-pi", help="Import the JSONL output and workspace of an external Pi run.")
    imported.add_argument("results", type=Path)
    imported.add_argument("run_id")
    imported.add_argument("--events", type=Path, required=True)
    imported.add_argument("--workspace", type=Path, required=True)
    imported.add_argument("--exit-code", type=int, required=True)
    imported.add_argument("--elapsed-ms", type=int)
    summary = commands.add_parser("report", help="Report measured runs with optional independently supplied grades.")
    summary.add_argument("results", type=Path)
    summary.add_argument("--grades", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            value = prepare(args.manifest, args.output, args.repeats)
        elif args.command == "run-native":
            key = resolve_key(args.api_key_env, args.api_key_ref)
            value = run_native(
                args.results, args.run_id, args.endpoint, args.model, key, args.max_calls, args.sandbox_image,
            )
        elif args.command == "export-pi":
            export_pi(args.results, args.run_id, args.output)
            value = {"run_id": args.run_id, "output": str(args.output)}
        elif args.command == "import-pi":
            value = import_pi(args.results, args.run_id, args.events, args.workspace, args.exit_code, args.elapsed_ms)
        else:
            value = report(args.results, args.grades)
    except KeyboardInterrupt:
        print("Benchmark: interrupted", file=sys.stderr)
        return 130
    except (OSError, ValueError, RunError, tarfile.TarError) as exc:
        print(f"Benchmark: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(value, indent=2))
    return 0
