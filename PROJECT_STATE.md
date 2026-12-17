# OpenUltron project state

Canonical checkpoint for the next agent. Update this file at every milestone.

**Last updated:** 2026-12-16
**Branch:** `main`
**Mission:** `docs/OPENULTRON_MISSION.md` (authoritative specification)
**Working tree:** OpenUltron orchestrator, standalone CIM, tests, docs, a local
web page and example configuration are present. Earlier worker/broker
milestones are committed and unchanged.

## Current phase

- Hosted research (2026-12-16) — Run
  `python -m scripts.benchmark_remote_research` from the project environment
  with fresh public questions on standard input, one per line. This starts an
  isolated HUD API using the configured catalog. It stops on exhausted quota.
  Respect the reported cooldown before restarting an isolated benchmark,
  since each isolated API has its own temporary provider-state database.
  The harness counts only uncached, cited research replies from an identified
  hosted model in under ten seconds. Review the cited passages for accuracy
  and completeness separately. The structured benchmark cannot establish
  this result.
- Live result — Three initial HUD questions, one diagnostic probe and four
  fresh HUD questions after cooldown yielded zero hosted completions. All
  ten configured free OpenCode models reported a usage limit again after
  their individual retry windows. The earliest new retry was around 15:21
  Pacific on December 16, not a guaranteed quota reset. The regression run
  passed 733 tests with two skips. No live hosted accuracy claim is supported.
- Public research (2026-12-16) — The HUD question path supports up to two
  model-requested follow-up searches within its original deadline. The local
  and OpenCode paths retain source numbering and verify quotes and operands.
  A separate reader follows source field labels or a named relationship in
  a passage, then asks the local model to select a cited chain. Ambiguous
  numerical definitions can produce a clarification.
- The structured benchmark (seed 8621522187678974161) scored 99/100 single
  lookups and 96/100 comparisons before the final reader changes. Five grading
  requests timed out. Three passed on regrade and two matched the World Bank
  CSV archive. This benchmark exercises structured sources only.
- Next evaluation — Test unfamiliar questions against independent sources
  and score complete answers separately from partial quotes and clarifications.
  Check selection under slow local inference and incomplete search results.
  The follow-up loop has fixture coverage for both providers. Live remote
  multi-step completion remains unverified.
- Live evidence quality varied across cold runs. Six relationship questions
  produced sourced answers in one isolated HUD run. In the final explanation
  check, wet sand and onions were answered, while seasonal leaf loss remained
  unresolved. An earlier run had selected a passage about leaf color. Test
  the same questions repeatedly with a cold cache and check the requested
  relationship before treating the answer as correct.

- OpenUltron orchestrator: **implemented** in `src/ultron/orchestrator/`.
  Supervisor, implementer and reviewer are separate model sessions; missions run
  end to end through isolated worktrees, CIM, review and acceptance.
- Change Integration Manager: **implemented** as the standalone package
  `src/change_integration_manager/` (no `ultron` import).
- Hardening mission (2026-12-14): permission boundaries, approval binding,
  recovery continuation and duplicate-patch idempotency were strengthened, and a
  local web page was added. See `docs/OPENULTRON_DECISIONS.md` D-015…D-019.
- Filesystem-isolation audit (2026-12-15): an adversarial suite established what
  a check can actually reach. Staging roots and staging paths are now refused
  when they would put a check in the canonical project, and the canonical
  project is fingerprinted around every check. The audit confirms that checks
  are **not** filesystem-confined; see D-021.
- OpenCode adapter over real HTTP: **OpenCode 2.5.1 v2 API** (`GET /api/info`,
  `POST /api/session`, `POST /api/session/{id}/prompt`,
  `POST /api/experimental/session/{id}/wait`, `GET /api/session/{id}/message`,
  interrupt and delete). It discovers the OpenCode service through its CLI
  (starting the background service when needed) and authenticates with Basic
  auth using the password from `~/.config/opencode/service.json`. The v2 stub
  (`tests/orchestrator/stub_opencode.py`) and adapter contract tests
  (`tests/orchestrator/test_opencode_v2_runtime.py`) cover the protocol.
- Live hosted model: **verified on 2026-12-15.** A live mission on a scratch Git
  repository reached `accepted` through the running OpenCode service with the
  free model `opencode/nemotron-3.5-super-vl-free`: one implementer session, CIM
  check, fast-forward integration, one reviewer session and 6/6 acceptance
  checks. See D-022.
- Free model registry and cold start: `~/.openjarvis/orchestrator-models.json`
  lists ten free OpenCode models and `~/.openjarvis/orchestrator.env` holds the
  local server settings. `Start Ultron.cmd` runs `ultron.launcher`, which loads
  that env file (or `ULTRON_HOME/orchestrator.env`), starts Magnitude when
  needed (CLI found on `PATH` or under `%LOCALAPPDATA%\Programs\Magnitude CLI`),
  loads the configured model and waits until Magnitude reports catalog
  residency `Ready`, finds or starts the OpenCode service, starts or reuses the
  API with `runtime=opencode`, starts or reuses the HUD, and opens the HUD. The
  launcher defaults `ULTRON_LOCAL_COMPACT_CONTEXT=1` when the env file leaves
  it unset. Full cold start was verified from `Start Ultron.cmd` on 2026-12-15
  with Magnitude, OpenCode, the API and the HUD stopped, in both an empty
  temporary `ULTRON_HOME` and the normal home: each completed in about 33 s
  with the model `Ready`, ten free models and schema v4 stores (the fresh home
  seeded from the example registry), runtime `opencode`, local probe healthy,
  local speech and TTS available, and HUD routes serving 200. A fresh-home
  non-task message answered correctly with 813 compact prompt tokens and zero
  Work Items (first reply 14.78 s total / 13.02 s TTFT with a cold prompt
  cache); a warm rerun reused all four services with unchanged PIDs. The
  launcher expands `%VAR%` values from `orchestrator.env` and restarts an idle
  API whose runtime or effective config differs from the current environment.
- Local text interpretation (2026-12-15): **implemented and live-tested against
  Magnitude on loopback** with Nemotron 3.5 Bolt E4B Q4_K_M. The prompt template
  is stored at `src/ultron/orchestrator/prompts/LOCAL_INTERPRETATION_PROMPT.md`;
  the six-case live benchmark passes all targets (450-token template,
  833.7-835.0 average prompt tokens, 4.409-4.482 s average total latency,
  1.732-1.778 s average TTFT across five consecutive runs, plus a
  post-cold-start run at 834.7 prompt tokens, 4.995 s total and 1.869 s TTFT
  with 6/6 schema, 6/6 semantic and 0 duplicate/invented operations). See
  `docs/architecture/local-interpretation.md`.
- Unified Work Item / Agent Run rewrite (2026-12-15): **implemented**. One
  canonical `work_items` table holds both to-dos and runnable work; only
  runnable items create an `agent_runs` record (legacy `missions` table and
  `/api/missions` aliases stay for compatibility). Conversation messages and
  `/ultron` voice share the same orchestrator conversation. Non-task messages
  get a short local Nemotron answer without creating work or calling a cloud
  model. Canonical routes live under `/api/work-items`, `/api/runs`,
  `/api/notifications`, `/api/local-model`, `/api/status`, `/api/providers`,
  `/api/audit` and `/api/conversations`. The slim server
  `ultron.server.orchestrator_app` serves the built SPA and local speech
  routes (`/v1/ultron/voice/info`, `/v1/ultron/speak`,
  `/v1/speech/transcribe`, `/v1/speech/health`, `/v1/speech/tts/health`) with
  no cloud fallback; the embedded `/ui` page was removed.
- Background work and completion notices (2026-12-15): mission requests return
  an immediate acknowledgement and leave the conversation open for new prompts.
  Each terminal mission persists one bounded completion packet, one durable
  notification and one concise conversation message (idempotent across retries,
  restarts and reconnects). Follow-ups are answered from retained packet data
  without another agent run; status questions about active jobs bind to the
  running mission without starting duplicate work. Notification API, restart
  backfill and focused tests are in `docs/architecture/local-interpretation.md`
  and `test_notifications.py`.

## Implemented and verified by tests

| Area | Evidence |
|---|---|
| Deterministic core: proposal schema, state machines, versioned tasks, stale-version refusal | `tests/orchestrator/test_orchestrator_core.py` |
| Project scope: an ancestor of the allowed root, `..` traversal, symlinks and protected directories are refused | `test_orchestrator_security.py::TestProjectScope` |
| Command guard: exact configured check only, dangerous shell forms refused | `test_orchestrator_security.py::TestCommandGuard` |
| Checks run with a minimal environment: a server secret is absent from the child's environment and output; allowlisted, `ULTRON_*` and passthrough names are visible | `tests/cim/test_cim_check_isolation.py::TestCheckEnvironment`, `TestEnvironmentBuilder` |
| A check starts in the staging tree, and `..`/`../..` do not reach the source checkout; a computed deep relative path does, which the reach row below records as a limit | `TestCheckWorkingDirectory`, `test_cim_check_filesystem.py::TestWorkingDirectory` |
| A hanging check is stopped (whole process tree) and fails the change with `timed out after N s`; canonical head/files unchanged; staging removed | `TestCheckTimeout`, `test_cim_check_filesystem.py::TestWorkingDirectory::test_the_timeout_stops_the_whole_process_tree` |
| A check cannot start in the canonical project: a missing staging tree, a staging path that resolves into the project, a staging root inside the project and a staging tree that moves between commands are refused | `test_cim_check_filesystem.py::TestWorkingDirectory`, `TestLinks` |
| Reach measured: `..` alone does not find the project, while a computed deep relative path, an absolute path, a junction and (where the account allows it) a symlink do reach it, for both reading and writing — the tests assert that the access **succeeded** | `TestRelativeTraversal`, `TestAbsolutePaths`, `TestLinks` |
| A check that changes the canonical worktree, config, refs or hooks is detected, the change fails with `the canonical project changed` and nothing is integrated | `TestCanonicalIntegrity`, `TestAbsolutePaths` |
| A read-only check of the canonical project still integrates | `TestCanonicalIntegrity::test_a_read_only_check_still_integrates` |
| A staging path replaced by a link to the project after the checks is refused by `apply_patch` and `commit`; canonical head, file and status stay unchanged, and a late write through the link still does not reach the branch | `TestStagingIdentity` |
| Cleanup after a swapped path removes the link, leaves the project intact and leaves one worktree registered; every out-of-tree write test asserts staging is removed | `TestStagingIdentity::test_remove_staging_on_a_swapped_path_keeps_the_project`, `TestRelativeTraversal`, `TestAbsolutePaths`, `TestLinks` |
| Passthrough and timeout settings reach the CIM from the orchestrator configuration | `test_orchestrator_security.py::TestCheckConfinement` |
| Approval binds to a scope digest; after approval the goal, plan and criteria cannot change; mission updates are version-checked | `TestApprovalBinding` |
| Patch contract: traversal, absolute paths, secret files and `.git` are refused before integration | `TestPatchBoundary`, `tests/cim/test_cim_contracts.py` |
| Restart after integration resumes review and accepts without integrating twice | `test_orchestrator_recovery.py::test_a_crash_after_integration_resumes_review_and_accepts` |
| Restart between submission and integration resumes integration without re-running the implementer | `test_a_crash_between_submission_and_integration_does_not_reimplement` |
| A retried duplicate patch is deduplicated, never integrated twice | `test_an_accepted_mission_is_not_integrated_twice` |
| Two store instances cannot claim the same queue row | `TestQueueClaims` |
| Follow-ups keep the same task (due date, priority, criteria), cancellation is explicit, ambiguous references are not guessed | `test_orchestrator_followups.py` |
| Two conversations stay isolated; context survives a restart | `TestConversationIsolation` |
| Mission pipeline: implement → integrate → review → accept, tasks closed, audit trail | `test_orchestrator_flows.py::TestMissionPipeline` |
| Review revision: integrated change reverted, fresh revision, second review passes | `test_a_review_revision_reverts_and_retries` |
| Real HTTP adapter path, `say` path and forced conflict over a scripted server | `test_orchestrator_live_stub.py` |
| OpenCode v2 adapter: Basic auth, session payload, transcript parsing, pagination, failures, timeout, cancellation, discovery | `tests/orchestrator/test_opencode_v2_runtime.py` |
| Reviewer model rotation: a rate-limited free model is marked unavailable and the next eligible free model reviews the diff | `test_orchestrator_core.py::TestModelRotation::test_a_failed_reviewer_rotates_to_the_next_free_model` |
| Test/tool caches never enter a change: workspace diffs and CIM commits exclude `__pycache__`, `.pytest_cache` and similar artifacts | `test_orchestrator_core.py::TestWorkspaces::test_test_run_artifacts_are_not_part_of_a_change`, `tests/cim/test_cim_file_shapes.py::TestFileShapes::test_check_artifacts_are_not_committed` |
| Live mission on OpenCode 2.5.1 with a free hosted model (manual run, 2026-12-15): implementer → CIM check → integration → reviewer → accepted | mission `mission-2ecce07d8cde` in `~/.openjarvis/orchestrator.db`; scratch repo removed after verification |
| CIM: validation, duplicate refusal, three-way apply, conflicts, revision, checks, recovery | `tests/cim` |
| CIM file shapes: delete and rename integrate; binary content fails cleanly; missing base revision is refused | `tests/cim/test_cim_file_shapes.py` |
| CIM stays standalone (no `ultron` import) | `tests/cim`; `pyproject.toml` lists both packages |
| Speech, permission tiers, durable checkpoints | `test_orchestrator_speech_permissions.py` |
| Local text layer: typed/speech equivalence, strict JSON and schema validation, transactional apply, clarification/no-op/error outcomes, per-conversation ordering, bounded context | `test_local_interpretation.py` |
| Magnitude adapter: `/models` model check, `/chat/completions` exact model, loopback config, HTTP/timeout/invalid-reply errors, API status route, no fallback | `test_local_magnitude.py` |
| Live local smoke against Magnitude + Nemotron 3.5 Bolt | `test_local_interpretation_live.py` (opt-in `ULTRON_RUN_LIVE_TESTS=1`), `scripts/benchmark_local_interpretation.py` |
| HTTP surface, CLI and the local web page | `test_orchestrator_api.py` |
| Background acknowledgement, completion packets, idempotent notices, concurrent missions, restart backfill, retained follow-ups and notification API | `test_notifications.py` |

Last full run of the new suites before D-022: **274 passed, 2 skipped**
(`tests/orchestrator` 172 collected, 1 skipped; `tests/cim` 104 collected,
1 skipped). Each skip is a symbolic link that this Windows account cannot
create (`WinError 1314`); a junction covers the same property on this platform.
After D-022, earlier focused runs passed: `test_orchestrator_core.py`,
`test_orchestrator_flows.py`, `test_orchestrator_live_stub.py` and
`test_opencode_v2_runtime.py` (**139 passed**), `test_orchestrator_api.py` plus
the live-stub and v2 suites (**85 passed**), and `tests/cim/test_cim_file_shapes.py`
(**6 passed**). After the audit fixes and new launcher tests,
`test_launcher.py` with the core, flows, live-stub, v2 and file-shapes suites
passed (**162 passed**). `ruff check` is clean on both packages, the launcher,
the new server module and both test trees. After the background notification
audit, `tests/orchestrator`, `tests/cim` and `tests/server/test_ultron_local_mode.py`
passed together (**430 passed, 3 skipped**; the skips are two platform symlink
cases and the opt-in live test in the default run), and the focused notification
suite passed (**17 passed**). After the Work Item / Agent Run rewrite, audit hardening and final-HEAD
validation, the full suites passed: `tests/orchestrator` **332 passed, 2
skipped**; `tests/cim` plus `tests/server` **655 passed, 1 skipped**; the
frontend Vitest suite **136 passed** (27 files) and `npm run build` succeeded;
`ruff check` is clean. The opt-in live Magnitude + Nemotron 3.5 Bolt smoke test
passed again on the final tree. The six-case live benchmark was rerun three
times on the final code after fixing its temporary fixture: every run reported
6/6 schema compliance, 6/6 semantic correctness, 0 duplicate/invented
operations and `token_split_valid: true`. The final run measured 1511.3
average prompt tokens, 14.609 s average total latency and 7.177 s average
time to first token; the preceding runs measured 1510.5 / 14.682 s / 6.991 s
and 1505.3 / 14.167 s / 7.251 s. Earlier runs on the same day measured 1486.3,
1482.8 and 1482.7 prompt tokens with 21.789 s, 16.995 s and 18.437 s total
latency. The benchmark now uses a temporary Git project and drains only the
interactive interpretation lane so runnable Work Item runs cannot change
state during no-op cases; empty results report failure instead of crashing.
Its JSON report records the fixture and the missing-original-utterances
limitation. Live smoke on the slim server verified `/health`, SPA routes `/`,
`/ultron`, `/dashboard`, `/ui` 404, local Piper TTS WAV output, immediate
acknowledgement, a non-task local answer with zero Work Items/Runs, and a
tracked to-do that stays non-runnable. Audit fixes added local-only speech
enforcement, project-path validation for to-dos and runnable toggles,
default-project resolution, recovery from blocked-permission runs, scope
locking once a run exists, retryable items after cancelled or rejected runs,
barge-in pause preservation, new-chat creation without a mounted chat view,
the slim navigation palette, and legacy route redirects; the focused
regressions are in `test_audit_regressions.py` and
`speechController.test.ts`. Live smoke also verified `/api/workspace/default`,
rejection of `C:/Windows` (409), resolution of a runnable item without a path
to the default Git project, Piper/Kokoro-local TTS health, Dashboard
project-path edit plus Retry run, and `/agents` redirecting to `/dashboard`.

Local voice input is verified in this environment. The locked local-STT
versions expected by the project's `desktop`/`speech` extras were installed
into `.venv` with `uv pip install --python .venv/Scripts/python.exe
"faster-whisper==1.2.1" "ctranslate2==4.7.1" "tokenizers==0.23.2"
"av==16.1.0"`, matching `uv.lock` (only these local-STT packages were
installed, not the full extras); `GET /v1/speech/health`
returned `available: true` with `backend: faster-whisper`, and
`POST /v1/speech/transcribe` transcribed a local Piper WAV of “Open the
dashboard and show my work items.” exactly (`language: en`, 2.697 s,
`backend: faster-whisper`). The first use downloaded the Whisper `base` model
to the Hugging Face cache and CTranslate2 used `int8` on this CPU. On a fresh
machine without that extra, the speech health route still reports local
`faster-whisper` unavailable with the install reason; this machine now has it
working.

## End-to-end state

A mission created from a message runs:

1. message routed to the interactive lane, supervisor returns a mission proposal;
2. implementation lane creates a worktree, runs the implementer, gets a change;
3. integration lane applies the patch to a staging tree at the latest head, runs
   the configured check, fast-forwards the project;
4. review lane reviews the integrated diff; acceptance recomputes evidence;
5. mission `accepted`, canonical project contains the file, tree clean, audit
   complete;
6. one completion packet and one concise notification are persisted for the
   terminal mission; follow-ups read the retained packet.

A restart at any stage pauses the mission and records what happened. `/resume`
queues the job for the recorded stage: review if the change is integrated,
integration if it was submitted, a revision if the change needs one.

## Invariants to keep

- No model edits the canonical checkout; the only way into the project is CIM.
- A project must sit inside `ULTRON_PROJECT_ROOT`; an ancestor of the root is
  refused. Protected directories are refused before a worktree is created.
- An approval covers the goal, plan, criteria, project and risk shown to the
  user. Changing them after approval is refused.
- Acceptance is recomputed from the store and the change record; no agent can
  approve its own work.
- Zero-cost only: hosted models must be `cost_class: "free"`; paid, unknown
  and local reasoning providers are refused. Paid authorization env/DB/API
  paths were removed.
- An unknown base revision, unknown state, unknown field, missing check or
  missing revision is an error, never a warning.
- `workers/`, `broker/` and their tests keep their public behaviour.

## Not done / limits

- OpenCode's free hosted models enforce per-model usage limits (HTTP 429 with a
  reset about an hour away). The registry lists ten verified free models; a
  failed turn marks the model unavailable and the session rotates to the next
  eligible one. When every model is limited, the mission enters
  `blocked_provider_unavailable` and retries with backoff. The launcher starts
  the OpenCode background service with its CLI even when the Desktop app is
  closed; it falls back to a private `opencode serve` per workspace only when
  its CLI cannot find or start a service.
- **The implementer's shell is not OS-sandboxed.** OpenUltron confines the
  project path, the worktree and the route into the project, but the model's own
  tool calls run with the user's account. Run OpenCode with its own permission
  settings or a dedicated account before a live mission. See D-018.
- **A check is not filesystem-confined.** Three properties hold, and only
  three.
  1. *Environment:* the platform allowlist, every `ULTRON_*` name and the
     explicit passthrough. A name that looks like a credential is never copied.
  2. *Working directory:* a check starts in the staging worktree and its
     children inherit it. A missing staging tree, a staging path that resolves
     into the project, a staging root inside the project and a staging tree
     that moves between commands are refused.
  3. *Filesystem:* **no isolation.** The check runs as the server's account. An
     absolute path, a computed deep relative path and a junction or symlink
     inside the tree all reach outside staging, and writes through them
     succeed. `tests/cim/test_cim_check_filesystem.py` asserts that they
     succeed, so it is evidence of the limit, not of a sandbox.
  What is enforced is detection around the canonical project: before and after
  every check the CIM fingerprints HEAD, the worktree status, refs, the
  worktree list, `.git/config` and `.git/hooks`. A check that changes any of
  them fails with `a project check was stopped: the canonical project changed`
  and the change is not integrated. `.git/index` and loose objects are not
  covered; a write outside the canonical project is not detected at all. The
  fingerprint covers the check's own run: a check that leaves a background
  process can write after it. A check that runs `git branch`, `git worktree
  add` or `git config` against its own worktree writes into the shared
  repository and now fails as `refs`, `worktrees` or `config`; use `git init`
  for throwaway repositories. Genuine confinement needs an OS boundary (a
  separate account, a container or an AppContainer profile); see D-021 for
  what each one would guarantee on this host.
- The speech surface accepts transcripts; microphone capture is not part of this
  milestone. No TTS engine is bundled.
- Local interpretation passes the six-case live benchmark with the compact
  setup: 6/6 schema, 6/6 semantic, 0 duplicate/invented, 450-token template,
  803-token template plus schema floor, 833.7-835.0 average prompt tokens,
  4.409-4.482 s average total latency, and 1.732-1.778 s average TTFT across
  five consecutive runs. This requires Magnitude's DFlash drafter with
  context 8192, a loaded model (`residencyState: Ready`),
  `ULTRON_LOCAL_COMPACT_CONTEXT=1`, `ULTRON_LOCAL_REASONING_EFFORT=none` and a
  warm prompt cache. The benchmark preflights the provider, model, loaded
  residency, context 8192, DFlash drafter and compact flag before inference,
  fails if prompt-cache warm-up errors or misses, and includes the
  template/latency targets in `ok`. The first request after a cold model load is
  slower; without the drafter generation is about 10 tokens/s and the 5 s / 2 s
  targets are not met.
- The web UI (served at `/` and `/ultron` by `orchestrator_app`) is local only
  and has no login. Do not bind the server to a public interface; see
  `docs/architecture/remote-access.md`. The old embedded `/ui` route returns 404.
- Windows service installation is not implemented.

## How to run

Local interpretation is enabled by default when configuration comes from the
environment (`ULTRON_LOCAL_PROVIDER=magnitude`). Start Magnitude with the
Nemotron 3.5 Bolt model on `127.0.0.1:10100`, set the model context to Fixed
8192 and DFlash drafter Auto, then check:

```bash
curl http://127.0.0.1:10100/inference/v1/models
ULTRON_LOCAL_PROVIDER=magnitude \
ULTRON_MAGNITUDE_BASE_URL=http://127.0.0.1:10100/inference/v1 \
ULTRON_LOCAL_MODEL_ID=hf:nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-4GB/Nemotron-3.5-Bolt-E4B-Q4_K_M.gguf \
ULTRON_LOCAL_REASONING_EFFORT=none \
ULTRON_LOCAL_COMPACT_CONTEXT=1 \
.venv/Scripts/python.exe scripts/benchmark_local_interpretation.py
```

The benchmark fails non-zero with an explicit `error` if the model, DFlash
drafter, context 8192 or compact flag is missing or wrong, if warm-up fails, or
if the template/latency targets are missed.

For remote supervisor missions, start everything with `Start Ultron.cmd` (or
`.venv\Scripts\python.exe -m ultron.launcher --open`). Settings live in
`~/.openjarvis/orchestrator.env`; the free model registry is
`~/.openjarvis/orchestrator-models.json` (copy from
`configs/ultron/examples/orchestrator-models.example.json`). The launcher
discovers the running OpenCode 2.x service and its Basic auth automatically;
`ULTRON_OPENCODE_URL` is optional.

```bash
# ~/.openjarvis/orchestrator.env (loaded by Start Ultron.cmd)
ULTRON_ORCHESTRATOR_RUNTIME=opencode
ULTRON_PROJECT_ROOT=C:\Users\ryanr\Documents\AI
ULTRON_PROJECT_CHECKS="C:\path\to\venv\python.exe" -m pytest -q

ultron mission status
ultron mission create "Add a greeting file" --project /path/to/repo \
  --plan "Add greet.txt" --criteria "greet.txt exists"
ultron mission show <mission-id>
```

The launcher starts the slim API
(`.venv/Scripts/python.exe -m ultron.server.orchestrator_app`) and opens the
built SPA. The shared `/` Chat and `/ultron` voice HUD use the same
orchestrator conversation through `/api/conversations/...`; `/dashboard` shows
Work Items, Agent Runs, approvals, completion notifications with executive
summaries and the pause/resume speech control, `/settings` shows the zero-cost
policy, providers and local Nemotron/speech status, and `/logs` reads
`/api/audit`. A slow reply first shows “Working on it, I'll get back to you in
a second.”; barge-in pauses speech in place (Dashboard/HUD Resume or “keep
going with your explanation” resumes it). The reviewer must return a non-empty
`executive_summary`, stored in the completion packet and notification body.

See `docs/architecture/openultron.md`, `docs/architecture/local-interpretation.md`,
`docs/architecture/remote-access.md` and `docs/cim/README.md`.
