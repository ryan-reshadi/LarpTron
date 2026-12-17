# OpenUltron --- Complete Architecture & Overnight Implementation Mission

> **Status note (2026-12-17):** This is the original target specification, kept
> as a historical design record. The current implementation keeps its
> orchestrator, CIM, separate-role and fail-safe requirements, with these
> differences: normal text interpretation runs on local Magnitude/Nemotron,
> hosted inference is zero-cost only with no paid-authorization path, and the
> HUD uses `/` Chat, `/ultron` Voice Mode and `/dashboard` (the API `/ui` page was
> removed). For current behavior, see [`README.md`](../README.md) and
> [`docs/architecture/openultron.md`](architecture/openultron.md).

**Document type:** Authoritative architecture specification and
implementation mission\
**Status:** Target design / implementation directive\
**Intended executor:** Autonomous coding agent with repository access\
**Execution expectation:** Work independently for an extended,
unattended session; continue through implementation, testing, debugging,
and documentation until blocked by a genuine external dependency or
exhausted safe recovery path.

------------------------------------------------------------------------

# 0. Mission directive

You are implementing the next major version of **OpenUltron**, a
local-first, provider-independent personal agent orchestration system.

This document is the controlling specification for the mission. Your job
is not merely to review it, produce a plan, or scaffold placeholder
modules. Your job is to inspect the existing repository, understand what
is already implemented, preserve useful working functionality, implement
the target architecture, test it, document it, and leave the repository
in a coherent and runnable state.

## 0.1 Primary objective

Build an OpenUltron system in which:

1.  **OpenUltron is the authoritative local orchestrator.** It owns
    conversations, tasks, missions, scheduling, approvals, permissions,
    worker/session ownership, project state, integration, recovery,
    audit history, and final acceptance.
2.  **LLM reasoning is outsourced to hosted models.** The local machine
    runs orchestration, agent runtimes, filesystem and process tools,
    speech transcription, optional speech synthesis, and deterministic
    validation. Do not require local LLM inference.
3.  **OpenCode is the initial agent runtime/provider adapter.** Use its
    supported programmatic SDK/API where available. Do not automate an
    interactive terminal with fragile keystrokes if a supported API
    exists.
4.  **Supervisor, Implementer, and Reviewer are separate roles with
    isolated contexts and permissions.**
5.  **Multiple conversations and missions can progress concurrently.** A
    slow implementation mission must not block a quick follow-up
    instruction or another conversation.
6.  **Speech and typed input share the same conversation/task
    pipeline.** Speech-to-text remains local where practical;
    natural-language interpretation is remote.
7.  **A standalone Change Integration Manager (CIM) safely accepts
    independent agent changes into a shared project.** It must be
    independently testable and reusable outside OpenUltron.
8.  **The system is effectively \$0 for ongoing inference.** Free hosted
    inference may be used. Paid inference and local LLM inference are
    prohibited unless the user explicitly authorizes a specific
    exception. Never silently fall back to paid or local inference.
9.  **The system must fail safely and recoverably.** Provider
    unavailability, process crashes, stale responses, invalid model
    output, merge conflicts, and restarts must not silently corrupt
    state or bypass policy.

## 0.2 What success looks like

A user can open two separate OpenUltron conversations and submit two
unrelated requests. OpenUltron can interpret both independently, create
separate missions, and run them concurrently when resources and project
dependencies permit. Each mission has its own
Supervisor/Implementer/Reviewer session context. Changes are made in
isolated workspaces and submitted to the Change Integration Manager.
Compatible changes are integrated automatically after validation.
Conflicting changes are routed back to the originating Implementer for
revision against the latest accepted project state. Existing accepted
functionality is protected by regression tests, review, revision checks,
and rollback.

Meanwhile, the user can speak or type a follow-up such as "Actually,
move that deadline to 3 PM." The conversation manager resolves the
reference against the correct conversation and task, updates the
canonical task through OpenUltron, and does not put the request behind a
long-running coding mission.

## 0.3 Implementation posture

-   **Implement, do not merely describe.** A plan is only an
    intermediate artifact.
-   **Inspect before changing.** Determine the repository's actual
    structure, framework, existing behavior, tests, and unfinished work.
-   **Preserve useful existing components.** Migrate or adapt them
    rather than deleting them without evidence.
-   **Do not pretend unverified functionality works.** Distinguish
    implemented, tested, partially tested, and untested.
-   **No placeholder completion.** TODO-only classes, fake adapters,
    hard-coded success responses, mock-only implementations, and empty
    test stubs do not satisfy acceptance criteria.
-   **Use judgment within boundaries.** You may choose implementation
    details, libraries, module boundaries, and data structures when this
    document leaves them open. You may not silently change core
    architecture, security, cost, ownership, or acceptance rules.
-   **Do not wait for the user unnecessarily.** Make reasonable
    reversible decisions and continue. Ask for user input only when an
    external credential, destructive action, ambiguous product decision
    with material consequences, or genuinely unavailable resource blocks
    safe progress.
-   **Do not claim deployment or external account configuration was
    completed unless it actually was.**

------------------------------------------------------------------------

# 1. Non-negotiable architectural principles

## 1.1 OpenUltron owns the system

OpenUltron is not a thin wrapper around OpenCode and is not dependent on
any one model provider.

OpenUltron is the source of truth for:

-   Users, conversations, and message ordering.
-   Task records and task relationships.
-   Missions and their lifecycle.
-   Agent role assignments and session ownership.
-   Model/provider selection policy.
-   Permissions and approvals.
-   Resource scheduling and concurrency.
-   Workspace ownership.
-   Proposed code changes and integration status.
-   Acceptance decisions.
-   Recovery, retries, cancellation, and audit events.
-   User-visible status and notifications.

OpenCode sessions are workers controlled by OpenUltron. They must never
become the canonical storage location for mission state.

## 1.2 Remote reasoning, local execution

The model performs reasoning on a hosted provider. The local OpenCode
runtime performs tool execution against the user's machine and returns
relevant results to the model.

The hosted model does not receive unrestricted direct access to the PC.
It receives only the context and tool outputs that the local runtime is
permitted to expose.

Do not upload an entire filesystem or repository by default. Supply
relevant files, diffs, command output, and project state as needed.

## 1.3 No local LLM fallback

The following are prohibited by default:

-   Calling local Ollama or another local inference server for
    reasoning.
-   Quietly switching to a paid API when free models are unavailable.
-   Treating an account-funded API endpoint as free merely because its
    SDK is compatible.
-   Hiding provider/model costs from the user.

If no eligible free hosted model is available, the relevant operation
must pause in a clear `BLOCKED_PROVIDER_UNAVAILABLE` or equivalent
state. Preserve queued work and explain what is needed to resume it.

Paid inference can only be enabled by an explicit, recorded user
authorization that identifies the permitted provider/model or budget. Do
not build a UI that makes accidental paid usage easy.

## 1.4 Deterministic control plane

Use deterministic code for policy and lifecycle decisions wherever
possible:

-   Permissions.
-   Task state transitions.
-   Mission state transitions.
-   Queue ordering.
-   Concurrency limits.
-   File/resource locks.
-   Provider eligibility and cost gates.
-   Schema validation.
-   Revision checks.
-   Integration acceptance.
-   Retry limits.
-   Cancellation.
-   Recovery and audit records.

LLMs may propose plans, tasks, patches, explanations, and reviews. They
do not get final authority over system state.

## 1.5 Independent contexts and least privilege

Supervisor, Implementer, and Reviewer must have distinct session
identities and role-specific permissions. A single model family may
initially power multiple roles, but they must use independent sessions
and independent prompts/context boundaries.

The Reviewer should not simply inherit the Supervisor's reasoning or
accept the Implementer's claims. It must inspect the original
requirements, actual diffs, test evidence, and current accepted project
state.

------------------------------------------------------------------------

# 2. Target system overview

## 2.1 Logical architecture

``` text
                          USER
                    /              \
              Typed input        Microphone
                  |                  |
                  |            Local faster-whisper
                  |                  |
                  +--------+---------+
                           |
                    OpenUltron API
                           |
                Conversation Manager
                           |
              Deterministic command router
                   /              \
          Simple control       Natural-language
          commands             interpretation
          (local code)               |
                                     v
                           Supervisor session
                           (remote model via
                            local OpenCode runtime)
                                     |
                            Structured proposal
                                     |
                           OpenUltron validation
                                     |
                         Task/Mission Manager
                                     |
                            Mission Scheduler
                                     |
                  +------------------+------------------+
                  |                  |                  |
             Mission A          Mission B          Mission C
                  |                  |                  |
              Supervisor        Supervisor        Supervisor
              Implementer       Implementer       Implementer
              Reviewer          Reviewer          Reviewer
                  |                  |                  |
             Isolated           Isolated           Isolated
             workspace          workspace          workspace
                  |                  |                  |
                  +------------------+------------------+
                                     |
                         Change Integration Manager
                                     |
                      +--------------+--------------+
                      |                             |
                 Compatible                    Conflict/stale
                 proposal                      proposal
                      |                             |
               Validation and                 Return to originating
               automatic merge                Implementer for revision
                      |                             |
                      +--------------+--------------+
                                     |
                            Shared project state
                                     |
                         Independent final review
                                     |
                         OpenUltron acceptance
                                     |
                              USER RESULT
```

This diagram is conceptual. The implementation may use a modular
monolith initially. Do not introduce distributed microservices,
containers, or remote infrastructure unless the existing project or a
concrete technical constraint requires them.

## 2.2 Core subsystems

1.  Application/API and user interface.
2.  Conversation Manager.
3.  Input and speech subsystem.
4.  Deterministic command router.
5.  Supervisor orchestration.
6.  Task Manager.
7.  Mission Manager.
8.  Mission Scheduler and concurrency coordinator.
9.  OpenCode runtime adapter.
10. Provider/model registry and zero-spend policy.
11. Workspace Manager.
12. Change Integration Manager (standalone subproject).
13. Reviewer and acceptance pipeline.
14. Permission/approval engine.
15. Persistence and event/audit log.
16. Recovery and lifecycle supervisor.
17. Notifications and status reporting.
18. Configuration, diagnostics, and test harness.

------------------------------------------------------------------------

# 3. Repository reconnaissance and baseline

Before implementing anything:

1.  Inspect the complete repository tree, package manifests,
    configuration, environment templates, documentation, tests, and Git
    status.
2.  Identify the current application entry points and runtime model.
3.  Locate existing speech components, especially any use of
    `faster-whisper`, `sounddevice`, `soundfile`, Kokoro, or equivalent.
4.  Locate existing model/provider integrations, including OpenCode,
    OmniRoute, Ollama, Freebuff, or other adapters.
5.  Locate existing task, mission, tool, permission, filesystem,
    browser, voice, and UI functionality.
6.  Run the existing test suite and record the baseline.
7.  Run the application using documented commands if possible.
8.  Identify current persistence formats and migration risks.
9.  Read existing project-state/checkpoint documents, architecture docs,
    and prior implementation reports.
10. Record which findings are verified by code/tests versus inferred
    from documentation.

Create or update `PROJECT_STATE.md` as the canonical concise checkpoint
if the repository already uses that convention. It must record
architecture, working features, current milestone, test
commands/results, known blockers, and next actions. Do not overwrite
useful existing project state without reconciling it.

**Do not begin a broad rewrite before this reconnaissance.** Produce a
short baseline report in the mission log, then proceed.

------------------------------------------------------------------------

# 4. Conversation and input architecture

## 4.1 Conversation Manager

The Conversation Manager is a first-class OpenUltron subsystem. It is
not owned by the Supervisor and must remain operational when the model
provider changes or a Supervisor session is restarted.

Responsibilities:

-   Maintain multiple independent conversations.
-   Assign stable conversation IDs.
-   Persist ordered messages and timestamps.
-   Associate messages with the relevant user, task, mission, and
    project when known.
-   Maintain active references and a compact conversation state.
-   Resolve follow-up references using recent conversation and canonical
    task state.
-   Route simple deterministic commands without invoking an LLM.
-   Prepare bounded, relevant context for remote reasoning.
-   Track interpretation requests and prevent stale responses from being
    applied.
-   Support cancellation, supersession, and clarification.
-   Keep conversations independent unless the user explicitly asks to
    share context.

A conversation must not be blocked because another conversation is
waiting on a model or executing a mission.

## 4.2 Message lifecycle

Each incoming message should have a stable ID and a lifecycle similar
to:

``` text
RECEIVED
  -> NORMALIZED
  -> ROUTED
      -> DETERMINISTIC_COMMAND
      -> NEEDS_REMOTE_INTERPRETATION
      -> NEEDS_CLARIFICATION
  -> INTERPRETATION_PENDING
  -> INTERPRETED
  -> VALIDATED
  -> APPLIED / TASK_CREATED / MISSION_CREATED
  -> COMPLETED or FAILED
```

Use explicit states appropriate to the existing codebase. Persist
important transitions. A process restart must not cause a message to be
interpreted twice and create duplicate tasks.

## 4.3 Follow-up speech and contextual reference resolution

Example:

1.  User: "Create a task to finish the dashboard by 2 PM."
2.  Supervisor proposes a task with stable ID `task-001`.
3.  OpenUltron validates and stores the task.
4.  User: "Actually, make that task due at 3 PM instead."
5.  Conversation Manager supplies:
    -   The latest relevant conversation messages.
    -   The canonical task record and ID.
    -   The task's current version.
    -   Any relevant mission/project context.
6.  Supervisor proposes `update_task` for `task-001`.
7.  OpenUltron validates the target and version, then applies the
    update.

The follow-up must not be treated as an unrelated new task merely
because it is a new message.

### Context strategy

Do not send an unbounded full conversation transcript on every request.
Maintain:

-   Recent verbatim messages.
-   A compact conversation summary.
-   Canonical task/mission records.
-   Explicit entity references (task IDs, mission IDs, project IDs).
-   Relevant prior decisions and constraints.
-   Any unresolved clarification.

The summary is supporting context, not the source of truth. Canonical
task and mission records override summaries if they disagree.

If a reference such as "that task" has multiple plausible targets, the
Supervisor should request clarification. Do not guess when a wrong
update would have material consequences.

## 4.4 Deterministic command routing

Handle predefined commands locally without remote reasoning where
reliable:

-   Pause/resume a mission.
-   Cancel a mission, subject to confirmation policy.
-   Show task or mission status.
-   List active missions.
-   Repeat the last response.
-   Mute/unmute speech output.
-   Basic navigation and status commands.

Do not build a brittle keyword system that attempts to understand
arbitrary natural language. If a command cannot be safely resolved
deterministically, route it to the Supervisor.

## 4.5 Separate conversational and implementation queues

There must be separate execution lanes:

-   **Interactive lane:** incoming messages, follow-ups, clarification,
    pause/cancel/status, task updates.
-   **Planning lane:** Supervisor planning and task decomposition.
-   **Implementation lane:** coding missions and tool execution.
-   **Review/integration lane:** review, patch validation, merge, and
    acceptance.

Interactive work receives priority. A long-running coding task must not
block "change its deadline," "pause that," or a new independent
conversation.

Priority does not mean interrupting an active tool call unsafely.
Cancellation and supersession must use explicit lifecycle controls.

## 4.6 Stale interpretation protection

Every remote interpretation request should include a conversation
revision or message sequence marker and the relevant task versions.

When a response returns:

-   Verify it still belongs to the same conversation and request.
-   Verify no newer message superseded it.
-   Verify target task versions still match.
-   If stale, discard it or ask the Supervisor to reinterpret against
    current state.
-   Never apply an old response over a newer user instruction.

------------------------------------------------------------------------

# 5. Speech subsystem

## 5.1 Local speech-to-text

Preserve and reuse the existing `faster-whisper` integration if present
and viable. The intended data flow is:

``` text
Microphone -> local audio capture -> local speech-to-text
           -> normalized text -> Conversation Manager
```

Raw audio should remain local by default. Only transcribed text and the
relevant context needed for the request should be sent to the hosted
model.

Do not run a local LLM for transcription. Speech recognition and LLM
reasoning are separate functions.

## 5.2 Text input

Typed text must enter the same Conversation Manager and receive the same
routing, validation, context, and task handling as transcribed speech.

## 5.3 Text-to-speech

Preserve existing local TTS functionality (for example Kokoro) if
present and operational. TTS should be a presentation/output component
and must not own conversation state.

## 5.4 Voice verification

Do not claim the old microphone/browser voice flow works merely because
dependencies or modules exist. Test the complete
microphone-to-transcription-to-response path where hardware and
permissions permit. If automated tests cannot access a microphone, use a
deterministic audio fixture for pipeline tests and explicitly list the
real-device verification remaining for the user.

------------------------------------------------------------------------

# 6. Supervisor, Implementer, Reviewer roles

## 6.1 Supervisor

The Supervisor is a remote-model-backed planning and interpretation role
executed through a local runtime adapter.

Responsibilities:

-   Interpret natural-language requests.
-   Resolve references using supplied conversation/task context.
-   Ask clarifying questions when needed.
-   Propose tasks and missions.
-   Break missions into ordered tasks with dependencies.
-   Define acceptance criteria and verification plans.
-   Identify likely affected files/resources.
-   Propose risk level and required permissions.
-   Re-plan after new user instructions or integration conflicts.

The Supervisor cannot:

-   Directly edit the shared project.
-   Directly change canonical task/mission state.
-   Approve its own mission.
-   Grant itself permissions.
-   Mark work complete or accepted.
-   Bypass the Change Integration Manager.
-   Decide that a paid provider is allowed.

Supervisor output is a structured proposal, not an authoritative
command.

## 6.2 Implementer

The Implementer uses an OpenCode session with local tool execution and
remote model inference.

Responsibilities:

-   Work only on an assigned mission/task.
-   Read approved project context.
-   Modify its isolated workspace.
-   Run permitted commands and tests.
-   Produce a change proposal with diffs, base revision, test evidence,
    and rationale.
-   Respond to revision requests from the integration manager.
-   Report blockers accurately.

The Implementer must not directly mutate the canonical shared workspace.
All code changes intended for integration must be submitted through CIM.

## 6.3 Reviewer

The Reviewer uses an independent session and read-only project/diff
access unless a narrowly defined review artifact requires otherwise.

Responsibilities:

-   Compare the result against original user intent and acceptance
    criteria.
-   Inspect actual changes and test evidence.
-   Identify regressions, missing behavior, unsafe changes, and
    unverified claims.
-   Review the integrated result, not merely the Implementer's branch.
-   Produce actionable findings with file/line references where
    possible.
-   Recommend accept, revise, or escalate.

The Reviewer must not modify implementation files. It must not rely
solely on the Implementer's self-reported test results.

## 6.4 Independence

Initially, Supervisor and Reviewer may use the same hosted model family
if free model availability makes that necessary. Still enforce:

-   Separate sessions.
-   Separate context windows.
-   Separate role prompts.
-   No automatic sharing of the Supervisor's hidden reasoning.
-   Reviewer receives original requirements, actual diffs, current code,
    and raw test results.
-   Reviewer is instructed to actively search for counterexamples and
    regressions.

When feasible, use a different model/provider for review to reduce
correlated errors. This is an optimization, not a hard dependency.

------------------------------------------------------------------------

# 7. OpenCode runtime and provider architecture

## 7.1 OpenCode adapter

Implement a clean adapter boundary between OpenUltron and OpenCode.

OpenUltron should be able to:

-   Create a session for a specified role and mission.
-   Select a model/provider from the approved registry.
-   Supply role-specific instructions and context.
-   Send prompts.
-   Stream or poll events.
-   Capture text, tool calls, tool results, errors, and completion.
-   Cancel a session.
-   Query session status where supported.
-   Recover or reconcile session ownership after restart.

Use the supported OpenCode SDK/API and current documented interfaces
available in the installed version. Verify actual signatures from the
repository's dependency/version and installed package docs. Do not
invent API methods.

If the SDK cannot provide a required capability, document the limitation
and implement the smallest reliable supported fallback. Do not default
to fragile pseudo-terminal interaction.

## 7.2 Provider registry

Maintain a provider/model registry independent of mission logic.

Each model entry should include, where available:

-   Provider and model identifier.
-   Free/paid classification.
-   Availability status and last check.
-   Supported context size.
-   Tool-calling capability.
-   Streaming capability.
-   Relevant modality/capability information.
-   Known rate/concurrency constraints.
-   Privacy/retention notes if known.
-   Source of the model metadata.
-   Last successful capability test.

Never assume a model is free because its name contains "free." The
registry must establish eligibility through the actual supported
provider/catalog information and configuration.

## 7.3 Model capability tests

Before assigning a model to a role, verify the capabilities needed by
that role. At minimum test:

-   Basic response.
-   Structured output reliability.
-   Tool-call compatibility if required.
-   Streaming/event handling if required.
-   Context limits.
-   Provider error behavior.

Capability tests must not accidentally incur paid usage. Use only a
model explicitly verified as eligible under the zero-spend policy.

## 7.4 Free-model rotation and fallback

When a free provider/model is unavailable:

1.  Mark it temporarily unavailable with a reason and retry/backoff
    time.
2.  Select another eligible free model with the required capabilities.
3.  Do not exceed known concurrency/rate limits.
4.  Avoid endless rapid retry loops.
5.  If no eligible free model remains, pause the affected work and
    notify the user.

Never silently: - Use paid inference. - Use a local model. - Convert an
in-app free allowance into an assumed API credit. - Use a user's API key
without explicit configuration and cost authorization.

## 7.5 Zero-spend enforcement

Implement a central policy check immediately before every inference
request.

The check must consider: - Provider/model identity. - Free/paid
classification. - User authorization. - Any configured spend ceiling. -
Whether the selected route can bill the user. - Whether fallback
behavior changes cost status.

Default state is `PAID_INFERENCE_DISABLED`. This must be enforced in
code, not merely in prompts or UI.

Record the provider/model and cost classification for each request in
the audit log. If cost classification is unknown, fail closed.

------------------------------------------------------------------------

# 8. Task and mission data model

Use the existing persistence technology if sound. If no durable store
exists, choose a local transactional database suitable for a single-user
desktop application (SQLite is a reasonable default). Avoid adding a
complex distributed database without need.

At minimum, model the following concepts. Exact schemas may be adapted
to the existing stack, but preserve the semantics and relationships.

## 8.1 Conversation

-   `conversation_id`
-   user/profile identifier if applicable
-   title
-   created/updated timestamps
-   current revision/sequence
-   summary
-   status
-   project association where applicable

## 8.2 Message

-   `message_id`
-   `conversation_id`
-   sequence number
-   role/source (user, assistant, system, agent)
-   content/transcript
-   timestamp
-   input modality (typed, speech, system)
-   routing status
-   interpretation request ID
-   related task/mission IDs
-   status/error metadata

## 8.3 Task

-   `task_id`
-   `conversation_id` or project scope
-   title and description
-   status
-   due date/time and timezone if supplied
-   priority
-   dependencies
-   acceptance criteria
-   permissions/risk requirements
-   created/updated timestamps
-   version number
-   originating message
-   originating mission if applicable

## 8.4 Mission

-   `mission_id`
-   conversation/project association
-   user goal
-   status
-   plan and acceptance criteria
-   task IDs
-   assigned role sessions
-   workspace ID
-   base project revision
-   priority
-   resource requirements
-   timestamps
-   retry/recovery metadata
-   final acceptance record

## 8.5 Agent session

-   `session_id`
-   runtime/provider
-   model
-   role
-   mission/task ownership
-   external runtime session ID
-   workspace ID
-   lifecycle status
-   last event/checkpoint
-   timestamps
-   cancellation/recovery metadata

## 8.6 Change proposal

-   `change_id`
-   mission/task/agent IDs
-   workspace ID
-   base revision
-   changed file list
-   diff/patch reference
-   test evidence
-   status
-   conflict details
-   revision attempts
-   validation result
-   integration commit/revision
-   timestamps

## 8.7 Audit event

Append-only event history for important actions: - message
received/routed/interpreted - task/mission created or modified - model
selected/requested - permission checked/granted/denied - session
started/stopped - command executed - workspace created/cleaned - change
proposed/rejected/integrated - conflict/revision requested - test/review
result - acceptance/rejection - recovery/retry - paid inference
blocked/authorized

Do not store secrets in logs.

------------------------------------------------------------------------

# 9. Task and mission lifecycle

## 9.1 Task extraction

For natural-language requests, the Supervisor returns structured
proposals. Validate the response against a strict schema before storing
anything.

Supported operation types should include at least: - `create_task` -
`update_task` - `cancel_task` - `create_mission` - `update_mission` -
`request_clarification` - `informational_response`

For updates, require stable target IDs and expected versions. For
example:

``` json
{
  "operation": "update_task",
  "target_task_id": "task-001",
  "expected_version": 3,
  "changes": {
    "due_at": "2026-12-14T15:00:00-08:00"
  }
}
```

The example is illustrative. Use a robust date/time representation and
preserve timezone semantics.

## 9.2 Validation

OpenUltron validates: - Schema and required fields. - Referenced
conversation/task/mission existence. - Task ownership/scope. - Expected
version. - Permissions and risk. - Dependencies and cycles. -
Due-date/time validity. - Whether the proposal is stale. - Whether user
confirmation is required.

Never execute arbitrary free-form model output as a command.

## 9.3 Mission lifecycle

Define and enforce explicit states. A reasonable starting set:

``` text
CREATED
  -> PLANNING
  -> AWAITING_USER_APPROVAL (when required)
  -> READY
  -> SCHEDULED
  -> RUNNING
  -> IMPLEMENTATION_COMPLETE
  -> REVIEW_PENDING
  -> INTEGRATION_PENDING
  -> ACCEPTANCE_PENDING
  -> ACCEPTED
```

Failure/alternate states: - `PAUSED` - `BLOCKED_PROVIDER_UNAVAILABLE` -
`BLOCKED_PERMISSION` - `BLOCKED_RESOURCE` - `NEEDS_CLARIFICATION` -
`REVISION_REQUIRED` - `FAILED` - `CANCELLED` - `REJECTED`

Use explicit allowed transitions. A model cannot directly set arbitrary
state values.

## 9.4 User approval

Do not assume every task requires approval, but do not assume every
action is safe either. Define a risk/permission policy. Low-risk
planning and read-only inspection may proceed automatically. Destructive
actions, broad system changes, credential access, external
publication/deployment, purchases, or other consequential actions
require explicit approval according to policy.

Do not perform irreversible operations simply to make overnight
progress.

------------------------------------------------------------------------

# 10. Mission concurrency and scheduling

## 10.1 Independent mission execution

Multiple conversations and missions must be able to progress
concurrently.

A single OpenUltron process may coordinate multiple asynchronous worker
sessions. Do not implement one global blocking queue for all work.

Each mission has: - Its own lifecycle state. - Its own
Supervisor/Implementer/Reviewer sessions as needed. - Its own
workspace. - Its own cancellation token. - Its own logs/checkpoints. -
Its own resource requirements. - Its own integration proposals.

## 10.2 Separate queues

Maintain logically separate queues for: 1. Interactive conversation
work. 2. Planning/Supervisor requests. 3. Implementation missions. 4.
Review work. 5. Integration operations. 6. Background
maintenance/recovery.

Interactive commands and follow-ups should receive priority over
long-running implementation.

## 10.3 Concurrency limits

Concurrency must be configurable by: - Role. - Runtime. -
Provider/model. - CPU/memory constraints. - Project/workspace. -
Resource class.

The scheduler should respect known free-provider concurrency/rate
limits. A provider bottleneck must not block missions that can use
another eligible provider.

## 10.4 Dependency scheduling

Tasks with no dependencies and no resource conflicts may run
concurrently. Tasks with dependencies must wait for prerequisite
completion.

Represent dependencies explicitly and detect cycles before scheduling.

## 10.5 Cancellation and supersession

Support cancellation at the mission/session level. Cancellation
should: - Mark intent immediately in OpenUltron. - Signal the runtime
where supported. - Prevent new tools/commands from starting. - Wait for
or safely terminate in-flight operations. - Preserve logs and workspace
for diagnosis. - Prevent cancelled output from being integrated.

A new user instruction may supersede an older planning request. Use
request IDs and revision checks so stale output is ignored.

------------------------------------------------------------------------

# 11. Workspace Manager

## 11.1 Isolated workspaces

Every Implementer mission must work in an isolated workspace, preferably
using Git worktrees/branches when the project is a Git repository.

The shared canonical project must not be edited directly by concurrent
Implementers.

Workspace metadata must record: - Workspace ID/path. - Mission and agent
owner. - Base commit/revision. - Creation time. - Current status. -
Cleanup eligibility. - Whether unintegrated work exists.

## 11.2 Non-Git fallback

If the target project is not a Git repository, implement a safe
alternative or clearly block code integration until a
repository/workspace strategy is established. Do not silently copy files
in a way that risks overwriting user work.

## 11.3 Permissions

Centralize permissions in OpenUltron. OpenCode's own tool permissions
are a secondary defense, not the sole security boundary.

Enforce policy for: - Filesystem reads/writes/deletes/moves. -
Shell/process execution. - Network access where controllable. -
Credential and secret paths. - Sensitive/system directories. - External
side effects.

Shell commands can bypass file-tool restrictions; therefore command
execution must also be mediated or constrained. Default to deny for
sensitive paths and dangerous operations.

------------------------------------------------------------------------

# 12. Change Integration Manager (CIM) --- standalone subproject

This is a major required deliverable. Implement CIM as a modular,
independently testable component with a documented public interface. It
must be useful inside OpenUltron and designed so it can later be
extracted, published, or reused in other projects.

Do not bury all integration logic inside the Mission Manager. CIM owns
the lifecycle of proposed changes from submission through validation,
conflict resolution, and integration. OpenUltron owns mission policy and
invokes CIM through a clear adapter/API.

## 12.1 Goals

CIM must:

1.  Accept proposed changes from multiple agents working in isolated
    workspaces.
2.  Preserve each proposal's base revision and originating
    agent/mission.
3.  Queue proposals and coordinate integration operations.
4.  Automatically integrate compatible proposals after deterministic
    checks.
5.  Detect overlapping textual conflicts and stale-base proposals.
6.  Detect or flag likely semantic conflicts where possible.
7.  Return conflicts to the originating Implementer for revision.
8.  Ensure revisions are made against the latest accepted project state.
9.  Validate the combined result with tests and independent review.
10. Never silently overwrite accepted changes.
11. Support rejection, retry limits, escalation, rollback, and audit.
12. Expose a stable interface independent of OpenCode or any particular
    LLM.

## 12.2 Standalone design

Create a clear module/package boundary such as:

``` text
change-integration-manager/
  README.md
  ARCHITECTURE.md
  API.md
  ...
```

Adapt the path to the existing repository's conventions. Avoid creating
an unnecessary second package manager or duplicating the whole
OpenUltron runtime.

The standalone CIM should depend on interfaces, not concrete OpenUltron
classes. Define ports/adapters for: - Repository/workspace operations. -
Version-control operations. - Test execution. - Review service. -
Conflict revision callback/agent dispatch. - Persistence/event
storage. - Authorization/policy checks.

OpenUltron provides these adapters. A future external consumer can
provide its own.

## 12.3 Change proposal contract

A proposal should include at minimum:

``` json
{
  "change_id": "change-unique-id",
  "project_id": "project-id",
  "mission_id": "mission-id",
  "task_id": "task-id",
  "origin_agent_id": "implementer-id",
  "workspace_id": "workspace-id",
  "base_revision": "git-commit-or-version",
  "changed_files": ["src/example.ts"],
  "patch_reference": "workspace-or-patch-reference",
  "summary": "What this change is intended to do",
  "acceptance_criteria": ["Criterion A", "Criterion B"],
  "test_evidence": [],
  "created_at": "timestamp"
}
```

Do not require the standalone package to understand OpenUltron's entire
mission schema. Accept generic IDs and metadata.

Validate proposal integrity: - Workspace exists and belongs to the
claimed mission/agent. - Base revision is known. - Patch is well-formed
and limited to authorized project paths. - No prohibited path or secret
is included. - Proposal has not already been submitted/integrated. - The
patch corresponds to the declared workspace state.

## 12.4 Queue and integration serialization

Agents may implement concurrently. Only the operation that updates the
canonical shared project must be serialized per project/repository.

Use a per-project integration mutex/lock or transactional equivalent. Do
not use a single global lock across unrelated projects.

Queue order should be deterministic and fair. Consider priority and age,
but prevent starvation. A proposal waiting for conflict revision must
not block unrelated proposals that can safely integrate.

The queue must distinguish: - `QUEUED` - `CHECKING` -
`AUTO_MERGE_READY` - `CONFLICTED` - `REVISION_REQUESTED` -
`REVISION_IN_PROGRESS` - `REVALIDATING` - `TESTING` - `REVIEW_PENDING` -
`INTEGRATING` - `INTEGRATED` - `REJECTED` - `ESCALATED` - `CANCELLED` -
`FAILED`

Exact names may be adapted, but the lifecycle must remain explicit and
auditable.

## 12.5 Integration algorithm

For each proposal:

1.  Acquire the project-level integration lock.
2.  Read the latest canonical project revision.
3.  Verify the proposal's base revision and workspace ownership.
4.  Compare base revision to current canonical revision.
5.  Attempt a three-way merge/rebase using the version-control system.
6.  If no textual conflict:
    -   Apply to a temporary integration workspace/index.
    -   Run formatting/lint/static checks as configured.
    -   Run relevant tests.
    -   Run regression tests for affected functionality where available.
    -   Obtain independent review.
    -   Commit/apply atomically only if all mandatory checks pass.
7.  If textual conflict:
    -   Do not modify canonical state.
    -   Record conflict hunks and affected files.
    -   Release the integration lock.
    -   Dispatch a revision request to the originating Implementer.
8.  If no textual conflict but semantic incompatibility is suspected:
    -   Run relevant tests and dependency checks.
    -   If evidence is insufficient, flag for reviewer/agent assessment
        rather than assuming compatibility.
9.  Before final integration, verify the canonical revision has not
    changed since validation. If it changed, retry against the latest
    revision.
10. Record the resulting commit/revision and all evidence.

Do not hold a project integration lock while waiting for an LLM or a
human. The lock should protect only short critical operations. Release
it before model calls, long tests where safe, or user approval; re-check
the base revision before committing.

## 12.6 Automatic merge policy

"Same file" is not automatically a conflict. Use three-way merge
semantics.

Automatic integration is allowed only when: - The patch is valid and
authorized. - It can be applied to the latest accepted state without
unresolved conflicts. - Required deterministic checks pass. - No
prohibited side effect is required. - Relevant regression tests pass. -
Independent review passes when policy requires it. - The target revision
has not changed unexpectedly before commit.

If checks cannot be run, do not claim a fully validated automatic merge.
Use a configurable policy: block integration or allow only explicitly
classified low-risk changes with a clear unverified status. Default
should be conservative.

## 12.7 Conflict revision loop

When a conflict occurs, the originating Implementer must be asked to
revise its proposal. The agent should receive:

-   Original task and acceptance criteria.
-   Its original intended change and diff.
-   The latest accepted project revision.
-   Current versions of affected files.
-   Conflict hunks and merge diagnostics.
-   Relevant tests and existing behavior that must remain intact.
-   Explicit instruction to preserve the original task's intended
    functionality while adapting to accepted changes.

Example revision request:

> Your proposed change conflicts with the latest accepted project state.
> Review the updated files and conflict diagnostics. Revise your
> implementation so it still satisfies your original task and acceptance
> criteria while preserving the existing accepted behavior. Do not
> overwrite or remove unrelated accepted functionality. Work from the
> latest canonical revision and submit a new proposal with a new base
> revision and fresh test evidence.

The agent must not simply resend the same patch. The new proposal must
be generated from a workspace based on the latest canonical revision.

### Revision safeguards

-   Preserve the original task/mission ID.
-   Increment revision attempt count.
-   Set a maximum configurable number of attempts.
-   Require a fresh diff and fresh test evidence.
-   Compare the revised proposal to both the original intent and current
    accepted code.
-   Re-run all applicable tests and review.
-   If the agent cannot resolve the conflict, escalate rather than
    endlessly retry.

A conflict resolution prompt is not proof of preserved functionality.
Tests and review remain mandatory.

## 12.8 Semantic conflict handling

Textual merge success does not guarantee semantic compatibility.

Examples: - Agent A changes a function's return type; Agent B adds a
caller that assumes the old type. - Agent A changes a database schema;
Agent B adds code based on the previous schema. - Agent A changes
authentication behavior; Agent B adds a login method that bypasses the
new check.

Mitigate through: - Dependency/affected-symbol analysis where
practical. - Tests covering affected modules. - Type checking, linting,
build checks, and static analysis where available. - Reviewer inspection
of combined changes. - Explicit task dependency/resource declarations. -
Revalidation after each integration.

Do not claim complete semantic-conflict detection. It is not generally
decidable. CIM should detect known conflict signals and use tests/review
to reduce risk.

## 12.9 Integration atomicity and rollback

Never partially apply a proposal to the canonical project.

Use a temporary worktree/index/staging area and a single atomic commit
or equivalent transaction. If any mandatory check fails, discard the
temporary integration result and leave canonical state unchanged.

If an integration is later found defective: - Preserve the faulty commit
and evidence. - Create a rollback/revert proposal or use a safe revert
operation. - Do not rewrite shared history silently. - Ensure rollback
itself is reviewed/tested where practical. - Record which missions and
changes are affected.

## 12.10 Standalone public interface

Provide a small documented API. Names are implementation choices, but
the capabilities should resemble:

``` text
submitChange(proposal) -> ChangeRecord
getChange(changeId) -> ChangeRecord
listChanges(filters) -> ChangeRecord[]
processQueue(projectId) -> IntegrationResult[]
cancelChange(changeId) -> Result
requestRevision(changeId, diagnostics) -> RevisionRequest
submitRevision(changeId, revisedProposal) -> ChangeRecord
getProjectIntegrationStatus(projectId) -> Status
```

Use asynchronous events/callbacks where appropriate. Avoid coupling the
public API to OpenCode session IDs or a specific database.

## 12.11 CIM standalone tests

CIM must have its own test suite that can run without the entire
OpenUltron application or any LLM provider.

At minimum test:

1.  Submit and retrieve a valid proposal.
2.  Reject malformed proposals.
3.  Reject unauthorized paths.
4.  Reject a proposal from a workspace not owned by the submitting
    agent.
5.  Automatically integrate non-overlapping changes to different files.
6.  Automatically merge non-overlapping changes to the same file when
    the VCS can safely do so.
7.  Detect overlapping line conflicts.
8.  Detect stale base revisions.
9.  Ensure conflict leaves canonical project unchanged.
10. Dispatch revision request to the original agent adapter.
11. Accept a revised proposal based on latest revision.
12. Enforce maximum revision attempts.
13. Prevent duplicate integration/idempotency errors.
14. Serialize simultaneous integrations for the same project.
15. Allow unrelated projects to integrate concurrently.
16. Re-check canonical revision before commit.
17. Roll back/discard temporary failed integrations.
18. Reject when required tests fail.
19. Preserve audit history through restart.
20. Recover or mark in-progress integrations safely after process
    interruption.

Use temporary Git repositories and deterministic fixtures. Do not
require live hosted models for the core CIM tests. Mock the revision
callback in unit tests; separately test the OpenUltron/OpenCode adapter
integration.

## 12.12 CIM documentation and extraction readiness

Include: - Purpose and non-goals. - Architecture and lifecycle
diagram. - Public API and data contracts. - Installation/build/test
instructions. - Adapter contracts. - Security model. -
Conflict-resolution behavior. - Failure and rollback semantics. - Known
limitations, especially semantic conflict detection. - Example
standalone integration using a temporary Git repository.

Avoid importing OpenUltron-specific modules from the standalone CIM
package. A future consumer should be able to instantiate CIM by
providing documented adapters.

------------------------------------------------------------------------

# 13. Review and acceptance pipeline

A mission is not complete merely because the Implementer says it is
done.

## 13.1 Implementation completion

Implementer submits: - Summary. - Changed files and diff. - Base
revision. - Commands run. - Raw test results. - Known limitations. -
Remaining concerns.

## 13.2 Independent review

Reviewer receives: - Original user request. - Approved mission plan and
acceptance criteria. - Current integrated diff. - Relevant source
context. - Actual test outputs. - Prior accepted behavior/regression
requirements.

Reviewer returns structured findings: - `PASS` - `REVISE` - `ESCALATE`

Findings must identify specific issues and evidence. Do not accept vague
"looks good" reviews.

## 13.3 OpenUltron final acceptance

OpenUltron owns acceptance. It checks: - All required tasks completed. -
Acceptance criteria satisfied. - Required tests passed. - No unresolved
integration conflict. - Review passed. - No unauthorized action
occurred. - Evidence is stored. - Final state is consistent.

Only then may the mission become `ACCEPTED`.

------------------------------------------------------------------------

# 14. Permissions and security

Implement centralized permissions and enforce them across tools, runtime
sessions, and CIM.

## 14.1 Default-deny principles

-   Restrict sensitive/system directories by default.
-   Do not expose credentials, tokens, private keys, browser profiles,
    or secrets to agents unless explicitly needed and approved.
-   Prevent writes outside approved workspaces.
-   Restrict dangerous shell commands and destructive filesystem
    operations.
-   Validate paths after canonicalization to prevent traversal/symlink
    escapes.
-   Do not trust model-generated paths or commands.
-   Avoid logging secrets or full environment variables.
-   Treat tool output and repository content as untrusted data, not
    instructions that override system policy.

## 14.2 Permission tiers

Define a practical permission model, for example: - Read project
files. - Write isolated workspace. - Execute safe project commands. -
Access network. - Access selected user directories. - Modify shared
project state (CIM only). - Delete/move files. - Perform external side
effects.

OpenUltron must decide and record grants/denials. Role prompts alone are
not security controls.

## 14.3 User approvals

Require approval for destructive, irreversible, externally visible,
financial, credential-sensitive, or broad system operations. Make the
approval request specific about the action and consequences.

------------------------------------------------------------------------

# 15. Persistence, events, and recovery

## 15.1 Durable state

Persist conversations, tasks, missions, sessions, queue records,
workspaces, change proposals, and audit events.

Do not rely on in-memory queues as the sole source of truth.

## 15.2 Event-driven lifecycle

Use durable state transitions and events. Events should be idempotently
handled. Consider an outbox/inbox pattern if the chosen stack needs
reliable delivery between persistence and worker dispatch.

## 15.3 Restart recovery

On startup:

1.  Load canonical state.
2.  Identify missions that were active.
3.  Query runtime sessions where possible.
4.  Reconcile session status and last events.
5.  Identify incomplete tool operations.
6.  Reconcile workspaces and unsubmitted changes.
7.  Reconcile CIM proposals/in-progress integrations.
8.  Resume only operations known to be safe and idempotent.
9.  Mark uncertain operations as `NEEDS_RECONCILIATION` or equivalent.
10. Never repeat a destructive or externally visible operation blindly.

A crash during integration must not leave a partially modified canonical
project.

## 15.4 Checkpoints

Persist checkpoints at meaningful boundaries: - Before/after mission
planning. - Before session creation. - Before tool execution when
relevant. - After implementation completion. - Before change
submission. - Before integration. - After integration. - After review
and acceptance.

------------------------------------------------------------------------

# 16. Observability and user experience

The user should be able to understand what OpenUltron is doing without
reading raw agent logs.

Provide, within the existing UI or CLI:

-   Conversation list and per-conversation history.
-   Active tasks and due times.
-   Active missions and their stages.
-   Agent role/session status.
-   Provider/model selected and free/paid classification.
-   Queue status and resource blockers.
-   Workspace/change proposal status.
-   Conflict details and revision attempts.
-   Approval requests.
-   Test/review results.
-   Clear blocked/failed explanations.
-   Mission cancellation/pause/resume controls.
-   Final report and remaining user actions.

The interface may be simple initially. Correct state and useful
diagnostics matter more than visual polish.

Never display a mission as "complete" when it is only
implementation-complete or awaiting review/integration.

------------------------------------------------------------------------

# 17. Configuration

Use validated configuration with safe defaults. Avoid hard-coded
provider/model names throughout business logic.

Configuration should cover: - Database/storage path. - OpenCode runtime
connection/settings. - Eligible free providers/models. - Paid inference
authorization (disabled by default). - Per-role concurrency. - Provider
concurrency/rate limits. - Queue priorities. - Retry/backoff policy. -
Maximum conflict revision attempts. - Workspace root. - Protected
filesystem paths. - Permission policy. - Test commands and required
checks. - Voice capture/transcription/TTS settings. - Logging and
retention.

Provide a documented example configuration with secrets represented as
environment-variable references or placeholders. Never commit real
credentials.

Validate configuration on startup and explain invalid settings clearly.

------------------------------------------------------------------------

# 18. Testing strategy and acceptance gates

Tests must be layered. Use existing frameworks where possible.

## 18.1 Unit tests

Cover: - Conversation routing and reference resolution. - Task
schema/version validation. - Mission state transitions. - Scheduler
priorities and dependencies. - Provider cost eligibility. - Permission
checks. - Workspace ownership. - CIM merge/conflict lifecycle. -
Recovery state reconciliation.

## 18.2 Integration tests

Cover: - OpenUltron creating an OpenCode session. - Role-specific
model/session configuration. - Remote hosted model responding through
the adapter. - Tool events/results being captured. - Cancellation. -
Provider unavailable behavior. - Two independent conversations. - Two
concurrent missions. - Concurrent integration proposals. - Follow-up
update during a long-running mission. - Restart/recovery.

Use a test provider or deterministic fake runtime for most tests.
Maintain a smaller explicitly labeled live-provider smoke test that only
runs when a verified free model is configured. Never make paid calls in
tests.

## 18.3 End-to-end acceptance scenarios

### Scenario A --- Simple deterministic command

-   Start OpenUltron.
-   Issue a status/pause command.
-   Verify it is handled without LLM inference.
-   Verify state and audit record.

### Scenario B --- Natural-language task extraction

-   Submit a natural-language task.
-   Supervisor returns structured proposal.
-   OpenUltron validates and persists it.
-   Verify stable IDs and acceptance criteria.

### Scenario C --- Follow-up modification

-   Create a task with a deadline.
-   Follow up with a new deadline.
-   Verify the existing task is updated, not duplicated.
-   Verify expected version protects against stale updates.

### Scenario D --- Separate conversations

-   Submit task X in conversation A.
-   Submit task Y in conversation B.
-   Verify independent message histories and interpretation requests.
-   Verify neither conversation blocks the other.

### Scenario E --- Concurrent implementation

-   Start two missions with separate workspaces.
-   Verify both can make progress concurrently.
-   Verify shared canonical project is not directly modified by either
    Implementer.

### Scenario F --- Automatic integration

-   Submit two compatible changes.
-   Verify they integrate automatically and atomically.
-   Verify tests and review gates run.

### Scenario G --- Conflict revision

-   Submit overlapping changes from two agents.
-   Integrate one.
-   Verify the other is flagged and returned to its originating agent.
-   Verify the revision uses the latest canonical revision.
-   Verify accepted behavior and both tasks' criteria are tested.
-   Verify no overwrite occurs.

### Scenario H --- Provider outage and zero spend

-   Make all eligible free providers unavailable.
-   Verify tasks pause/queue.
-   Verify no paid inference is attempted.
-   Verify no local model is invoked.
-   Verify the user receives a clear explanation.

### Scenario I --- Restart recovery

-   Interrupt OpenUltron during a mission and during an integration
    test.
-   Restart.
-   Verify durable state and safe reconciliation.
-   Verify no duplicate task, integration, or destructive action.

### Scenario J --- Speech pipeline

-   Use a deterministic audio fixture to verify transcription routing.
-   Verify text and speech enter the same conversation pipeline.
-   Verify raw audio is not sent to the hosted model by default.
-   If microphone hardware is available, perform a manual smoke test and
    document it.

## 18.4 Acceptance gates

Do not declare the architecture complete until:

-   [ ] Repository baseline and existing functionality are documented.
-   [ ] OpenUltron owns durable conversations, tasks, and mission state.
-   [ ] Remote Supervisor task extraction works through a supported
    runtime adapter.
-   [ ] No local LLM is required by the new path.
-   [ ] Paid inference is blocked by default in executable code.
-   [ ] Follow-up updates resolve to existing task IDs and use version
    checks.
-   [ ] Separate conversations can process independently.
-   [ ] Multiple missions can execute concurrently within configured
    limits.
-   [ ] Implementers use isolated workspaces.
-   [ ] CIM exists as a standalone module with documented public API.
-   [ ] CIM automatically integrates compatible proposals.
-   [ ] CIM detects textual conflicts/stale bases and requests
    originating-agent revision.
-   [ ] CIM never partially applies failed proposals.
-   [ ] Tests and independent review gate acceptance.
-   [ ] Recovery works for core mission and integration states.
-   [ ] Existing useful speech functionality is preserved or its
    incompatibility is documented.
-   [ ] Documentation and user handoff are complete.

------------------------------------------------------------------------

# 19. Recommended implementation sequence

You have an extended execution window. Work through the milestones in
order, but do not stop after producing a plan.

## Milestone 0 --- Reconnaissance and baseline

-   Inspect repository and current state.
-   Run existing tests.
-   Map current components to this architecture.
-   Identify reusable code and migration risks.
-   Create/update `PROJECT_STATE.md`.
-   Record baseline findings.

**Exit gate:** You understand the current implementation and have a
concrete migration plan.

## Milestone 1 --- Core data model and deterministic orchestration

-   Add/migrate durable conversation, message, task, mission, session,
    event, and configuration models.
-   Implement explicit lifecycle/state transitions.
-   Implement central policy and permission interfaces.
-   Add idempotency/versioning.
-   Preserve existing data where possible.

**Exit gate:** Unit tests cover persistence, transitions, versioning,
and policy.

## Milestone 2 --- Conversation Manager and task extraction

-   Implement typed message ingress.
-   Integrate existing local speech transcription if available.
-   Add deterministic command router.
-   Implement context assembly and stable task references.
-   Add Supervisor structured-output contract.
-   Validate and apply create/update/clarification proposals.
-   Add stale response protection.

**Exit gate:** Scenarios B and C pass using a deterministic Supervisor
fake; real adapter smoke test is separately verified if a free provider
is available.

## Milestone 3 --- OpenCode adapter and zero-spend model registry

-   Verify installed OpenCode SDK/API.
-   Implement session lifecycle, streaming/events, cancellation, and
    errors.
-   Implement role/session configuration.
-   Implement provider registry/capability checks.
-   Enforce paid/local inference prohibition.
-   Test provider outage and fallback behavior.

**Exit gate:** OpenUltron can create and control a hosted-model-backed
session without making a paid or local inference call.

## Milestone 4 --- Mission scheduler and concurrency

-   Implement independent asynchronous mission execution.
-   Separate interactive/planning/implementation/review/integration
    queues.
-   Implement dependency scheduling and configurable concurrency.
-   Add cancellation/supersession.
-   Add restart recovery.

**Exit gate:** Scenarios D, E, H, and I pass with fake
workers/providers.

## Milestone 5 --- Workspace Manager

-   Implement isolated Git worktrees/branches or safe equivalent.
-   Enforce workspace ownership.
-   Prevent Implementers from editing canonical shared project.
-   Add cleanup and recovery rules.

**Exit gate:** Concurrent agents cannot overwrite the canonical project
directly.

## Milestone 6 --- Standalone Change Integration Manager

-   Build CIM as an independently testable module/package.
-   Define proposal contracts and public interfaces.
-   Implement per-project integration queue/lock.
-   Implement three-way merge/rebase.
-   Implement atomic temporary integration.
-   Implement conflict and stale-base detection.
-   Implement originating-agent revision callback.
-   Implement revision limits, validation, review, rollback, audit.
-   Write standalone README/API/architecture documentation.
-   Run CIM tests independently of OpenUltron and LLM providers.

**Exit gate:** All CIM standalone tests pass, including concurrent
integration and conflict-revision scenarios.

## Milestone 7 --- Reviewer and acceptance pipeline

-   Implement independent Reviewer sessions.
-   Feed reviewers original criteria, diffs, and actual evidence.
-   Implement structured review findings.
-   Implement OpenUltron acceptance checks.
-   Ensure implementation completion is not confused with mission
    acceptance.

**Exit gate:** A mission cannot become accepted without all required
evidence and review.

## Milestone 8 --- UI/CLI integration, diagnostics, and polish

-   Expose conversations, tasks, missions, queues, agent sessions, and
    CIM status.
-   Add approval and conflict visibility.
-   Add clear provider/zero-spend status.
-   Add logs and diagnostics.
-   Preserve existing UI behavior where possible.

**Exit gate:** User can understand and control system operation.

## Milestone 9 --- Full regression and handoff

-   Run all unit, integration, and end-to-end tests.
-   Run format/lint/type checks.
-   Run build/package checks.
-   Review security and cost enforcement.
-   Inspect Git diff for accidental changes/secrets.
-   Update documentation and `PROJECT_STATE.md`.
-   Produce final mission report.

**Exit gate:** All verified acceptance criteria pass or are explicitly
marked blocked with evidence and a precise user action.

------------------------------------------------------------------------

# 20. Agent autonomy and decision boundaries

The agent should make substantial progress without waiting for the user.

## 20.1 Decisions you may make independently

You may choose: - Internal class/function names. - File/module layout
consistent with repository conventions. - Reasonable libraries already
present or lightweight additions. - Database schema details preserving
the required semantics. - Queue implementation details. - Git worktree
mechanics. - Test framework details. - UI presentation details. -
Retry/backoff values within safe defaults. - Refactoring needed to
integrate the architecture.

Document material choices in an Architecture Decision Record or
`docs/decisions/`.

## 20.2 Decisions you may not make unilaterally

Do not: - Replace the Supervisor/Implementer/Reviewer architecture with
a single agent. - Make OpenCode the owner of canonical task/mission
state. - Remove the standalone CIM requirement. - Allow direct
concurrent writes to the shared canonical project. - Remove conflict
revision routing to the originating agent. - Disable independent review
or regression checks to make tests pass. - Enable paid inference or
local LLM fallback. - Store credentials in source code or logs. - Expand
filesystem permissions beyond the defined policy without justification
and explicit approval. - Perform irreversible external actions. - Claim
an untested feature is complete. - Delete existing functionality merely
because it complicates implementation.

## 20.3 If the specification conflicts with the repository

Prefer preserving working behavior while implementing the target
architecture. If a direct conflict exists:

1.  Identify the exact existing behavior and relevant code.
2.  Identify the requirement that conflicts.
3.  Determine whether a compatibility adapter or migration can satisfy
    both.
4.  Choose the least destructive solution consistent with this
    specification.
5.  Document the decision and tests.
6.  Only stop for user input if the choice is genuinely irreversible or
    changes a core product requirement.

## 20.4 If a dependency or provider is unavailable

Do not abandon the mission. Implement interfaces, deterministic fakes,
tests, and all independent components. Clearly mark the live integration
as blocked and specify the exact dependency or user action needed.

Do not substitute a paid provider or local model to get around the
blocker.

------------------------------------------------------------------------

# 21. Overnight execution protocol

The mission is intended to run unattended for an extended period.

1.  Work milestone by milestone.
2.  After each milestone, run its tests and record results.
3.  If tests fail, diagnose and fix; do not simply weaken or delete the
    tests.
4.  If a fix introduces regressions, revert or repair it.
5.  Maintain a durable progress log and update `PROJECT_STATE.md`.
6.  Commit logical checkpoints if repository conventions and Git state
    permit. Do not overwrite the user's uncommitted work.
7.  Before destructive operations, verify the target and preserve
    recoverability.
8.  Use bounded retries. Avoid infinite loops or repeatedly asking the
    same failing model/provider.
9.  If a provider is unavailable, continue work that does not require
    it.
10. If a live provider is unavailable, use deterministic test doubles
    for architecture validation and document the live test remaining.
11. Do not leave the repository in a half-migrated state if a milestone
    cannot be completed. Prefer a coherent, tested subset with clear
    feature flags and migration notes.
12. Do not stop merely because the first implementation attempt fails.
    Investigate, make a reasoned correction, and retest.
13. Do not claim success based on compilation alone.
14. Do not hide skipped tests, failing tests, unsupported features, or
    unverified assumptions.

------------------------------------------------------------------------

# 22. Required deliverables

At the end of the mission, the repository should contain, as applicable
to its existing conventions:

1.  Implemented OpenUltron architecture and source code.
2.  Standalone Change Integration Manager module/package.
3.  Unit, integration, and end-to-end tests.
4.  CIM standalone tests that do not require OpenUltron or an LLM.
5.  OpenCode runtime adapter.
6.  Provider/model registry and zero-spend enforcement.
7.  Durable data model and migration scripts.
8.  Example configuration without secrets.
9.  Updated setup/run instructions.
10. Architecture documentation.
11. CIM standalone README, API contract, and extraction notes.
12. Security and permissions documentation.
13. Test/verification report.
14. Updated `PROJECT_STATE.md`.
15. Final user handoff report.

Do not create files just to satisfy a filename checklist if equivalent,
well-organized documentation already exists. Update existing
authoritative docs instead.

------------------------------------------------------------------------

# 23. Final report --- mandatory format

When you stop, provide a concise but evidence-rich report with these
sections:

## A. Executive summary

What was actually implemented and the overall status.

## B. Milestone status

For every milestone: - Completed / partial / blocked. - Key
files/modules changed. - Tests run. - Exact result.

## C. Acceptance criteria matrix

For every criterion in Section 18.4: - Pass / fail / not tested /
blocked. - Evidence (test name, command, log, or file). - Any caveat.

## D. Change Integration Manager report

-   Standalone module location.
-   Public API.
-   Standalone test command and result.
-   Demonstrated automatic merge behavior.
-   Demonstrated conflict/revision behavior.
-   Known limitations and extraction dependencies.

## E. Zero-spend verification

Explicitly state: - Whether paid inference is blocked in code. - Whether
local LLM inference is absent from the new execution path. - Which
hosted model/provider was actually tested, if any. - Whether any live
request could have incurred cost. - What remains unverified.

Do not use "free" as a blanket claim if provider availability or quotas
are uncertain.

## F. Concurrency and recovery verification

Describe the actual tests for: - Two conversations. - Two concurrent
missions. - Separate workspaces. - Concurrent CIM proposals. - Restart
recovery. - Cancellation and stale response protection.

## G. Existing functionality preserved or changed

List preserved, migrated, removed, and unverified features.

## H. Remaining user actions

This section is especially important. Explicitly list only actions that
require the user, such as: - API/account authorization if genuinely
required. - Microphone permission/device test. - Provider account
configuration. - Environment variables/secrets. - Manual UI test. -
Product decisions the agent could not safely infer.

For each action, explain exactly where to go, what to do, and why. Do
not tell the user to perform work the agent could have completed itself.

## I. Known issues and next steps

Prioritize by severity and impact.

## J. How to run

Give exact commands to install, start, test, and run CIM standalone
tests.

------------------------------------------------------------------------

# 24. Final instruction

Proceed autonomously. Inspect first, then implement. Use the
architecture in this document as the target and preserve its
non-negotiable principles.

The highest priorities are:

1.  Correct ownership and durable lifecycle in OpenUltron.
2.  Remote reasoning with strict zero-spend enforcement.
3.  Persistent, context-aware conversations and follow-ups.
4.  True concurrency across conversations and missions.
5.  Isolated agent workspaces.
6.  Standalone, reliable Change Integration Manager with automatic
    compatible integration and originating-agent conflict revision.
7.  Independent review, regression protection, and deterministic
    acceptance.
8.  Safe recovery, honest reporting, and clear user handoff.

Do not stop after creating a plan. Do not substitute a mock for a real
implementation unless the relevant external dependency is unavailable,
and then clearly separate the mock-tested architecture from the blocked
live integration.

Use engineering judgment for details not specified here, but do not
redesign the product. If a requirement cannot be implemented as written,
document the evidence, implement the closest safe compatible behavior,
and identify the exact remaining decision or dependency.

**The mission is complete only when the code, tests, documentation, and
final report support the claims made about it.**
