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
3. Standalone questions use the question flow below. For remaining turns, `LocalInterpreter` builds a compact, bounded context (active entity,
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
* Task lists, counts and details read canonical Work Items in the current
  conversation. Upcoming lists include open, in-progress and blocked items.
  Relative dates use the submitting device's time zone, falling back to
  `ULTRON_LOCAL_TIMEZONE` or the local clock. The reply shows up to eight titles
  and counts all matches. Follow-ups use the persisted selection, including an
  empty list, and reload the selected records. Explicit `/tasks` still shows
  legacy tasks. These reads use the shared text and speech path and require
  zero model calls.
* Identity and bounded arithmetic complete at submission when conversation
  ordering permits. Other standalone public questions use the same typed and
  speech queue. The short local router can answer, clarify, request a lookup,
  or request research. Numerical and current factual questions enter retrieval.
* Web access follows `ULTRON_TOOLS_ALLOWED` and `ULTRON_TOOLS_DENIED`.
  Retrieval can use the configured search engine, linked pages and tables,
  live Wikidata properties, the World Bank indicator catalog, Open-Meteo
  historical daily highs at supplied coordinates, and Jolpica race results.
  Named measurements use publisher records before general search. World Bank
  record timeouts fall back to its bulk CSV series; both series and race
  seasons can be reused for 15 minutes. Verified public answers can be reused
  for the same question for 15 minutes.
* The research route uses eligible free OpenCode models in a temporary
  workspace. Ultron handles retrieval and checks cited passages and calculation
  inputs. Research honors provider cooldowns separately from mission models.
  In agent-first mode an agent can explain a comparison. Its operation, operands,
  dates and citations are checked against the publisher records. A failed
  comparison falls back to the direct calculation. Audit events include
  the route, stage times, cache status, delegation reason and outcome. Replies
  keep the existing `reply_to` and `sources` fields.
* Run `python scripts/benchmark_factual_questions.py --count 5 --seed 41391`
  for a repeatable development sample. The default launches a separate local
  API and database. `--release` evaluates two fresh cold 100-case tiers per
  seed, stopping on a failed run; pass `--strategy early_agent` so the
  live-agent check can answer a comparison. Both runs require at least 95%
  correct, cited answers within 8 seconds for single lookups and 25 seconds
  for complex questions, plus a correct live external-agent answer. The
  answering process receives only the question. The grader retrieves the
  reference observations.
  Recorded 2026-12-15: `--count 100 --seed 41391` passed 100/100 simple cases
  (p50 0.172 s, p95 0.516 s, max 0.985 s) and 100/100 complex cases (p50
  0.250 s, p95 0.656 s, max 0.906 s), with no errors and all sources cited.
  The 5-case sample passed 5/5 in both tiers (p50 0.578 s and 0.406 s; p95
  0.906 s and 0.985 s).
  Release gate attempt 2026-12-15:
  `.venv/Scripts/python.exe scripts/benchmark_factual_questions.py --release
  --strategy early_agent` exited 1 after its first run (seed
  2229139258646137920), so the harness stopped before the second fresh run.
  That run passed 100/100 simple cases (p50 0.250 s, p95 0.906 s, max
  2.703 s) and 96/100 complex cases (p50 0.266 s, p95 1.719 s, max 7.328 s);
  both tiers met the 95% threshold. Its four failed complex cases returned
  the correct answer, but the grader's World Bank oracle fetch raised
  `ReadTimeout` after bounded retries. No complex case received audit route
  `research`: 100 simple and 30 complex questions had no agent attempt, 69
  complex questions got `no_eligible_model`, and one got `rate_limited`; all
  200 routes stayed `web`. Probing all 10 registered free OpenCode models
  returned `opencode failed: Free usage limit reached. Connect a provider or
  subscribe to OpenCode Go to keep going, or switch models.` with retry-after
  values from 3656 to 4477 seconds. The gate and thresholds were not weakened.
  A separate run of the harness's five release smoke checks passed: identity,
  2+2, and 7 factorial returned `I'm Ultron.`, `4`, and `5040` in 0.016 s,
  0.015 s, and 0.016 s, and both guard questions returned
  `insufficient_evidence`.
* Task messages create or update a Work Item. `runnable` decides execution:
  ordinary to-dos stay tracked with no Agent Run; only runnable work items
  create runs, and retries or follow-ups create additional runs for the same
  item.
* Work Item scope changes are blocked after approval or once a run starts.

## Immediate acknowledgement, background work and completion notices

A queued public question shows a quiet pending indicator. A task reply is acknowledged immediately with **“Working on it, I'll get back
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
  `/` with `/ultron` voice HUD, `/dashboard`, `/settings` and `/logs`; the API
  `/ui` returns 404, and the HUD has no `/ui` route.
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
| `ULTRON_LOCAL_COMPACT_CONTEXT` | `false` in config; launcher defaults it to `1` when unset (env file value wins) | Send only the resolved active Work Item; the latency benchmark requires `1` (preflight fails if disabled) |

`GET /api/local-model` (legacy alias `/api/missions/local-model`) reports the
configured provider, model, base URL, prompt path, limits and last
interpretation outcome; `?probe=1` also queries Magnitude health.

The prompt template is `src/ultron/orchestrator/prompts/LOCAL_INTERPRETATION_PROMPT.md`
and must contain the placeholders `current_datetime`, `timezone`,
`active_entity`, `recent_entities`, `pending_clarification`,
`relevant_entities`, `allowed_domain_schema` and `user_utterance`. It is loaded
on interpreter construction and rendered with one-pass substitution so a
placeholder-looking string inside the user's utterance is preserved verbatim.
In compact mode, the renderer keeps the template through `</USER_UTTERANCE>`
and appends only the present context lines: pending clarification (with its
candidates), non-empty entity/message/completion context, `ACTIVE` when a Work
Item is resolved, and `NOW:<YYYY-MM-DD HH:MM> <TZ>`. Timezone names are
shortened to initials. The template must contain `</USER_UTTERANCE>` for
compact mode; full mode uses all template placeholders as before.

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
  correctness, duplicate or invented operations, tokens and latency. It first
  runs a read-only preflight: `GET /health` for the Magnitude ACN id,
  `GET /inference/v1/models` for the model `context_length` and the RPC
  `GetModelCatalog` for the Nemotron entry's `drafterChoice`, DFlash verdict,
  `drafterPending`/`drafterWithheld`, `speculativeMethod`, `contextChoice`,
  served context and `residencyState`. It does not change Magnitude settings;
  it exits non-zero with an explicit `error` when the required model, loaded
  model state (`Ready`), DFlash drafter, context 8192, compact-context flag,
  or reasoning effort is missing or wrong.
* `scripts/benchmark_local_interpretation.py` measures the template/schema
  floor with two calibration prompts, then warms the prompt cache with two
  identical compact-default warm-up prompts and requires a cache hit on the
  second call. Warm-up errors and missing cache hits are reported in `warmup`
  and fail the run.
  The report `ok` flag and exit code require all accuracy checks, template
  tokens <=487, average total <5 s, average TTFT <2 s, preflight `ok` and warm-up
  `ok`; a latency or template miss is never reported as a pass.
* Reproducible benchmark command (Git Bash), matching the env example:

```bash
ULTRON_LOCAL_PROVIDER=magnitude \
ULTRON_MAGNITUDE_BASE_URL=http://127.0.0.1:10100/inference/v1 \
ULTRON_LOCAL_MODEL_ID=hf:nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-4GB/Nemotron-3.5-Bolt-E4B-Q4_K_M.gguf \
ULTRON_LOCAL_REASONING_EFFORT=none \
ULTRON_LOCAL_COMPACT_CONTEXT=1 \
.venv/Scripts/python.exe scripts/benchmark_local_interpretation.py
```

* `tests/orchestrator/test_local_benchmark.py` checks that the token parts sum
  to each case total, that date/time is absent from the baseline template, that
  crafted duplicate or invented operations make the report `ok` flag false,
  that empty result states fail safely instead of crashing, and that the
  benchmark's temporary Git project satisfies the runnable path policy, and
  that draining the benchmark skips queued planning jobs. It also covers the
  target thresholds, Magnitude preflight pass/fail cases (compact disabled,
  thinking enabled, wrong model, wrong context, drafter off and unreadable
  state), and warm-up failure/cache-hit reporting. The benchmark drains only
  the interactive interpretation lane so Agent Run lifecycle changes cannot
  alter Work Item state during a no-op case; its JSON report includes a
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

### Current measured results (2026-12-15, compact setup)

Hardware: the configured Magnitude server on this PC. Model:
`hf:nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-4GB/Nemotron-3.5-Bolt-E4B-Q4_K_M.gguf`,
reasoning effort `none`, context **8192**, and Magnitude's DFlash speculative
drafter enabled (`nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-4GB-DFlash`, Auto). The
benchmark runs with `ULTRON_LOCAL_COMPACT_CONTEXT=1`.

Live six-utterance benchmark:

* **6/6 schema compliant, 6/6 semantically correct**, 0 duplicate or invented
  operations and `token_split_valid: true`.
* Five consecutive live runs with the command above passed all targets:
  average prompt tokens **833.7-835.0**, average total latency **4.409-4.482 s**,
  average time to first token **1.732-1.778 s**, template **450** tokens. Per-case
  prompt tokens were 808-847; context plus utterance was 30.7-32.0 tokens on
  average. Preflight reported `ok: true` with `residencyState: Ready`, model
  context 8192, DFlash drafter Auto/present, served speculative method DFlash
  and Fixed 8192 context; warm-up reported `ok: true` with a prompt cache hit
  (811 cached tokens, 758 cached prompt tokens on each case). A live run after
  a `Start Ultron.cmd` cold start also passed all targets with 6/6 schema, 6/6
  semantic, 0 duplicate/invented operations, **834.7** average prompt tokens,
  **4.995 s** average total and **1.869 s** average TTFT.
* The benchmark measures the template/schema floor with two calibration prompts,
  then warms the provider with two identical compact-default prompts that have
  a non-empty dummy utterance before case 1 and fails if warm-up errors or the
  second call has no prompt-cache hit. The non-empty utterance makes Magnitude
  cache the full shared static prefix (766 tokens on each case) even after a
  cold model load; before this, case 1 could see only a partial cache (about
  6.9 s TTFT and 9.8 s total in tuning runs). The averages above are warm-cache
  measurements. The first local message after a fresh-home `Start Ultron.cmd`
  cold start took 14.78 s total and 13.02 s TTFT because the prompt cache was
  still cold: launcher completion confirms Magnitude is `Ready`, not that
  inference is warmed. The benchmark warms the provider in its own preflight.
  With compact mode and the shortened tail, cases 1 and 3 fit in one 64-token
  prefill chunk (about 1.1-1.2 s TTFT), while the cases with an active Work Item
  need two chunks (about 2.0-2.15 s); the average still has about 0.22-0.27 s
  margin under the 2 s target. The latency targets also depend on the DFlash
  drafter: without it generation is about 10 tokens/s and the 5 s / 2 s targets
  are not met. Deliberately running with `ULTRON_LOCAL_COMPACT_CONTEXT=0` or
  with Magnitude's drafter off makes the preflight exit 2 with an explicit
  message naming the missing setting; a `Stopped` model is rejected before
  inference with a residency error.

Prompt token breakdown, measured with Magnitude's own `usage.prompt_tokens`
(the template baseline has empty context, date/time and utterance; the runtime
date/time and timezone are counted only in the conversation context):

| Component | Tokens | Share |
|---|---:|---:|
| Stored prompt template | 450 | 53.98% |
| Domain schema | 353 | 42.34% |
| Conversation context plus utterance (includes runtime date/time) | 30.7 | 3.68% |
| Conversation history | 0 | 0% |
| **Total** | **833.7** | **100%** |

The parts sum exactly to the total (representative first run; across five runs
the template and schema stay 450 and 353 and context plus utterance is
30.7-32.0).

The irreducible template plus schema floor is **803 tokens (96.32%)**. The stored template alone is **450 tokens**, below the compact target of about
487 prompt tokens. The compact template uses four short one-line examples and
keeps the controlled operation forms. The domain schema is 353 tokens and keeps
the operation forms, required fields and enums; duplicated schema prose was
removed. In compact mode context is bounded to the resolved active Work Item
(its id, title, priority and version) plus runtime date/time and the utterance;
no recent history, recent entities or relevant list is sent, empty optional
and active/pending lines are omitted, and the clock/timezone tail is shortened
to `NOW:<YYYY-MM-DD HH:MM> <TZ>`. Compact mode is a latency option: the
`ultron` server configuration defaults it off, while `Start Ultron.cmd` sets
`ULTRON_LOCAL_COMPACT_CONTEXT=1` when the env file does not set it; set it to
`0` to send full context. Details such as `due_at` or `description` are not
sent in compact mode. Prompt total varies slightly between runs because the rendered
context includes the runtime time, timezone and the model's own applied Work
Item changes.

The duplicate/invented-operation check compares each case against its expected
operations and created-task count. It flags a repeated operation name or extra
created task as a duplicate, and an operation the utterance did not ask for or
any store change for the no-op case as invented. The live run reported 0. A
focused test exercises crafted repeated-operation, extra-created-task,
unrequested-operation and no-op-store-change samples; each sets the report
`ok` flag to false.

Targets are 100% schema compliance, 6/6 semantic correctness, 0 duplicate or
invented operations, 0 incorrect ambiguity resolution, template tokens <=487,
under 5 s average total latency and under 2 s average time to first token. The
schema, semantic and warm-cache latency targets are met; ambiguity resolution is
covered by the deterministic test suite, not by the six live cases. The script
enforces the template and latency targets in the report `ok` flag and exit code:
these are `ok: false` and exit 1 on a miss. The latency targets require the
DFlash drafter, compact context and a warm prompt cache; a cold first request
after model load does not meet the 2 s TTFT target. The preflight command fails
before inference when any required setting is missing or wrong.

The Work Item contract added creation, update and cancellation operations, so
prompt tokens grew from the earlier mission/task pass (1190.3 average) to
1486.3-1511.3 average before the compact setup and 833.7-835.0 with it, with
schema compliance and semantic correctness staying 6/6 and 0 duplicate/invented
operations. The calibration baseline is fully empty, so runtime date/time and
rendered context count in context instead of template.
Final post-audit checks
(2026-12-15): `tests/orchestrator` **332 passed, 2 skipped**, `tests/cim` plus
`tests/server` **655 passed, 1 skipped**, frontend Vitest **136 passed** (27
files), `npm run build` succeeded, and `ruff check` is clean. Live smoke on the
slim server verified `/api/workspace/default` returns `default_project`,
`C:/Windows` is refused for a to-do with HTTP 409, a runnable item without a
path resolves the default Git project instead of parking on a permission
block, TTS health reports Piper or Kokoro, API `/ui` is 404, `/agents` redirects to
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
