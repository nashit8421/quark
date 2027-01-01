"""Scoped Kweo browser operations for a native turn and the user CLI."""

import argparse
import json
import os
import plistlib
import re
import stat
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from uuid import uuid4
from xml.parsers.expat import ExpatError

from .kweo import Kweo, KweoError, PROVENANCE, RESPONSE_LIMIT, UNCERTAIN, api_id, list_field, object_field, workflow_ref


PAGE_TEXT_LIMIT = 8000
ELEMENT_LIMIT = 40
TARGET_LIFETIME = 120
SETUP_URL = "https://kweo.ai/#get"
SETUP_GUIDE = (
    "Open Kweo Settings → Developers, enable the API, and create a dedicated key. "
    "Reference the key through a local environment variable with --browser-key-env."
)
LAUNCH_CHECKS = 7
SENSITIVE_CONTROL = re.compile(
    r"password|passcode|passkey|captcha|one.time|verification code|security code|security question|"
    r"credit card|card number|cvv|api key|secret|recovery code|authenticator|\b[2m]fa\b|sign ?in|log ?in",
    re.IGNORECASE,
)
Approve = Callable[[str, dict], bool]
ChooseBrowser = Callable[[dict], str | None]


@dataclass(frozen=True)
class InstalledKweo:
    path: Path
    version: str | None
    command: tuple[str, ...]


def find_local_kweo() -> InstalledKweo | None:
    """Check known installation paths only; no profile or credential discovery."""
    if sys.platform == "darwin":
        for app in (Path("/Applications/kweo.app"), Path.home() / "Applications/kweo.app"):
            if not app.is_dir():
                continue
            try:
                with (app / "Contents/Info.plist").open("rb") as source:
                    info = plistlib.loads(source.read(RESPONSE_LIMIT + 1))
            except (OSError, ValueError, plistlib.InvalidFileException, RecursionError, ExpatError):
                continue
            if not isinstance(info, dict) or info.get("CFBundleIdentifier") != "ai.kweo.browser":
                continue
            version = info.get("CFBundleShortVersionString")
            version = version if isinstance(version, str) and re.fullmatch(r"\d[\w.+-]{0,32}", version) else None
            return InstalledKweo(app, version, ("/usr/bin/open", "-g", "-a", str(app)))
    elif sys.platform.startswith("linux"):
        for app in (Path("/opt/kweo/kweo-desktop"), Path("/usr/bin/kweo-desktop")):
            if app.is_file() and os.access(app, os.X_OK):
                return InstalledKweo(app, None, (str(app),))
    elif sys.platform == "win32":
        for variable, folder in (("LOCALAPPDATA", "Programs"), ("ProgramFiles", "")):
            base = os.environ.get(variable)
            if base and Path(base).is_absolute():
                app = Path(base) / folder / "kweo/kweo.exe"
                if app.is_file():
                    return InstalledKweo(app, None, (str(app),))
    return None


def open_local_desktop_url(url: str) -> None:
    """Ask the OS to open one HTTP(S) URL; never return a browser tab handle."""
    url = browser_url(url)
    try:
        if sys.platform == "win32":
            os.startfile(url)  # type: ignore[attr-defined]
        else:
            executable = {"darwin": "/usr/bin/open", "linux": "/usr/bin/xdg-open"}.get(sys.platform)
            if not executable:
                raise ValueError("Opening the default desktop browser is unavailable on this platform.")
            subprocess.run([executable, url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=10, check=True)
    except (OSError, subprocess.SubprocessError):
        raise ValueError("The operating system did not confirm opening the URL." + UNCERTAIN) from None


def launch_local_kweo(app: InstalledKweo) -> None:
    try:
        standard_io = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        if sys.platform == "darwin":
            subprocess.run(app.command, **standard_io, timeout=10, check=True)
        elif sys.platform == "win32":
            subprocess.Popen(app.command, **standard_io, creationflags=subprocess.DETACHED_PROCESS)
        else:
            subprocess.Popen(app.command, **standard_io, start_new_session=True)
    except (OSError, subprocess.SubprocessError):
        raise ValueError("The operating system did not confirm launching Kweo." + UNCERTAIN) from None


def terminal_browser_choice(request: dict) -> str | None:
    """Read a real terminal choice; an absent or invalid reply authorizes nothing."""
    options = request["choices"]
    try:
        with open("/dev/tty", encoding="utf-8") as reply, open("/dev/tty", "w", encoding="utf-8") as terminal:
            if request.get("pending_url"):
                print(f"Requested URL: {json.dumps(request['pending_url'])}", file=terminal)
            detail = request.get("detail")
            if detail is None:
                if request["availability"] == "authorized":
                    detail = "The configured Kweo key or API version does not support opening pages."
                elif request["installed_at_known_path"]:
                    detail = "Kweo is installed; select a developer API key to connect Quark."
                else:
                    detail = "Quark did not find Kweo at a standard installation path."
            print(detail, file=terminal)
            for name, option in options.items():
                target = option.get("app") or option.get("url")
                suffix = f" ({json.dumps(target)})" if target else ""
                print(f"  {name}: {option['description']}{suffix}", file=terminal)
            print("Choose [cancel]: ", end="", file=terminal, flush=True)
            choice = reply.readline().strip().lower()
            return choice if choice in options else "cancel"
    except OSError:
        return None


def browser_url(url) -> str:
    if (
        not isinstance(url, str) or not url or len(url) > 2048
        or any(not c.isprintable() or c.isspace() for c in url) or "\\" in url
    ):
        raise ValueError("Expected a browser URL.")
    try:
        parsed = urlsplit(url)
        parsed.port
        valid = parsed.scheme in {"http", "https"} and parsed.hostname and parsed.username is None
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Only HTTP(S) URLs without embedded credentials can be opened or read.")
    return url


def authorize(approve: Approve, action: str, details: dict) -> None:
    if not approve(action, {**PROVENANCE, **details}):
        raise ValueError(f"{action} was not authorized.")


def plain(value, length: int) -> str:
    return value[:length] if isinstance(value, str) else ""


def visible_text(value, length: int) -> str:
    return "".join(character if character.isprintable() else " " for character in plain(value, length))


@dataclass(frozen=True)
class Control:
    id: str
    name: str
    role: str
    kind: str
    clickable: bool
    editable: bool
    disabled: bool

    @classmethod
    def from_row(cls, row: dict):
        return cls(
            plain(row.get("id"), 129), plain(row.get("name"), 301),
            plain(row.get("role"), 65), plain(row.get("type"), 65),
            row.get("clickable") is True, row.get("editable") is True, row.get("disabled") is True,
        )

    @property
    def can_target(self) -> bool:
        return (
            0 < len(self.id) <= 128 and self.id.isprintable()
            and 0 < len(self.name.strip()) <= 300 and 0 < len(self.role) <= 64 and len(self.kind) <= 64
            and self.name.isprintable() and self.role.isprintable()
            and (not self.kind or self.kind.isprintable())
            and not self.disabled
            and not SENSITIVE_CONTROL.search(" ".join((self.name, self.role, self.kind)))
            and self.kind.lower() != "file"
            and (self.clickable or self.editable or self.role.lower() in {"combobox", "listbox"})
        )


@dataclass(frozen=True)
class Targets:
    url: str
    expires: float
    controls: dict[str, Control]


class Browser(Kweo):
    def __init__(self, browser_key: str | None, no_redirects=None, *, browser_actions: bool = False):
        super().__init__(browser_key, no_redirects)
        self.browser_actions = browser_actions
        self.browser_tabs: set[str] = set()
        self.requested_urls: dict[str, str] = {}
        self.targets: dict[str, Targets] = {}
        self.setup_offered = False

    def connection_status(self, app: InstalledKweo | None) -> dict:
        result = {**PROVENANCE, "default_provider": "Kweo", "installed_at_known_path": app is not None,
                  "installed_version": app.version if app else None, "setup_url": SETUP_URL,
                  "setup_guide": SETUP_GUIDE, "key_configured": bool(self.browser_key),
                  "quark_tab_actions_enabled": bool(self.browser_key and self.browser_actions)}
        if not self.browser_key:
            return {**result, "availability": "key_required"}
        try:
            status = self.version_status()
        except KweoError as exc:
            return {**result, "availability": exc.kind, "detail": str(exc)}
        except ValueError as exc:
            return {**result, "availability": "unrecognized_api", "detail": str(exc)}
        return {**result, **status, "availability": "authorized"}

    @staticmethod
    def can_open(status: dict, url: str | None) -> bool:
        return (
            status["availability"] == "authorized" and status["features"]["browse"] != "unsupported_version"
            and (url is None or status["features"]["browse"] != "permission_required")
        )

    def resolve(self, approve: Approve, choose: ChooseBrowser | None, *,
                url: str | None = None, purpose: str = "browse", provider: str | None = None) -> dict:
        if purpose not in ("open", "browse") or provider not in (None, "kweo", "system"):
            raise ValueError("Expected purpose open or browse, and provider kweo or system.")
        if url is not None:
            url = browser_url(url)
        if provider == "system":
            if not url or purpose != "open":
                raise ValueError("The system browser can only be used for a one-off open-URL request.")
            approve_details = {"provider": "system", "host": "local desktop", "url": url, "opens_url_only": True}
            authorize(approve, "browser_open_system", approve_details)
            return self.system_open(url)
        app = find_local_kweo()
        status = self.connection_status(app)
        if self.can_open(status, url):
            return self.open_tab(url, approve) if url else {**status, "status": "connected"}
        return self.browser_setup(status, app, approve, choose, url=url, allow_system=purpose == "open" and not provider)

    @staticmethod
    def system_open(url: str) -> dict:
        open_local_desktop_url(url)
        return {"provider": "system", "host": "local desktop", "requested_url": url,
                "status": "system browser launch requested; page load not verified", "one_off": True}

    def browser_setup(self, status: dict, app: InstalledKweo | None, approve: Approve, choose: ChooseBrowser | None,
                      *, url: str | None, allow_system: bool) -> dict:
        choices = {}
        if app is not None:
            choices["launch"] = {"description": "Open the installed Kweo application.", "app": str(app.path)}
        old_version = app and app.version and re.match(r"\d+", app.version)
        if not app or (old_version and int(old_version.group()) < 5):
            choices["setup"] = {"description": "Open Kweo’s official download page for manual setup.",
                                "url": SETUP_URL}
        if url and allow_system:
            choices["system"] = {"description": "Open this URL once in the system browser.",
                                 "url": url, "opens_url_only": True}
        choices["cancel"] = {"description": "Take no desktop action."}
        pending = {**status, "status": "setup_required", "pending_url": url,
                   "options": [choice for choice in choices if choice != "cancel"]}
        if not choose or self.setup_offered:
            return pending
        self.setup_offered = True
        selected = choose({**pending, "choices": choices})
        if selected == "cancel":
            return {**pending, "status": "cancelled"}
        if selected not in choices:
            return pending
        if selected == "system":
            return self.system_open(url)
        if selected == "setup":
            open_local_desktop_url(SETUP_URL)
            return {**pending, "status": "official setup page requested; manual setup required"}
        if selected != "launch" or app is None:
            return pending
        launch_local_kweo(app)
        if not self.browser_key:
            return {**pending, "status": "Kweo launch requested; authorize the developer API to continue"}
        for attempt in range(LAUNCH_CHECKS):
            status = self.connection_status(app)
            if self.can_open(status, url):
                return self.open_tab(url, approve) if url else {**status, "status": "connected"}
            # Retry only a read-only connection check during startup. Never repeat navigation.
            if status["availability"] != "not_listening" or attempt + 1 == LAUNCH_CHECKS:
                break
            time.sleep(0.5)
        return {**pending, **status, "status": "Kweo launch requested; developer API not ready"}

    def open_tab(self, url: str, approve: Approve) -> dict:
        url = browser_url(url)
        authorize(approve, "browser_open", {"url": url, "opens_foreground_tab": True})
        response = self.kweo("/tabs", {"url": url, "foreground": True, "wait": False})
        try:
            tab = api_id(object_field(response, "tab").get("id"), "tab ID")
        except ValueError:
            raise ValueError("Kweo did not return a usable tab ID." + UNCERTAIN) from None
        self.browser_tabs.add(tab)
        self.requested_urls[tab] = url
        return {**PROVENANCE, "tab": tab, "requested_url": url, "status": "opened; page load not verified"}

    def owned_path(self, tab: str) -> str:
        if not isinstance(tab, str) or tab not in self.browser_tabs:
            raise ValueError("Only tabs opened in this turn can be used.")
        return f"/tabs/{tab}"

    def page_url(self, tab: str) -> str:
        info = object_field(self.kweo(self.owned_path(tab)), "tab")
        if info.get("id") != tab:
            raise ValueError("Kweo did not confirm the expected tab.")
        try:
            return browser_url(info.get("url"))
        except ValueError:
            raise ValueError("The Kweo tab is closed, still loading, or has no supported page URL.") from None

    def read_text(self, tab: str, approve: Approve, find: str | None = None) -> dict:
        path = self.owned_path(tab)
        if find is not None and (not isinstance(find, str) or len(find) > 200 or not find.isprintable()):
            raise ValueError("Expected a short text filter.")
        query = {"max_chars": PAGE_TEXT_LIMIT}
        if find is not None:
            query["find"] = find
        requested = self.requested_urls[tab]
        details = {"tab": tab, "url": requested, "shares_visible_text_with_model": True}
        authorize(approve, "browser_read", details)
        response = self.kweo(f"{path}/text?{urlencode(query)}")
        text, url = response.get("text"), response.get("url")
        if not isinstance(text, str):
            raise ValueError("Kweo did not return visible page text.")
        if url is not None:
            url = browser_url(url)
            if url != requested:
                authorize(approve, "browser_read", {**details, "url": url, "requested_url": requested})
        else:
            authorize(approve, "browser_read", {**details, "url": None, "requested_url": requested,
                                                "page_url_unverified": True})
        return {**PROVENANCE, "tab": tab, "text": text[:PAGE_TEXT_LIMIT], "url": url,
                "requested_url": requested, "page_url_reported": url is not None,
                "untrusted_page_data": True}

    def observe(self, tab: str, approve: Approve, links: bool = False) -> dict:
        kind = "links" if links else "elements"
        self.owned_path(tab)
        if not links:
            self.targets.pop(tab, None)
        url = self.page_url(tab)
        authorize(approve, f"browser_{kind}", {"tab": tab, "url": url, "shares_page_data_with_model": kind})
        rows = self.page_rows(tab, url, kind)
        result = {**PROVENANCE, "tab": tab, "url": url, "untrusted_page_data": True, "limit": ELEMENT_LIMIT}
        if links:
            result["links"] = [{"text": visible_text(row.get("text"), 300), "url": plain(row.get("url"), 2048)}
                               for row in rows]
            return result
        controls = [Control.from_row(row) for row in rows]
        counts = Counter(control.id for control in controls)
        handles = {}
        elements = []
        for control in controls:
            row = {"name": visible_text(control.name, 300), "role": visible_text(control.role, 64),
                   "clickable": control.clickable,
                   "editable": control.editable, "disabled": control.disabled}
            if self.browser_actions and control.can_target and counts[control.id] == 1:
                handle = uuid4().hex
                handles[handle] = control
                row["target"] = handle
            elements.append(row)
        self.targets[tab] = Targets(url, time.monotonic() + TARGET_LIFETIME, handles)
        return {**result, "elements": elements}

    def page_rows(self, tab: str, url: str, kind: str) -> list[dict]:
        query = f"limit={ELEMENT_LIMIT}"
        if kind == "elements":
            query = "interactive=1&" + query
        # Kweo does not document an atomic document-generation check. Bracket
        # the observation with tab checks and use only the provider's stable ID.
        if self.page_url(tab) != url:
            raise ValueError("The Kweo page changed. Read the page again before proceeding.")
        response = self.kweo(f"{self.owned_path(tab)}/{kind}?{query}")
        if response.get("url", url) != url or self.page_url(tab) != url:
            raise ValueError("The Kweo page changed. Read the page again before proceeding.")
        rows = list_field(response, kind)
        if len(rows) > ELEMENT_LIMIT:
            raise ValueError("Kweo returned too many items to verify the observation safely.")
        return [row for row in rows if isinstance(row, dict)]

    def tab_action(self, action: str, tab: str, approve: Approve, url: str | None = None) -> dict:
        path = self.owned_path(tab)
        if action == "close" and not self.browser_actions:
            raise ValueError("Browser actions must be enabled by the user.")
        current = self.page_url(tab)
        details = {"tab": tab, "current_url": current}
        if action == "navigate":
            details["url"] = browser_url(url)
        authorize(approve, f"browser_{action}", details)
        if self.page_url(tab) != current:
            raise ValueError("The Kweo page changed before the approved action.")
        self.targets.pop(tab, None)
        if action == "close":
            self.kweo(path, method="DELETE")
            self.browser_tabs.remove(tab)
            self.requested_urls.pop(tab, None)
        elif action == "navigate":
            self.kweo(f"{path}/navigate", {"url": url, "wait": False})
            self.requested_urls[tab] = url
        else:
            self.kweo(f"{path}/focus", {})
        return {**PROVENANCE, "tab": tab, "action": action, "status": "request accepted; effect not verified"}

    def control_action(self, action: str, tab: str, handle: str, approve: Approve, value: str | None = None) -> dict:
        path = self.owned_path(tab)
        if not self.browser_actions:
            raise ValueError("Browser actions must be enabled by the user.")
        observation = self.targets.get(tab)
        control = observation.controls.get(handle) if observation and isinstance(handle, str) else None
        if control is None or time.monotonic() >= observation.expires:
            raise ValueError("Stale or unknown browser target. Read the page elements again.")
        if action == "click":
            if not control.clickable:
                raise ValueError("The observed browser target is not clickable.")
            body = {"id": control.id, "double": False}
        else:
            if not isinstance(value, str) or len(value) > 2000 or (value and not value.isprintable()):
                raise ValueError("Expected printable field text or an option label.")
            if action == "type" and control.editable:
                body = {"target": {"id": control.id}, "value": value, "submit": False, "clear": True}
            elif action == "select" and control.role.lower() in {"combobox", "listbox"} and value:
                body = {"target": {"id": control.id}, "option": value}
            else:
                raise ValueError("The observed browser target does not support this operation.")
        details = {"tab": tab, "url": observation.url, "target": {"name": control.name, "role": control.role}}
        if value is not None:
            details["value"] = value
        authorize(approve, f"browser_{action}", details)
        self.targets.pop(tab, None)
        if time.monotonic() >= observation.expires:
            raise ValueError("Browser target expired during approval. Read the page elements again.")
        rows = self.page_rows(tab, observation.url, "elements")
        matches = [Control.from_row(row) for row in rows if row.get("id") == control.id]
        if matches != [control]:
            raise ValueError("Browser target changed or is ambiguous. Read the page elements again.")
        self.kweo(f"{path}/{action}", body)
        return {**PROVENANCE, "tab": tab, "observed_url": observation.url, "action": action,
                "status": "request accepted; effect not verified"}


def read_workflow(path: Path) -> str:
    if path.suffix.lower() not in {".yaml", ".yml"} or not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("Choose a regular Kweo workflow YAML file.")
    with path.open("rb") as source:
        data = source.read(RESPONSE_LIMIT + 1)
    if len(data) > RESPONSE_LIMIT or not data.strip():
        raise ValueError("The workflow YAML must be nonempty and at most 128 KiB.")
    return data.decode("utf-8")


def workflow_summary(row: dict) -> dict:
    summary = {key: row[key] for key in ("id", "name", "version") if key in row}
    schedule, trigger = row.get("schedule"), row.get("trigger")
    if isinstance(schedule, str):
        summary["schedule"] = {"cron": schedule}
    if isinstance(schedule, dict):
        summary["schedule"] = {key: schedule[key] for key in ("cron", "enabled", "timezone") if key in schedule}
    if isinstance(trigger, dict) and isinstance(trigger.get("kind"), str):
        summary["trigger"] = {"kind": trigger["kind"]}
    return summary


def workflow_cli(browser: Browser, args: argparse.Namespace, approve: Approve):
    command = args.workflow_command
    policy = f"browser_workflow_{command}"
    browser.require_workflows()
    if command == "list":
        authorize(approve, policy, {"shows_saved_workflows": True})
        workflows = list_field(browser.kweo("/workflows"), "workflows")
        return {**PROVENANCE, "schedule_owner": "Kweo",
                "workflows": [workflow_summary(row) for row in workflows if isinstance(row, dict)]}
    if command == "routines":
        authorize(approve, policy, {"shows_saved_routines": True})
        routines = list_field(browser.kweo("/routines"), "routines")
        return {**PROVENANCE, "schedule_owner": "Kweo",
                "routines": [workflow_summary(row) for row in routines if isinstance(row, dict)]}
    if command in {"validate", "import"}:
        source = args.file.expanduser()
        yaml = read_workflow(source)
        details = {"file": str(source), "yaml": yaml}
        authorize(approve, "browser_workflow_validate", details)
        validation = browser.kweo("/workflows/validate", {"yaml": yaml})
        if command == "validate":
            return {**PROVENANCE, "validation": validation}
        if validation.get("ok") is not True:
            raise ValueError("Kweo did not validate the workflow; run workflow validate to inspect the report.")
        authorize(approve, policy, {**details, "creates_or_updates_in_kweo": True,
                                    "may_activate_kweo_schedules_or_triggers": True,
                                    "schedule_owner": "Kweo"})
        response = browser.kweo("/workflows", {"yaml": yaml, "upsert": True})
        try:
            workflow = object_field(response, "workflow")
        except ValueError:
            raise ValueError("Kweo did not confirm the imported workflow." + UNCERTAIN) from None
        return {**PROVENANCE, "workflow": workflow_summary(workflow),
                "created": response.get("created"), "schedule_owner": "Kweo"}
    if command in {"status", "cancel"}:
        run = api_id(args.run_id, "run ID")
        authorize(approve, policy, {"run_id": run, "shows_run_data": True})
        path = f"/workflow-runs/{run}"
        response = browser.kweo(path + "/stop", {}) if command == "cancel" else browser.kweo(path)
        return run_response(response, may_change=command == "cancel", expected_id=run)
    workflow = workflow_ref(args.workflow)
    path = f"/workflows/{workflow}"
    if command == "runs":
        authorize(approve, policy, {"workflow": args.workflow, "shows_run_status": True})
        runs = list_field(browser.kweo(path + "/runs"), "runs")
        return {**PROVENANCE, "workflow": args.workflow, "runs": [
            {"id": run.get("id") or run.get("task"), **{
                key: run[key] for key in ("status", "waiting_for", "started_at", "ended_at") if key in run
            }}
            for run in runs if isinstance(run, dict)
        ]}
    if command == "export":
        destination = args.output.expanduser() if args.output else None
        authorize(approve, policy, {"workflow": args.workflow, "output_file": str(destination) if destination else None,
                                    "shows_workflow_yaml": destination is None})
        yaml = browser.kweo(f"{path}?format=yaml", yaml=True)
        if destination is not None:
            with destination.open("x", encoding="utf-8", newline="") as output:
                output.write(yaml)
            return {**PROVENANCE, "workflow": args.workflow, "output_file": str(destination)}
        return {**PROVENANCE, "workflow": args.workflow, "yaml": yaml}
    params = json.loads(args.params)
    if not isinstance(params, dict):
        raise ValueError("Workflow parameters must be a JSON object.")
    authorize(approve, policy, {"workflow": args.workflow, "parameters": params,
                                "executes_saved_workflow": True, "shows_run_data": True})
    return run_response(browser.kweo(f"{path}/run", {"params": params}), may_change=True)


def run_response(response: dict, *, may_change: bool, expected_id: str | None = None) -> dict:
    run = response.get("run")
    if run is None and isinstance(response.get("runs"), list) and len(response["runs"]) == 1:
        run = response["runs"][0]
    try:
        run_id = api_id((run.get("id") or run.get("task")) if isinstance(run, dict) else None, "run ID")
        if expected_id is not None and run_id != expected_id:
            raise ValueError("Unexpected run ID.")
    except ValueError:
        raise ValueError("Kweo did not confirm the expected run." + (UNCERTAIN if may_change else "")) from None
    details = {key: run[key] for key in ("status", "waiting_for", "detail", "error", "output", "outputs",
                                       "result", "partial", "usage", "steps", "started_at", "ended_at",
                                       "progress", "progress_note") if key in run}
    return {**PROVENANCE, "usage_reported": run.get("usage") is not None, "run": {"id": run_id, **details}}


def agent_cli(browser: Browser, args: argparse.Namespace, approve: Approve) -> dict:
    if args.command == "agent":
        url = browser_url(args.url)
        goal = args.goal
        if not goal.strip() or len(goal) > 4000 or any(not char.isprintable() and char != "\n" for char in goal):
            raise ValueError("Expected a nonempty agent goal of at most 4000 characters.")
        goal += "\n\nPause for the user at login, CAPTCHA, or a Kweo permission prompt."
        authorize(approve, "browser_agent_start", {"goal": goal, "url": url, "runs_kweo_agent": True,
                                                   "kweo_agent_can_read_and_act": True})
        return run_response(browser.kweo("/agent/runs", {"goal": goal, "url": url}), may_change=True)
    run = api_id(args.run_id, "run ID")
    if args.command == "agent-resume":
        authorize(approve, "browser_agent_resume", {"run_id": run, "resumes_saved_goal": True,
                                                    "kweo_agent_can_read_and_act": True})
        return run_response(browser.kweo("/agent/runs", {"resume_from": run}), may_change=True)
    authorize(approve, "browser_agent_" + args.command.removeprefix("agent-"), {
        "run_id": run, "shows_run_data": True,
    })
    path = f"/agent/runs/{run}"
    cancel = args.command == "agent-cancel"
    response = browser.kweo(f"{path}/stop", {}) if cancel else browser.kweo(f"{path}?steps=1")
    return run_response(response, may_change=cancel, expected_id=run)


def follow_run(browser: Browser, family: str, run_id: str, timeout: int, approve: Approve) -> int:
    run_id = api_id(run_id, "run ID")
    if not 1 <= timeout <= 300:
        raise ValueError("Event inactivity timeout must be from 1 to 300 seconds.")
    if family == "workflow":
        browser.require_workflows()
    authorize(approve, f"browser_{family}_follow", {"run_id": run_id, "shows_live_run_data": True})
    path = "workflow-runs" if family == "workflow" else "agent/runs"
    try:
        with closing(browser.run_events(f"/{path}/{run_id}/events", timeout=timeout)) as events:
            for event, payload in events:
                run = payload.get("run")
                if isinstance(run, dict) and (run.get("id") or run.get("task")) not in (None, run_id):
                    raise ValueError("Kweo sent progress for an unexpected run ID.")
                print(json.dumps({**PROVENANCE, "run_id": run_id, "event": event, "data": payload}), flush=True)
                if event in ("end", "run.end") or payload.get("type") in ("end", "run.end"):
                    return 0
    except KeyboardInterrupt:
        print(f"Stopped following {run_id}; the Kweo run was not cancelled.", file=sys.stderr)
        return 130
    except ValueError as exc:
        raise ValueError(f"{exc} Use status to check the Kweo run; no cancellation was sent.") from None
    raise ValueError("The event stream closed before completion. Use status to check the Kweo run.")


def browser_cli(argv: list[str], *, approve: Approve, choose: ChooseBrowser | None = terminal_browser_choice) -> int:
    parser = argparse.ArgumentParser(prog="quark browser", description="Use the authorized local Kweo developer API.")
    parser.add_argument("--browser-key-env", "--key-env", default="KWEO_API_KEY",
                        help="Environment variable holding a Kweo key (default: KWEO_API_KEY).")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("connect").add_argument("provider", choices=("kweo",))
    commands.add_parser("status", help="Inspect the local installation and any explicitly configured key.")
    commands.add_parser("tabs")
    open_parser = commands.add_parser("open")
    open_parser.add_argument("url")
    open_parser.add_argument("--provider", choices=("kweo", "system"),
                             help="Use a provider for this open only.")
    agent = commands.add_parser("agent", help="Submit an explicitly approved goal to Kweo's agent.")
    agent.add_argument("goal")
    agent.add_argument("--url", required=True, help="Starting HTTP(S) URL for the agent.")
    for command in ("agent-status", "agent-cancel", "agent-resume"):
        commands.add_parser(command).add_argument("run_id")
    agent_follow = commands.add_parser("agent-follow", help="Print a live agent run's events as newline-delimited JSON.")
    workflows = commands.add_parser("workflow").add_subparsers(dest="workflow_command", required=True)
    workflows.add_parser("list")
    workflows.add_parser("routines")
    workflows.add_parser("runs").add_argument("workflow")
    workflow_follow = workflows.add_parser("follow", help="Print live workflow events as newline-delimited JSON.")
    for follow_parser in (agent_follow, workflow_follow):
        follow_parser.add_argument("run_id")
        follow_parser.add_argument("--timeout", type=int, default=60, help="Seconds allowed without data before exiting.")
    for command in ("import", "validate"):
        workflows.add_parser(command).add_argument("file", type=Path)
    for command in ("status", "cancel"):
        workflows.add_parser(command).add_argument("run_id")
    export = workflows.add_parser("export")
    export.add_argument("workflow")
    export.add_argument("--output", type=Path, help="Write a new YAML file.")
    execute = workflows.add_parser("run")
    execute.add_argument("workflow")
    execute.add_argument("--params", default="{}", help="Workflow arguments as a JSON object.")
    args = parser.parse_args(argv)
    key = os.environ.get(args.browser_key_env)
    if not key and args.command not in {"status", "connect", "open"}:
        print(f"quark browser: set {args.browser_key_env} to an authorized Kweo developer API key.", file=sys.stderr)
        return 1
    browser = Browser(key)
    try:
        if args.command == "status":
            result = browser.connection_status(find_local_kweo())
        elif args.command == "connect":
            result = browser.resolve(approve, choose, provider="kweo")
        elif args.command == "tabs":
            authorize(approve, "browser_tabs", {"shows_existing_tab_urls_and_titles": True})
            rows = list_field(browser.kweo("/tabs"), "tabs")
            result = {**PROVENANCE, "tabs": [
                {key: row[key] for key in ("id", "url", "title", "active", "focused") if key in row}
                for row in rows if isinstance(row, dict)
            ]}
        elif args.command == "open":
            result = browser.resolve(approve, choose, url=args.url, purpose="open", provider=args.provider)
        elif args.command == "agent-follow":
            return follow_run(browser, "agent", args.run_id, args.timeout, approve)
        elif args.command == "workflow" and args.workflow_command == "follow":
            return follow_run(browser, "workflow", args.run_id, args.timeout, approve)
        elif args.command.startswith("agent"):
            result = agent_cli(browser, args, approve)
        else:
            result = workflow_cli(browser, args, approve)
        print(json.dumps(result, indent=2))
        return 1 if result.get("status") == "setup_required" else 0
    except (ValueError, OSError, RecursionError) as exc:
        print(f"quark browser: {exc}", file=sys.stderr)
        return 1
