# OpenUltron orchestrator

The orchestrator runs long coding missions and tracks everyday work on this
computer. Chat, voice mode and the API share one conversation and one canonical
Work Item / Agent Run model. A local Nemotron interpreter turns messages into
strict proposals; the orchestrator decides what changes. Every decision is
deterministic code, recorded in SQLite.

## Work Items and Agent Runs

* One `work_items` table holds both ordinary to-dos (`runnable: false`) and
  runnable work (`runnable: true`). Only a runnable work item starts an Agent
  Run; ordinary to-dos stay tracked without dispatching anything.
* Agent Runs are separate from Work Items so one item can have multiple runs
  and retries. Canonical API: `/api/work-items`, `/api/work-items/{id}`,
  `/api/work-items/{id}/run`, `/api/runs`, `/api/runs/{id}` with
  approve/reject/cancel/pause/resume controls. Legacy `/api/missions` routes are
  aliases over the same Agent Run records.
* Work item scope changes (title, plan, criteria, project) are refused after
  approval or after a run starts. Every follow-up or retry creates a new run.
* The reviewer must return a strict JSON verdict with a non-empty
  `executive_summary`. It is stored in the completion packet, notification body
  and follow-up answer.

## Zero cost only

* Only `cost_class: "free"` hosted models may run; paid and unknown entries
  fail closed.
* Local reasoning providers (`ollama`, `llama.cpp`, `lmstudio`) are refused
  even when `cost_class` says free. Local Magnitude/Nemotron is used only for
  bounded text interpretation.
* There is no paid authorization path: the env vars, DB table and API were
  removed. Status reports `Policy: zero_cost_only` and paid inference disabled.
* With no eligible model the run is `blocked_provider_unavailable`. The scope
  is not expanded and the run does not silently continue.

## Roles

| Role | Model session | Owns |
|---|---|---|
| Supervisor | `supervisor.reasoning` | Interprets a message, proposes a mission or task, answers questions |
| Implementer | `implementer.implementation` | Works inside one isolated Git worktree and returns a summary |
| Reviewer | `reviewer.review` | Reviews the **integrated** diff and returns `pass`, `revise` or `escalate` |

Roles are separate sessions with separate prompts. No role can approve its own
work: acceptance recomputes evidence from the store and the change record, and
only `review.accept` moves a mission to `ACCEPTED`.

The Change Integration Manager (CIM) is separate again — see
[docs/cim](../cim/README.md).

## One message, end to end

```
POST /api/conversations/{id}/messages   (or `ultron mission say`)
        │
        ├─ "/status", "/mute", "cancel <id> confirm" ──▶ deterministic command
        │
        └─ otherwise ──▶ interactive lane: interpret_message
                             │ supervisor proposes JSON
                             ▼
                        proposal applier (validation, version checks)
                             │
              ┌──────────────┴───────────────┐
        create_task / update_task      create_mission
              │                              │
        task store (versioned)          implementation lane: run_mission
                                             │ git worktree at head
                                             │ implementer session
                                             ▼
                                        change proposal
                                             │ integration lane: CIM
                                             │ staging tree + checks + apply
                                             ▼
                                        fast-forward the project
                                             │ review lane: reviewer session
                                             ▼
                                        acceptance checks → ACCEPTED
```

A failed review reverts the integration commit and queues a revision with the
reviewer's findings. A failed CIM apply dispatches a revision with the conflict
report. Both are bounded by `ULTRON_MAX_CONFLICT_REVISIONS`.

## States

Mission: `created → ready → scheduled → running → implementation_complete →
integration_pending → acceptance_pending → accepted`, with `planning`,
`review_pending`, `revision_required`, `paused`, `blocked_*`, `failed`,
`rejected`, `cancelled` as side states. Transitions are guarded centrally
(`models.ensure_mission_move`); an illegal move raises instead of writing.

Task: `open → in_progress → done`, plus `blocked`, `waiting_for_user`,
`cancelled`. Every task carries a `version`; a model update must name the
version it read, so a stale edit is refused (`StaleVersion`) instead of
overwriting.

Message: `received → normalized → routed_deterministic | interpretation_pending
→ interpreted → validated → applied | failed`. A newer user message in the same
conversation supersedes a pending interpretation; the older message is marked
`failed` with the reason.

## Lanes and concurrency

Six lanes, each with its own thread pool: `interactive`, `planning`,
`implementation`, `review`, `integration`, `maintenance`. Work is a row in a
queue table with `status`, `priority`, `attempts` and a dedupe key. Defaults are
one worker per lane; `ULTRON_LANE_CONCURRENCY='{"implementation":2}'` raises a
lane. A provider outage requeues the job with a backoff instead of failing the
mission, and the mission becomes `blocked_provider_unavailable`.

## Workspaces

Each mission gets `git worktree add` under `~/.openjarvis/workspaces/<mission>`
on branch `ultron/<mission>` at the current head. The implementer works only
there. Nothing is allowed to edit the canonical checkout directly: the change
travels as a patch through CIM, which stages its own tree at the latest head.

Project paths must be real Git repositories **inside** `ULTRON_PROJECT_ROOT`.
The path is resolved first, so `..`, a symlink and a case variant cannot escape;
an ancestor of the root is refused too, because accepting it would widen the
scope to everything above. Protected directories (`~/.ssh`, `~/.aws`, the
OpenUltron key file, and so on) are refused before a worktree is created.
Dangerous shell patterns are refused, a configured check must match exactly
(no `pytest && ...` suffix), and checks are configured by the human, not
proposed by a model. A patch can only name project-relative paths: `..`,
absolute paths, drive letters and secret files are rejected by the CIM contract
before anything is applied.

## Zero spend by default

* `PAID_INFERENCE_DISABLED` is the default state.
* A model may run only when its registry entry has `cost_class: "free"` and it
  is a hosted provider (`opencode`).
* Local inference (`ollama`, `llama.cpp`, `lmstudio`) is refused even when
  `cost_class` says free.
* `cost_class: "unknown"` fails closed.
* Paid inference needs **both** `ULTRON_PAID_INFERENCE_AUTHORIZED=1` with
  `ULTRON_PAID_INFERENCE_PROVIDERS` **and** a recorded per-provider
  authorization row in the database. Setting the env var alone changes nothing.
* With no eligible model the mission is `blocked_provider_unavailable`. The
  scope is not expanded and the run does not silently continue.

**Rotation.** A role session takes the first eligible free model that meets its
capability needs (tools for the implementer, 8k context for implementer and
reviewer). If that model fails at runtime, the session runner rotates to the
next eligible free model, audits `model_rotated`, and puts the failed model into
a backoff window: a provider `retryAfterMs` value when present (clamped to 24
hours), otherwise 60 seconds. Each attempt closes its runtime when done, and a
cancelled turn is recorded as cancelled without rotating or marking the model
unavailable. Rotation never crosses into a paid or local model.

The decision for every model is visible in `GET /api/missions/providers` and
`ultron mission status`.

## Speech, permissions and checkpoints

* **Speech is local.** `orchestrator/speech.py` uses the existing
  `faster-whisper` backend to turn audio into text, then feeds the transcript
  into the same conversation pipeline. Audio bytes are never stored or sent
  anywhere; only the transcript reaches a model. Optional local TTS reads a
  reply back, and `/mute` turns that off per conversation. Cloud STT/TTS
  providers are refused even when cloud API keys or `ULTRON_ALLOW_CLOUD_TTS`
  are present. The `desktop`/`speech` extras install `faster-whisper` and PyAV.
  When installed, the first transcription downloads the Whisper model once to
  the Hugging Face cache. When a backend is missing, `status()["stt"]` and
  `status()["tts"]` say so and the request is refused with the reason — no
  fake success.
* **Permissions are code, not prompts.** `orchestrator/permissions.py` gives each
  role a tier: supervisor reads, implementer writes only inside its workspace,
  reviewer reads, integration alone may modify shared state. Every role action
  is checked and the decision is audited (`permission_checked`).
* **Checkpoints are durable.** `workspace_ready`, `change_submitted`,
  `integrated` and `accepted` are written into the mission metadata and the
  audit log. After a crash, the last checkpoint shows what must not be repeated.

## Storage

`~/.openjarvis/orchestrator.db` (WAL, schema v4) holds conversations,
messages, work items, agent runs (legacy `missions`), sessions, changes
(mirrored from CIM), audit, queue, preferences, provider state and operations.
The former paid-authorization table was removed. `cim.db` sits beside it. Both
are ordinary SQLite files; back them up together. Speech routes use the local
Piper/Kokoro voice and local Whisper only; the frontend speech queue pauses in
place on barge-in and resumes from the same sentence position through the HUD
or Dashboard button, or with “keep going with your explanation”.

## Recovery

At startup the orchestrator requeues jobs that were `running`, marks sessions
`lost`, and pauses missions that were mid-run so they can be resumed
deliberately. `GET /api/missions/status` reports the recovery summary.
`/resume` then queues the job for the recorded stage, not a generic re-run:

| Recorded stage | Queued job |
|---|---|
| change integrated, review pending | `review_mission` — the change is **not** integrated again |
| change submitted, integration pending | `integrate` — the implementer does **not** run again |
| conflict or failed review revision | `revise_change` in the recorded mode |
| anything earlier | `run_mission` |

A retried submission whose patch already exists (same SHA-256) is matched to
the integrated change and resumed, so a crash after submission cannot create a
second change or fail the mission. An unknown base revision is refused by CIM
rather than treated as merely stale.

## Configuration

Environment variables (see `configs/ultron/examples/orchestrator.env.example`):

| Variable | Default | Meaning |
|---|---|---|
| `ULTRON_ORCHESTRATOR_RUNTIME` | `none` | `none`, `opencode`, or `fake` (explicit test runtime) |
| `ULTRON_OPENCODE_URL` | empty (auto-discover) | OpenCode 2.x v2 service URL; empty asks the OpenCode CLI for the running service |
| `ULTRON_OPENCODE_START_SERVER` | `0` | Start a private `opencode serve` inside each workspace; the launcher turns this on only when no shared service is running |
| `ULTRON_OPENCODE_COMMAND` | `opencode` | CLI name or path; the OpenCode Desktop bundled `opencode-cli` is found as a fallback |
| `ULTRON_PROJECT_ROOT` | cwd | Projects must live under this directory |
| `ULTRON_PROJECT_CHECKS` | empty | Semicolon-separated check commands (fallback: `~/.openjarvis/orchestrator-checks.json`) |
| `ULTRON_CHECK_TIMEOUT` | `900` | Seconds a single check may run before its process tree is stopped |
| `ULTRON_CHECK_ENV_PASSTHROUGH` | empty | Comma-separated variable names a check may see; secret-like names are refused |
| `ULTRON_ALLOW_UNVERIFIED_CHECKS` | `0` | Allow integration with no checks (not recommended) |
| `ULTRON_REQUIRE_REVIEW` | `1` | Require a reviewer verdict for acceptance |
| `ULTRON_CIM_PRE_REVIEW` | `0` | Also gate CIM integration on a review |
| `ULTRON_MAX_CONFLICT_REVISIONS` | `3` | Revision cap per mission |
| `ULTRON_LANE_CONCURRENCY` | all 1 | JSON lane to worker count |
| `ULTRON_SESSION_TIMEOUT` | `900` | Seconds per model session |
| `ULTRON_PAID_INFERENCE_AUTHORIZED` | `0` | Explicit paid-inference switch |
| `ULTRON_PAID_INFERENCE_PROVIDERS` | empty | Providers the switch covers |
| `ULTRON_LOCAL_PROVIDER` | `magnitude` (from env) | `magnitude` or `none`; programmatic config defaults to `none` |
| `ULTRON_MAGNITUDE_BASE_URL` | `http://127.0.0.1:10100/inference/v1` | Loopback Magnitude OpenAI-compatible API |
| `ULTRON_LOCAL_MODEL_ID` | Nemotron 3.5 Bolt E4B Q4_K_M GGUF | Exact model id from Magnitude `/models` |
| `ULTRON_LOCAL_PROMPT_PATH` | empty | Alternate prompt template; empty uses the packaged template |

Text interpretation runs through the local model layer when a local provider
is configured; the prompt template is stored at
`src/ultron/orchestrator/prompts/LOCAL_INTERPRETATION_PROMPT.md`. See
`docs/architecture/local-interpretation.md` and
`configs/ultron/examples/local-interpretation.env.example`.

The OpenCode service uses HTTP Basic auth (user `opencode`). The password
comes from `OPENCODE_PASSWORD`, `OPENCODE_SERVER_PASSWORD`, or
`~/.config/opencode/service.json` in that order; the URL comes from
`ULTRON_OPENCODE_URL` or from `opencode-cli service status`.

Models live in `~/.openjarvis/orchestrator-models.json`; example in
`configs/ultron/examples/orchestrator-models.example.json`. A candidate model
is only used after its cost decision and capability check pass (tools on,
context large enough for the prompt). The example registry lists ten free
hosted OpenCode models. A failed model is marked unavailable and the session
rotates to the next eligible one, so a free usage limit on one model does not
block a mission while another free model has quota.

## Cold start

`Start Ultron.cmd` runs `.venv\Scripts\pythonw.exe -m ultron.launcher --open`.
The launcher uses `~/.openjarvis` (or `ULTRON_HOME` when set) and loads its
`orchestrator.env` as defaults (`%VAR%` placeholders are expanded from the
environment), then:

1. starts Magnitude on the default loopback endpoint when it is not running,
   loading the configured model, and waits until Magnitude reports the model
   loaded and `Ready`; the CLI is found on `PATH` or in
   `%LOCALAPPDATA%\Programs\Magnitude CLI`;
2. finds the running OpenCode 2.x service with the OpenCode CLI (starting its
   background service when needed);
3. starts the Ultron API on `127.0.0.1:8000` with
   `ULTRON_ORCHESTRATOR_RUNTIME=opencode`, or reuses a running API only when its
   runtime, models, started state and effective config match the current
   environment (an idle mismatched API is restarted; a busy one is left alone);
4. starts the HUD on `http://localhost:5173/` and opens
   `http://localhost:5173/ultron` unless `ULTRON_NO_BROWSER=1`.

Running services are reused when their configuration matches. The launcher
does not run an inference warm-up, so the first local reply after a cold start
is slower while the prompt cache fills. The launcher defaults
`ULTRON_LOCAL_COMPACT_CONTEXT=1` when the env file does not set it, matching
the benchmark configuration; set it to `0` to send full context. It also
defaults `ULTRON_LOCAL_REASONING_EFFORT=none`. `start.log` records each step;
`magnitude.log`, `server.log` and `hud.log` hold the child output. If no
OpenCode service is running and its CLI cannot start one, the launcher sets
`ULTRON_OPENCODE_START_SERVER=1` so the API starts a private `opencode serve`
for each workspace. On a first start the launcher creates
`orchestrator-models.json` from the example registry, and the API creates its
SQLite store and applies migrations in the home directory.

Cold start was verified on 2026-12-15 from `Start Ultron.cmd` with Magnitude,
OpenCode, the API and the HUD stopped, in both an empty temporary
`ULTRON_HOME` and the normal home. Each run completed in about 33 s; Magnitude
reported the model `Ready` when the launcher finished, the fresh home received
the ten-model registry and schema v4 SQLite stores, the API reported
`runtime=opencode`, ten models, Magnitude with compact context and reasoning
`none`, a healthy local probe and available local speech/TTS, and the HUD
served `/ultron` with 200 (the removed API `/ui` returned 404). A fresh-home
non-task message returned the correct answer with zero Work Items and 813
prompt tokens; the first reply took 14.78 s total and 13.02 s TTFT with a cold
prompt cache, while the benchmark's separate warm-up brings latency under its
targets. A second run reused all four running services with unchanged PIDs.

## HTTP API

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/missions/status` | Lanes, models, spend policy, counts, recovery |
| GET | `/api/missions/providers` | Each model with its cost decision |
| GET | `/api/missions/lanes` | Queue depth per lane |
| GET | `/api/missions` | List missions (`state`, `project_path`, `limit`) |
| POST | `/api/missions` | Create a mission directly (no supervisor) |
| GET | `/api/missions/{id}` | Mission, tasks, changes, sessions, audit |
| POST | `/api/missions/{id}/approve\|reject\|pause\|resume\|cancel` | Controls |
| GET | `/api/missions/audit` | Audit log |
| GET | `/api/missions/local-model` | Local provider/model/prompt status (`?probe=1` checks Magnitude) |
| POST | `/api/conversations` | Start a conversation |
| POST | `/api/conversations/{id}/messages` | Typed message |
| POST | `/api/conversations/{id}/speech` | Transcript from speech |
| POST | `/api/conversations/{id}/audio` | Local audio bytes (wav) to transcribe |
| POST | `/api/conversations/{id}/speak` | Local TTS for a reply |
| GET | `/api/conversations/{id}/messages` | Message history (includes completion notices) |
| GET | `/api/notifications` | Durable completion notices (`conversation_id`, `unread_only`, `limit`) |
| GET | `/api/conversations/{id}/notifications` | Conversation notices and unread count |
| POST | `/api/conversations/{id}/notifications/{notification_id}/read` | Mark one notice read |
| GET | `/ui` | Local mission page (list, detail, controls, create form) |

Writes return 202/201 with the queued message or the mission; the model runs on
a lane, not on the request thread.

## CLI

```
ultron mission status
ultron mission list [--state running]
ultron mission show <mission-id>
ultron mission create "<goal>" --project <path> --plan "step" --criteria "check"
ultron mission approve|reject|pause|resume|cancel <mission-id>
ultron mission providers
ultron mission audit [--mission <id>] [--limit 50]
ultron mission new-conversation --title work --project <path>
ultron mission say <conversation-id> "add a greeting file"
```

## How the adapter is verified

`tests/orchestrator/stub_opencode.py` is a local HTTP server that speaks the
OpenCode 2.x v2 routes used by the adapter (`GET /api/info`,
`POST /api/session`, `POST /api/session/{id}/prompt`,
`POST /api/experimental/session/{id}/wait`, `GET /api/session/{id}/message`
with cursor pagination, `POST /api/session/{id}/interrupt` and
`DELETE /api/session/{id}`). It enforces HTTP Basic auth. The tests script it
per role and run the **real** `OpenCodeRuntime` against it over TCP. The stub
binds an ephemeral port (`127.0.0.1:0`), so repeated runs and parallel runs
cannot collide; a test checks two stubs get different ports. That path covers a
mission reaching `accepted` with the file on the canonical branch, the `say`
conversation path, a forced conflict that is revised and accepted on the second
attempt, the refusal of an identical patch, and the error cases (HTTP 500,
missing reply). `tests/orchestrator/test_opencode_v2_runtime.py` covers auth,
the session payload, transcript parsing, pagination, failed turns, cancellation
and service discovery with HTTPX's mock transport.

Against the real OpenCode Desktop 2.5.1 service, the adapter was run live on
this PC with Basic auth and a free model. A scratch Git repository mission
reached `accepted`: the implementer wrote the file in its worktree, CIM ran the
project check on the staging tree, fast-forwarded the canonical branch, and the
reviewer passed the integrated diff. The live run exposed and fixed three
issues that the stub could not: model rotation for the reviewer, a one-turn
reviewer prompt that does not call tools, and test caches (`.pyc`,
`.pytest_cache`) leaking into workspace diffs and CIM commits. See D-022.

## Local web page

`GET /ui` serves one static page from the API process. It lists missions, shows
the selected mission's tasks, changes and recent audit, and offers approve,
reject, pause, resume, cancel and a small create form. It calls only the same
JSON API on the same origin, loads no external resource, and is sent with a
restrictive Content-Security-Policy and `nosniff`. It has **no login**, so it is
for a server bound to `127.0.0.1`; `docs/architecture/remote-access.md` records
the requirements for reaching it from a phone without exposing the machine.

## Limits, stated plainly

* The OpenCode 2.5.1 adapter was run live on this machine against the running
  OpenCode Desktop service with Basic auth and a free hosted model. A scratch
  Git repository mission reached `accepted` (implementer → CIM check →
  fast-forward integration → reviewer → 6/6 acceptance checks).
* OpenCode's free hosted models enforce per-model usage limits (HTTP 429 with a
  reset roughly an hour away). A failed turn marks the model unavailable for
  the provider's `retryAfterMs` (clamped to 24 hours) and the session rotates
  across all eligible free models; when every model is limited the mission
  enters `blocked_provider_unavailable` and retries with backoff. Without any
  eligible model, reasoning stays **blocked**, by design.
* **The implementer is not OS-sandboxed.** It runs in an OpenCode session inside
  its worktree, and OpenCode executes the model's own tool calls with the
  user's account. OpenUltron confines what a mission may touch and what may
  enter the project (worktree, project root, patch contract, CIM-only
  integration), but it cannot confine an arbitrary shell command the model
  chooses to run. Configure OpenCode's permissions and use a dedicated account
  for live missions. This is the largest remaining security gap.
* **A check gets a small environment, a fixed working directory and a timeout —
  not a filesystem sandbox.** Three properties, tested separately:
  1. *Environment:* the platform allowlist (search path, temporary directory,
     home), every `ULTRON_*` value and the names in
     `ULTRON_CHECK_ENV_PASSTHROUGH`. A name that looks like a credential
     (`KEY`, `TOKEN`, `SECRET`, `PASSWORD`, `CREDENTIAL`) is never passed, even
     when listed.
  2. *Working directory:* the check starts in the staging worktree and its
     children inherit it. The CIM refuses a missing staging tree, a staging
     path that resolves into the canonical project, a staging root inside the
     project and a staging tree that moves between commands.
  3. *Filesystem:* none. The check runs as the server's account, so an absolute
     path, a computed deep relative path and a junction or symlink inside the
     tree reach outside staging; the adversarial tests assert that those reads
     and writes **succeed**.
  The strongest available safeguard is detection. A staging worktree shares the
  project's object store, configuration and hooks, so before and after each
  check the CIM fingerprints HEAD, the worktree status, refs, the worktree
  list, `.git/config` and `.git/hooks`. A check that changes any of them fails
  the change with `a project check was stopped: the canonical project changed`;
  nothing is integrated, and the staging tree is removed as after any failure.
  `.git/index` and loose objects are not covered, and a write outside the
  canonical project is invisible. The fingerprint covers the check's own run;
  a check that leaves a background process can write after it. Staging is
  checked again before the patch, every check and the commit, so a link swapped
  in later is refused rather than followed into the checkout. A check that runs
  `git branch`, `git worktree add` or `git config` against its own tree changes
  the shared repository and fails as `refs`, `worktrees` or `config`; use
  `git init` for throwaway repositories. Real confinement needs an OS boundary;
  see D-018 and D-021.
* `ULTRON_CHECK_TIMEOUT` (default 900 s) bounds each check; a timeout stops the
  check's whole process tree, fails the change with
  `required checks failed: <command> (timed out after N s)`, and the staging
  tree is removed in the same way as any other failed check.
* Provider, editor and voice integrations are out of scope for a mission run;
  the API and CLI are the surface.
* The `fake` runtime exists for tests only and is never selected implicitly.
