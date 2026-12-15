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

## Background work, completion notices and follow-ups

Creating a mission is accepted as background work on the existing scheduler
lanes. The conversation reply acknowledges it immediately ("I'm working on
this in the background...") and does not wait for the mission. Normal task or
no-op prompts get no background acknowledgement. The interactive lane stays
available while implementation, integration and review run, and separate
missions run concurrently in their own worktrees.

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

Notification API:

* `GET /api/conversations/{id}/notifications?unread_only=&limit=`
* `POST /api/conversations/{id}/notifications/{notification_id}/read`
* `GET /api/notifications?conversation_id=&unread_only=&limit=`
* `GET /api/missions/{mission_id}` includes `notifications` and the packet is
  in `mission.result["completion_packet"]`.
* `GET /api/missions/status` includes notification totals and unread count.
* `GET /api/conversations/{id}/messages` also returns the notification message,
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
  to each case total, that date/time is absent from the baseline template, and
  that crafted duplicate or invented operations make the report `ok` flag
  false.
* `tests/orchestrator/test_notifications.py` covers immediate background
  acknowledgement, continued prompts while a mission runs, active-job status
  questions without duplicate work, two missions finishing out of order while
  other prompts run, completion packet content/bounds/artifact references,
  failed/cancelled/rejected wording through the HTTP API, idempotent delivery,
  restart backfill and pending-notice persistence, HTTP-level read/unread and
  status reporting after restart, follow-ups from retained data after restart
  (including missing details and ambiguous jobs), natural-language follow-ups,
  local-mode follow-ups without a model call, and the notification API.

### Current measured results (2026-12-15, final lean pass)

Hardware: the configured Magnitude server on this PC. Model:
`hf:nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-4GB/Nemotron-3.5-Bolt-E4B-Q4_K_M.gguf`.

Live six-utterance benchmark:

* **6/6 schema compliant, 6/6 semantically correct**, 0 duplicate or invented
  operations, and `token_split_valid: true`.
* Average prompt tokens **1190.3**, average total latency **15.909 s**, average
  time to first token **7.869 s**. Per-case prompt tokens were 1126-1232; the
  context plus utterance was 59-165 tokens.

Prompt token breakdown, measured with Magnitude's own `usage.prompt_tokens`
(the template baseline has empty context, date/time and utterance; the runtime
date/time and timezone are counted only in the conversation context):

| Component | Tokens | Share |
|---|---:|---:|
| Stored prompt template | 661 | 55.6% |
| Domain schema | 406 | 34.2% |
| Conversation context plus utterance (includes runtime date/time) | 123.3 | 10.4% |
| Conversation history | 0 | 0% |
| **Total** | **1190.3** | **100%** |

The parts sum exactly to the total. The runtime date/time adds 27 tokens to the
template baseline (661 to 688) and is counted in the context figure; every case
context is at least that large.

The irreducible template plus schema floor is **1067 tokens (89.8%)**. The stored template alone is **661 tokens**, above the prior compact target of
about 487 prompt tokens. The template is sent unchanged, as the mission
requires.
 The domain schema is 406 tokens and keeps every required field,
operation form, type and enum; duplicated schema prose was removed. Context is
bounded and deduplicated: the active, recent and relevant entities are rendered
once, and no transcript or conversation history is sent.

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
 At 1126-1230 prompt
tokens, measured time to first token was 6.68-9.10 s; even the 1067-token floor
is far above 2 s, and total latency was 11.78-16.99 s. The floor is set by the
stored template (661 tokens), the required domain schema (406 tokens), and the
model/hardware throughput. Conversation history is 0 and context is 121.7
tokens on average, so trimming context cannot close the gap.

Compared with the earlier lean pass, prompt tokens changed by +1.6 (0.1%) and
latency by +0.7 s while schema compliance and semantic correctness stayed 6/6.
The calibration baseline is fully empty, so runtime date/time and rendered
context count in context instead of template. The live smoke test also passed two sequential utterances (create task, update due date).
A repeat live smoke test on 2026-12-15 after the notification work passed both
utterances through Magnitude with the Nemotron 3.5 Bolt id: 1112 and 1152
prompt tokens, 72 and 90 completion tokens, 17.6 s and 19.8 s elapsed, and
7.2 s and 7.6 s time to first token. A repeat six-case benchmark on the same
day passed 6/6 schema and semantics with 0 duplicate/invented operations at
1190.3 average prompt tokens and 15.909 s average latency.
The original six benchmark utterances referenced by the mission were not
present in the repository; the script contains six representative cases and
records this limitation.
