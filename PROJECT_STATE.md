# OpenUltron project state

Canonical checkpoint for the next agent. Update this file at every milestone.

**Last updated:** 2026-12-15
**Branch:** `main`
**Mission:** `docs/OPENULTRON_MISSION.md` (authoritative specification)
**Working tree:** OpenUltron orchestrator, standalone CIM, tests, docs, a local
web page and example configuration are present. Earlier worker/broker
milestones are committed and unchanged.

## Current phase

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
- OpenCode adapter over real HTTP: **proven against a scripted stub server**
  (`tests/orchestrator/stub_opencode.py`) that speaks `/global/health`,
  `POST /session`, `POST /session/{id}/message` and `POST /session/{id}/abort`.
- Live hosted model: **still not exercised on this PC.** No real
  `opencode serve` and no free hosted model are registered here. Without an
  eligible model a mission becomes `blocked_provider_unavailable` by design.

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
| CIM: validation, duplicate refusal, three-way apply, conflicts, revision, checks, recovery | `tests/cim` |
| CIM file shapes: delete and rename integrate; binary content fails cleanly; missing base revision is refused | `tests/cim/test_cim_file_shapes.py` |
| CIM stays standalone (no `ultron` import) | `tests/cim`; `pyproject.toml` lists both packages |
| Speech, permission tiers, durable checkpoints | `test_orchestrator_speech_permissions.py` |
| HTTP surface, CLI and the local web page | `test_orchestrator_api.py` |

Last full run of the new suites: **274 passed, 2 skipped** (`tests/orchestrator`
172 collected, 1 skipped; `tests/cim` 104 collected, 1 skipped). Each skip is a
symbolic link that this Windows account cannot create (`WinError 1314`); a
junction covers the same property on this platform. `ruff check` is clean on
both packages, the new server module and both test trees.

## End-to-end state

A mission created from a message runs:

1. message routed to the interactive lane, supervisor returns a mission proposal;
2. implementation lane creates a worktree, runs the implementer, gets a change;
3. integration lane applies the patch to a staging tree at the latest head, runs
   the configured check, fast-forwards the project;
4. review lane reviews the integrated diff; acceptance recomputes evidence;
5. mission `accepted`, canonical project contains the file, tree clean, audit
   complete.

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
- Paid inference is off unless authorized twice; local inference is always
  refused.
- An unknown base revision, unknown state, unknown field, missing check or
  missing revision is an error, never a warning.
- `workers/`, `broker/` and their tests keep their public behaviour.

## Not done / limits

- A real `opencode serve` and a hosted free model are unverified here.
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
- The web page (`/ui`) is local only and has no login. Do not bind the server to
  a public interface; see `docs/architecture/remote-access.md`.
- Windows service installation is not implemented.

## How to run

```bash
export ULTRON_ORCHESTRATOR_RUNTIME=opencode      # needs an OpenCode server
export ULTRON_PROJECT_CHECKS='\"python\" -m pytest -q'
# ~/.openjarvis/orchestrator-models.json must list a free hosted model
ultron mission status
ultron mission create "Add a greeting file" --project /path/to/repo \
  --plan "Add greet.txt" --criteria "greet.txt exists"
ultron mission show <mission-id>
```

Start the API (`ultron serve`, or the existing server entry point) and open
`http://127.0.0.1:8000/ui` for the mission list, detail, controls and a small
create form. See `docs/architecture/openultron.md`,
`docs/architecture/remote-access.md` and `docs/cim/README.md`.
