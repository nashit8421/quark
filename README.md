# Quark

Quark is a terminal workstation for native coding conversations, official Claude
Code and Codex sessions, and SSH. It runs on macOS or Linux with Python 3.11 or later.
The core has no third-party Python runtime dependencies.

## Install the preview

On macOS or Linux with Python 3.11 or later:

```bash
curl -fsSL https://kweo.ai/quark/install.sh | bash
quark --help
```

The [installer](install.sh) verifies the pinned wheel and installs Quark under
your home directory without `sudo`. You can also download the wheel from
[GitHub Releases](https://github.com/nashit8421/quark/releases).
Quark is licensed under [Apache 2.0](LICENSE).

## Start a native session

Run from this checkout with `python3 -m quark`, or install into a virtual
environment with `python3 -m pip install .` and use `quark`.

```bash
python3 -m quark --chat --workspace . \
  --endpoint http://127.0.0.1:8000/v1 --model YOUR_MODEL_ID
```

The endpoint must already be running and support OpenAI-compatible chat
completions with tool calls. Local HTTP is supported at `127.0.0.1` and `::1`;
remote endpoints require HTTPS. Add `--api-key-env NAME` when an endpoint
requires a key. On macOS, `--api-key-ref keychain:SERVICE` uses an existing
generic password entry for your local account. Quark sends the task and requested tool results to the chosen
endpoint. Use `--stream` if the endpoint supports SSE and streamed usage.
Run `quark --discover-models --endpoint URL` to list advertised model IDs.

Native permissions default to `read-only`. `--permissions ask` prompts before
each edit. `--permissions scoped` allows edits within the chosen workspace.
Edits require an exact match for existing text or a new filename that
does not exist. The read tool supports line ranges and returns a file version
an edit can use to detect stale content. Use a dedicated workspace when making
changes.

`--sandbox-image python:3.13-slim` enables the Bash tool if that trusted image is
already installed in a running local Docker daemon. Every command requires
terminal approval, including in scoped mode. It gets a filtered workspace
snapshot with no network or host mounts, and changes it makes stay in the
container. Install needed test dependencies in the trusted image ahead of time.
On macOS, `--sandbox-backend macos` is an alternative for Bash builtins and
allowlisted system utilities invoked with `exec`. It does not run pipelines,
background jobs, or arbitrary executables.

- `--chat` stores recent completed turns locally. Pass a quoted task instead
  for a one-shot run; add `--save-session` to make that run resumable.
- `--list-sessions` prints session IDs, `--dashboard` opens the keyboard-driven
  view for native chats, managed terminals, SSH sessions, jobs, and usage, and
  `--chat --resume ID` resumes a chat.
- Add `--worktree NAME` when starting from a Git repository root to create an
  isolated branch and worktree from committed `HEAD`. `/diff` shows tracked
  changes, and `quark worktree list` lists the repository's worktrees.
- Use `/model`, `/effort`, `/permissions`, and `/refine` in chat. `--refine`
  allows one review pass within the existing call cap. Effort is passed through
  only when selected and requires a compatible model.
- `--auto --advanced-model ID` can select a model on the same endpoint for
  higher-risk tasks, broader scope, or a long conversation. It can also promote
  a failed sandbox check at the start of a refinement pass when enough calls
  and output tokens remain. `--advanced-effort` applies where supported unless
  you set `--effort` explicitly. Add `--fallback-model ID` for provider-reported
  unavailability. `/model` pins a model and turns off auto switching.
- `--advanced-profile NAME` and `--fallback-profile NAME` can select another
  configured endpoint in auto mode. Quark asks before sending context to a
  different provider, including when switching back would share context from
  the earlier provider. Each profile uses its own credential reference.
- `--max-output-tokens`, `--token-budget`, and `--turn-seconds` bound native
  turns. The token budget uses provider-reported totals and a conservative
  context estimate before calls. Quark stops starting new requests when
  usage is unknown or the next request cannot fit. A provider can add opaque
  context or bill models differently. Use `--usd-budget AMOUNT` to stop new
  requests against configured per-model USD rates and observed usage. USD
  budgets treat missing prices or unaccounted earlier requests as unavailable.
  This is an application-side spending estimate, not a cap on provider invoices.
- `--stats` summarizes JSONL usage; add `--resume ID` to scope it. Usage the
  provider did not report and billed cost are shown as unknown.
- `quark usage --group-by model --format csv` exports measured usage. Reports
  can also group by project, provider, host, or session, or export the raw
  JSONL. `--since` filters by date or an offset-aware timestamp.

Save endpoint defaults in `~/.config/quark/config.toml` and use
`python3 -m quark --chat --profile home`:

```toml
[profiles.home]
workspace = "~/projects/my-project"
endpoint = "http://127.0.0.1:8000/v1"
model = "YOUR_MODEL_ID"
# api_key_env = "LOCAL_MODEL_KEY"
# auto = true
# advanced_model = "REASONER_ON_THE_SAME_ENDPOINT"
# advanced_effort = "high"
# fallback_models = ["ANOTHER_MODEL_ON_THE_SAME_ENDPOINT"]
# token_budget = 32000
```

For cross-provider routes and estimated USD accounting, add named profiles and
their configured prices. Use decimal strings for currency amounts:

```toml
[profiles.home.model_rates."YOUR_MODEL_ID"]
input_usd_per_million = "0"
output_usd_per_million = "0"

[profiles.review]
endpoint = "https://provider.example/v1"
model = "review-model"
api_key_env = "REVIEW_PROVIDER_KEY"

[profiles.review.model_rates."review-model"]
input_usd_per_million = "1.20"
output_usd_per_million = "4.00"
```

Run `quark --chat --profile home --auto --advanced-profile review --usd-budget
0.10`. Set the rates to your actual prices. The usage ledger separates
provider-reported dollars from estimated dollars.

## Terminals and SSH

```bash
python3 -m quark --engine claude-code --workspace .
python3 -m quark --engine claude-code --workspace . --resume CLAUDE_SESSION_ID
python3 -m quark --engine codex --workspace .
python3 -m quark --engine ssh --host obelix --tmux quark
python3 -m quark mux start coding -- --chat --profile home
python3 -m quark mux attach coding
```

Claude Code owns its authentication, permissions, and transcript. By default
Quark removes inherited provider overrides and checks that the official CLI
reports first-party subscription sign-in. `--allow-api-billing` opts into
Claude Code's configured authentication, which may incur charges.
Use `--headless "your task"` for the official structured stream on stdout.
Codex similarly uses its own authentication and confirms ChatGPT sign-in by
default. `quark handoff NATIVE_ID --target codex --goal "Review the patch"
--accept "Check the relevant tests"` previews a native-to-delegate handoff.
Add `--send` to send the preview after approval; transcript and Git diff
inclusion each require a separate opt-in flag.

SSH uses your existing OpenSSH configuration and host-key checks. The named
tmux session requires tmux on the remote host. Detach with `Ctrl-b d`. `quark
mux` provides the same detach and attach workflow for local terminals.

For remote sessions you want to keep in Quark's registry:

```bash
quark hosts import
quark hosts profile set work obelix --path /srv/project --group home --favorite
quark hosts start --profile work
quark hosts sessions
quark hosts status REMOTE_SESSION_ID
quark hosts attach REMOTE_SESSION_ID
```

`hosts sessions` shows cached observations without connecting; `hosts status`
queries remote tmux and distinguishes a missing session from a disconnected or
unknown host. `hosts attach` uses the saved backend ID and does not create a
replacement session. `hosts archive` hides the local record without stopping
the remote terminal.

For a native Quark worker, install Quark and set up a model profile on the
remote host first:

```bash
quark hosts worker start obelix \
  --remote-python /opt/quark/venv/bin/python \
  --remote-profile coding --path /srv/project --worktree
quark hosts worker status REMOTE_SESSION_ID
quark hosts attach REMOTE_SESSION_ID
```

`--worktree` isolates the worker from the existing checkout. Shared workspace
access requires `--allow-shared-workspace`. Worker status reports the actual
remote workspace and recorded usage when available.

For managed local sessions, start `quark supervisor serve` in a separate
terminal. Its private Unix socket accepts commands such as:

```bash
quark supervisor start coding -- --chat --profile home
quark supervisor list
quark supervisor attach TERMINAL_ID
quark supervisor events TERMINAL_ID
quark supervisor capture TERMINAL_ID
```

The supervisor recognizes native, Claude Code, Codex, SSH, raw terminal, and inference
sessions. The detached tmux process survives a supervisor restart. Use
`quark supervisor cancel TERMINAL_ID --confirm` to stop an active terminal.
`quark --overview` combines those statuses with saved native sessions, cached
SSH observations, and local jobs. `quark supervisor events TERMINAL_ID --follow`
streams state changes.

`quark models runtimes` locates Ollama, llama.cpp, and vLLM on PATH. `quark
models health http://127.0.0.1:11434/v1` probes discovery without generation.
Start an installed Ollama on loopback with
`quark supervisor start --kind inference ollama -- serve ollama`.
For llama.cpp or vLLM, pass an existing local `--model-path`.

## Optional browser, desktop, and voice

- Quark prefers Kweo for browser tasks. Set `--browser-key-env NAME` to expose
  the authorized local browser to the model. Use a browse-scoped Kweo
  developer API key. If Kweo is unavailable, Quark can offer official setup or
  a one-off system-browser launch for plain URL opens.
  Ask to open a website in ordinary language. Navigation and sending visible
  text to the model require approval. Reads are limited to tabs Quark opened
  during the current turn. `--browser-actions` adds individually approved
  click, type, select, and close actions. A control must match a recent
  structured observation before Quark attempts the action.
- `--editor com.microsoft.VSCode` on macOS or `--editor code.desktop` on
  Linux lets the model propose opening the workspace in your configured
  editor. Linux uses GIO and an installed system desktop entry. The terminal
  asks before launching it.
- `quark desktop status` checks desktop accessibility without prompting.
  In a directly attached local terminal, add `--desktop-app APP_ID` to native
  chat, or use `quark desktop windows APP_ID`, `quark desktop controls APP_ID
  --window N`, and the `focus` and `press` subcommands.
  Quark asks before listing windows, inspecting controls, moving focus, or
  pressing. A press revalidates the native control in the selected foreground
  window. Desktop actions are unavailable
  in read-only native chat, and protected fields are outside the tool scope.
- On macOS, use the bundle ID. On Linux, use the installed desktop entry
  ID without `.desktop`. Linux controls require an active, unlocked X11 or
  Wayland session, a supported GTK or Qt app, and the AT-SPI and PyGObject system
  bindings. On Debian or Ubuntu the relevant packages include `python3-gi`,
  `gir1.2-atspi-2.0`, and `at-spi2-core`. Run Quark with a Python that can
  import those bindings. If the compositor or toolkit declines focus, activate
  the window manually and observe it again.
- `quark desktop type APP_ID --window N --label LABEL --text TEXT`
  replaces a verified native text field without sending keystrokes or
  submitting. `quark desktop screenshot APP_ID --window N --output FILE`
  saves a new window-scoped PNG. macOS requires version 14+ and existing
  Screen Recording permission. Linux capture requires a composited X11
  session with XComposite and X-Resource 1.2 (Debian or Ubuntu packages
  `libxcomposite1` and `libxres1`), an inspectable foreground window with
  supported geometry and pixel format, and a maximum of 1280 pixels per edge.
  On supported KDE Wayland sessions, Quark can capture and target the
  foreground window using KWin. This requires Plasma window-management
  protocol version 22 or later, compositor-authorized `ScreenShot2`, matching
  AT-SPI window coordinates, and an unscaled client bitmap. On GNOME Wayland,
  install the optional Shell extension below. Recent Sway, Hyprland, and Niri builds
  can capture a verified native foreground window with system-installed
  `grim` 1.5 or later. They need an unlocked session and a compositor-provided
  foreign-toplevel ID; Sway and Niri also need a screen locker that can confirm the
  lock state. Other Wayland compositors still provide accessibility controls
  where available.
  Recent River and river-classic releases can capture individual Wayland
  toplevels, but Quark disables screenshots and visual targeting on those
  sessions because the public capture interfaces do not link the toplevel
  identifier to the selected AT-SPI window.
  For a vision-capable native model add
  `--desktop-images`; the bitmap requires separate capture and transmission
  approvals. Visual targeting resolves a screenshot pixel to a fresh,
  verified native control and requires another approval before activating it.
  In-turn screenshot pixels do not move to a different provider.

**GNOME Wayland:** The optional [Quark Window Capture extension](gnome-extension/)
lets GNOME Shell confirm the exact foreground window (native Wayland only)
and prompts on the desktop for each capture. Install the companion ZIP and
enable the extension:

```bash
gnome-extensions install quark-window-capture-gnome-0.10.0.zip
gnome-extensions enable quark-window-capture@quark.local
```

If GNOME doesn't list it after installation, sign out and back in before
enabling it. Quark requires matching AT-SPI window coordinates and an unscaled
window. Capture requests do not enable Shell unsafe mode or grant remote input.

- Use `/speak` to read the last completed answer aloud with macOS system
  speech or Linux eSpeak NG. `--speak-mode answer|completion` enables
  automatic playback. `/listen` records a short clip with FFmpeg. Choose
  `--whisper-model PATH` for local whisper.cpp or `--stt-endpoint` and
  `--stt-model` for a configured API. A recording sent to a remote transcription
  service requires approval, and the transcript is previewed before sending it
  as a task. Add `--chime` for a terminal bell on completion.

Use `quark browser connect kweo` to check the local connection. The browser
subcommand reads `KWEO_API_KEY` by default, or a variable selected with
`--browser-key-env`. Its `workflow` commands validate, import, export, run, and
inspect Kweo workflows. Kweo retains ownership of imported triggers and
schedules. `quark browser agent` can submit an explicitly approved goal to
Kweo. `agent-status`, `agent-follow`, and `agent-cancel` manage the returned
run ID; `quark browser workflow follow RUN_ID` streams workflow events.

## Local workflows and schedules

A workflow is a JSON file with a workspace path and deterministic steps:

```json
{
  "name": "Verify the project configuration",
  "workspace": ".",
  "steps": [
    {"type": "read", "path": "pyproject.toml", "as": "project"},
    {"type": "require_text", "from": "project", "contains": "quark-workstation"},
    {"type": "report", "message": "Quark project configuration verified."}
  ]
}
```

Relative workspaces are resolved from the workflow file. Preview with
`quark jobs add workflow.json --every 3600` and add `--approve` to save and
activate. Use `--at` with an ISO 8601 timestamp and UTC offset for a one-time
run, `--cron '0 9 * * 1-5' --timezone Asia/Kolkata` for a recurring calendar
schedule, or omit the schedule to save a manually runnable workflow. `quark jobs run ID`
queues a manual run. Keep `quark jobs serve` running to dispatch jobs, or use
`quark jobs work-once` to process one. The scheduler exposes a private Unix
socket for `quark jobs ping`. Inspect results using `quark jobs history ID`.
When the worker comes back after downtime, recurring runs coalesce missed
intervals and interrupted occurrences are recorded without being replayed.
`--watch-file PATH --debounce SECONDS` triggers after changes to one regular
workspace file have settled.

For more complex workflows, use `version: 1` with a `graph` containing an
`entry` node ID and a map of named `nodes`. Graphs support branches, bounded
repeats, reusable subflows, parallel branches, checkpoints, typed inputs,
and deterministic file, report, and notification steps. `sandbox_check` runs an approved literal command in a
disposable workspace snapshot. `local_model` takes one approved text input
and calls a loopback model without tool access. These steps require explicit
`max_sandbox_checks` or `max_model_calls` budgets; model steps support manual
or one-time jobs only. Jobs pin each queued run to a workflow revision. Use `quark
jobs revise`, `diff`, and `revert` to manage changes, and `quark jobs replay
RUN_ID --verify` to replay a past run while checking its file-read evidence.
`quark jobs stop` pauses dispatch and requests cancellation at step boundaries.
`quark jobs resume-run RUN_ID` queues an interrupted run from a verified
checkpoint. It uses the original inputs and revision, checks the recorded
deterministic steps, and continues without duplicating that history. A run
can continue past an external step with a confirmed receipt:

- A successful Kweo run restores `done` without contacting Kweo.
  Quark saves the provider run ID and its initial status in one transaction.
  If the worker was interrupted before claiming the launch, resume can continue
  from the verified checkpoint. This also applies in checkpointed parallel branches.
  When the last Kweo step has a recorded provider run ID but an unknown outcome,
  `quark jobs resume-run RUN_ID --refresh-kweo` can verify it with a status
  lookup. When Kweo advertises caller-supplied run IDs, Quark saves one before
  launch and verifies both the run ID and workflow ID on lookup, even if the
  launch response never arrived. The command never launches a new run.
- A `notify` step records whether the worker flushed the message to stdout
  or had notifications disabled. It does not attest to human delivery.
- `sandbox_check` with `"checkpoint_output": "exit_status"` gives subsequent
  steps the string `"0"` on success and does not retain command output.
- `local_model` with `"checkpoint_output": "boolean"` accepts only `true`
  or `false` and passes that value as text. The receipt does not retain raw
  model output.
- Use `"checkpoint_output": "text"` on a sandbox or local-model
  step to retain up to 16 KiB of its exact UTF-8 output in Quark's private
  state database. This is an explicit plaintext storage opt-in; regular step
  history shows a digest and byte count unless the graph separately reports
  the text.
- For a `sandbox_check` or `local_model` with an explicit `checkpoint_output`,
  set `"detached_checkpoint": true` to let an already-started connector finish and
  record its receipt even if the scheduler process exits. A loopback model's input
  is passed through a private pipe; the executor does not save another copy. This works in
  sequential workflows and in groups with `"checkpoint_effects": true`.
  If the executor is still finishing, wait for a receipt before resuming.
  If the scheduler exited before the executor claimed the action, resume
  revokes the unclaimed authorization before issuing a fresh one.

An unconfirmed dispatch blocks resume. Sandbox and model steps without a
checkpoint output mode still block resume once dispatched.

### Reuse steps and run independent checks in parallel

Define a named graph under `subflows` and call it with a `subflow` node.
The definition is stored with the job revision. Calls bind inputs explicitly
with `{"from": "caller_value"}` or `{"value": "literal"}`; declared outputs can
be mapped to new names in the caller. Parallel branches run concurrently with
isolated values, and step evidence is written in branch-name order. Set
`"allow_effects": true` on a parallel node to permit approved sandbox checks,
loopback model calls, Kweo runs, and notifications in its branches. Connector
budgets and approvals still apply. Keep the branches independent: one
branch failing does not undo another branch's dispatch.

Add `"checkpoint_effects": true` alongside `"allow_effects": true` to make
the group resumable after every branch has durably recorded a successful
result. Each sandbox and model step in that group needs its own
`checkpoint_output`; Kweo and notifications use their existing receipt
formats. The worker can recover even if it exited before publishing the
group's ordered history. Resume verifies the saved branch paths and outputs
without repeating any effects. A partially completed group can also continue
when each previously dispatched action has a saved successful result. Quark
verifies those receipts and the observations leading up to them before continuing
unfinished branches. An uncertain parallel Kweo action with a recorded provider
run ID can use `resume-run RUN_ID --refresh-kweo` for a status lookup without a
new launch. An action without a verifiable result still blocks resume.

```json
{
  "version": 1,
  "name": "Check project files",
  "workspace": ".",
  "subflows": {
    "check_agent": {
      "inputs": {"verify_description": {"type": "boolean", "default": true}},
      "graph": {"entry": "read", "nodes": {
        "read": {"type": "read", "path": "quark/__init__.py", "as": "body", "next": "choose"},
        "choose": {"type": "branch", "condition": {"from": "verify_description", "equals": true},
          "then": "verify", "else": null},
        "verify": {"type": "require_text", "from": "body", "contains": "native coding agent"}
      }}
    }
  },
  "graph": {"entry": "checks", "nodes": {
    "checks": {"type": "parallel", "branches": {
      "agent": {"entry": "verify", "nodes": {
        "verify": {"type": "subflow", "name": "check_agent", "inputs": {"verify_description": {"value": true}}}
      }},
      "package": {"entry": "read", "nodes": {
        "read": {"type": "read", "path": "pyproject.toml", "as": "project"}
      }}
    }, "next": "done"},
    "done": {"type": "report", "message": "Project checks complete."}
  }}
}
```

To record reproducible observations, start with `quark jobs record start
NAME --workspace DIR --read PATH --list DIR --approve`. Pass the returned ID
to `quark --record ID` during the native session. The recording retains scoped
selectors and fingerprints rather than file contents. Use `jobs record stop`
to seal it and `jobs record export` for a replayable workflow.

For signed HTTP events, create a connector with `quark webhook add NAME JOB_ID
--secret-env VARIABLE --approve`. Run `quark webhook serve` on loopback and
keep the job worker running separately. Send `POST /hooks/NAME` with a UUID
`event_id` and optional `inputs` JSON. Headers `X-Quark-Timestamp` (Unix
seconds) and `X-Quark-Signature` (hex HMAC-SHA256 over `NAME.timestamp.` plus
the exact request bytes) are required. The signing secret must have at least
32 bytes. Repeated event IDs do not queue duplicate runs.

### Use a saved Kweo workflow from a Quark graph

Add a `kweo_workflow` node and an explicit `max_kweo_runs` budget:

```json
{
  "type": "kweo_workflow",
  "workflow": {"id": "YOUR_WORKFLOW_ID"},
  "expected_revision": 4,
  "credential_env": "KWEO_WORKFLOW_KEY",
  "params": {"label": "approved literal"},
  "wait_seconds": 30,
  "as": "browser_status"
}
```

Use the `expected_revision` or `expected_version` value reported by Kweo.
Run `quark jobs add workflow.json` to preview, then `quark jobs add
workflow.json --approve` to save the approved scope. Start each occurrence
explicitly with `quark jobs run JOB_ID --approve-kweo`. A timed Kweo launch
requires `--approve` and `--kweo-expires-at ISO_TIME`; cron or interval jobs
also need `--kweo-max-occurrences COUNT`. Quark checks the pinned provider
revision and requires Kweo itself to report no active schedule or trigger
before launching. This check is not atomic with Kweo's start request.
Signed webhooks cannot trigger Kweo. `jobs history` preserves launch evidence even when an outcome cannot
be confirmed. If a receipt exists, inspect it with `quark browser workflow
status PROVIDER_RUN_ID`. The worker never retries an uncertain launch
automatically.

## Benchmark collection

`quark benchmark prepare MANIFEST --output RESULTS` freezes the supplied public
task fixtures and plans three repeats per engine by default. The manifest
contains a `tasks` array of objects with `id`, `prompt`, and `fixture`.
`run-native` collects native runs against a configured endpoint; `export-pi`
and `import-pi` exchange data with independently isolated Pi runs. `report`
shows coverage and usage and can consume separately supplied grades. The
runner neither executes grading programs nor sends hidden fixtures to either
engine.

## Verification and scope

Install `.[frameworks]` into a virtual environment to opt into the LangChain
and LangGraph adapters. `quark.frameworks.langchain_tools(Path("project"))`
returns scoped read and list tools. `langgraph_workspace(Path("project"))`
returns a deterministic workspace-read graph that can be composed into an
existing graph or compiled with the caller's checkpointer. Neither adapter
loads as part of the native event loop.

```bash
python3 -m unittest discover -s tests -v
```

### Live acceptance

| Area | Result |
| --- | --- |
| Local workflow recovery | Passed with a real macOS sandbox, including stale executor rejection and exactly one dispatch. |
| Claude Code | Passed a subscription-backed request through Quark with no tools called. |
| Kweo | Passed manual and one-time scheduled launches through Quark, each with a durable provider receipt. The disposable test workflow was removed. |
| Desktop | Live capture and control still need an unlocked graphical session. Mocked adapter tests are not live acceptance. |
| Codex | Passed a subscription-backed, headless read-only request through Quark with no tool actions. |
| SSH | Three of five configured aliases authenticated and ran a read-only command with strict host-key checking. The other two timed out on the latest check. |
| Official Pi comparison | Needs the original frozen V1 spec and benchmark plan, the five public task snapshots, a pinned Pi runtime, and independent grades. Keep hidden fixtures outside either agent's workspace. |

River capture and recovery from an action with no trustworthy outcome are
support limits. Quark needs compositor-verifiable window identity for visual
control, and it does not repeat an action that may have already run.

The [workstation requirements](QUARK_FINAL_MASTER_SPECIFICATION.md)
also describe richer native desktop control, workflow interoperability, and
provider routing than the commands above currently implement. The referenced
frozen V1 spec, benchmark plan, and hidden fixtures were not present in this
workspace, so no official Pi comparison is reported.
