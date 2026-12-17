<div align="center">

<img src="assets/ultron-banner.png" alt="Ultron banner: a red neural sphere beside the word ULTRON and the line 'Your own voice AI, running on your PC.'" width="820">

# LarpTron

### A local-first Ultron assistant and coding-mission orchestrator, built on OpenJarvis.

**LarpTron is a spinoff of [Open Ultron](https://github.com/codeWithNitish01/OpenUltron), not the original project.** Open Ultron is by Nitish ([codeWithNitish01](https://github.com/codeWithNitish01)). This repository keeps that assistant and changes it to run local-first.

[![Stars](https://img.shields.io/github/stars/ryan-reshadi/LarpTron?style=social)](https://github.com/ryan-reshadi/LarpTron/stargazers)
[![License](https://img.shields.io/badge/license-Apache%202.0-green)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11%E2%80%933.13-blue)](pyproject.toml)
[![Built on OpenJarvis](https://img.shields.io/badge/built%20on-OpenJarvis%20(Stanford)-8c1515)](https://github.com/open-jarvis/OpenJarvis)

[Quick start](#quick-start) · [Configuration](#configuration) · [Security and limits](#security-and-limits) · [Credits](#credits) · [Support Open Ultron](#support-open-ultron)

</div>

## Current design

LarpTron runs the OpenUltron path: one canonical **Work Item / Agent Run** model, shared `/` Chat and `/ultron` Voice Mode, a local Nemotron interpreter, and a strict zero-cost policy. The existing checkpoint is [`PROJECT_STATE.md`](PROJECT_STATE.md). The repository also carries the broader OpenJarvis framework; this README describes the slim launcher, API and HUD that `Start Ultron.cmd` starts.

- **Local interpretation.** Magnitude serves the configured local model on loopback at `http://127.0.0.1:10100/inference/v1`. The default model is `hf:nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-4GB/Nemotron-3.5-Bolt-E4B-Q4_K_M.gguf`. The interpreter renders one strict-JSON prompt template with bounded context, reasoning effort defaults to `none`, and the launcher defaults compact context to on. Model output is validated before any store change.
- **Chat and Voice Mode.** `/` and `/ultron` use the same conversation. An optional wake-word check is off by default; a follow-up window can skip it when enabled. Task messages are acknowledged immediately and leave the conversation open for new prompts. Completion notices are stored in the conversation and Dashboard.
- **Work Items and Agent Runs.** Ordinary to-dos stay tracked without running anything. Only runnable Work Items start Agent Runs; one item can have multiple runs. Canonical APIs live under `/api/work-items`, `/api/runs`, `/api/conversations`, `/api/notifications`, `/api/status`, `/api/providers`, `/api/local-model` and `/api/audit`; legacy `/api/missions` routes are aliases.
- **Free hosted runs only.** Agent Runs use an OpenCode 2.x service and models from `~/.openjarvis/orchestrator-models.json`. On a fresh home the launcher seeds ten free OpenCode models from `configs/ultron/examples/orchestrator-models.example.json`. Only entries with `cost_class: "free"` from non-local providers are eligible; paid, unknown-cost and local providers are refused for runs. When no eligible free model is available, the run is blocked as `blocked_provider_unavailable`.
- **Separate roles and integration.** Supervisor, implementer and reviewer are separate model sessions. The implementer works in a separate Git worktree. The Change Integration Manager (CIM) stages each change, runs the configured checks, and fast-forwards the canonical project only from a clean staged tree. The reviewer reviews the integrated diff and must return a non-empty `executive_summary`; it is stored in the completion packet and notification.
- **Public questions.** Identity and arithmetic have deterministic paths. Task-list questions read stored Work Items without a model call. Standalone public questions can use public sources and web search with citations: Wikidata facts, World Bank indicators, Open-Meteo historical daily highs, Jolpica race results, Wikipedia and linked pages. The optional research path uses eligible free OpenCode models and verifies cited passages; web lookup needs the `web` tool group (off by default under strict privacy; see [Configuration](#configuration)).
- **Local voice.** Voice Mode uses local faster-whisper for speech-to-text and Piper for text-to-speech by default; Kokoro works when its packages and model are installed. Barge-in pauses speech in place; resume from the HUD or Dashboard button, or say “keep going with your explanation” in Voice Mode.
- **HUD routes.** `/` is Chat, `/ultron` is Voice Mode, `/dashboard` shows Work Items, Agent Runs, approvals, notifications and speech controls, `/settings` shows status, providers, local model and speech health, and `/logs` shows the audit log. Legacy `/agents`, `/data-sources` and `/get-started` routes redirect to `/dashboard`. The old embedded API page is gone: `/ui` on the API returns 404, and the HUD has no `/ui` route.

## Quick start

`Start Ultron.cmd` is the Windows one-command entry point. The API and HUD are local Python and Node services.

### Requirements

| Requirement | Details |
|---|---|
| OS | Windows for `Start Ultron.cmd` |
| Python | 3.11–3.13 |
| [uv](https://docs.astral.sh/uv/getting-started/installation/) | Python package manager |
| Node.js / npm | Node.js `>=22.22`, npm `>=11.19 <12` |
| Magnitude CLI | Serves the local Nemotron model on loopback and supports `magnitude serve` and `magnitude models load` |
| OpenCode 2.x | Desktop or CLI service for Agent Runs and hosted research |
| Git | For project worktrees and CIM integration |
| Microphone | Optional, for Voice Mode |

Before the first start, install Magnitude CLI and the default Nemotron model in Magnitude, and install OpenCode 2.x Desktop or its CLI. The launcher installs neither tool nor the model. It looks for `magnitude` on `PATH` or under `%LOCALAPPDATA%\Programs\Magnitude CLI` or `%LOCALAPPDATA%\Programs\Magnitude`. For the shared OpenCode service it uses a CLI on `PATH` or the copy bundled with OpenCode Desktop (`%APPDATA%\ai.opencode.desktop\cli` or `%LOCALAPPDATA%\Programs\ai.opencode.desktop\resources`); the orchestrator runtime also accepts an explicit `ULTRON_OPENCODE_COMMAND`. The local interpretation benchmark preflight requirements are listed in `configs/ultron/examples/local-interpretation.env.example`.

### Install

```powershell
git clone https://github.com/ryan-reshadi/LarpTron.git
cd LarpTron
uv sync --extra desktop --extra voice-piper
cd frontend; npm install; cd ..
New-Item -ItemType Directory -Force "$HOME\.openjarvis\models\piper"
.venv\Scripts\python.exe -m piper.download_voices en_GB-northern_english_male-medium --download-dir "$HOME\.openjarvis\models\piper"
```

`desktop` installs the API and local Whisper dependencies; `voice-piper` installs the default local voice. Kokoro is optional. Rust is not needed for this launcher and HUD path.

### Start

Double-click `Start Ultron.cmd`, or run:

```powershell
.venv\Scripts\python.exe -m ultron.launcher --open
```

The launcher:

1. loads `~/.openjarvis/orchestrator.env` as defaults, expanding `%VAR%` placeholders; existing environment variables win;
2. seeds `~/.openjarvis/orchestrator-models.json` from the example when missing and requires at least one non-local free hosted model;
3. starts or verifies Magnitude, loads the configured model and waits until Magnitude reports it `Ready` (skipped when `ULTRON_LOCAL_PROVIDER=none`, or when the configured model is already loaded and `Ready`);
4. starts or reuses the shared OpenCode service through its CLI; when no shared service is available, the orchestrator starts a private `opencode serve` per workspace;
5. starts or reuses the Ultron API on `127.0.0.1:8000` (an idle API with different configuration is restarted; a busy one is left alone);
6. starts or reuses the HUD at `http://localhost:5173/` and opens `http://localhost:5173/ultron` unless `ULTRON_NO_BROWSER=1`.

A running Magnitude model, OpenCode service and HUD are reused when they are already serving; the API is reused only when its runtime and configuration match. Logs are written to `~/.openjarvis/start.log`, `magnitude.log`, `server.log`, `hud.log` and `opencode-service.log` (under `ULTRON_HOME` if set).

## Configuration

Settings live in `~/.openjarvis/orchestrator.env`. The full example is [`configs/ultron/examples/orchestrator.env.example`](configs/ultron/examples/orchestrator.env.example); the local model example is [`configs/ultron/examples/local-interpretation.env.example`](configs/ultron/examples/local-interpretation.env.example).

| Variable | Default and effect |
|---|---|
| `ULTRON_HOME` | `~/.openjarvis`. Holds configuration, SQLite stores, models, logs and worktrees. |
| `ULTRON_LOCAL_PROVIDER` | `magnitude`. Set `none` to skip Magnitude and disable local interpretation. |
| `ULTRON_MAGNITUDE_BASE_URL` | `http://127.0.0.1:10100/inference/v1`. Must be a loopback address. |
| `ULTRON_LOCAL_MODEL_ID` | The Nemotron 3.5 Bolt E4B Q4_K_M id above. Must match an id returned by Magnitude. |
| `ULTRON_LOCAL_REASONING_EFFORT` | `none`. Supports `none`, `low`, `medium` or `high`. |
| `ULTRON_LOCAL_COMPACT_CONTEXT` | Config default `0`; `Start Ultron.cmd` defaults it to `1` when unset (a value in `orchestrator.env` wins). Set `0` for full context. |
| `ULTRON_PROJECT_ROOT` | Launcher: parent folder of the repository; config: current folder. Projects must be Git repositories under this root. |
| `ULTRON_DEFAULT_PROJECT` | Unset. Default Git repository for runnable Work Items that omit a path. |
| `ULTRON_PROJECT_CHECKS` | Unset. Semicolon-separated check commands; fallback is `~/.openjarvis/orchestrator-checks.json`. |
| `ULTRON_TOOLS_ALLOWED` / `ULTRON_TOOLS_DENIED` | Unset. Add or remove tool groups. The default privacy level is `strict`, so web lookup needs `ULTRON_TOOLS_ALLOWED=web`. |
| `ULTRON_TTS_MODEL_DIR` | `~/.openjarvis/models/piper`. Location of Piper `.onnx` voice files. |
| `ULTRON_OPENCODE_URL` / `ULTRON_OPENCODE_COMMAND` | Empty / `opencode`. Orchestrator runtime setting for a pinned OpenCode URL or CLI path/name; shared-service discovery in the launcher is separate. |
| `ULTRON_NO_BROWSER` | Unset. Set `1` to skip opening the HUD in a browser. |

The project state and exact benchmark results, including the current free-model quota blocker, are recorded in [`PROJECT_STATE.md`](PROJECT_STATE.md) and [`docs/architecture/local-interpretation.md`](docs/architecture/local-interpretation.md).

## CLI

The CLI reads the same environment and SQLite store as the API. From a shell with the same variables loaded:

```bash
uv run ultron mission status
uv run ultron mission providers
uv run ultron mission create "Add a greeting file" --project <git-repo> \
  --plan "Add greet.txt" --criteria "greet.txt exists"
uv run ultron mission show <mission-id>
```

`ultron mission approve|reject|pause|resume|cancel <mission-id>` controls a run. Use `--no-run` with `mission create` to create it paused.

## Security and limits

- **Loopback only, no login.** The API defaults to `127.0.0.1:8000` and has no authentication. Every caller that can reach the port has full control of the local orchestrator. Do not expose it to a network.
- **Project scope and CIM integration.** Project paths must resolve inside `ULTRON_PROJECT_ROOT`; protected directories are refused. Proposed changes are integrated through CIM: it applies a patch to a fresh staging worktree, runs the configured checks, requires at least one configured check unless `ULTRON_ALLOW_UNVERIFIED_CHECKS=1`, and fast-forwards the canonical branch only from a clean staged tree. See [`docs/cim/README.md`](docs/cim/README.md).
- **Not an OS sandbox.** OpenCode runs the implementer's tool calls with your account, so the shell is not confined to its worktree. Configure OpenCode's permissions and use a dedicated account for untrusted projects. Checks get a small environment, a fixed working directory and a timeout, but the filesystem is not confined; a check can reach outside staging. CIM fingerprints selected canonical Git state (HEAD, status, refs, worktree list, config and hooks) before and after each check and refuses a change when it detects an alteration; `.git/index` and loose objects are not covered, and detection is not prevention.
- **Network use.** Magnitude stays on loopback. The API's speech endpoints accept only local STT/TTS backends; the HUD can opt into a browser speech recognizer and browser/OS system voice, which may use browser or operating-system services. Public questions contact their public sources. Hosted Agent Runs and hosted research send prompts, source passages, diffs or test output to the selected free OpenCode provider.
- **Free quota can block work.** OpenCode free models enforce usage limits. If all registered models are limited, Agent Runs enter `blocked_provider_unavailable` and optional hosted research cannot run, so public answers rely on the direct public-source path. Paid, unknown-cost and local models are never used as a fallback.

## Credits

This repository starts from **[Open Ultron](https://github.com/codeWithNitish01/OpenUltron)** by Nitish ([codeWithNitish01](https://github.com/codeWithNitish01)). Open Ultron is built on **[OpenJarvis](https://github.com/open-jarvis/OpenJarvis)**, developed by Jon Saad-Falcon, Avanika Narayan, Robby Manihani, Tanvir Bhathal, Herumb Shandilya, Hakki Orhun Akengin, Gabriel Bo, Andrew Park, Matthew Hart, Caia Costello, Chuan Li, Christopher Ré and Azalia Mirhoseini at Stanford's [Hazy Research](https://hazyresearch.stanford.edu/) and [Scaling Intelligence Lab](https://scalingintelligence.stanford.edu/). The original copyright and attribution notices are kept in [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE).

LarpTron is an independent spinoff, not the Open Ultron project. It is not affiliated with or endorsed by Open Ultron, the OpenJarvis authors, NVIDIA, OpenRouter, Magnitude or OmniRoute.

If you use the OpenJarvis framework in research, cite the original paper:

```bibtex
@misc{saadfalcon2026openjarvispersonalaipersonal,
      title={OpenJarvis: Personal AI, On Personal Devices},
      author={Jon Saad-Falcon and Avanika Narayan and Robby Manihani and Tanvir Bhathal and Herumb Shandilya and Hakki Orhun Akengin and Gabriel Bo and Andrew Park and Matthew Hart and Caia Costello and Chuan Li and Christopher Ré and Azalia Mirhoseini},
      year={2026},
      eprint={2605.17172},
      archivePrefix={arXiv},
      primaryClass={cs.LG},
      url={https://arxiv.org/abs/2605.17172},
}
```

## Support Open Ultron

This donation address belongs to the original **Open Ultron** project, not to this spinoff. LarpTron is free as well, and a ⭐ on this repository is the best way to support it. If you want to tip the upstream project, it accepts **USDT on the Ethereum network (ERC-20)**:

<div align="center">

<img src="assets/donate-usdt-erc20.png" alt="QR code for the USDT (ERC-20) donation address" width="200">

`0x0FCC9898c5b9a3AC2961a05bAcd983405F3Bc584`

</div>

> **Send only USDT or ETH on the Ethereum network (ERC-20) to this address.** Tokens sent on another network (Tron/TRC-20, BNB Chain/BEP-20, and so on) can't be recovered. A ⭐ is just as welcome.

## License

[Apache 2.0](LICENSE)
