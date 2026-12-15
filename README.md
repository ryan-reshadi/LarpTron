<div align="center">

<img src="assets/ultron-banner.png" alt="A red neural-sphere logo next to the word ULTRON, on upstream artwork" width="820">

# LarpTron

### A spinoff of Open Ultron: your own voice AI assistant, running on your PC, for $0.

**LarpTron is a spinoff of [Open Ultron](https://github.com/codeWithNitish01/OpenUltron), not the original project.** Open Ultron is by Nitish ([codeWithNitish01](https://github.com/codeWithNitish01)). This repository keeps that assistant and changes it to run local-first.

Say **"Ultron"**. Ask anything. Get a spoken answer in under a second.<br>
Free cloud models when they're faster, a local model when you're offline, and your data stays on your machine.

[![Stars](https://img.shields.io/github/stars/ryan-reshadi/LarpTron?style=social)](https://github.com/ryan-reshadi/LarpTron/stargazers)
[![License](https://img.shields.io/badge/license-Apache%202.0-green)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11%E2%80%933.13-blue)](pyproject.toml)
[![Local-first](https://img.shields.io/badge/local--first-127.0.0.1%20only-red)](#privacy-and-security)
[![Built on OpenJarvis](https://img.shields.io/badge/built%20on-OpenJarvis%20(Stanford)-8c1515)](https://github.com/open-jarvis/OpenJarvis)

[Quick start](#1-install) · [Free API keys](#3-free-nvidia-nemotron-api-key) · [Local LLM](#2-local-llm-ollama) · [Privacy](#privacy-and-security) · [Credits](#credits) · [Support](#support-open-ultron)

<img src="assets/ultron-demo.gif" alt="The Ultron orb listening for its wake word, hearing a question, thinking, then speaking the answer" width="640">

</div>

> **OpenUltron rewrite (2026-12-15): local Nemotron + OpenCode, zero cost only.**
> The orchestrator now uses one canonical **Work Item / Agent Run** model and a shared
> `/` Chat and `/ultron` voice UI. Magnitude on `127.0.0.1:10100` with NVIDIA Nemotron 3.5
> Bolt interprets messages; non-task messages get a short local answer with no work item and
> no cloud call. Only runnable Work Items start Agent Runs. Paid/unknown models and local
> reasoning providers are refused, and cloud/paid speech fallbacks were removed; voice uses
> local Piper/Kokoro and local Whisper. The reviewer writes a short executive summary for
> every completion notification. Barge-in pauses speech in place; resume from the HUD or
> Dashboard button, or say “keep going with your explanation”. The old embedded `/ui` page
> was removed; start everything with `Start Ultron.cmd`. The older sections below that
> mention Ollama or cloud providers are legacy and are not part of the zero-cost path.
> See `PROJECT_STATE.md` and `docs/architecture/local-interpretation.md`.

> **Standing on the shoulders of giants.** This spinoff starts from **[Open Ultron](https://github.com/codeWithNitish01/OpenUltron)**, which is built on **[OpenJarvis](https://github.com/open-jarvis/OpenJarvis)**, the local-first personal AI framework by **Jon Saad-Falcon, Avanika Narayan and the team at Stanford's [Hazy Research](https://hazyresearch.stanford.edu/) and [Scaling Intelligence Lab](https://scalingintelligence.stanford.edu/)** ([paper](https://arxiv.org/abs/2605.17172) · [project site](https://openjarvis.stanford.edu/)). All of the agent, memory, skills and eval machinery is theirs. Open Ultron adds the voice assistant on top, and LarpTron changes it to local-first. Please go star **[OpenJarvis](https://github.com/open-jarvis/OpenJarvis)** and **[Open Ultron](https://github.com/codeWithNitish01/OpenUltron)** too. Full credits [below](#credits).

---

## Why Ultron?

Most "personal" assistants send every word you say to someone else's server and charge you monthly for it. Ultron flips that:

| | Typical cloud assistant | **LarpTron** |
|---|---|---|
| Cost | Subscription | **Free** (NVIDIA + OpenRouter free tiers, or 100% local) |
| Wake word + speech-to-text | In the cloud | **On your CPU, offline** |
| Works offline | No | **Yes**, falls back to Ollama automatically |
| Screen reading | Uploads screenshots | **Local vision model**, screenshots never leave |
| Your name / identity | Sent to the model | **Kept on your PC**, swapped in after the reply |
| Risky actions (send email, shutdown) | Often just happen | **Held until you say "yes"** |
| Open source | No | **Apache 2.0** |

## Features

- 🎙️ **Hands-free voice.** Offline "Ultron" wake word + faster-whisper speech-to-text, a deep metallic voice (Edge neural TTS, or fully offline SAPI).
- 🔴 **Floating orb + holographic HUD.** An always-on-top neural orb on your desktop, and a full-screen sci-fi HUD with live transcript at `/ultron`.
- ⚡ **Sub-second replies.** Instant local path for time, volume, media, brightness, lock and app launching (~0.1 s, no model call). Cloud replies stream sentence by sentence.
- 🆓 **Free cloud brain, opt-in.** NVIDIA Nemotron + OpenRouter `:free` models through [OmniRoute](https://github.com/cheaper-inference/OmniRoute), with automatic fallback between them. Off until you set `ULTRON_PROVIDER=cloud`.
- 🏠 **Local by default.** Any [Ollama](https://ollama.com) model; this spinoff uses `qwen2.5-coder:7b` unless you set `ULTRON_LOCAL_MODEL`.
- 🧰 **Real tools.** Weather, web search, reminders + morning brief, Google Calendar, Gmail (read + draft), memory, files, clipboard, media keys, open/close apps, browser automation, "what's on my screen".
- 📱 **Telegram bot.** Text or voice notes in, voice replies out, locked to your own chat.
- 🛡️ **Safety built in.** Secret/OTP/card redaction before anything reaches a model, approval gates on side effects, an action log, CSRF + DNS-rebinding protection.
- 🧪 **The whole OpenJarvis framework.** Agents, skills, presets, memory backends, evals and the learning loop are all still here via the `ultron` CLI.

---

## How it fits together

```
 you ──voice──▶ orb / HUD ──▶ Ultron server (127.0.0.1:8000)
                                   │
                                   ├──▶ OmniRoute (127.0.0.1:20128) ──▶ NVIDIA Nemotron (free)
                                   │                                 └─▶ OpenRouter :free models
                                   └──▶ Ollama (127.0.0.1:11434) ── local fallback + vision
```

Everything listens on `127.0.0.1` only. Nothing is reachable from your network.

---

## Requirements

| | |
|---|---|
| OS | Windows 10/11 for the desktop orb and PC control. The server, CLI and HUD also run on macOS/Linux. |
| Python | 3.11 – 3.13 |
| [uv](https://docs.astral.sh/uv/getting-started/installation/) | Python package manager |
| [Node.js](https://nodejs.org) 22+ | HUD frontend + OmniRoute |
| [Ollama](https://ollama.com/download) | Local models (optional but recommended) |
| [Rust](https://rustup.rs) | Only for the native extension (`--group desktop-native`) |
| A microphone | For voice |

---

## 1. Install

```bash
git clone https://github.com/ryan-reshadi/LarpTron.git
cd LarpTron
uv sync --extra desktop --extra voice --extra browser --group desktop-native
cd frontend && npm install && cd ..
```

Drop `--group desktop-native` if you do not have Rust installed; everything still works, a little slower.

---

## 2. Local LLM (Ollama)

1. Install Ollama from [ollama.com/download](https://ollama.com/download) and start it.
2. Pull the default local model (≈4.7 GB):

   ```bash
   ollama pull qwen2.5-coder:7b
   ```

3. Check it answers:

   ```bash
   ollama run qwen2.5-coder:7b "Say hi in five words"
   ```

Want a different local model? Pull it and set `ULTRON_LOCAL_MODEL=<model>` (or `OMNIROUTE_LOCAL_FALLBACK` in the keys file in step 5). The same model is used for "what's on my screen" unless you set `ULTRON_VISION_MODEL`.

**Fully offline?** Skip steps 3–4. That is the default: LarpTron answers from Ollama and contacts no cloud host. Expect slower replies than a cloud model (≈2–3 s to first word on a mid-range GPU).

---

## 3. Free NVIDIA Nemotron API key

NVIDIA hosts Nemotron models for free (rate-limited) on its developer API.

1. Go to **[build.nvidia.com](https://build.nvidia.com)** and sign in or create a free NVIDIA Developer account.
2. Search for **Nemotron** and open a model page.
3. Click **Get API Key** (sometimes shown as *Generate API Key*) and copy the key. It starts with `nvapi-`.
4. Keep it somewhere safe. You will paste it into OmniRoute in the next step, and optionally into `cloud-keys.env`.

**Optional second provider: OpenRouter.** Sign in at [openrouter.ai](https://openrouter.ai), open **Keys** → **Create Key** (starts with `sk-or-`). Models whose name ends in `:free` cost nothing. Having two providers means one being rate-limited does not stop Ultron.

> Free tiers change. If a model disappears, pick another free one in OmniRoute; no code changes needed.

---

## 4. OmniRoute (free model router)

OmniRoute is a local OpenAI-compatible gateway. This step is optional: LarpTron answers with Ollama by default. With `ULTRON_PROVIDER=cloud`, every chat goes to OmniRoute, which tries your free models in order and falls back automatically.

1. Install and start it:

   ```bash
   npm install -g omniroute
   omniroute --no-open
   ```

   On Windows, set `OMNIROUTE_SERVER_HOST=127.0.0.1` first so it only listens locally (the desktop app does this for you).

2. Open the dashboard at **http://127.0.0.1:20128**.
3. Under providers, add **NVIDIA** with your `nvapi-…` key, and **OpenRouter** with your `sk-or-…` key if you have one.
4. Create a **combo** named exactly **`ultron-free`** and add models in this order:
   1. an NVIDIA Nemotron model (fast "lightning"/"nano" variants first, bigger ones second)
   2. one or two OpenRouter `:free` models
5. Keep client API-key auth **off** for local use. Ultron calls OmniRoute from the same machine without a key.

> **Keep OmniRoute's storage key stable.** OmniRoute encrypts saved provider keys. Put a fixed `STORAGE_ENCRYPTION_KEY` in `~/.omniroute/.env` (any long random string, e.g. `openssl rand -hex 32`). Without it, your saved keys become unreadable after a restart.

Using a different combo name? Set `OMNIROUTE_MODELS=<name>`.

---

## 5. Your keys file

Create `~/.openjarvis/cloud-keys.env` (on Windows: `C:\Users\<you>\.openjarvis\cloud-keys.env`). The desktop app loads it at start and never logs the values. It lives outside the repo, so it can never be committed.

```ini
# Required for the cloud brain (also stored in OmniRoute)
NVIDIA_API_KEY=nvapi-xxxxxxxx
OPENROUTER_API_KEY=sk-or-xxxxxxxx

# Optional: your name. Swapped in on THIS PC only, never sent to a cloud model.
ULTRON_CREATOR=YourName

# Optional: Telegram bot (get a token from @BotFather)
TELEGRAM_BOT_TOKEN=

# Optional: Gmail read + draft (use a Google "App password", not your real password)
GMAIL_ADDRESS=
GMAIL_APP_PASSWORD=

# Optional: Google Calendar secret iCal URL (Calendar settings → "Secret address in iCal format")
GOOGLE_CALENDAR_ICS=

# Optional tuning
ULTRON_HOME_CITY=
OMNIROUTE_LOCAL_FALLBACK=qwen2.5-coder:7b
```

Only if you chose the cloud path, set the cloud model in `~/.openjarvis/config.toml`:

```toml
[intelligence]
default_model = "ultron-free"
```

Without this, LarpTron answers with Ollama and `qwen2.5-coder:7b`.

---

## 6. Run it

**Windows (one command, cold start):**

Double-click **`Start Ultron.cmd`** (or run `.venv\Scripts\python.exe -m ultron.launcher --open`). It loads `~/.openjarvis/orchestrator.env` (expanding `%VAR%` placeholders), starts Magnitude on its default loopback endpoint and loads the configured installed model until it is Ready, finds or starts OpenCode, starts the Ultron API and HUD, and opens **http://localhost:5173/ultron**. Running services are reused when their configuration matches; an idle API with stale runtime or config is restarted. Local interpretation starts with reasoning off and compact context by default; set `ULTRON_LOCAL_COMPACT_CONTEXT=0` to send full context. Set `ULTRON_LOCAL_PROVIDER=none` to skip Magnitude or `ULTRON_NO_BROWSER=1` to skip opening the browser. Startup progress goes to `~/.openjarvis/start.log`, with child output in `magnitude.log`, `server.log`, and `hud.log` in the same directory.

The optional desktop voice UI (orb and tray icon, with OmniRoute) is still available separately:

```powershell
.venv\Scripts\pythonw.exe -m ultron.ultron_desktop --open
```

**Any OS (server + HUD in the browser):**

```bash
uv run ultron gui
```

Then open **http://localhost:5173/ultron**.

**Talk to it:** say **"Ultron"**, then your question. Or click the core in the HUD.

> Only one listener runs at a time. While the HUD's mic is on, the floating orb pauses itself so you are not answered twice. Turn the HUD mic off (or close it) and the orb resumes within ~8 seconds.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| Orb doesn't react to "Ultron" | A HUD tab is listening (see the note above), or the wrong mic is picked. Check `~/.openjarvis/desktop.log` for `Listening on …` and `Wake check:` lines. |
| "Network error" opening the HUD | Vite listens on `localhost` (IPv6 on some PCs). Use `http://localhost:5173`, not `127.0.0.1`. |
| Empty replies from Nemotron | Leave `OMNIROUTE_REASONING` unset (default `none`). Reasoning mode spends the whole reply on hidden thinking. |
| Provider keys "expired" after restart | Set a fixed `STORAGE_ENCRYPTION_KEY` in `~/.omniroute/.env` and re-enter the keys once. |
| Slow first local reply | Normal: the model loads into memory once (10–20 s), then stays warm. |
| "The files tools are switched off" in chat | Add `ULTRON_TOOLS_ALLOWED=files` to `~/.openjarvis/orchestrator.env`. Stop the running Ultron API (PowerShell: `Get-NetTCPConnection -LocalPort 8000 -State Listen | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force }`), then run `Start Ultron.cmd` again. The launcher reuses a running API, so the restart is needed to load the new setting. |
| `ultron gui` won't start after an update | Close any open `ultron chat` window (it locks `ultron.exe`) and run `uv sync` again. |

Logs: `~/.openjarvis/desktop.log` (orb) and `~/.openjarvis/server.log` (server).

---

## Privacy and security

- **Local by default.** Telemetry, leaderboard uploads and update pings from upstream are disabled. The only data that leaves your PC is the chat you send to the cloud model, and you can go fully local.
- **Secrets are redacted** (API keys, OTPs, card numbers) from tool results before anything reaches a cloud model.
- **Your name stays local.** The creator name is inserted on your PC after the reply comes back.
- **Side effects need your "yes".** Sending email, power actions, moving files and similar are held until you confirm.
- **Localhost only,** with Origin + Host checks on every Ultron route (CSRF and DNS-rebinding protection).
- Screen reading uses a **local** vision model; screenshots never leave the machine.

Full write-up: [SECURITY-ASSESSMENT.md](SECURITY-ASSESSMENT.md). Found a vulnerability? Please open a private security advisory on GitHub instead of a public issue.

---

## The framework underneath

Everything from OpenJarvis is still available through the `ultron` CLI:

```bash
uv run ultron                     # chat in the terminal
uv run ultron init --preset deep-research --force
uv run ultron ask "Summarize this repo"
uv run ultron doctor              # check your setup
```

Presets (`morning-digest-*`, `deep-research`, `code-assistant`, `scheduled-monitor`, `chat-simple`), skills, memory, agents and evals are documented in [`docs/`](docs/).

## OpenUltron missions

Long coding missions run through a local orchestrator with separate supervisor,
implementer and reviewer sessions, isolated Git worktrees and a standalone
Change Integration Manager. Reasoning is remote; every decision (workspace,
patch, integration, acceptance) is deterministic and audited. Paid inference is
off by default and local models are refused.

```bash
uv run ultron mission status
uv run ultron mission create "Add a greeting file" --project <git-repo> \
  --plan "Add greet.txt" --criteria "greet.txt exists"
```

Architecture: [`docs/architecture/openultron.md`](docs/architecture/openultron.md).
Integration service: [`docs/cim/`](docs/cim/).
Specification: [`docs/OPENULTRON_MISSION.md`](docs/OPENULTRON_MISSION.md).
Configuration examples: [`configs/ultron/examples/`](configs/ultron/examples/).

## Contributing

```bash
uv sync --extra dev
uv run pytest tests/ -q
```

See [CONTRIBUTING.md](CONTRIBUTING.md). Good first contributions: new wake-word variants, more instant commands, macOS/Linux support for the desktop orb, translations, new voices.

## Roadmap

- [ ] One-click Windows installer
- [ ] macOS + Linux desktop orb
- [ ] Custom wake words from the settings drawer
- [ ] Ultron logo and artwork (the image assets still carry upstream branding)
- [ ] More free providers in the default OmniRoute combo

## FAQ

**Is it really free?** Yes. NVIDIA and OpenRouter both offer free, rate-limited tiers, and Ollama is free and fully local. You never need a credit card to run Ultron.

**Does it need a GPU?** No. Speech-to-text runs on the CPU. A 4 GB GPU makes the local fallback model faster; without one, Ollama runs on the CPU.

**Is my voice sent to the cloud?** No. The wake word and speech-to-text run locally. Only the text of your question goes to the cloud model, and only if you configured one.

**Why "Ultron", and why "LarpTron"?** "Ultron" is the wake word and the name the assistant answers to, a villain-red take on the personal assistant. The `openjarvis` import name is kept so upstream updates still merge cleanly. "LarpTron" is the name of this spinoff repository.

---

<div align="center">

**If Ultron is useful to you, a ⭐ helps other people find it.**

[![Star History](https://api.star-history.com/svg?repos=ryan-reshadi/LarpTron&type=Date)](https://star-history.com/#ryan-reshadi/LarpTron&Date)

</div>

---

## Support Open Ultron

This donation address belongs to the original **Open Ultron** project, not to this spinoff. LarpTron is free as well, and a ⭐ on this repository is the best way to support it. If you want to tip the upstream project, it accepts **USDT on the Ethereum network (ERC-20)**:

<div align="center">

<img src="assets/donate-usdt-erc20.png" alt="QR code for the USDT (ERC-20) donation address" width="200">

`0x0FCC9898c5b9a3AC2961a05bAcd983405F3Bc584`

</div>

> **Send only USDT or ETH on the Ethereum network (ERC-20) to this address.** Tokens sent on another network (Tron/TRC-20, BNB Chain/BEP-20, and so on) can't be recovered. A ⭐ is just as welcome.

---

## Credits

**Open Ultron is the project this spinoff starts from.** It is by Nitish ([codeWithNitish01](https://github.com/codeWithNitish01)) at [github.com/codeWithNitish01/OpenUltron](https://github.com/codeWithNitish01/OpenUltron). LarpTron keeps its assistant and its tooling, and changes the defaults to local-first. Please star the original too.

Open Ultron would not exist without **[OpenJarvis](https://github.com/open-jarvis/OpenJarvis)**, created and owned by the **[open-jarvis](https://github.com/open-jarvis)** organization and developed at Stanford's **[Hazy Research](https://hazyresearch.stanford.edu/)** and **[Scaling Intelligence Lab](https://scalingintelligence.stanford.edu/)** ([Stanford SAIL](https://ai.stanford.edu/)), as part of the [Intelligence Per Watt](https://www.intelligence-per-watt.ai/) research initiative.

**OpenJarvis authors:** Jon Saad-Falcon, Avanika Narayan, Robby Manihani, Tanvir Bhathal, Herumb Shandilya, Hakki Orhun Akengin, Gabriel Bo, Andrew Park, Matthew Hart, Caia Costello, Chuan Li, Christopher Ré and Azalia Mirhoseini.

**What comes from OpenJarvis:** the framework itself: the engine layer (Ollama, vLLM, cloud engines), agents, tools and registries, memory and storage backends, skills, connectors, channels, presets, the eval suite, the learning loop, the Rust security crates, the CLI and the base web/desktop UI.

**What Open Ultron adds:** the voice assistant layer: desktop orb and tray app, offline "Ultron" wake word, the holographic HUD, the OmniRoute free-model engine with local fallback, the assistant brain and its tools (PC, browser, desktop control, reminders, calendar, Gmail, screen reading), the Ultron voice, Telegram voice notes, secret redaction for assistant tool output, and telemetry removal.

**What LarpTron changes:** Ollama is the default provider and the cloud is opt-in, a tool policy keeps the risky groups off until you ask for them, speech uses local Piper instead of a cloud voice, and the per-machine setup notes stay out of the repository.

Open Ultron is a derivative work used under the [Apache License 2.0](LICENSE); the original copyright notice is kept and attribution is in [NOTICE](NOTICE). Project site: [openjarvis.stanford.edu](https://openjarvis.stanford.edu/). If you use the framework in research, please cite the original paper:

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

LarpTron is an independent spinoff, not the Open Ultron project. It is not affiliated with or endorsed by Open Ultron, the OpenJarvis authors, NVIDIA, OpenRouter or OmniRoute.

## License

[Apache 2.0](LICENSE)
