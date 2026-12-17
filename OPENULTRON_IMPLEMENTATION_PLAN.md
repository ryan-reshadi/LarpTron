# OpenUltron implementation plan (historical record)

This file previously described the first local-assistant implementation pass.
That pass used Ollama and an optional OmniRoute gateway, added the legacy
`/v1/ultron` assistant routes, and was built around the old embedded HUD. The
current launcher does **not** mount those routes or use Ollama/OmniRoute.

The earlier plan text is kept in git history. It is superseded by the current
OpenUltron path:

- [`README.md`](README.md) — current overview, setup, configuration and limits
- [`OPENULTRON_SETUP_GUIDE.md`](OPENULTRON_SETUP_GUIDE.md) — step-by-step local setup
- [`docs/architecture/openultron.md`](docs/architecture/openultron.md) — Work Items, Agent Runs, roles, CIM, API, CLI and launcher
- [`OPENULTRON_OPERATIONS.md`](OPENULTRON_OPERATIONS.md) — health, runs, conversations, notifications, recovery and troubleshooting
- [`OPENULTRON_VOICE_ENGINE.md`](OPENULTRON_VOICE_ENGINE.md) — local Whisper, Piper/Kokoro and Voice Mode behavior
- [`OPENULTRON_SECURITY_AUDIT.md`](OPENULTRON_SECURITY_AUDIT.md) and [`SECURITY-ASSESSMENT.md`](SECURITY-ASSESSMENT.md) — current security model and limits
- [`docs/architecture/local-interpretation.md`](docs/architecture/local-interpretation.md) — local Magnitude/Nemotron interpretation and benchmark results
- [`docs/cim/README.md`](docs/cim/README.md) — standalone Change Integration Manager

Some legacy modules remain in `src/ultron/` for the broader OpenJarvis
framework path. They are not part of the slim `orchestrator_app` started by
`Start Ultron.cmd`.
