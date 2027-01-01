import curses
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass

from .terminal import terminal_text


@dataclass(frozen=True)
class Entry:
    title: str
    subtitle: str
    details: tuple[str, ...]
    identifier: str | None = None


PANELS = ("Native", "Terminals", "SSH", "Jobs", "Usage")


def display(value) -> str:
    return terminal_text(str(value)).replace("\n", " ").replace("\t", " ")


def terminal_rows(snapshot: dict) -> dict[str, list[Entry]]:
    native = [
        Entry(
            display(row["workspace"]), display(row["model"]),
            (f"Session: {row['id']}", f"Workspace: {row['workspace']}", f"Model: {row['model']}",
             f"Endpoint: {row['endpoint']}", f"Saved: {row['updated']} UTC"),
            row["id"],
        )
        for row in snapshot["native_sessions"]
    ]
    supervisor = snapshot["supervisor"]
    observed = supervisor["observed"]
    terminals = [
        Entry(
            display(row["name"]), f"{row['kind']} · {row['status']}" if observed else "status unverified",
            (f"Terminal: {row['id']}", f"Engine: {row['kind']}", f"Directory: {row['cwd']}",
             f"{'Status' if observed else 'Last observed'}: {row['status']}",
             f"Exit code: {row.get('exit_code') if row.get('exit_code') is not None else 'unknown'}"),
            row["id"],
        )
        for row in supervisor.get("terminals", supervisor.get("last_observed", []))
    ]
    ssh = [
        Entry(
            display(row["name"]), f"{row['host']} · cached {row['state']}",
            (f"Session: {row['id']}", f"Host: {row['host']}",
             f"Remote directory: {row.get('path') or 'login default'}",
             f"Backend: {row['backend_id']}", f"Cached state: {row['state']}",
             f"Last seen: {row.get('last_seen') or 'unknown'}",
             f"Checked at: {row.get('checked') or 'not yet'}"),
            row["id"],
        )
        for row in snapshot["ssh_sessions_cached"]
    ]
    jobs = [
        Entry(
            display(row["name"]), "scheduled" if row["enabled"] else "inactive",
            (f"Job: {row['id']}", f"Name: {row['name']}", f"Next scheduled: {row['next_at'] or 'none'}",
             f"Revision: {row.get('revision', 'unknown')}"),
            row["id"],
        )
        for row in snapshot["jobs"]
    ]
    usage = snapshot["usage"]
    usage_rows = [
        Entry(
            "Model requests", str(usage["model_calls"]),
            (f"Model requests: {usage['model_calls']}", f"Failed model requests: {usage['failed_model_calls']}",
             f"Tool calls: {usage['tool_calls']}", f"Reported total cost (USD): {usage['billed_cost'] or 'unknown'}",
             f"Estimated cost (USD, where rated): {usage.get('estimated_cost_usd') or 'unknown'}",
             "Source: native provider usage logs"),
        ),
        *[
            Entry(
                field.replace("_", " "), str(record["reported_total"])
                if record["reported_total"] is not None else "unknown",
                (f"Metric: {field}", f"Calls reporting: {record['calls_reporting']}",
                 f"Total model requests: {usage['model_calls']}", "Totals include reported values only."),
            )
            for field, record in usage["tokens"].items()
        ],
    ]
    return dict(zip(PANELS, (native, terminals, ssh, jobs, usage_rows)))


def select_entry(snapshot: Callable[[], dict], start_panel: str = "Native") -> tuple[str, str] | None:
    if not sys.stdin.isatty() or not sys.stdout.isatty() or not os.environ.get("TERM"):
        raise ValueError("The dashboard requires an interactive terminal.")

    def screen(window) -> tuple[str, str] | None:
        panel_index, cursor = PANELS.index(start_panel), 0
        query, status = "", ""
        input_filter = False
        rows_by_panel = terminal_rows(snapshot())
        while True:
            panel = PANELS[panel_index]
            rows = [
                row for row in rows_by_panel[panel]
                if query.casefold() in " ".join((row.title, row.subtitle, *row.details)).casefold()
            ]
            cursor = min(cursor, max(0, len(rows) - 1))
            window.erase()
            height, width = window.getmaxyx()

            def write(y: int, x: int, text: str, limit: int, style: int = curses.A_NORMAL) -> None:
                if limit <= 0 or not 0 <= y < height or not 0 <= x < width:
                    return
                try:
                    window.addnstr(y, x, display(text), min(limit, width - x - 1), style)
                except curses.error:
                    # A wide glyph may occupy more terminal cells than its character count.
                    pass

            if height < 7 or width < 38:
                write(0, 0, "QUARK: resize the terminal or press q", width - 1)
            else:
                write(0, 0, "QUARK  /  " + "  ".join(
                    f"[{name}]" if name == panel else name for name in PANELS
                ), width - 1, curses.A_BOLD)
                write(1, 0, "Tab: section   ↑↓: select   Enter: open   /: search   r: refresh   q: exit", width - 1)
                write(2, 0, (f"Search: {query}" if query or input_filter else status), width - 1)

                visible = height - 5
                first = max(0, cursor - visible + 1)
                left = width // 2 if width >= 80 else width
                for offset, row in enumerate(rows[first:first + visible]):
                    label = f"{row.title}  {row.subtitle}"
                    style = curses.A_REVERSE if first + offset == cursor else curses.A_NORMAL
                    write(4 + offset, 0, label, left - 2, style)
                if not rows:
                    write(4, 0, "No matching records." if query else "Nothing to show.", left - 2)
                elif left < width:
                    for offset, detail in enumerate(rows[cursor].details[:visible]):
                        write(4 + offset, left, detail, width - left - 1)

            window.refresh()
            try:
                key = window.get_wch()
            except curses.error:
                continue
            if input_filter:
                if key == "\x1b":
                    query, input_filter = "", False
                elif key in ("\n", "\r", curses.KEY_ENTER):
                    input_filter = False
                elif key in ("\x7f", "\b", curses.KEY_BACKSPACE):
                    query = query[:-1]
                elif isinstance(key, str) and key.isprintable() and len(query) < 150:
                    query += key
                cursor = 0
                continue
            if key in ("q", "\x1b"):
                return None
            if key in ("\n", "\r", curses.KEY_ENTER) and rows:
                selected = rows[cursor]
                if selected.identifier is not None:
                    return panel, selected.identifier
            elif key in ("\t", curses.KEY_RIGHT, curses.KEY_BTAB, curses.KEY_LEFT):
                direction = -1 if key in (curses.KEY_BTAB, curses.KEY_LEFT) else 1
                panel_index = (panel_index + direction) % len(PANELS)
                cursor, query = 0, ""
            elif key in ("k", curses.KEY_UP):
                cursor = max(0, cursor - 1)
            elif key in ("j", curses.KEY_DOWN):
                cursor = min(cursor + 1, max(0, len(rows) - 1))
            elif key == "/":
                input_filter = True
            elif key == "r":
                rows_by_panel = terminal_rows(snapshot())
                status = "Refreshed"

    try:
        return curses.wrapper(screen)
    except curses.error as exc:
        raise ValueError("The terminal could not initialize the dashboard. Use --overview.") from exc
