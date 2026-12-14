# OpenUltron project state

Canonical checkpoint for the next agent. Update this file at every milestone.

**Last updated:** 2026-12-14
**Branch:** `main`
**Mission:** `docs/OPENULTRON_MISSION.md` (authoritative specification)
**Working tree:** OpenUltron orchestrator, standalone CIM, tests, docs and
example configuration are present. Earlier worker/broker milestones are
committed and unchanged.

## Current phase

- OpenUltron orchestrator: **implemented** in `src/ultron/orchestrator/`.
  Supervisor, implementer and reviewer are separate model sessions; missions run
  end to end through isolated worktrees, CIM, review and acceptance.
- Change Integration Manager: **implemented** as the standalone package
  `src/change_integration_manager/` (no `ultron` import).
- Live model reasoning: **not verified on this PC.** No OpenCode server and no
  free hosted model are registered here. Without them a mission becomes
  `blocked_provider_unavailable` by design — it does not fall back to a local
  model or to a paid provider.
- Earlier milestones (worker protocol, broker, approvals, live protocol channel)
  are unchanged; see `docs/OPENULTRON_DECISIONS.md` and git history.

## Implemented and verified by tests

| Area | Evidence |
|---|---|
| Deterministic core: proposal schema, state machines, versioned tasks, stale-version refusal | `tests/orchestrator/test_orchestrator_core.py` |
| Command router and command service (status, pause/resume, mute, cancel with confirmation, repeat) with no model call | same file, `TestRouter`/`TestCommandService`; `test_orchestrator_flows.py::TestDeterministicCommands` |
| Zero-spend policy: free hosted only, local refused, unknown cost refused, paid needs config **and** a stored authorization | `test_orchestrator_core.py::TestProvidersAndCost` |
| Workspace isolation: real `git worktree`, diff, dirty-workspace protection, project-root policy, command validation | `TestWorkspaces` |
| Conversation pipeline: remote interpretation, follow-up update of the same task, stale version refusal, newer message supersedes a pending one, replayed message id is not interpreted twice | `test_orchestrator_flows.py::TestTaskExtraction`, `TestConversationIndependence` |
| Mission pipeline: implement → integrate → review → accept, tasks closed, audit trail, canonical project updated | `TestMissionPipeline::test_a_mission_runs_end_to_end` |
| Approval gate for high-risk missions; reject and cancel leave the project untouched | `TestMissionPipeline` |
| Review revision: integrated change reverted, fresh revision from the latest head, second review passes, mission accepted | `test_a_review_revision_reverts_and_retries` |
| No configured checks means the mission fails closed rather than claiming verification | `test_projects_without_checks_are_not_called_verified` |
| Concurrency: two missions in two workspaces, peak implementation parallelism observed ≥ 2 | `TestConcurrency` |
| Provider outage: message stays pending-ish, job requeued with backoff, no session created; mission blocked, not failed | `TestProviderOutage` |
| Recovery: running job requeued, lost session recorded, mid-run mission paused; pending interpretation requeued | `TestRecovery` |
| Speech: local transcription into the same pipeline, local TTS, mute, honest `unavailable` state, audio never sent to a model | `tests/orchestrator/test_orchestrator_speech_permissions.py` |
| Permission tiers per role, refusal raises, decisions audited | same file, `TestPermissions` |
| Durable checkpoints (`workspace_ready`, `change_submitted`, `integrated`, `accepted`) with metadata merges on fresh reads | same file, `TestCheckpoints` |
| HTTP surface and CLI | `tests/orchestrator/test_orchestrator_api.py` |
| CIM: validation, duplicate patch refusal, three-way apply, conflict dispatch, revision, checks, review verdicts, recovery, status | `tests/cim` (63 tests) |
| CIM is standalone | `tests/cim` imports no `ultron`; `pyproject.toml` lists both packages |

Last full run of the new suites: **185 passed** (`tests/orchestrator` 122 +
`tests/cim` 63), `ruff check` clean on the new packages.

## End-to-end state (deterministic runtime)

A mission created from a message runs:

1. message routed to the interactive lane, supervisor returns a mission proposal;
2. implementation lane creates a worktree, runs the implementer, gets a change;
3. integration lane applies the patch to a staging tree at the latest head, runs
   the configured check, fast-forwards the project;
4. review lane reviews the integrated diff; acceptance recomputes evidence;
5. mission `accepted`, canonical project contains the file, tree clean, audit
   complete.

This path is covered by tests with a real Git repository and a scripted runtime.
With the real OpenCode runtime the same code path runs, but it has **not** been
executed against a live server on this machine.

## Invariants to keep

- No model edits the canonical checkout; the only way into the project is CIM.
- Acceptance is recomputed from the store and the change record; no agent can
  approve its own work.
- Paid inference is off unless authorized twice (configuration + stored row);
  local inference is always refused.
- An unknown state, unknown field, missing check or missing revision is an
  error, never a warning.
- `workers/`, `broker/` and their tests keep their public behaviour.

## Not done / limits

- Live OpenCode reasoning is unverified here (no server, no free model entry).
- The speech surface accepts transcripts; microphone capture and TTS are not
  part of this milestone.
- No desktop panel; the HTTP API and `ultron mission` CLI are the interfaces.
- Windows service installation for the orchestrator is not implemented; run the
  API server as usual.

## How to run

```bash
export ULTRON_ORCHESTRATOR_RUNTIME=opencode      # needs an OpenCode server
export ULTRON_PROJECT_CHECKS='"python" -m pytest -q'
# ~/.openjarvis/orchestrator-models.json must list a free hosted model
ultron mission status
ultron mission create "Add a greeting file" --project /path/to/repo \
  --plan "Add greet.txt" --criteria "greet.txt exists"
ultron mission show <mission-id>
```

See `docs/architecture/openultron.md` and `docs/cim/README.md` for the full
configuration and API.
