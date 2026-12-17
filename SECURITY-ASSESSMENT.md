# OpenUltron security and data-protection assessment

This is the current short assessment of the local OpenUltron path started by
`Start Ultron.cmd`. It replaces the earlier pre-publish assessment of the
legacy assistant. It is a code-based review, not a new penetration test or
dependency audit. The detailed control-by-control record is in
[`OPENULTRON_SECURITY_AUDIT.md`](OPENULTRON_SECURITY_AUDIT.md); remote-access
status is in [`docs/architecture/remote-access.md`](docs/architecture/remote-access.md).

## Verdict

The default path is local-first for interpretation, storage and voice, with a
clear set of explicit boundaries. It is not a general-purpose sandbox and must
stay on loopback:

- Local Magnitude/Nemotron interprets text; local faster-whisper and
  Piper/Kokoro handle speech by default.
- Agent Runs and optional hosted research use only free hosted OpenCode models.
  There is no paid override and no fallback to a paid or local reasoning model.
- The API and HUD have no login. The implementer runs tools with the user's
  account, and checks are not filesystem-confined.

## Data flows

| Destination | Data | Control |
|---|---|---|
| Local Magnitude (`127.0.0.1:10100`) | Text, bounded context, prompt template | Loopback only; non-loopback Magnitude URL refused |
| Local API (`127.0.0.1:8000`) | Chat, Work Items, runs, audio and speech text | Loopback default; no authentication |
| Local HUD (`localhost:5173`) | UI and local API proxy | Loopback dev server; no login |
| Local speech | Audio → text (Whisper); text → WAV (Piper/Kokoro) | Slim API accepts local backends only; `cloud: false` |
| Public sources and web search | Question text, queries, URLs | Off under default `strict` privacy until `ULTRON_TOOLS_ALLOWED=web` |
| Free OpenCode models | Prompts, code/diffs, check output, source passages | Free-only `cost_class: "free"` non-local registry entries; quota rotation; blocked when unavailable |
| Browser recognizer / OS voice (opt-in) | Microphone audio or reply text | HUD-side choices; may use browser or OS network services |

## Controls in place

- **Zero-cost policy:** local, paid and unknown-cost models are blocked from
  Agent Runs. The launcher verifies the model registry has at least one free
  hosted model. No paid-authorization env vars, routes or override exist in the
  slim orchestrator.
- **Tool policy:** default privacy level is `strict`; web is off until allowed
  with `ULTRON_TOOLS_ALLOWED=web`. `ULTRON_TOOLS_DENIED` removes groups.
- **Structured proposals:** the local interpreter returns strict JSON that is
  schema-checked and deterministically validated before any store change. Model
  output never edits project files directly.
- **Project scope:** project paths must resolve inside `ULTRON_PROJECT_ROOT`;
  protected directories are refused. A patch can name only project-relative
  paths; `.git`, absolute paths, traversal and secret files are refused.
- **Integration path:** the implementer works in a separate worktree; CIM
  applies patches in a fresh staging worktree, runs configured checks, and
  fast-forwards the canonical branch only from a clean staged tree. At least
  one check is required unless `ULTRON_ALLOW_UNVERIFIED_CHECKS=1` is set.
- **Check environment:** checks get a minimal environment, a staging working
  directory and a timeout. Credential-like passthrough names are refused.
- **Review and completion:** a separate reviewer session reviews the integrated
  diff, and completion notifications carry the reviewer's executive summary.
- **Local speech:** the slim API's speech routes expose only faster-whisper,
  Piper and Kokoro. Older cloud speech opt-in modules are not mounted by the
  launcher.

## Gaps and limits

| Area | Limit | Mitigation |
|---|---|---|
| API/HUD access | No authentication, TLS, CSRF/DNS middleware or security headers in the slim app | Keep both services on loopback; do not port-forward; use SSH/VPN if remote access is required |
| Implementer execution | OpenCode runs tool calls with the user's account; the shell can reach outside the worktree | Configure OpenCode permissions; use a dedicated account for untrusted projects |
| Project checks | No filesystem confinement. Checks can reach outside staging, and a change to canonical Git state is detected after the fact rather than prevented | Run only trusted check commands. CIM fingerprints selected Git state (not `.git/index` or loose objects) |
| Browser speech | Optional browser recognizer and OS system voice may use network services | Use local Whisper and Piper/Kokoro for local speech |
| Hosted inference | Free-model quotas can block work; hosted runs send prompts, diffs, check output and research passages to the selected provider | Treat hosted providers as external recipients; wait for quota or use the local interpretation/public-source path |
| Legacy modules | Older full-framework routes and assistant modules remain in the repository | The launcher mounts the slim `orchestrator_app`; do not run the old `ultron serve` path as this setup |

## AI and application security posture

- **Prompt injection:** public pages and web content are untrusted input.
  Hosted agents can still be influenced by content they read; keep tool
  permissions narrow and review changes in the worktree/CIM flow.
- **Excessive agency:** implementer actions are separated from integration and
  review; high-risk Work Items wait for approval; zero-cost and tool policies
  fail closed.
- **Sensitive data:** local interpretation and local speech keep that data on
  the machine. Hosted Agent Runs and hosted research send only what the run or
  research prompt needs. Avoid placing credentials in project files.
- **Auditability:** state changes, permission checks, model rotation/messages,
  integration events and recovery are written to the local audit store and
  visible at `/logs` and `/api/audit`.
- **Supply chain:** this assessment did not rerun dependency or container
  scans. Review the lockfiles and installed extras as part of release work.

## Secret hygiene

- Keep `.openjarvis/` home data, environment files, keys, databases and logs
  out of version control.
- Use `orchestrator.env` for non-secret configuration. Put secrets required by
  external services in the process environment or the service's own credential
  store.
- Check pass-through names in `ULTRON_CHECK_ENV_PASSTHROUGH`; names that look
  like credentials (`KEY`, `TOKEN`, `SECRET`, `PASSWORD`, `CREDENTIAL`) are
  never passed to checks.
- Rollback and incident response: stop the API/HUD processes, inspect
  `server.log`, `start.log` and the audit route, and remove or restrict any
  project path that should not be reachable.

## Related documents

- [`README.md`](README.md) — current setup and configuration
- [`OPENULTRON_SECURITY_AUDIT.md`](OPENULTRON_SECURITY_AUDIT.md) — detailed current security model
- [`OPENULTRON_VOICE_ENGINE.md`](OPENULTRON_VOICE_ENGINE.md) — local voice and privacy boundary
- [`docs/architecture/remote-access.md`](docs/architecture/remote-access.md) — loopback status and future remote-access requirements
- [`docs/cim/README.md`](docs/cim/README.md) — CIM guarantees and check limits
