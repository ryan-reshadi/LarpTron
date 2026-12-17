# OpenUltron operations

How to inspect and control the current local OpenUltron path. All examples use
the API on `http://127.0.0.1:8000`. The API has no login; keep it on loopback.
See [`README.md`](README.md) for setup and
[`docs/architecture/openultron.md`](docs/architecture/openultron.md) for design.

## 1. Start, logs and data

`Start Ultron.cmd` runs `.venv\Scripts\pythonw.exe -m ultron.launcher --open`.
It loads `~/.openjarvis/orchestrator.env`, starts or verifies Magnitude,
OpenCode, the API and the Vite HUD, and writes logs to the home directory
(`~/.openjarvis` unless `ULTRON_HOME` is set):

| File | Content |
|---|---|
| `start.log` | Launcher steps and the startup error, if any |
| `magnitude.log` | Magnitude CLI output |
| `server.log` | Slim API output |
| `hud.log` | Vite HUD output |
| `opencode-service.log` | Shared OpenCode service startup output |
| `orchestrator.db` | Work Items, Agent Runs, conversations, audit, queue, notifications, provider state (SQLite, schema v4) |
| `cim.db` | Change Integration Manager records (SQLite) |
| `workspaces/` | Per-run Git worktrees and staging trees |

The launcher does not install a Windows service. It reuses a running Magnitude
model, OpenCode service and HUD. It reuses the API only when the runtime,
models, started state and effective config match; an idle mismatched API is
restarted, and an API with a running job is left alone.

## 2. Check health and status

```powershell
curl.exe http://127.0.0.1:8000/health
curl.exe http://127.0.0.1:8000/api/status
curl.exe http://127.0.0.1:8000/api/providers
curl.exe "http://127.0.0.1:8000/api/local-model?probe=true"
curl.exe http://127.0.0.1:8000/api/lanes
curl.exe http://127.0.0.1:8000/api/workspace/default
```

- `/health` returns `{"ok":true,"service":"openultron"}`.
- `/api/status` reports `started`, `runtime`, `config`, `counts`, notifications,
  `missions_by_state`, `changes_by_status`, `lanes`, `models`, `zero_spend`,
  `speech`, `local_interpretation`, `permissions`, `cim` and `recovery`.
- `/api/providers` lists each model entry with its availability, cost decision
  and `zero_spend` policy. Paid, unknown-cost and local providers are blocked.
- `/api/local-model` reports the local interpreter. `?probe=true` also checks
  Magnitude. A missing model is reported as `model_unavailable`.
- `/api/lanes` returns queued/running counts per lane.
- `/api/workspace/default` returns `project_root`, `default_project` and
  `runtime`.

Legacy aliases remain for old clients: `/api/missions/status`,
`/api/missions/providers`, `/api/missions/local-model`, `/api/missions/lanes`,
`/api/missions/states` and `/api/missions/audit`.

## 3. Inspect and control Work Items and Agent Runs

A **Work Item** is one tracked item. Ordinary to-dos have `runnable: false` and
never run. A runnable Work Item can start one or more **Agent Runs** (stored in
the legacy `missions` table).

```powershell
# Lists
curl.exe "http://127.0.0.1:8000/api/work-items?limit=50"
curl.exe "http://127.0.0.1:8000/api/work-items?runnable=true&state=open"
curl.exe "http://127.0.0.1:8000/api/runs?limit=50"
curl.exe "http://127.0.0.1:8000/api/runs?state=blocked_provider_unavailable"

# One Work Item
curl.exe http://127.0.0.1:8000/api/work-items/<work-item-id>

# One Agent Run (includes work item, tasks, changes, sessions and audit)
curl.exe http://127.0.0.1:8000/api/runs/<run-id>

# Start, approve, reject, pause, resume or cancel
curl.exe -X POST http://127.0.0.1:8000/api/work-items/<work-item-id>/run
curl.exe -X POST http://127.0.0.1:8000/api/runs/<run-id>/approve
curl.exe -X POST http://127.0.0.1:8000/api/runs/<run-id>/reject
curl.exe -X POST http://127.0.0.1:8000/api/runs/<run-id>/pause
curl.exe -X POST http://127.0.0.1:8000/api/runs/<run-id>/resume
curl.exe -X POST http://127.0.0.1:8000/api/runs/<run-id>/cancel
```

You can create a Work Item through the HUD or `POST /api/work-items` with a
JSON body. Required: `title`. Optional: `description`, `conversation_id`,
`runnable` (default `false`), `due_at`, `timezone`, `priority`,
`acceptance_criteria`, `dependencies`, `risk`, `permissions`, `project_path`.
`PATCH /api/work-items/<id>` updates allowed fields and accepts
`expected_version` for optimistic concurrency.

High-risk Work Items start in `awaiting_user_approval`. Approve or reject them
in the Dashboard or with the endpoints above. Reject and cancel accept an
optional JSON body `{"reason":"..."}`; pause and resume take no body. With no
reason, a default reason is recorded.

Work Item states: `open`, `in_progress`, `blocked`, `done`, `cancelled`.
Agent Run states include `created`, `planning`, `awaiting_user_approval`,
`ready`, `scheduled`, `running`, `implementation_complete`, `review_pending`,
`integration_pending`, `acceptance_pending`, `accepted`, `paused`,
`revision_required`, `needs_clarification`, `blocked_provider_unavailable`,
`blocked_permission`, `blocked_resource`, `failed`, `rejected` and `cancelled`.

The Dashboard at `http://localhost:5173/dashboard` shows the same records, plus
approve/reject/pause/resume/cancel controls, notifications and speech controls.

## 4. Conversations, messages and notifications

```powershell
curl.exe "http://127.0.0.1:8000/api/conversations?limit=50"
curl.exe -X POST http://127.0.0.1:8000/api/conversations -H "Content-Type: application/json" -d "{}"
curl.exe "http://127.0.0.1:8000/api/conversations/<conversation-id>/messages?limit=200"
curl.exe "http://127.0.0.1:8000/api/conversations/<conversation-id>"
```

`POST /api/conversations/<id>/messages` takes `text` (required), optional
`message_id` and `source`. It returns HTTP 202 after queueing. The interactive
lane interprets and applies the message; task messages get an immediate
acknowledgement while the Agent Run continues in the background.

For a single shell command, use the CLI:

```powershell
uv run ultron mission say <conversation-id> "add a greeting file"
```

The CLI reads process environment variables; it does not load
`orchestrator.env` by itself.

Other conversation routes:

- `POST /api/conversations/<id>/speech` — submit an externally transcribed
  speech message (`transcript`, optional `message_id`, `source`).
- `POST /api/conversations/<id>/audio` — raw local audio bytes; set
  `X-Audio-Format` if it is not `wav`.
- `POST /api/conversations/<id>/speak` — local TTS for reply text.

Notifications are durable completion records. `GET /api/notifications` and
`GET /api/conversations/<id>/notifications` list them; `POST
/api/notifications/<id>/read` marks one read. Completion bodies include the
reviewer's `executive_summary` when one exists. The same notification message
also appears in the conversation message history.

## 5. Audit, queue and diagnostics

```powershell
curl.exe "http://127.0.0.1:8000/api/audit?limit=50"
curl.exe "http://127.0.0.1:8000/api/audit?conversation_id=<conversation-id>&limit=50"
curl.exe "http://127.0.0.1:8000/api/audit?run_id=<run-id>&limit=100"
curl.exe "http://127.0.0.1:8000/api/work-queue?limit=20"
curl.exe http://127.0.0.1:8000/api/states
```

The audit log records launches, message routing, interpretations, permission
checks, run transitions, model rotations, integration events and recovery.
`/api/work-queue` groups current user work by status. `/api/states` lists the
Agent Run state names.

## 6. Restart recovery and failures

On startup, `reconcile` runs before the scheduler starts:

- claimed queue jobs are requeued;
- pending text interpretations are requeued idempotently;
- active sessions from the stopped process are marked `lost`;
- Agent Runs that were mid-flight are paused for explicit resume when no active
  job remains;
- interrupted CIM changes are recovered;
- missing terminal notifications are created.

The result is in `/api/status` under `recovery` and in the audit event
`recovery_completed`. Resume a paused run with `POST /api/runs/<id>/resume` or
the Dashboard button. Resume continues from the recorded stage. For example, a
change waiting for review is not integrated again, and a submitted change
waiting for integration does not rerun the implementer.

Common failure states:

| State or message | Meaning | Action |
|---|---|---|
| `blocked_provider_unavailable` | No eligible free model is available, or all free models are at their usage limit | Check `/api/providers`, the OpenCode service and `opencode-service.log`. Wait for quota or restore a free model. Paid and local models are never used as fallback. |
| `model_unavailable` | `ULTRON_LOCAL_MODEL_ID` is not served by Magnitude or Magnitude is not ready | Check `/api/local-model?probe=true`, `magnitude.log` and the configured model id. |
| `blocked_permission` | The project path failed scope or Git repository checks, or the permission policy refused a step | Fix the project path in the Work Item, or inspect the run detail and audit. Approval uses `awaiting_user_approval`. |
| `revision_required` | Review failed or CIM reported a conflict; a bounded revision is queued | Inspect the run detail and audit; the revision cap is `ULTRON_MAX_CONFLICT_REVISIONS` (default 3). |
| `no checks are configured and unverified integration is disabled` | CIM requires at least one configured check | Set `ULTRON_PROJECT_CHECKS` or `orchestrator-checks.json`. Only set `ULTRON_ALLOW_UNVERIFIED_CHECKS=1` deliberately. |
| Model quota (HTTP 429) | A free model is cooling down | The session rotates to the next eligible free model. A failed model backs off for `retryAfterMs` (clamped to 24 hours), else 60 seconds. |
| Speaker but no sound | Piper voice model missing or browser voice blocked | Check `GET /v1/speech/tts/health`, download a Piper voice, or test in `/ultron` Settings. |

The older `/v1/ultron/workers`, `/v1/approvals`, `/v1/ultron/integrations` and
`/v1/ultron/reply` routes from the legacy assistant are **not mounted** by the
slim launcher app. The modules remain for the upstream framework path; the
launcher and HUD use the canonical `/api/...` and local speech routes above.

## 7. CLI reference

```bash
uv run ultron mission status
uv run ultron mission providers
uv run ultron mission list [--state running]
uv run ultron mission show <run-id>
uv run ultron mission create "<goal>" --project <git-repo> --plan "step" --criteria "check"
uv run ultron mission approve|reject|pause|resume|cancel <run-id>
uv run ultron mission audit [--mission <id>] [--limit 50]
uv run ultron mission conversations
uv run ultron mission new-conversation --title work --project <git-repo>
uv run ultron mission say <conversation-id> "add a greeting file"
```

`--no-run` with `mission create` creates the Agent Run paused.

## 8. Remote access and security

Remote access is not implemented. Do not expose port 8000 or 5173. The API has
no login, the implementer shell is not OS-sandboxed, and checks are not
filesystem-confined. See
[`docs/architecture/remote-access.md`](docs/architecture/remote-access.md),
[`OPENULTRON_SECURITY_AUDIT.md`](OPENULTRON_SECURITY_AUDIT.md) and
[`docs/cim/README.md`](docs/cim/README.md).
