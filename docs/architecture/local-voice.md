# Local Michael preset

Open **Voice HUD → Settings → Use Michael · local Ultron preset**, then **Test voice**. This selects local Whisper input and a CPU-only Kokoro voice with speed 1, pitch −0.75 semitones, effects 0.16 and reverb 0.025. Choose **Normal** for dry speech, or select Fenrir, George or an installed Piper voice to compare. The preset applies on this browser. For CLI or registry callers, explicitly select the Kokoro backend and `am_michael` for clean synthesis.

Install once from the project root:

```powershell
uv sync --inexact --extra voice-kokoro-onnx
uv run --no-sync python -m ultron.speech.kokoro_assets
```

The installer verifies both files against the project's SHA-256 pins. For an offline install from already downloaded model files, add `--from-dir PATH` to the second command. Restart the API after installing the optional packages. The model and voice bank live in `$OPENJARVIS_HOME/models/kokoro-onnx-v1`, defaulting to `~/.openjarvis/models/kokoro-onnx-v1`. Synthesis reads these files locally. The English runtime uses ONNX Runtime CPU, NumPy, phonemizer and eSpeak NG. This repository downloads the assets separately. For redistribution, retain the MIT runtime and Apache-2.0 model notices and the license notices and source offers applicable to the bundled phonemizer/eSpeak NG components. [Runtime and licensing](https://github.com/thewh1teagle/kokoro-onnx) · [Pinned model release](https://github.com/thewh1teagle/kokoro-onnx/releases/tag/model-files-v1.0)

The HUD prepares its fixed acknowledgement when Kokoro is selected. The current voice settings identify the in-memory cached WAV. Dynamic results are synthesized from their actual text. During multi-sentence playback the HUD prepares one sentence ahead. New completion notices enter playback in chronological order when the current reply finishes. Disabling spoken replies leaves completion text available in the dashboard and conversation.

On the development Windows machine, headless Edge reached Web Audio playback start in 4 ms p95 for the warm acknowledgement and 507 ms for “Mission ‘Add a greeting file’ is finished.” With local Whisper and Nemotron running concurrently the corresponding values were 5 ms and 1,239 ms. Each condition used 30 requests through the speech controller. The first uncached acknowledgement took 1,412 ms. These numbers measure synthesis, delivery, decoding and scheduling up to Web Audio start. They exclude the time spent interpreting a command, performing a task and transmitting sound from the physical speakers.
