# OpenUltron security model

Scope: the current local OpenUltron path started by `Start Ultron.cmd`. This
replaces the 2026-12-13 audit of the legacy `/v1/ultron` assistant, which used
Ollama/OmniRoute and the old full assistant routes. For the current setup, see
[`README.md`](README.md) and
[`OPENULTRON_SETUP_GUIDE.md`](OPENULTRON_SETUP_GUIDE.md). This is a code-based
review of current controls and limits; it is not a new penetration test.

## 1. What runs

```text
Vite HUD (localhost:5173)
        │ local proxy
        ▼
Slim OpenUltron API (127.0.0.1:8000)
  ├─ orchestrator control plane: Work Items, Agent Runs, conversations,
  │  notifications, providers, local model status, audit
  ├─ local speech: faster-whisper in, Piper/Kokoro out
  ├─ Magnitude (127.0.0.1:10100) → local Nemotron text interpretation
  └─ OpenCode service / private `opencode serve` per workspace
        └─ eligible free hosted models (Agent Runs, optional research)
```

The HUD routes are `/`, `/ultron`, `/dashboard`, `/settings` and `/logs`.
`/agents`, `/data-sources` and `/get-started` redirect to `/dashboard`. The old
embedded API `/ui` page is gone: `/ui` on the API returns 404, and the HUD has
no `/ui` route.

## 2. Network paths and data

| Destination | Data | When | Default |
|---|---|---|---|
| `127.0.0.1:10100` Magnitude | Text, bounded context and prompt template for interpretation | Normal text/speech interpretation | Local only; non-loopback URLs are refused |
| `127.0.0.1:8000` API | Chat, Work Items, runs, speech text/audio | HUD and CLI | Loopback only; no login |
| `localhost:5173` Vite HUD | UI assets and local API proxy | HUD sessions | Loopback only; dev server |
| Local Piper/Kokoro | Reply text and local WAV synthesis | Voice Mode (`/v1/ultron/speak`) | Local only; no cloud speech backend in the slim API |
| Local faster-whisper | Microphone audio → transcript | Voice Mode default | Local; first use downloads the model once |
| Public data sources and search | Question text, queries, source URLs | Public questions when the `web` tool group is allowed | Off under default `strict` privacy until `ULTRON_TOOLS_ALLOWED=web` |
| OpenCode free hosted models | Prompts, code context, workspace diffs, check output and source passages | Agent Runs and optional hosted research | Only non-local `cost_class: "free"` models; quota limited |
| Browser speech recognizer (opt-in) | Microphone audio | HUD ears set to browser recognizer | Off by default; browser may send audio to its vendor |
| Browser/OS system voice (opt-in) | Reply text | HUD voice set to browser/OS voice | Off by default; some OS voices may use a network service |

The slim API's speech endpoints accept only local STT/TTS backends. The
presence of legacy keys or old speech settings does not enable cloud speech in
the slim app.

## 3. Access control and network exposure

- The API defaults to `127.0.0.1:8000`; the HUD Vite server binds `127.0.0.1`.
- The API has **no authentication**. Every caller that can reach port 8000 has
  full control of the local orchestrator, including starting runs that execute
  an OpenCode shell with the user's account.
- Middleware in the slim app is limited to timezone handling and CORS for local
  HUD/API origins. CORS is not authentication. The slim app does not add CSRF,
  DNS-rebinding, rate-limit or security-header middleware.
- Do not expose port 8000 or 5173 to a LAN or public network. Phone access is
  not implemented. See
  [`docs/architecture/remote-access.md`](docs/architecture/remote-access.md).

## 4. Zero-cost enforcement

- The provider registry is `~/.openjarvis/orchestrator-models.json`.
- `ZeroSpendPolicy` allows only non-local entries with `cost_class: "free"`.
  Paid entries are blocked as `blocked_paid_inference`; unknown cost is blocked
  as `blocked_cost_unknown`; local provider names are blocked from Agent Runs.
- The launcher verifies the registry has at least one free hosted model before
  starting. On a fresh home it seeds the ten entry example registry.
- No paid-authorization path exists in the slim orchestrator: there are no
  paid-inference override variables or authorization routes.
- When no eligible free model is available, the run enters
  `blocked_provider_unavailable` and does not fall back to a paid or local
  reasoning model. Free-model quota limits rotate to the next eligible free
  model with backoff.

## 5. Tools, prompts and model output

- The local interpreter returns strict JSON only. It is validated against the
  proposal schema and deterministic checks before the store changes; all
  operations in one response are applied in one transaction or none are.
- The model does not write project files. Changes enter a repository only as a
  project-relative patch through CIM.
- The chat/voice tool policy defaults to privacy level `strict`. Web lookup is
  off until the operator allows the group with `ULTRON_TOOLS_ALLOWED=web`.
- Public answers keep source references; optional hosted research verifies
  cited passages. Public web content is untrusted input.
- Agents and checks receive prompts and content from the workspace and project;
  do not place secrets in files an implementer or check can read.

## 6. Project and execution boundaries

These controls limit the configured integration path, but they are not an OS
sandbox:

- Project paths must resolve inside `ULTRON_PROJECT_ROOT`. Protected paths
  (`~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.openjarvis/cloud-keys.env`,
  `~/.openjarvis/.env`, `~/.omniroute`) are refused.
- Each Agent Run gets a separate Git worktree under
  `~/.openjarvis/workspaces/`. CIM stages patches in a fresh staging worktree,
  runs configured checks, and fast-forwards the canonical branch only from a
  clean staged tree.
- CIM requires at least one configured check by default. Setting
  `ULTRON_ALLOW_UNVERIFIED_CHECKS=1` deliberately allows integration with no
  checks; leave it at `0`.
- Patches may name only project-relative paths. `..`, absolute paths, drive
  letters, `.git` and secret files are rejected by the patch contract.
- **Implementer gap:** OpenCode executes the model's tool calls with the user's
  account. It can run a shell command outside its worktree. The worktree and
  patch contract are an integration boundary, not confinement. Configure
  OpenCode permissions and use a dedicated account for untrusted projects.
- **Check gap:** checks get a minimal environment (credential-like passthrough
  names are refused), a staging working directory and a timeout, but the
  filesystem is not confined. An absolute path, a deep relative path or a link
  can read or write outside staging.
- **Detection, not prevention:** CIM fingerprints selected canonical Git state
  (HEAD, status, refs, worktree list, config and hooks) before and after each
  check and fails a change when it detects an alteration. `.git/index` and
  loose objects are not covered; a write outside the canonical project is
  invisible; a background process left by a check can write after it finishes.
  See [`docs/cim/README.md`](docs/cim/README.md) for the full contract.

## 7. Data at rest and logs

- `orchestrator.db` holds Work Items, Agent Runs, conversations, messages,
  audit, queue, notifications, provider state and operations.
- `cim.db` holds CIM change records. Both live under `~/.openjarvis` unless
  `ULTRON_HOME` changes it.
- Logs are local files: `start.log`, `magnitude.log`, `server.log`, `hud.log`
  and `opencode-service.log`.
- Back up `orchestrator.db` and `cim.db` together. Do not commit the home
  directory, environment files, keys or logs.

## 8. Known gaps

1. The API and HUD have no authentication or TLS and must stay on loopback.
2. The implementer shell is not OS-sandboxed.
3. Checks are not filesystem-confined; canonical project changes are detected,
   not prevented.
4. The optional browser recognizer and OS system voice can rely on browser or
   OS network services; local Whisper and Piper avoid that when selected.
5. Free hosted model usage limits can block Agent Runs and optional research.
6. Hosted Agent Runs and hosted research send prompts, workspace content,
   check output and source passages to the selected free provider.
