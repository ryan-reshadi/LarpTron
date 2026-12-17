# OpenUltron voice engine

Voice Mode in the HUD (`/ultron`) shares the Chat conversation and uses the
current local speech path:

- **Ears:** local faster-whisper by default (`Whisper · local`), with an
  optional browser speech recognizer.
- **Voice:** local Piper by default, optional local Kokoro, and an optional
  browser/OS system voice.
- **Cloud:** the slim API refuses cloud STT/TTS backends. It reports
  `cloud: false` and `cloud_allowed: false` even if old cloud keys or
  `ULTRON_ALLOW_CLOUD_TTS` are present.

See [`OPENULTRON_SETUP_GUIDE.md`](OPENULTRON_SETUP_GUIDE.md) for install steps
and [`docs/architecture/local-voice.md`](docs/architecture/local-voice.md) for
the optional Kokoro ONNX preset.

## What runs

```text
Browser HUD (/ultron)
  ├─ microphone → browser recognizer (optional) OR local recorder → POST /v1/speech/transcribe
  ├─ typed text or transcript → same conversation as Chat
  └─ reply text → sentence queue → POST /v1/ultron/speak (Piper/Kokoro) OR browser speechSynthesis
                                         │
                                         ▼
                     src/ultron/speech/local_voice.py
                     ├─ Piper (.onnx voices, CPU)
                     └─ Kokoro (optional, local ONNX model)
                                         │
                     src/ultron/speech/voice_profile.py
                     └─ pitch, effects, reverb → 16-bit mono WAV
```

| File | Role |
|---|---|
| `src/ultron/speech/local_voice.py` | Local provider discovery, voice list, model loading, synthesis and clear install hints. Providers are `piper` and `kokoro` only. |
| `src/ultron/speech/voice_profile.py` | Voice settings bounds, pitch/effects/reverb profile and WAV writer. |
| `src/ultron/orchestrator/speech.py` | Orchestrator STT and TTS: local faster-whisper in, local Piper/Kokoro out. Never cloud. |
| `src/ultron/server/orchestrator_app.py` | Slim API speech endpoints. |
| `frontend/src/lib/voice.ts` | HUD voice preferences, defaults, migration from the old `engine` field. |
| `frontend/src/lib/speechController.ts` | One playback queue for Voice Mode and the Dashboard, with pause and resume in place. |
| `frontend/src/pages/UltronPage.tsx` | Voice Mode UI, microphone flow, wake word, barge-in and voice settings. |

## Defaults and controls

Voice preferences live in the browser's `localStorage` and apply to this
browser profile.

| Setting | Default |
|---|---|
| Provider | `piper` |
| Piper voice | `en_GB-northern_english_male-medium` |
| Character | `ultron` (depth and effects on); `normal` sends pitch, effects and reverb 0 |
| Speed | `1.0` |
| Pitch | `-1.5` semitones |
| Effect intensity | `0.35` |
| Reverb | `0.12` |
| Volume | `1.0` (browser gain; not baked into the WAV) |
| Ears | `whisper` (local) |
| Speak replies | on |
| Barge-in | on |
| Wake word | off |

The HUD also has a **Use Michael · local Ultron preset** button. It selects
local Whisper input and a CPU-only Kokoro voice with speed 1, pitch −0.75
semitones, effects 0.16 and reverb 0.025. Kokoro requires its optional runtime
and model; see [`docs/architecture/local-voice.md`](docs/architecture/local-voice.md).
The preset works only once Kokoro is installed and cached.

Piper voices are `*.onnx` files with matching `.onnx.json` configs in
`~/.openjarvis/models/piper` (override with `ULTRON_TTS_MODEL_DIR`). The
launcher's `voice-piper` extra installs the runtime. Download a voice once:

```powershell
.\.venv\Scripts\python.exe -m piper.download_voices en_GB-northern_english_male-medium --download-dir "$HOME\.openjarvis\models\piper"
```

Normal synthesis never downloads a voice and never falls back to a different
provider. A missing package or voice returns a clear reason and install hint.

## Local API endpoints

All endpoints are served by the slim API on `127.0.0.1:8000`.

| Method | Path | Contract |
|---|---|---|
| GET | `/v1/ultron/voice/info` | Defaults, `model_dir`, and only `piper` and `kokoro` providers with `available`, `reason`, `hint`, `voices`, `default_voice`. |
| POST | `/v1/ultron/speak` | JSON: `text` (1–1500 chars), optional `provider`, `voice`, `speed` (0.6–1.8), `pitch` (-6 to 6), `effects` (0–1), `reverb` (0–1). Returns `audio/wav` with `X-Voice-Provider`, `X-Voice-Id` and `X-Sample-Rate`. Non-local provider is 400; unavailable voice is 503. |
| POST | `/v1/speech/transcribe` | Multipart file upload with local audio. Detects `wav`, `mp3`, `m4a`, `ogg`, `flac` or `webm` (default). Returns `text`, `language`, `confidence` (null), `duration_seconds`, `backend`. |
| GET | `/v1/speech/health` | Local STT health: `available`, `backend`, `reason`. |
| GET | `/v1/speech/tts/health` | Local TTS health: `available`, `backend`, `provider`, `voice_id`, `reason`, `cloud_allowed: false`, `cloud: false`. |

Conversation speech routes also exist:

- `POST /api/conversations/{id}/speech` accepts an externally transcribed
  `transcript` and queues it as a speech message.
- `POST /api/conversations/{id}/audio` accepts raw audio bytes with
  `X-Audio-Format` (default `wav`) and transcribes locally.
- `POST /api/conversations/{id}/speak` reads a reply with the orchestrator's
  local speech layer.

## Voice Mode behavior

- **Same conversation as Chat.** `/ultron` and `/` share the current
  conversation. Typed input in `/ultron` uses the same pipeline.
- **Wake word.** Off by default. When enabled, a transcript must contain
  “Ultron” (with a small fuzzy list of common mishearings) for the first
  question. After Ultron finishes a reply, follow-ups within 30 seconds skip
  the wake-word check.
- **Barge-in.** On by default. Talking over Ultron pauses the current reply in
  place: the current sentence keeps its playback offset and the remaining
  sentences stay queued. Resume with the HUD or Dashboard button, or say
  “keep going” or “keep going with your explanation”.
- **Stop words.** “stop”, “wait”, “hold on”, “enough”, “quiet” and similar
  phrases pause speech rather than discarding the rest of the reply.
- **Completion notices.** New unread completion notices for the current
  conversation are spoken in chronological order when playback is idle and
  spoken replies are enabled. Turning spoken replies off keeps the text in the
  conversation and Dashboard.

## Privacy boundary

- With local Whisper, recorded audio goes only to the local API's transcription
  endpoint; audio bytes are not stored or sent to a cloud speech provider.
- With Piper or Kokoro, reply text goes to the local API's synthesis endpoint
  and stays on the machine.
- The optional **browser recognizer** is run by the browser. In Edge or Chrome
  it may send audio to the browser vendor's service. It is opt-in; the default
  ears are local Whisper.
- The optional **system/browser voice** is spoken by the browser/OS. Windows may
  back some “Natural” voices with a network service. Pick an offline voice, or
  keep Piper/Kokoro, for fully local speech.
- The slim API has no cloud STT/TTS backend. Older full-framework speech
  modules (including the old cloud policy gate) still exist in the repository
  for the upstream framework path, but `Start Ultron.cmd` does not mount them.

## Limits

- The first local Whisper use downloads the configured Whisper model to the
  Hugging Face cache; later uses reuse it. On CPU, transcription speed depends on
  the model and recording length.
- The local Piper/Kokoro synthesizer processes one request at a time. The HUD
  queues sentences so replies play in order.
- Browser speech APIs vary by browser, OS and installed voices. A browser
  recognizer may need network access; local Whisper does not.
- Kokoro is optional and needs extra packages and cached model files. Piper is
  the default and the small CPU-first choice.
- Voice quality is subjective. Use **Test voice** and adjust speed, character,
  effects and reverb in `/ultron` Settings.
- Chat's legacy **Read aloud** button and automatic Chat read-aloud call
  `/v1/speech/synthesize`, which the slim API does not mount. They are not part
  of the current launcher path; use Voice Mode at `/ultron` for local speech
  synthesis.

## Related tests

Relevant coverage lives in `tests/speech/`,
`tests/orchestrator/test_orchestrator_app.py`,
`frontend/src/lib/voice.test.ts` and
`frontend/src/lib/speechController.test.ts`. Run them with the project's
normal test commands.
