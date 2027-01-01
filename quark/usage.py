"""Queries and exports over the local provider-reported usage ledger."""

import argparse
import csv
import json
import sys
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

from .routing import usd_amount

TOKEN_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens", "cached_tokens", "reasoning_tokens")
GROUP_FIELDS = {"model": "model", "project": "workspace", "host": "host", "session": "session", "provider": "endpoint"}


def timestamp(value: str) -> float:
    if "T" in value:
        date_time = datetime.fromisoformat(value)
        if date_time.tzinfo is None:
            raise ValueError("Specify an offset in timestamps, or use YYYY-MM-DD for midnight UTC.")
    else:
        day = date.fromisoformat(value)
        date_time = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    return date_time.timestamp()


def read_records(directory: Path, identifier: str | None = None, since: float | None = None):
    pattern = f"{identifier}-*.jsonl" if identifier else "*.jsonl"
    for path in sorted(directory.glob(pattern)):
        # Old logs predate per-call timestamps. Their file timestamp is the
        # closest available approximation for filtering those records.
        modified = path.stat().st_mtime
        with path.open(encoding="utf-8") as log:
            for line in log:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict) or record.get("event", "model") not in {"model", "tool"}:
                    continue
                recorded_at = record.get("time")
                try:
                    call_time = timestamp(recorded_at) if isinstance(recorded_at, str) else modified
                except ValueError:
                    call_time = modified
                if since is None or call_time >= since:
                    yield record


def summarize(records) -> dict:
    totals = {"model_calls": 0, "tool_calls": 0, "failed_model_calls": 0}
    tokens = {field: {"reported_total": 0, "calls_reporting": 0} for field in TOKEN_FIELDS}
    prices = {"reported_cost_usd": Decimal(0), "estimated_cost_usd": Decimal(0)}
    coverage = dict.fromkeys(prices, 0)
    for record in records:
        if record.get("event") == "tool":
            totals["tool_calls"] += 1
            continue
        totals["model_calls"] += 1
        totals["failed_model_calls"] += record.get("status") != "ok"
        for field in prices:
            if record.get(field) is None:
                continue
            try:
                prices[field] += usd_amount(record[field], field)
            except ValueError:
                continue
            coverage[field] += 1
        usage = record.get("usage")
        if not isinstance(usage, dict):
            continue
        prompt_details = usage.get("prompt_tokens_details")
        completion_details = usage.get("completion_tokens_details")
        values = {field: usage.get(field) for field in TOKEN_FIELDS}
        if isinstance(prompt_details, dict) and "cached_tokens" in prompt_details:
            values["cached_tokens"] = prompt_details["cached_tokens"]
        if isinstance(completion_details, dict) and "reasoning_tokens" in completion_details:
            values["reasoning_tokens"] = completion_details["reasoning_tokens"]
        for field, value in values.items():
            if type(value) is int and value >= 0:
                tokens[field]["reported_total"] += value
                tokens[field]["calls_reporting"] += 1
    for token in tokens.values():
        if not token["calls_reporting"]:
            token["reported_total"] = None
    return {
        **totals, "tokens": tokens,
        "billed_cost": str(prices["reported_cost_usd"])
        if totals["model_calls"] and coverage["reported_cost_usd"] == totals["model_calls"] else None,
        **{field: str(amount) if coverage[field] else None for field, amount in prices.items()},
        "calls_reporting_cost": coverage["reported_cost_usd"],
        "calls_with_cost_estimates": coverage["estimated_cost_usd"],
    }


def usage_summary(directory: Path, identifier: str | None) -> dict:
    return summarize(read_records(directory, identifier))


def usage_cli(argv: list[str], default_directory: Path) -> int:
    from .sessions import session_id

    parser = argparse.ArgumentParser(prog="quark usage", description="Inspect or export native provider usage.")
    parser.add_argument("--usage-dir", type=Path, default=default_directory)
    parser.add_argument("--session", help="Filter by saved native session.")
    parser.add_argument("--since", help="Filter since YYYY-MM-DD UTC or a timezone-aware ISO timestamp.")
    parser.add_argument("--group-by", choices=tuple(GROUP_FIELDS), help="Aggregate by a recorded dimension.")
    parser.add_argument("--format", choices=("json", "jsonl", "csv"), default="json")
    args = parser.parse_args(argv)
    identifier = session_id(args.session) if args.session is not None else None
    since = timestamp(args.since) if args.since is not None else None
    records = read_records(args.usage_dir, identifier, since)
    if args.format == "jsonl":
        if args.group_by:
            parser.error("--group-by is not available with raw JSONL export")
        for record in records:
            print(json.dumps(record))
        return 0
    if args.group_by:
        groups = defaultdict(list)
        field = GROUP_FIELDS[args.group_by]
        for record in records:
            value = record.get(field)
            groups[value if isinstance(value, str) and value else "unknown"].append(record)
        rows = [{"group": key, **summarize(values)} for key, values in sorted(groups.items())]
    else:
        rows = [{"group": "total", **summarize(records)}]
    if args.format == "json":
        print(json.dumps({"group_by": args.group_by, "rows": rows}, indent=2))
    else:
        columns = [
            "group", "model_calls", "tool_calls", "failed_model_calls", "billed_cost",
            "reported_cost_usd", "estimated_cost_usd", "calls_reporting_cost", "calls_with_cost_estimates",
        ]
        writer = csv.writer(sys.stdout)
        writer.writerow(columns + [f"{name}_{metric}" for name in TOKEN_FIELDS
                                    for metric in ("reported_total", "calls_reporting")])
        for row in rows:
            # Literal spreadsheet formulas should not be interpreted when
            # a model identifier is opened in a spreadsheet.
            label = row["group"]
            group = "'" + label if label.lstrip().startswith(("=", "+", "-", "@")) else label
            writer.writerow([group, *(row[key] for key in columns[1:]),
                             *(row["tokens"][name][metric] for name in TOKEN_FIELDS
                               for metric in ("reported_total", "calls_reporting"))])
    return 0
