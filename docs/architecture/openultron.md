# OpenUltron orchestrator

The orchestrator runs long coding missions on this computer. It plans nothing
itself: a remote model reasons, the orchestrator decides. Every decision —
which mission runs, which workspace it uses, whether a change enters the
project, whether a mission is accepted — is deterministic code, recorded in
SQLite.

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

Project paths must be real Git repositories inside `ULTRON_PROJECT_ROOT`.
Dangerous shell patterns are refused, and checks are configured by the human,
not proposed by a model.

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
next eligible free model once, audits `model_rotated`, and puts the failed model
into a backoff window. Rotation never crosses into a paid or local model.

The decision for every model is visible in `GET /api/missions/providers` and
`ultron mission status`.

## Speech, permissions and checkpoints

* **Speech is local.** `orchestrator/speech.py` uses the existing
  `faster-whisper` backend to turn audio into text, then feeds the transcript
  into the same conversation pipeline. Audio bytes are never stored or sent
  anywhere; only the transcript reaches a model. Optional local TTS reads a
  reply back, and `/mute` turns that off per conversation. When a backend is
  missing, `status()["speech"]` says so and the request is refused with the
  reason — no fake success.
* **Permissions are code, not prompts.** `orchestrator/permissions.py` gives each
  role a tier: supervisor reads, implementer writes only inside its workspace,
  reviewer reads, integration alone may modify shared state. Every role action
  is checked and the decision is audited (`permission_checked`).
* **Checkpoints are durable.** `workspace_ready`, `change_submitted`,
  `integrated` and `accepted` are written into the mission metadata and the
  audit log. After a crash, the last checkpoint shows what must not be repeated.

## Storage

`~/.openjarvis/orchestrator.db` (WAL) holds conversations, messages, tasks,
missions, sessions, changes (mirrored from CIM), audit, queue, preferences,
provider state, paid authorizations and operations. `cim.db` sits beside it.
Both are ordinary SQLite files; back them up together.

## Recovery

At startup the orchestrator requeues jobs that were `running`, marks sessions
`lost`, and pauses missions that were mid-run so they can be resumed
deliberately. `GET /api/missions/status` reports the recovery summary. A
mission resumes from its recorded state; nothing is re-run automatically
without a queue row.

## Configuration

Environment variables (see `configs/ultron/examples/orchestrator.env.example`):

| Variable | Default | Meaning |
|---|---|---|
| `ULTRON_ORCHESTRATOR_RUNTIME` | `none` | `none`, `opencode`, or `fake` (explicit test runtime) |
| `ULTRON_OPENCODE_URL` | `http://127.0.0.1:4096` | OpenCode server address |
| `ULTRON_OPENCODE_START_SERVER` | `0` | Start `opencode serve` inside each workspace |
| `ULTRON_PROJECT_ROOT` | cwd | Projects must live under this directory |
| `ULTRON_PROJECT_CHECKS` | empty | Semicolon-separated check commands (fallback: `~/.openjarvis/orchestrator-checks.json`) |
| `ULTRON_ALLOW_UNVERIFIED_CHECKS` | `0` | Allow integration with no checks (not recommended) |
| `ULTRON_REQUIRE_REVIEW` | `1` | Require a reviewer verdict for acceptance |
| `ULTRON_CIM_PRE_REVIEW` | `0` | Also gate CIM integration on a review |
| `ULTRON_MAX_CONFLICT_REVISIONS` | `3` | Revision cap per mission |
| `ULTRON_LANE_CONCURRENCY` | all 1 | JSON lane to worker count |
| `ULTRON_SESSION_TIMEOUT` | `900` | Seconds per model session |
| `ULTRON_PAID_INFERENCE_AUTHORIZED` | `0` | Explicit paid-inference switch |
| `ULTRON_PAID_INFERENCE_PROVIDERS` | empty | Providers the switch covers |

Models live in `~/.openjarvis/orchestrator-models.json`; example in
`configs/ultron/examples/orchestrator-models.example.json`. A candidate model
is only used after its cost decision and capability check pass (tools on,
context large enough for the prompt).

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
| POST | `/api/conversations` | Start a conversation |
| POST | `/api/conversations/{id}/messages` | Typed message |
| POST | `/api/conversations/{id}/speech` | Transcript from speech |
| POST | `/api/conversations/{id}/audio` | Local audio bytes (wav) to transcribe |
| POST | `/api/conversations/{id}/speak` | Local TTS for a reply |
| GET | `/api/conversations/{id}/messages` | Message history |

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
documented routes (`/global/health`, `POST /session`,
`POST /session/{id}/message`, `POST /session/{id}/abort`). The tests script it
per role and run the **real** `OpenCodeRuntime` against it over TCP. The stub
binds an ephemeral port (`127.0.0.1:0`), so repeated runs and parallel runs
cannot collide; a test checks two stubs get different ports. That path covers a
mission reaching `accepted` with the file on the canonical branch, the `say`
conversation path, a forced conflict that is revised and accepted on the second
attempt, the refusal of an identical patch, and the error cases (HTTP 500,
missing reply). It has run three times back to back with the same result.

## Limits, stated plainly

* A real `opencode serve` with a hosted free model has **not** been run on this
  machine. The adapter and the whole mission path around it are proven against
  the stub; the vendor server and its model remain the unverified part. Without
  an eligible model, reasoning is **blocked**, by design.
* Provider, editor and voice integrations are out of scope for a mission run;
  the API and CLI are the surface.
* The `fake` runtime exists for tests only and is never selected implicitly.
