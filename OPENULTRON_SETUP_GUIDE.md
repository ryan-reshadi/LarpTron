# OpenUltron setup guide — local first

This guide covers the current Windows path. `Start Ultron.cmd` starts Magnitude,
OpenCode, the slim OpenUltron API and the Vite HUD. For the system design, see
[`docs/architecture/openultron.md`](docs/architecture/openultron.md); for the
short overview, see [`README.md`](README.md).

The repository also carries the older OpenJarvis/Open Ultron framework and
assistant modules. Do not use the old `ultron serve -e ollama` path for this
launcher setup. Its routes are not mounted by the slim API.

## 1. Requirements

| Requirement | Details |
|---|---|
| OS | Windows for `Start Ultron.cmd` |
| Python | 3.11–3.13 |
| [uv](https://docs.astral.sh/uv/getting-started/installation/) | Python package manager |
| Node.js / npm | Node.js `>=22.22`, npm `>=11.19 <12` |
| Magnitude CLI | Runs the local Nemotron model on loopback; supports `magnitude serve` and `magnitude models load` |
| OpenCode 2.x | Desktop or CLI service for Agent Runs and hosted research |
| Git | For project worktrees and CIM integration |
| Microphone | Optional, for Voice Mode |

Magnitude and OpenCode are external installations. Before the first start:

1. Install Magnitude CLI and the default Nemotron model in Magnitude. The
   launcher starts Magnitude and loads the model when needed; it does not
   install either one.
2. Install OpenCode 2.x Desktop or its CLI. The launcher uses the OpenCode CLI
   on `PATH` or the copy bundled with OpenCode Desktop.
3. For the local interpretation benchmark, set Magnitude to context 8192 and
   enable the Auto DFlash drafter. The exact preflight requirements are listed
   in `configs/ultron/examples/local-interpretation.env.example`.

Everything below runs as your normal user. No administrator rights and no
Windows service are needed.

## 2. Install

```powershell
git clone https://github.com/ryan-reshadi/LarpTron.git
cd LarpTron
uv sync --extra desktop --extra voice-piper
cd frontend; npm install; cd ..
New-Item -ItemType Directory -Force "$HOME\.openjarvis\models\piper"
.venv\Scripts\python.exe -m piper.download_voices en_GB-northern_english_male-medium --download-dir "$HOME\.openjarvis\models\piper"
```

`desktop` installs the API and local Whisper dependencies. `voice-piper`
installs the default local voice, and the command above downloads the default
Piper voice model. Kokoro is optional; see
[`docs/architecture/local-voice.md`](docs/architecture/local-voice.md). Rust is
not needed for the launcher, slim API or HUD.

## 3. Configure

The launcher loads `~/.openjarvis/orchestrator.env` as defaults, expands
`%VAR%` placeholders and keeps existing environment variables. Create that file
or copy `configs/ultron/examples/orchestrator.env.example`. The full example
already includes the project and check settings.

Common settings:

| Variable | Default and effect |
|---|---|
| `ULTRON_HOME` | `~/.openjarvis`. Holds configuration, SQLite stores, models, logs and worktrees. |
| `ULTRON_PROJECT_ROOT` | The launcher defaults to the repository's parent folder. Projects must be Git repositories under this root. |
| `ULTRON_DEFAULT_PROJECT` | Unset. Default Git repository for runnable Work Items that omit a path. |
| `ULTRON_PROJECT_CHECKS` | Unset. Semicolon-separated check commands; fallback is `~/.openjarvis/orchestrator-checks.json`. |
| `ULTRON_TOOLS_ALLOWED` / `ULTRON_TOOLS_DENIED` | Unset. The default privacy level is `strict`, so web lookup needs `ULTRON_TOOLS_ALLOWED=web`. |
| `ULTRON_LOCAL_PROVIDER` | `magnitude`. Set `none` to skip Magnitude and disable local interpretation. |
| `ULTRON_LOCAL_MODEL_ID` | `hf:nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-4GB/Nemotron-3.5-Bolt-E4B-Q4_K_M.gguf`. |
| `ULTRON_LOCAL_REASONING_EFFORT` | `none`. Supports `none`, `low`, `medium` or `high`. |
| `ULTRON_LOCAL_COMPACT_CONTEXT` | Config default `0`; the launcher defaults it to `1` when unset. Set `0` for full context. |
| `ULTRON_TTS_MODEL_DIR` | `~/.openjarvis/models/piper`. Folder for Piper voice files. |
| `ULTRON_NO_BROWSER` | Unset. Set `1` to skip opening the HUD after start. |

On a fresh home, the launcher seeds `~/.openjarvis/orchestrator-models.json`
with ten free OpenCode models from the example registry. The registry must
contain at least one non-local model with `cost_class: "free"`. Paid,
unknown-cost and local models are refused for Agent Runs. There is no paid
override.

To change a setting, edit `orchestrator.env` and start the launcher again. It
restarts an idle API with different configuration and leaves a busy API alone.

## 4. Start

Double-click `Start Ultron.cmd`, or run:

```powershell
.venv\Scripts\python.exe -m ultron.launcher --open
```

The launcher:

1. loads `orchestrator.env`, the free-model registry and the project settings;
2. starts or verifies Magnitude and waits until the configured local model is
   `Ready`;
3. starts or reuses the shared OpenCode service, or falls back to a private
   `opencode serve` per workspace;
4. starts or reuses the Ultron API on `127.0.0.1:8000`;
5. starts or reuses the HUD on `http://localhost:5173/`;
6. opens `http://localhost:5173/ultron` unless `ULTRON_NO_BROWSER=1`.

Use these pages:

- `/` — Chat
- `/ultron` — Voice Mode
- `/dashboard` — Work Items, Agent Runs, approvals, notifications and speech controls
- `/settings` — status, providers, local model and speech health
- `/logs` — audit log

The old `/agents`, `/data-sources` and `/get-started` pages redirect to
`/dashboard`. The old embedded API `/ui` page is gone: `/ui` on the API returns
404, and the HUD has no `/ui` route.

Logs are written to `~/.openjarvis/start.log`, `magnitude.log`, `server.log`,
`hud.log` and `opencode-service.log`. `start.log` shows startup progress and
the cause of a failed start.

## 5. Stop and restart

No Windows service, scheduled task or autostart entry is installed, and there is
no stop command. Stop the API, HUD, Magnitude and OpenCode processes from Task
Manager when you want them stopped. On the next start, the launcher reuses any
service that is already serving.

To change the API environment, rerun `Start Ultron.cmd` after editing
`orchestrator.env`. An idle API is restarted when its effective configuration
differs; an API with a running job is left alone.

## 6. Verify the current setup

```powershell
curl.exe http://127.0.0.1:8000/health
curl.exe "http://127.0.0.1:8000/api/local-model?probe=true"
curl.exe http://127.0.0.1:8000/api/status
curl.exe http://127.0.0.1:8000/v1/speech/tts/health
```

- `/health` returns `{"ok":true,"service":"openultron"}`.
- `/api/local-model?probe=true` reports the configured local provider, model,
  prompt path and limits, and checks Magnitude when `probe` is set. The model
  must be enabled, reachable and `Ready`.
- `/api/status` reports the API runtime (`opencode` when started by the
  launcher), lanes, queue counts, model registry, zero-cost policy, permissions,
  local interpretation and restart recovery.
- `/v1/speech/tts/health` reports the local Piper/Kokoro backend and
  `cloud: false`. `/v1/speech/health` reports the local Whisper backend.

For a first voice check:

1. Open `http://localhost:5173/ultron`.
2. Keep the default ears as **Whisper · local** and the voice engine as
   **Piper**.
3. Open Settings and click **Test voice**.
4. Speak a short question and check that the transcript and reply appear in
   the conversation.

The default local voice uses the Piper model in
`~/.openjarvis/models/piper`. To add another voice:

```powershell
.\.venv\Scripts\python.exe -m piper.download_voices en_GB-alan-medium --download-dir "$HOME\.openjarvis\models\piper"
```

Then choose it in the HUD's voice settings.

The API's speech endpoints accept only local Whisper, Piper and Kokoro.
Optional browser speech recognition (Edge/Chrome) and the browser/OS system
voice are HUD-only choices and may use browser or operating-system services.
The optional wake-word check is off by default. Barge-in, when enabled, pauses
speech in place; resume from the HUD or Dashboard button, or say “keep going
with your explanation” in Voice Mode.

## 7. Enable web lookups and project runs

Web lookup is off under the default `strict` privacy level. To enable it, add
this line to `orchestrator.env` and restart the launcher:

```powershell
ULTRON_TOOLS_ALLOWED=web
```

Public questions can then use public sources and web search with citations.
The optional research path also uses eligible free OpenCode models, which
enforce their own free usage limits.

For coding missions, `ULTRON_PROJECT_ROOT` must contain the Git repositories
you allow. Each runnable Work Item needs a Git repository, either from the
conversation, `ULTRON_DEFAULT_PROJECT`, or the default Git project under the
root. Configure checks with `ULTRON_PROJECT_CHECKS` or
`~/.openjarvis/orchestrator-checks.json`. CIM refuses integration when no checks
are configured unless `ULTRON_ALLOW_UNVERIFIED_CHECKS=1` is set; keep the
default `0`.

You can start work from Chat, the Dashboard, or the CLI:

```powershell
uv run ultron mission status
uv run ultron mission providers
uv run ultron mission create "Add a greeting file" --project <git-repo> --plan "Add greet.txt" --criteria "greet.txt exists"
uv run ultron mission show <mission-id>
```

The CLI reads the current process environment; it does not load
`orchestrator.env` by itself. Set the same variables in the shell, or use the
HUD/API. High-risk Work Items wait for approval in the Dashboard or with
`ultron mission approve <id>`.

## 8. Troubleshooting

| Symptom | What to check |
|---|---|
| `Ultron API did not become ready` | Read `~/.openjarvis/server.log`. Check whether another process holds port 8000. |
| `Magnitude is not ready` | Read `magnitude.log`. Check the Magnitude CLI path, that the model is installed, and that `ULTRON_LOCAL_MODEL_ID` matches its model id. |
| `no verified free hosted models` | Check `~/.openjarvis/orchestrator-models.json`, or copy `configs/ultron/examples/orchestrator-models.example.json`. |
| Run state `blocked_provider_unavailable` | OpenCode has no usable free model, or all free models are at their quota. Check `/api/providers` and the OpenCode service. |
| `no checks are configured` | Set `ULTRON_PROJECT_CHECKS` or `orchestrator-checks.json`; do not enable unverified integration by accident. |
| Web lookup says it is disabled | Add `ULTRON_TOOLS_ALLOWED=web` to `orchestrator.env` and restart. |
| Voice reports no Piper voice model | Download a Piper voice to `~/.openjarvis/models/piper`; check `/v1/speech/tts/health`. |
| HUD does not load | Check that port 5173 is free and read `hud.log`; open `http://localhost:5173/ultron`. |
| Browser speech recognition fails | Switch ears back to **Whisper · local**; the browser recognizer may need network access. |

## 9. Limits and further reading

- OpenCode runs the implementer's tool calls with your account. The shell is not
  OS-sandboxed. Use OpenCode's permission settings and a dedicated account for
  untrusted projects.
- Checks get a small environment, a staged working directory and a timeout, but
  no filesystem sandbox. CIM fingerprints selected canonical Git state around
  checks; detection is not prevention.
- The API has no login and binds loopback. Do not expose port 8000 or 5173 to a
  network. See [`docs/architecture/remote-access.md`](docs/architecture/remote-access.md).
- Current measured results, including benchmark and quota blockers, are in
  [`PROJECT_STATE.md`](PROJECT_STATE.md) and
  [`docs/architecture/local-interpretation.md`](docs/architecture/local-interpretation.md).
- Operations and troubleshooting: [`OPENULTRON_OPERATIONS.md`](OPENULTRON_OPERATIONS.md).
- Voice details: [`OPENULTRON_VOICE_ENGINE.md`](OPENULTRON_VOICE_ENGINE.md).
- Security limits: [`OPENULTRON_SECURITY_AUDIT.md`](OPENULTRON_SECURITY_AUDIT.md)
  and [`SECURITY-ASSESSMENT.md`](SECURITY-ASSESSMENT.md).
