# Local text interpretation

OpenUltron can interpret typed text and externally transcribed speech through
a local model before the normal orchestrator proposal pipeline. The layer is
provider-neutral (`LocalModelProvider`); the configured provider is Magnitude
(`magnitude`), reached only through its loopback OpenAI-compatible API.

## Flow

1. A message enters through `POST /api/conversations/{id}/messages` (typed) or
   `POST /api/conversations/{id}/speech` (transcript). Both store the raw
   utterance text and set `source` / `modality` metadata; empty or whitespace
   input is rejected with a validation error.
2. The interactive lane claims `interpret_message` jobs in per-conversation
   order. When `local_provider` is enabled the local interpreter runs instead
   of the remote supervisor; there is no fallback to another provider.
3. `LocalInterpreter` builds a compact, bounded context (active entity,
   recent entities, pending clarification, relevant entities, current time and
   timezone) and renders the stored prompt template
   `src/ultron/orchestrator/prompts/LOCAL_INTERPRETATION_PROMPT.md`. The
   template and the canonical domain schema are sent with every utterance.
4. Magnitude is asked for one non-streaming chat completion at
   `POST /inference/v1/chat/completions` with the exact configured model id.
   The provider validates the id against `GET /inference/v1/models` (cached
   briefly by `ULTRON_LOCAL_MODEL_CHECK_TTL`) and sets temperature, token cap
   and reasoning effort. A missing model is reported as `model_unavailable`.
5. The reply is parsed as strict JSON: no prose, code fences or duplicate keys.
   It must match the contract `intent`, `operations`, `clarification_required`,
   `clarification_question`; each operation is mapped to the existing
   `openultron.proposal.v1` schema and validated again by the existing
   proposal parser.
6. Deterministic validation checks target IDs, conversation ownership, versions,
   task/mission state rules, dependencies, cycles, approval scope and
   already-satisfied updates. Nothing mutates before validation. All operations
   of one response are applied in one store transaction; any failure rolls the
   whole response back.
7. The outcome is recorded as an audit event
   (`local_interpretation_outcome`) and reflected in the message state and the
   assistant reply: `applied`, `no_op`, `clarification_required`,
   `validation_failed`, `invalid_model_output`, `provider_unavailable`,
   `model_unavailable`, `timeout`, `invalid_response`, `generation_failure` or
   `cancelled`.

Model output is always untrusted data. The model never writes to the store
directly and never edits project files.

## Work Items, Agent Runs and non-task answers

One canonical contract separates conversation, retrieval and execution:

* The model output is strictly `intent`, `operations`, `answer`,
  `clarification_required`, `clarification_question`. Intents are
  `create_work_item`, `update_work_item`, `cancel_work_item`, `mixed`, `answer`
  and `clarify`.
* A non-task message gets a short local Nemotron `answer` (outcome `answered`):
  no work item is created, no Agent Run starts and no cloud model is called.
* Task messages create or update a Work Item. `runnable` decides execution:
  ordinary to-dos stay tracked with no Agent Run; only runnable work items
  create runs, and retries or follow-ups create additional runs for the same
  item.
* Work Item scope changes are blocked after approval or once a run starts.

## Immediate acknowledgement, background work and completion notices

A slow reply is acknowledged immediately with **“Working on it, I'll get back
to you in a second.”** before interpretation or a run continues; `/` Chat and
`/ultron` voice both show it and keep the conversation open. A run is accepted
as background work on the existing scheduler lanes. In the Work Item model,
creating a runnable item can start an Agent Run; creating a plain to-do does
not. The interactive lane stays available while implementation, integration
and review run, and separate runs execute concurrently in their own worktrees.
The reviewer returns a required non-empty `executive_summary`, which is stored
in the completion packet and the notification body.

When a mission reaches a terminal state (`accepted`, `failed`, `cancelled` or
`rejected`), `notifications.ensure_terminal_notification` persists one bounded
completion packet in `mission.result["completion_packet"]` and inserts one
`notifications` row plus one concise assistant message (modality `system`) in
the conversation. The packet contains the canonical job id, title, status,
mission state, conversation id, completion time, a short summary, bounded
result details (`key`, `title`, `content`) and artifact references. Details
come from stored change/evidence/review/task data: changed files, integration
revision, configured checks with pass/fail output tail, review verdict and
findings, task states and the failure/cancellation/rejection reason. Artifact
references cover the workspace path, change id, integrated revision, changed
file paths and session ids when they exist. The notification body is a short
heads-up only; it never pastes raw agent output or a long summary.

Delivery is idempotent and durable. The notification id is
`notif:<mission_id>` and the conversation message id is
`msg-notif-<mission_id>`; retries, restarts and reconnects return the stored
rows instead of creating duplicates. `recovery.reconcile` backfills terminal
missions that are missing a notice and reports `notifications_created`.
Failures and cancellations use distinct statuses and bodies, never a success
message.

Follow-ups about a finished job (for example "show me the test results",
"did the tests pass?" or "what did it change?") are resolved deterministically
from the retained completion packets before the model is called. A single
recent job or an explicit title/id selects the packet; several plausible jobs
ask one concise clarification question. A detail present in the packet is
answered directly. A missing detail is reported as not retained, and no new
agent run or full output retrieval starts. A pending clarification still goes
to the normal interpretation path.

A status or progress question about an already-running job (for example "how
is the mission going?") resolves to the canonical active mission record in the
conversation. It returns the recorded state, title, mission id and reason
without calling the model or starting a duplicate job. If several active jobs
match, the same one-question clarification rule applies. Active and completion
follow-ups work after a process restart because they read only persisted
missions, notifications and packets.

Canonical API:

* `GET/POST /api/conversations`, `GET /api/conversations/{id}`,
  `POST /api/conversations/{id}/messages` (immediate acknowledgement while
  pending), plus `/speech`, `/audio` and `/speak`.
* `GET/POST /api/work-items`, `GET/PATCH/DELETE-like POST /api/work-items/{id}`,
  `POST /api/work-items/{id}/run`, `POST /api/work-items/{id}/cancel`.
* `GET /api/runs`, `GET /api/runs/{id}` and approve/reject/cancel/pause/resume.
  Legacy `/api/missions` aliases remain for compatibility.
* `GET /api/conversations/{id}/notifications?unread_only=&limit=`,
  `POST /api/conversations/{id}/notifications/{notification_id}/read`,
  `GET /api/notifications?conversation_id=&unread_only=&limit=`,
  `POST /api/notifications/{notification_id}/read`.
* `GET /api/status`, `/api/providers`, `/api/local-model?probe=true`,
  `/api/workspace/default` (project root, default Git project and runtime),
  `/api/audit`, `/api/lanes`, `/api/states`; the legacy health/info paths are
  available under `/api/missions/...`.
* Work Item policy applies to to-dos and runs alike: any supplied project path
  must be inside `ULTRON_PROJECT_ROOT`, a runnable item needs an existing Git
  repository (explicit path, conversation path, `ULTRON_DEFAULT_PROJECT`, or a
  Git project root), and changing `runnable` revalidates the stored path.
  Once an item has an Agent Run, its scope fields are locked; only
  `project_path` can be corrected while the latest run is recoverably
  `blocked_permission` or `failed` without approval, and the blocked run is
  updated before the retry. `blocked_permission` runs do not block a fresh
  run, and cancelling or rejecting a run leaves the Work Item open for retry
  while cancelling the Work Item itself keeps it cancelled.
* Local speech endpoints on the slim server: `GET /v1/ultron/voice/info`,
  `POST /v1/ultron/speak` (Piper/Kokoro local WAV only),
  `POST /v1/speech/transcribe` (local Whisper), `GET /v1/speech/health` and
  `GET /v1/speech/tts/health` (`cloud: false`). The built frontend is served at
  `/` with `/ultron` voice HUD, `/dashboard`, `/settings` and `/logs`; embedded
  `/ui` returns 404.
* Barge-in in `/ultron` truly pauses speech (the current sentence keeps its
  playback offset and the remaining queue stays intact). Resume through the HUD
  or Dashboard button, or say “keep going with your explanation”. Paid/cloud
  voice fallbacks were removed.

`GET /api/conversations/{id}/messages` also returns the notification message,
so a reconnecting client sees it through the existing message channel.

## Configuration

See `configs/ultron/examples/local-interpretation.env.example`.

| Variable | Default | Meaning |
|---|---|---|
| `ULTRON_LOCAL_PROVIDER` | `magnitude` (from env) | `magnitude` or `none`; programmatic `OrchestratorConfig()` defaults to `none` to keep the remote supervisor path |
| `ULTRON_MAGNITUDE_BASE_URL` | `http://127.0.0.1:10100/inference/v1` | Magnitude OpenAI-compatible base URL; must be loopback |
| `ULTRON_LOCAL_MODEL_ID` | Nemotron 3.5 Bolt E4B Q4_K_M GGUF id | Exact id from `GET /inference/v1/models` |
| `ULTRON_LOCAL_TEMPERATURE` | `0.0` | Sampling temperature |
| `ULTRON_LOCAL_MAX_TOKENS` | `600` | Completion token cap |
| `ULTRON_LOCAL_TIMEOUT` | `30` | Request timeout in seconds |
| `ULTRON_LOCAL_REASONING_EFFORT` | `none` | `none`, `low`, `medium` or `high` |
| `ULTRON_LOCAL_MODEL_CHECK_TTL` | `30` | Seconds to cache the model inventory check |
| `ULTRON_LOCAL_PROMPT_PATH` | empty | Optional alternate template path; empty uses the packaged template |
| `ULTRON_LOCAL_MAX_RECENT_ENTITIES` | `5` | Bounded recent entity count |
| `ULTRON_LOCAL_MAX_RELEVANT_ENTITIES` | `10` | Bounded relevant entity count |

`GET /api/missions/local-model` reports the configured provider, model, base
URL, prompt path, limits and last interpretation outcome; `?probe=1` also
queries Magnitude health.

The prompt template is `src/ultron/orchestrator/prompts/LOCAL_INTERPRETATION_PROMPT.md`
and must contain the placeholders `current_datetime`, `timezone`,
`active_entity`, `recent_entities`, `pending_clarification`,
`relevant_entities`, `allowed_domain_schema` and `user_utterance`. It is loaded
on interpreter construction and rendered with one-pass substitution so a
placeholder-looking string inside the user's utterance is preserved verbatim.

## Verification

* `tests/orchestrator/test_local_interpretation.py` covers input preservation,
  rejection of empty input, typed and speech-transcript equivalence, create /
  update / cancel / mission semantics, clarification and pending state,
  no-op repeats, validation failures with no mutation, per-conversation
  ordering, prompt rendering and bounded context.
* `tests/orchestrator/test_local_magnitude.py` covers the Magnitude adapter
  against `tests/orchestrator/stub_magnitude.py`, exact model request and
  paths, missing model, HTTP errors, timeout, invalid reply, loopback config,
  provider-failure no-fallback behavior and the HTTP API.
* `tests/orchestrator/test_local_interpretation_live.py` is an opt-in live
  smoke test (`ULTRON_RUN_LIVE_TESTS=1`).
* `scripts/benchmark_local_interpretation.py` runs six sequential utterances
  against the real local model and reports schema compliance, semantic
  correctness, duplicate or invented operations, tokens and latency.
* `tests/orchestrator/test_local_benchmark.py` checks that the token parts sum
  to each case total, that date/time is absent from the baseline template, that
  crafted duplicate or invented operations make the report `ok` flag false,
  that empty result states fail safely instead of crashing, and that the
  benchmark's temporary Git project satisfies the runnable path policy, and
  that draining the benchmark skips queued planning jobs. The benchmark drains
  only the interactive interpretation lane so Agent Run lifecycle changes
  cannot alter Work Item state during a no-op case; its JSON report includes a
  `fixture` field and a `limitations` field.
* `tests/orchestrator/test_notifications.py` covers immediate background
  acknowledgement, continued prompts while a mission runs, active-job status
  questions without duplicate work, two missions finishing out of order while
  other prompts run, completion packet content/bounds/artifact references,
  failed/cancelled/rejected wording through the HTTP API, idempotent delivery,
  restart backfill and pending-notice persistence, HTTP-level read/unread and
  status reporting after restart, follow-ups from retained data after restart
  (including missing details and ambiguous jobs), natural-language follow-ups,
  local-mode follow-ups without a model call, and the notification API.
* `tests/orchestrator/test_audit_regressions.py` covers runnable work items
  without a resolvable project, explicit/default Git projects, to-do and
  legacy-bad paths outside the root, `WorkspaceManager` allowed-root
  enforcement, awaiting-approval scope locking, blocked-permission path
  recovery and retry, cancelled/rejected-run retryability, and local-only
  speech with cloud keys and TTS opt-in present.

### Current measured results (2026-12-15, final HEAD validation)

Hardware: the configured Magnitude server on this PC. Model:
`hf:nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-4GB/Nemotron-3.5-Bolt-E4B-Q4_K_M.gguf`.

Live six-utterance benchmark on the final code (three consecutive runs after
the benchmark fixture was fixed):

* **All runs: 6/6 schema compliant, 6/6 semantically correct**, 0 duplicate
  or invented operations, and `token_split_valid: true`.
* Final run: average prompt tokens **1511.3**, average total latency
  **14.609 s**, average time to first token **7.177 s**. Per-case prompt
  tokens were 1279-1632, total latency 12.406-18.421 s and time to first token
  4.793-8.457 s; context plus utterance was 299.3 tokens on average.
* Two preceding runs after the same fix: 1510.5 and 1505.3 average prompt
  tokens, 14.682 s and 14.167 s average total latency, 6.991 s and 7.251 s
  average time to first token; prompt ranges 1279-1631 and 1279-1625, total
  11.844-18.906 s and 12.609-15.500 s, time to first token 4.868-8.216 s and
  5.133-8.448 s, context plus utterance 298.5 and 293.3.
* Earlier runs on the same day gave the same 6/6 schema, 6/6 semantic and
  0 duplicate/invented results at 1486.3, 1482.8 and 1482.7 average prompt
  tokens, 21.789 s, 16.995 s and 18.437 s average total latency, and 9.606 s,
  8.224 s and 9.051 s average time to first token.

Prompt token breakdown, measured with Magnitude's own `usage.prompt_tokens`
(the template baseline has empty context, date/time and utterance; the runtime
date/time and timezone are counted only in the conversation context):

| Component | Tokens | Share |
|---|---:|---:|
| Stored prompt template | 832 | 55.05% |
| Domain schema | 380 | 25.14% |
| Conversation context plus utterance (includes runtime date/time) | 299.3 | 19.80% |
| Conversation history | 0 | 0% |
| **Total** | **1511.3** | **100%** |

The parts sum exactly to the total.

The irreducible template plus schema floor is **1212 tokens (80.20%)**. The stored template alone is **832 tokens**, above the prior compact target of
about 487 prompt tokens. The template is sent unchanged, as the mission
requires.
 The domain schema is 380 tokens and keeps every required field,
operation form, type and enum; duplicated schema prose was removed. Context is
bounded and deduplicated: the active, recent and relevant entities are rendered
once, and no transcript or conversation history is sent. Prompt total varies
slightly between runs because the rendered context includes the runtime date,
time, timezone and the model's own applied Work Item changes.

The duplicate/invented-operation check compares each case against its expected
operations and created-task count. It flags a repeated operation name or extra
created task as a duplicate, and an operation the utterance did not ask for or
any store change for the no-op case as invented. The live run reported 0. A
focused test exercises crafted repeated-operation, extra-created-task,
unrequested-operation and no-op-store-change samples; each sets the report
`ok` flag to false.

Targets were 100% schema compliance, 6/6 semantic correctness, 0 duplicate or
invented operations, 0 incorrect ambiguity resolution, under 5 s average total
latency and under 2 s average time to first token. The schema and semantic
targets are met; ambiguity resolution is covered by the deterministic test
suite, not by the six live cases. The latency targets are **not met**.
 At 1279-1632 prompt
tokens on the final run, measured time to first token was 4.79-8.46 s; even the
1212-token floor is far above 2 s, and total latency was 12.41-18.42 s. The
floor is set by the stored template (832 tokens), the required domain schema
(380 tokens), and the model/hardware throughput. Conversation history is 0, so
trimming history cannot close the gap.

The Work Item contract added creation, update and cancellation operations, so
prompt tokens grew from the earlier mission/task pass (1190.3 average) to
1486.3-1511.3 average across live runs, with schema compliance and semantic
correctness staying 6/6 and 0 duplicate/invented operations. The calibration
baseline is fully empty, so runtime date/time and rendered context count in
context instead of template.
Final post-audit checks
(2026-12-15): `tests/orchestrator` **332 passed, 2 skipped**, `tests/cim` plus
`tests/server` **655 passed, 1 skipped**, frontend Vitest **136 passed** (27
files), `npm run build` succeeded, and `ruff check` is clean. Live smoke on the
slim server verified `/api/workspace/default` returns `default_project`,
`C:/Windows` is refused for a to-do with HTTP 409, a runnable item without a
path resolves the default Git project instead of parking on a permission
block, TTS health reports Piper or Kokoro, `/ui` is 404, `/agents` redirects to
`/dashboard`, and the Dashboard exposes project-path editing plus Retry run for
blocked permission runs.

Local voice input is verified on this machine. The locked local-STT versions
expected by the project's `desktop`/`speech` extras were installed into
`.venv` with `uv pip install --python .venv/Scripts/python.exe
"faster-whisper==1.2.1" "ctranslate2==4.7.1" "tokenizers==0.23.2"
"av==16.1.0"`, matching `uv.lock` (the full extras were not installed, only
these local-STT packages). `GET /v1/speech/health` returned `available: true`,
`backend: faster-whisper`, and `POST /v1/speech/transcribe` transcribed a local
Piper WAV of “Open the dashboard and show my work items.” exactly, with
`language: en`, `duration_seconds: 2.69675` and `backend: faster-whisper`.
The first use downloaded the Whisper `base` model to the Hugging Face cache;
CTranslate2 selected `int8` on this CPU because `float16` is unsupported. The
opt-in live Magnitude + Nemotron 3.5 Bolt smoke test passed again on this tree
before the final commit.
The original six benchmark utterances referenced by the mission were not
present in the repository; the script contains six representative cases and
its JSON report records this limitation in a `limitations` field.
