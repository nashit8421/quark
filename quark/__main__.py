import argparse
import json
import os
import socket
import sqlite3
import sys
import tempfile
import tomllib
from contextlib import nullcontext
from copy import copy
from pathlib import Path

from .credentials import resolve_key
from .dashboard import select_entry
from .desktop import DesktopCapabilities, desktop_cli
from .models import models_cli
from .native import RunError, completion_url, discover_models, run
from .routing import ProviderTarget, Rate, RoutingPolicy, usd_amount
from .sandbox import macos_sandbox_available
from .sessions import Sessions, session_id
from .speech import record_local_transcript, record_transcript, speak
from .supervisor import send as supervisor_request
from .supervisor import supervisor_cli
from .terminal import claude, codex, mux_cli, ssh, terminal_text
from .usage import usage_cli, usage_summary
from .worktrees import add_worktree, workspace_diff, worktrees_cli


STATE_HOME = Path.home() / ".local/state/quark"
PERMISSIONS = ("read-only", "ask", "scoped")
EFFORTS = ("low", "medium", "high")
NATIVE_PREFERENCES = (
    "effort", "auto", "advanced_model", "advanced_effort", "fallback_model",
    "advanced_profile", "fallback_profile", "max_output_tokens", "token_budget", "turn_seconds",
    "usd_budget", "model_rates",
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="quark", description="Quark terminal workstation.")
    parser.add_argument("task", nargs="?", help="Describe the coding task in your own words.")
    parser.add_argument("--engine", choices=("native", "claude-code", "codex", "ssh"), default="native")
    parser.add_argument("--workspace", type=Path, help="Directory the model may read.")
    parser.add_argument("--worktree", help="Create a named isolated Git worktree for a new native session.")
    parser.add_argument("--endpoint", help="OpenAI-compatible base URL, including /v1 if used.")
    parser.add_argument("--model", help="Model ID served by the endpoint.")
    parser.add_argument("--fallback-model", action="append", help="Permitted fallback model on the same endpoint.")
    parser.add_argument("--advanced-model", help="Permitted same-endpoint model for more demanding turns.")
    parser.add_argument("--advanced-profile", help="Named alternative provider profile for more demanding turns.")
    parser.add_argument("--fallback-profile", action="append", help="Named alternative provider profile for unavailability.")
    parser.add_argument("--advanced-effort", choices=EFFORTS, help="Preferred effort for the advanced model.")
    parser.add_argument("--auto", action=argparse.BooleanOptionalAction,
                        help="Use permitted advanced routes and availability fallbacks with approval for provider changes.")
    parser.add_argument("--discover-models", action="store_true", help="List advertised model IDs without starting a turn.")
    parser.add_argument("--api-key-env", help="Name of the environment variable containing the endpoint key.")
    parser.add_argument("--api-key-ref", help="Endpoint credential reference: env:VARIABLE or keychain:SERVICE.")
    parser.add_argument("--max-calls", type=int, default=8, help="Maximum model requests (default: 8).")
    parser.add_argument("--max-output-tokens", type=int, help="Token cap per model response (default: 2048).")
    parser.add_argument("--token-budget", type=int, help="Stop a turn when reported usage cannot be kept within the token budget.")
    parser.add_argument("--usd-budget", help="Per-turn USD limit estimated from configured rates and provider usage.")
    parser.add_argument("--input-usd-per-million", help="Input token price for the selected primary model.")
    parser.add_argument("--output-usd-per-million", help="Output token price for the selected primary model.")
    parser.set_defaults(model_rates=None)
    parser.add_argument("--turn-seconds", type=int, help="Time budget for starting native requests and tool actions.")
    parser.add_argument("--usage-dir", type=Path, default=STATE_HOME / "runs",
                        help="Directory for per-run JSONL usage logs.")
    parser.add_argument("--state-dir", type=Path, default=STATE_HOME / "registry")
    parser.add_argument("--profile", help="Named native endpoint/workspace profile.")
    parser.add_argument("--config", type=Path, default=Path.home() / ".config/quark/config.toml")
    parser.add_argument("--permissions", choices=PERMISSIONS, default="read-only")
    parser.add_argument("--sandbox-image", help="Trusted, locally installed Docker image with Bash and tar.")
    parser.add_argument("--sandbox-backend", choices=("macos", "docker"), help="Explicit isolated Bash backend.")
    parser.add_argument("--effort", choices=EFFORTS, help="Send reasoning effort to a compatible model.")
    parser.add_argument("--stream", action="store_true", help="Show text as it arrives from an SSE-capable endpoint.")
    parser.add_argument("--refine", action="store_true", help="Allow one review pass within the same model-call limit.")
    parser.add_argument("--browser-key-env", help="Environment variable holding a browse-scoped Kweo API key.")
    parser.add_argument("--browser-key-ref", help="Credential reference for the scoped Kweo API key.")
    parser.add_argument("--browser-actions", action="store_true", help="Allow individually approved changes to Quark-opened Kweo tabs.")
    parser.add_argument("--no-browser", action="store_true", help="Disable native browser capability discovery for this session.")
    parser.add_argument("--editor", help="Authorized macOS bundle ID or Linux .desktop ID for workspace launches.")
    parser.add_argument("--desktop-app", action="append", metavar="APP_ID",
                        help="Allow explicitly approved desktop observations/actions on this app in a local terminal.")
    parser.add_argument("--desktop-images", action="store_true",
                        help="Offer approved window screenshots to a vision-capable native model.")
    parser.add_argument("--chat", action="store_true", help="Start an interactive, saved native conversation.")
    parser.add_argument("--save-session", action="store_true", help="Save a one-shot native conversation.")
    parser.add_argument("--record", help="Record approved observations into this active workflow recording ID.")
    parser.add_argument("--resume", help="Resume a native or official Claude Code session by ID.")
    parser.add_argument("--list-sessions", action="store_true", help="List saved native sessions.")
    parser.add_argument("--dashboard", action="store_true", help="Open the unified terminal dashboard.")
    parser.add_argument("--overview", action="store_true", help="Summarize local agents, terminal status, SSH records and jobs.")
    parser.add_argument("--stats", action="store_true", help="Summarize logged usage; scope with --resume.")
    parser.add_argument("--chime", action="store_true", help="Ring the terminal bell after a successful turn.")
    parser.add_argument("--voice", help="Local system voice for playback.")
    parser.add_argument("--voice-rate", type=int, help="Playback speed in words per minute.")
    parser.add_argument("--speak-mode", choices=("off", "answer", "completion"), default="off")
    parser.add_argument("--stt-endpoint", help="OpenAI-compatible transcription base URL for /listen.")
    parser.add_argument("--stt-model", help="Model ID served by the transcription endpoint.")
    parser.add_argument("--stt-key-env", help="Name of the transcription API key's environment variable.")
    parser.add_argument("--stt-key-ref", help="Credential reference for the transcription endpoint.")
    parser.add_argument("--whisper-model", type=Path, help="Local whisper.cpp model for offline microphone transcription.")
    parser.add_argument("--microphone", default="default", help="AVFoundation or PulseAudio input, or alsa:DEVICE on Linux.")
    parser.add_argument("--allow-api-billing", action="store_true", help="Allow the delegated CLI's configured billing.")
    parser.add_argument("--headless", action="store_true", help="Use official structured output in a delegated CLI.")
    parser.add_argument("--host", help="OpenSSH host alias for the SSH engine.")
    parser.add_argument("--tmux", help="Attach to or create this remote tmux session.")
    return parser


def workspace_path(path: Path | None) -> Path:
    if path is None:
        raise ValueError("Specify --workspace or select a profile with a workspace.")
    root = path.expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Workspace must be a directory.")
    return root


def read_profile(config: Path, name: str) -> dict:
    with config.open("rb") as source:
        profiles = tomllib.load(source).get("profiles", {})
    profile = profiles.get(name) if isinstance(profiles, dict) else None
    if not isinstance(profile, dict):
        raise ValueError(f"No profile named {name}.")
    return profile


def select_profile(args: argparse.Namespace) -> None:
    if args.profile is None:
        return
    profile = read_profile(args.config, args.profile)
    if args.endpoint is not None and "endpoint" in profile:
        configured = profile["endpoint"]
        if not isinstance(configured, str) or completion_url(args.endpoint) != completion_url(configured):
            raise ValueError("Use a different profile rather than overriding its endpoint and credential scope.")
    settings = [
        "endpoint", "model", "workspace", "effort", "advanced_model", "advanced_effort", "advanced_profile",
        "sandbox_image", "sandbox_backend", "editor",
    ]
    for prefix in ("api", "browser"):
        pair = (f"{prefix}_key_env", f"{prefix}_key_ref")
        if all(getattr(args, key) is None for key in pair):
            settings.extend(pair)
    for key in settings:
        if getattr(args, key) is not None or key not in profile:
            continue
        if key in {"workspace", "model"} and (args.resume or args.dashboard):
            continue
        value = profile[key]
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Profile setting {key} must be a nonempty string.")
        if key in {"effort", "advanced_effort"} and value not in EFFORTS:
            raise ValueError("Invalid reasoning effort in profile.")
        if key == "sandbox_backend" and value not in {"macos", "docker"}:
            raise ValueError("Invalid sandbox backend in profile.")
        if key == "workspace":
            value = Path(value).expanduser()
            if not value.is_absolute():
                value = args.config.parent / value
        setattr(args, key, value)
    for setting in ("fallback_model", "fallback_profile"):
        if getattr(args, setting) is None and f"{setting}s" in profile:
            choices = profile[f"{setting}s"]
            if not isinstance(choices, list) or not all(isinstance(value, str) and value.strip() for value in choices):
                raise ValueError(f"Profile {setting}s must be a list of nonempty names.")
            setattr(args, setting, choices)
    for key in ("max_output_tokens", "token_budget", "turn_seconds", "auto"):
        if getattr(args, key) is not None or key not in profile:
            continue
        value = profile[key]
        expected = bool if key == "auto" else int
        if type(value) is not expected or (expected is int and value < 1):
            raise ValueError(f"Invalid {key} in profile.")
        setattr(args, key, value)
    if args.usd_budget is None and "usd_budget" in profile:
        args.usd_budget = str(usd_amount(profile["usd_budget"], "USD budget", positive=True))
    if "model_rates" in profile:
        args.model_rates = normalize_rates(profile["model_rates"])


def normalize_rates(rates) -> dict:
    if not isinstance(rates, dict):
        raise ValueError("Profile model_rates must be a table keyed by model ID.")
    for value in rates.values():
        Rate.parse(value)
    return rates


def provider_target(config: Path, name: str) -> ProviderTarget:
    profile = read_profile(config, name)
    for field in ("endpoint", "model"):
        if not isinstance(profile.get(field), str) or not profile[field].strip():
            raise ValueError(f"Provider profile {name!r} needs an endpoint and model.")
    keys = {field: profile.get(field) for field in ("api_key_env", "api_key_ref")}
    if any(value is not None and not isinstance(value, str) for value in keys.values()) or all(keys.values()):
        raise ValueError(f"Invalid credential reference for provider profile {name!r}.")
    effort = profile.get("effort")
    if effort is not None and effort not in EFFORTS:
        raise ValueError(f"Invalid reasoning effort for provider profile {name!r}.")
    rates = normalize_rates(profile.get("model_rates", {}))
    rate = Rate.parse(rates[profile["model"]]) if profile["model"] in rates else None
    return ProviderTarget(name, completion_url(profile["endpoint"]), profile["model"], effort, rate=rate, **keys)


def approve(name: str, arguments: dict) -> bool:
    try:
        with open("/dev/tty", "r", encoding="utf-8") as reply, open(
            "/dev/tty", "w", encoding="utf-8"
        ) as terminal:
            print(f"Approve {name}?\n{json.dumps(arguments, indent=2)}\n[y/N] ",
                  end="", file=terminal, flush=True)
            return reply.readline().strip().lower() == "y"
    except OSError:
        return False


def require_local_desktop_terminal() -> None:
    if (
        not sys.stdin.isatty() or not sys.stdout.isatty()
        or any(os.environ.get(name) for name in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "TMUX"))
    ):
        raise ValueError("Desktop controls require a directly attached local terminal outside SSH and tmux.")


def desktop_approval(name: str, arguments: dict) -> bool:
    require_local_desktop_terminal()
    return approve(name, arguments)


def workstation_overview(state_dir: Path, usage_dir: Path) -> dict:
    from .hosts import Hosts
    from .jobs import Jobs

    state = Sessions(state_dir)
    try:
        terminals = supervisor_request(state_dir, {"operation": "list"}, timeout=2)["terminals"]
        supervisor = {"observed": True, "terminals": terminals}
    except (ValueError, OSError) as exc:
        with state.connect() as connection:
            available = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'terminals' AND type = 'table'"
            ).fetchone()
            records = connection.execute("SELECT * FROM terminals ORDER BY updated DESC").fetchall() if available else []
        supervisor = {"observed": False, "last_observed": [dict(row) for row in records], "detail": str(exc)}
    return {
        "native_sessions": [dict(row) for row in state.list_sessions()],
        "supervisor": supervisor,
        "ssh_sessions_cached": Hosts(state_dir).list_sessions(),
        "jobs": Jobs(state).list_jobs(),
        "usage": usage_summary(usage_dir, None),
    }


def dashboard(args: argparse.Namespace) -> int:
    from .hosts import hosts_cli
    from .jobs import jobs_cli

    state_option = ["--state-dir", str(args.state_dir)]
    panel = "Native"
    while True:
        selected = select_entry(lambda: workstation_overview(args.state_dir, args.usage_dir), panel)
        if selected is None:
            return 0
        panel, identifier = selected
        pause = panel == "Jobs"
        try:
            if panel == "Native":
                resumed = copy(args)
                resumed.resume, resumed.chat, resumed.task = identifier, True, None
                native(resumed)
            elif panel == "Terminals":
                pause = supervisor_cli([*state_option, "attach", identifier], args.state_dir) != 0
            elif panel == "SSH":
                pause = hosts_cli([*state_option, "attach", identifier], args.state_dir) != 0
            elif panel == "Jobs":
                jobs_cli([*state_option, "history", identifier], args.state_dir)
        except (OSError, ValueError, RunError, sqlite3.Error) as exc:
            print(f"quark: {terminal_text(str(exc))}", file=sys.stderr)
            pause = True
        except KeyboardInterrupt:
            pause = False
        if pause:
            try:
                input("Press Enter to return to the dashboard.")
            except EOFError:
                return 0


def saved_preferences(args: argparse.Namespace) -> dict:
    return {key: getattr(args, key) for key in (*NATIVE_PREFERENCES, "api_key_env", "api_key_ref")
            if getattr(args, key) is not None}


def apply_preferences(args: argparse.Namespace, preferences: dict) -> None:
    if args.api_key_env is None and args.api_key_ref is None:
        args.api_key_env = preferences.get("api_key_env")
        args.api_key_ref = preferences.get("api_key_ref")
    if args.model is not None and args.auto is None:
        args.auto = False
    for key in NATIVE_PREFERENCES:
        if getattr(args, key) is None:
            setattr(args, key, preferences.get(key))


def validate_route_settings(args: argparse.Namespace) -> None:
    if args.auto and not (args.fallback_model or args.advanced_model or args.advanced_profile or args.fallback_profile):
        raise ValueError("Configure a permitted advanced or fallback model or provider profile before enabling --auto.")
    if args.advanced_model and args.advanced_profile:
        raise ValueError("Choose either --advanced-model or --advanced-profile.")
    if args.advanced_model is not None and not args.advanced_model.strip():
        raise ValueError("The advanced model ID must not be blank.")
    if args.advanced_effort and not (args.advanced_model or args.advanced_profile):
        raise ValueError("--advanced-effort requires an advanced model or profile.")
    if any(not model.strip() for model in args.fallback_model or ()):
        raise ValueError("Fallback model IDs must not be blank.")
    if any(value is not None and value < 1 for value in (args.max_output_tokens, args.token_budget, args.turn_seconds)):
        raise ValueError("Native output, token, and time budgets must be positive.")
    if args.usd_budget is not None:
        usd_amount(args.usd_budget, "USD budget", positive=True)
    rate_flags = (args.input_usd_per_million, args.output_usd_per_million)
    if any(value is not None for value in rate_flags):
        for value in rate_flags:
            usd_amount(value, "input/output rate")


def run_turn(args, root, endpoint, model, api_key, browser_key, history, sessions, identifier, task):
    args.usage_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = sessions.claim_workspace(root) if sessions and args.permissions != "read-only" else nullcontext()

    def switched(old: str, new: str) -> None:
        nonlocal model
        model = new
        print(terminal_text(f"Model switched from {old} to {new}: the same endpoint reported {old} unavailable."),
              file=sys.stderr)

    def routed(old: str, new: str, reason: str) -> None:
        print(terminal_text(f"Auto route: {old} → {new} ({reason})."), file=sys.stderr)

    provider = provider_target(args.config, args.advanced_profile) if args.auto and args.advanced_profile else None
    fallbacks = tuple(provider_target(args.config, name) for name in dict.fromkeys(args.fallback_profile or ())) if args.auto else ()
    routing = None
    if provider is not None:
        routing = RoutingPolicy(provider.model, args.advanced_effort or provider.effort, provider)
    elif args.auto and args.advanced_model:
        routing = RoutingPolicy(args.advanced_model, args.advanced_effort)
    rates = dict(args.model_rates or {})
    if args.input_usd_per_million is not None:
        rates[model] = {
            "input_usd_per_million": args.input_usd_per_million,
            "output_usd_per_million": args.output_usd_per_million,
        }
        args.model_rates = rates
        args.input_usd_per_million = args.output_usd_per_million = None
    prices = {name: Rate.parse(rate) for name, rate in rates.items()}
    answer_destination = (endpoint, None)

    def remember_destination(answer_endpoint: str, answer_profile: str | None) -> None:
        nonlocal answer_destination
        answer_destination = answer_endpoint, answer_profile

    desktop = DesktopCapabilities(args.desktop_app) if args.desktop_app else None
    observe_tool = None
    if args.record:
        from .recording import Recordings

        recording_id = session_id(args.record)
        recording = Recordings(sessions)
        recording.check_active(recording_id, root)
        recording_failed = False

        def observe_tool(call: dict, result: dict) -> None:
            nonlocal recording_failed
            if recording_failed:
                return
            try:
                recording.observe(recording_id, root, call, result)
            except (ValueError, sqlite3.Error) as exc:
                recording_failed = True
                print(f"quark: recording interrupted: {terminal_text(str(exc))}", file=sys.stderr)

    with lock, tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=args.usage_dir,
        prefix=f"{identifier or 'run'}-", suffix=".jsonl", delete=False,
    ) as usage_log:
        print(f"Usage log: {usage_log.name}", file=sys.stderr)
        streamed = False
        display = None
        if args.stream:
            def display(piece: str) -> None:
                nonlocal streamed
                streamed = True
                print(terminal_text(piece), end="", flush=True)
        try:
            answer = run(
                task, root, endpoint, model, api_key, args.max_calls, usage_log,
                history=history, permissions=args.permissions, image=args.sandbox_image,
                sandbox_backend=args.sandbox_backend, observe_tool=observe_tool,
                effort=args.effort, browser_key=browser_key, browser_actions=args.browser_actions,
                browser_onboarding=not args.no_browser and (sys.stdin.isatty() or browser_key is not None),
                editor=args.editor, approve=approve,
                refine=args.refine, display=display,
                fallbacks=tuple(args.fallback_model or ()) if args.auto else (), announce_switch=switched,
                routing=routing, announce_route=routed, output_token_cap=args.max_output_tokens or 2048,
                token_limit=args.token_budget, turn_seconds=args.turn_seconds,
                fallback_providers=fallbacks, price_rates=prices, on_answer_destination=remember_destination,
                dollar_limit=usd_amount(args.usd_budget, "USD budget", positive=True) if args.usd_budget is not None else None,
                desktop=desktop,
                desktop_images=args.desktop_images,
                log_context={"session": identifier, "workspace": str(root), "host": socket.gethostname(),
                             "endpoint": endpoint.removesuffix("/chat/completions")},
            )
        finally:
            if streamed:
                print()
    answer_endpoint, answer_profile = answer_destination
    history = [
        *history, {"role": "user", "content": task},
        {"role": "assistant", "content": answer, "quark_endpoint": answer_endpoint, "quark_provider": answer_profile},
    ][-12:]
    if identifier:
        sessions.save(identifier, history, model, saved_preferences(args))
    if not streamed:
        print(terminal_text(answer))
    if args.chime and sys.stdout.isatty():
        print("\a", end="", flush=True)
    if args.speak_mode != "off":
        try:
            speak(answer if args.speak_mode == "answer" else "Quark turn complete.", args.voice, args.voice_rate)
        except (OSError, ValueError) as exc:
            print(f"quark: {terminal_text(str(exc))}", file=sys.stderr)
        except KeyboardInterrupt:
            print("\nquark: playback interrupted", file=sys.stderr)
    return history, model


def native(args: argparse.Namespace) -> int:
    if args.max_calls < 1:
        raise ValueError("--max-calls must be positive.")
    if args.task is not None and not args.task.strip():
        raise ValueError("Task must not be blank.")
    if args.desktop_app:
        require_local_desktop_terminal()
        DesktopCapabilities(args.desktop_app)
    elif args.desktop_images:
        raise ValueError("--desktop-images requires at least one --desktop-app.")
    if args.sandbox_backend == "macos" and (args.sandbox_image or not macos_sandbox_available()):
        raise ValueError("The macOS sandbox requires an available Seatbelt launcher and does not use Docker images.")
    if args.sandbox_backend == "docker" and not args.sandbox_image:
        raise ValueError("Choose an installed --sandbox-image for the Docker backend.")
    if args.whisper_model and args.stt_endpoint:
        raise ValueError("Choose either offline Whisper or a transcription endpoint.")
    if not args.chat and args.task is None:
        raise ValueError("Provide a task or use --chat.")
    identifier = session_id(args.resume) if args.resume else None
    sessions = None
    if identifier or args.chat or args.save_session or args.record or args.permissions != "read-only":
        sessions = Sessions(args.state_dir)
    supplied_root = workspace_path(args.workspace) if args.workspace is not None else None
    supplied_endpoint = completion_url(args.endpoint) if args.endpoint is not None else None
    if args.worktree and identifier:
        raise ValueError("A resumed session already has a workspace; omit --worktree.")
    if identifier is None:
        validate_route_settings(args)
        if supplied_root is None or supplied_endpoint is None or not args.model:
            raise ValueError("Starting a native session requires a workspace, endpoint, and model.")
        if args.worktree:
            supplied_root = add_worktree(args.state_dir, supplied_root, args.worktree)
        if args.chat or args.save_session:
            identifier = sessions.create(supplied_root, supplied_endpoint, args.model, saved_preferences(args))

    with sessions.claim(identifier) if identifier else nullcontext():
        history = []
        root, endpoint, model = supplied_root, supplied_endpoint, args.model
        if identifier:
            saved = sessions.get(identifier)
            root = workspace_path(Path(saved["workspace"]))
            endpoint = saved["endpoint"]
            model = model or saved["model"]
            if supplied_root not in (None, root) or supplied_endpoint not in (None, endpoint):
                raise ValueError("A saved session cannot move to a different workspace or endpoint.")
            history = json.loads(saved["messages"])
            apply_preferences(args, sessions.preferences(identifier))
            validate_route_settings(args)
            print(f"Native session: {identifier}", file=sys.stderr)
        api_key = resolve_key(args.api_key_env, args.api_key_ref)
        browser_key = None if args.no_browser else resolve_key(args.browser_key_env, args.browser_key_ref)
        if args.task is not None:
            history, model = run_turn(
                args, root, endpoint, model, api_key, browser_key, history, sessions, identifier, args.task,
            )
        if not args.chat:
            return 0

        print(terminal_text(f"Native · {root} · {endpoint}\n"
                            "Commands: /help, /model, /effort, /permissions, /refine, /diff, /stats, /listen, /speak, /quit"))
        while True:
            try:
                refine = " · refine on" if args.refine else ""
                auto = " · auto on" if args.auto else ""
                task = input(terminal_text(f"{model} [{args.effort or 'default'} · {args.permissions}{refine}{auto}] > ")).strip()
            except EOFError:
                return 0
            if not task:
                continue
            command, _, value = task.partition(" ")
            value = value.strip()
            if command == "/quit":
                return 0
            if command == "/help":
                print("/model ID · /auto on|off · /effort low|medium|high|default · "
                      "/permissions read-only|ask|scoped · /refine on|off · /diff · /stats · "
                      "/voice off|answer|completion · /mute · /listen · /speak · /quit")
            elif command == "/stats":
                print(json.dumps(usage_summary(args.usage_dir, identifier), indent=2))
            elif command == "/diff":
                try:
                    changes = workspace_diff(root)
                    print(terminal_text(changes) if changes else "No changes to tracked files.")
                except (OSError, ValueError) as exc:
                    print(f"quark: {terminal_text(str(exc))}", file=sys.stderr)
            elif command == "/model" and value:
                model = value
                args.auto = False
            elif command == "/auto" and value in {"on", "off"}:
                if value == "on" and not (args.fallback_model or args.advanced_model or args.advanced_profile or args.fallback_profile):
                    print("Configure an advanced or fallback model or profile before enabling auto mode.")
                else:
                    args.auto = value == "on"
            elif command == "/effort" and value in (*EFFORTS, "default"):
                args.effort = None if value == "default" else value
            elif command == "/permissions" and value in PERMISSIONS:
                args.permissions = value
            elif command == "/refine" and value in {"on", "off"}:
                args.refine = value == "on"
            elif command == "/mute":
                args.chime = False
                args.speak_mode = "off"
            elif command == "/voice" and value in {"off", "answer", "completion"}:
                args.speak_mode = value
            elif command == "/speak":
                try:
                    if not history:
                        raise ValueError("There is no completed turn to read aloud.")
                    speak(history[-1]["content"], args.voice, args.voice_rate)
                except (OSError, ValueError) as exc:
                    print(f"quark: {terminal_text(str(exc))}", file=sys.stderr)
                except KeyboardInterrupt:
                    print("\nquark: playback interrupted", file=sys.stderr)
            elif command in {"/model", "/auto", "/effort", "/permissions", "/refine", "/voice"}:
                print("Invalid value. See /help.")
            else:
                try:
                    if command == "/listen":
                        if args.whisper_model:
                            text = record_local_transcript(args.whisper_model, args.microphone).strip()
                        elif args.stt_endpoint and args.stt_model:
                            text = record_transcript(
                                args.stt_endpoint, args.microphone, args.stt_model,
                                resolve_key(args.stt_key_env, args.stt_key_ref), approve,
                            ).strip()
                        else:
                            raise ValueError("Configure --whisper-model or --stt-endpoint and --stt-model.")
                        if not text:
                            raise ValueError("The recording produced no transcript.")
                        print(f"Transcript:\n{terminal_text(text)}")
                        choice = input("Send, replace, or cancel? [s/r/N] ").strip().lower()
                        if choice == "s":
                            task = text
                        elif choice == "r":
                            task = input("Replacement: ").strip()
                        else:
                            continue
                        if not task:
                            continue
                    history, model = run_turn(
                        args, root, endpoint, model, api_key, browser_key, history, sessions, identifier, task,
                    )
                except (OSError, RunError, ValueError) as exc:
                    print(f"quark: {terminal_text(str(exc))}", file=sys.stderr)
                except KeyboardInterrupt:
                    print("\nquark: turn interrupted", file=sys.stderr)
                except EOFError:
                    return 0


def main() -> int:
    try:
        if sys.argv[1:2] == ["jobs"]:
            from .jobs import jobs_cli

            return jobs_cli(sys.argv[2:], STATE_HOME / "registry")
        if sys.argv[1:2] == ["mux"]:
            return mux_cli(sys.argv[2:])
        if sys.argv[1:2] == ["supervisor"]:
            return supervisor_cli(sys.argv[2:], STATE_HOME / "registry")
        if sys.argv[1:2] == ["models"]:
            return models_cli(sys.argv[2:])
        if sys.argv[1:2] == ["worktree"]:
            return worktrees_cli(sys.argv[2:], STATE_HOME / "registry")
        if sys.argv[1:2] == ["usage"]:
            return usage_cli(sys.argv[2:], STATE_HOME / "runs")
        if sys.argv[1:2] == ["hosts"]:
            from .hosts import hosts_cli

            return hosts_cli(sys.argv[2:], STATE_HOME / "registry")
        if sys.argv[1:2] == ["browser"]:
            from .browser import browser_cli

            return browser_cli(sys.argv[2:], approve=approve)
        if sys.argv[1:2] == ["benchmark"]:
            from .benchmark import benchmark_cli

            return benchmark_cli(sys.argv[2:])
        if sys.argv[1:2] == ["handoff"]:
            from .handoffs import handoff_cli

            return handoff_cli(sys.argv[2:], STATE_HOME / "registry", approve, sys.stdout)
        if sys.argv[1:2] == ["webhook"]:
            from .webhooks import webhooks_cli

            return webhooks_cli(sys.argv[2:], STATE_HOME / "registry")
        if sys.argv[1:2] == ["desktop"]:
            return desktop_cli(sys.argv[2:], approve=desktop_approval)
        args = build_parser().parse_args()
        if args.overview:
            print(json.dumps(workstation_overview(args.state_dir, args.usage_dir), indent=2))
            return 0
        if args.list_sessions:
            print(json.dumps([dict(row) for row in Sessions(args.state_dir).list_sessions()], indent=2))
            return 0
        if args.stats:
            identifier = session_id(args.resume) if args.resume else None
            print(json.dumps(usage_summary(args.usage_dir, identifier), indent=2))
            return 0
        if args.engine == "ssh":
            if args.host is None or args.task is not None:
                raise ValueError("The SSH engine requires --host and accepts no model task.")
            return ssh(args.host, args.tmux)
        if args.engine == "claude-code":
            return claude(
                workspace_path(args.workspace or Path.cwd()), args.resume, args.task, args.allow_api_billing,
                headless=args.headless, model=args.model, effort=args.effort,
            )
        if args.engine == "codex":
            return codex(
                workspace_path(args.workspace or Path.cwd()), args.resume, args.task, args.allow_api_billing,
                headless=args.headless, model=args.model, effort=args.effort, permissions=args.permissions,
            )
        select_profile(args)
        if args.discover_models:
            if not args.endpoint:
                raise ValueError("Model discovery requires --endpoint or a configured profile.")
            print(json.dumps(discover_models(args.endpoint, resolve_key(args.api_key_env, args.api_key_ref)), indent=2))
            return 0
        if args.dashboard:
            return dashboard(args)
        return native(args)
    except (OSError, RunError, ValueError, sqlite3.Error) as exc:
        print(f"quark: {terminal_text(str(exc))}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("quark: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
