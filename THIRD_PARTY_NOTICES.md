# Third-party notices

The MIT licence in [`LICENSE`](LICENSE) covers JARVIS's own code only. JARVIS uses the components below under their own
licences. **None of them is included in this repository**: models are downloaded by each user, and packages are
installed from PyPI or npm.

Licences were read on 2026-12-12 from the installed packages' metadata, the lock files, the projects' GitHub licence files,
the Hugging Face model cards and the licence text stored with each Ollama model. This is a summary, not legal advice.

## Please read first

1. **The wake-word model is non-commercial.** `hey_jarvis_v0.1` from openWakeWord is under **CC BY-NC-SA 4.0**. You may not use
   it commercially. Push-to-talk works without it. A commercial build needs another wake-word model.
2. **The Kokoro speech path uses GPL-3.0 software.** `kokoro-onnx` (MIT) turns text into sounds with `phonemizer` (GPL-3.0) and
   the eSpeak NG library (GPL-3.0, installed by `espeakng-loader`). Installing and running them yourself is fine. If you
   **distribute** an app that bundles JARVIS with them, the GPL applies to that bundle. The macOS `say` voice
   (`JARVIS_VOICE_TTS_ENGINE=say`) avoids them while JARVIS is running.
3. **Llama 3.2** has its own licence and an acceptable-use policy. It is not an open-source licence.

## Models (downloaded by the user, never in the repository)

| Model | Used for | Licence | Source |
|---|---|---|---|
| openWakeWord `hey_jarvis_v0.1`, with its `melspectrogram` and `embedding_model` files | wake word | **CC BY-NC-SA 4.0, non-commercial** (openWakeWord README: "all of the included pre-trained models") | github.com/dscripka/openWakeWord, release v0.5.1 |
| Silero VAD v6 | speech detection | MIT | github.com/snakers4/silero-vad |
| Parakeet TDT 0.6B v2 by NVIDIA, MLX conversion by mlx-community | speech to text | **CC BY 4.0, attribution required** | huggingface.co/mlx-community/parakeet-tdt-0.6b-v2 |
| Whisper small.en by OpenAI, ggml conversion by ggerganov | fallback speech to text | MIT | huggingface.co/ggerganov/whisper.cpp |
| Kokoro-82M by hexgrad, ONNX files by thewh1teagle | text to speech | Apache-2.0 | github.com/thewh1teagle/kokoro-onnx, release model-files-v1.1 |
| `qwen3:4b`, `qwen3:4b-instruct-2507-q4_K_M` by the Qwen team | replies | Apache-2.0 | Ollama library |
| `llama3.2:3b` by Meta | fallback replies | **Llama 3.2 Community License** | Ollama library |

Attribution: speech recognition uses *Parakeet TDT 0.6B v2* by NVIDIA, licensed under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/), in the MLX conversion by mlx-community, unmodified. Built with
Llama.

File sizes and SHA-256 hashes: [`voice/models.md`](voice/models.md).

## Voice packages that matter most

| Package | Licence |
|---|---|
| `openwakeword` (code) | Apache-2.0 |
| `parakeet-mlx` | Apache-2.0 |
| `mlx`, `mlx-metal` | MIT |
| `kokoro-onnx` (code) | MIT |
| `phonemizer` | **GPL-3.0-or-later** |
| `espeakng-loader` (code MIT) with the eSpeak NG library and data inside | **GPL-3.0** for eSpeak NG |
| `pywhispercpp`, whisper.cpp | MIT |
| `onnxruntime` | MIT |
| `sounddevice` (only for the live microphone mode) | MIT |
| PortAudio (inside `sounddevice`) | MIT-style PortAudio licence |

## Python packages in the lock files

| File | Packages | Permissive (MIT, BSD, Apache-2.0, ISC, PSF and similar) | Not permissive |
|---|---|---|---|
| `requirements.lock` (backend and its tests) | 28 | 27 | `certifi` (MPL-2.0) |
| `voice/requirements-voice.txt` | 57 | 53 | `phonemizer` (GPL-3.0-or-later), `espeakng-loader` (contains eSpeak NG, GPL-3.0), `certifi` (MPL-2.0), `tqdm` (MPL-2.0 and MIT) |
| `voice/requirements-voice-live.txt` | 4 | 4 (`sounddevice` MIT, `cffi` MIT-0, `pycparser` BSD-3-Clause, `numpy` BSD-3-Clause and others) | none |
| `voice/requirements-voice-test.txt` | 3 | 3 | none |

## npm packages (`frontend/package-lock.json`)

| Group | Packages | Licences |
|---|---|---|
| In the built web page | 3: `react`, `react-dom`, `scheduler` | MIT |
| Build and test tools only | 115 | MIT 92, MPL-2.0 12 (`lightningcss` and its platform files), Apache-2.0 4, BSD 4, ISC 2, BlueOak-1.0.0 1 (`lru-cache`) |

MPL-2.0 asks you to publish changes to the MPL files themselves. JARVIS does not change them.
