# Voice models: manifest, sources and licences

Models are **never committed**. They live outside the repo in `~/Desktop/JARVIS-Development/voice-models/`
(override with `JARVIS_VOICE_MODELS_DIR`). Run 4 copied them from the Phase 0 scratch folder
(`voice-scratch/`), whose `MANIFEST.md` recorded the download URLs and hashes on 2026-12-06; every hash below was
re-verified after the copy. Check a models folder with:

```bash
~/Desktop/JARVIS-Development/voice-env/bin/python -m voice.check_models          # size + SHA-256
~/Desktop/JARVIS-Development/voice-env/bin/python -m voice.check_models --quick  # sizes only
```

| File (relative to the models folder) | Bytes | SHA-256 | Source | Licence |
|---|---|---|---|---|
| `oww/melspectrogram.onnx` | 1087958 | `ba2b0e0f8b7b875369a2c89cb13360ff53bac436f2895cced9f479fa65eb176f` | github.com/dscripka/openWakeWord release v0.5.1 | openWakeWord pretrained model: **CC BY-NC-SA 4.0** |
| `oww/embedding_model.onnx` | 1326578 | `70d164290c1d095d1d4ee149bc5e00543250a7316b59f31d056cff7bd3075c1f` | openWakeWord release v0.5.1 | **CC BY-NC-SA 4.0** (as distributed by openWakeWord) |
| `oww/hey_jarvis_v0.1.onnx` | 1271370 | `94a13cfe60075b132f6a472e7e462e8123ee70861bc3fb58434a73712ee0d2cb` | openWakeWord release v0.5.1 | **CC BY-NC-SA 4.0 — non-commercial** (decision D2: accepted for private use only) |
| `vad/silero_vad.onnx` | 2204103 | `f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31` | github.com/snakers4/silero-vad (v6, ONNX) | MIT |
| `kokoro/kokoro-v1.0.int8.onnx` | 114119327 | `ae315a79b623f244700e4afb9246c46a26066782e049ba174bf3ba433970ee9c` | github.com/thewh1teagle/kokoro-onnx release model-files-v1.1 | Apache-2.0 (Kokoro-82M) |
| `kokoro/voices-v1.0.bin` | 28214398 | `bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d` | kokoro-onnx model-files-v1.1 | Apache-2.0 |
| `whispercpp/ggml-small.en.bin` | 487614201 | `c6138d6d58ecc8322097e0f987c32f1be8bb0a18532a3f88f734d1bbf9c41e5d` | huggingface.co/ggerganov/whisper.cpp @5359861 | MIT (OpenAI Whisper weights) |
| `parakeet-tdt-0.6b-v2/model.safetensors` | 2471559904 | `b958c37a6baa6874a279108755c8f2818e27bf647d72d54800a234a421341dfe` | huggingface.co/mlx-community/parakeet-tdt-0.6b-v2 @8ae1553 | **CC-BY-4.0** (NVIDIA; attribution required) |
| `parakeet-tdt-0.6b-v2/tokenizer.model` | 251396 | `5a3a82c48998709f9bc9f5db2924d99a899d20bf82550ca52272da7c7557b0a0` | same snapshot | CC-BY-4.0 |
| `parakeet-tdt-0.6b-v2/config.json` | 36176 | `9bd323e60afe2615c983a5d9fc3a2c0470df2a03edf90c0f861bd59509d07264` | same snapshot (git blob 8955c58 verified) | CC-BY-4.0 |

The Parakeet folder also holds `tokenizer.vocab`, `vocab.txt` and `README.md` from the same snapshot (not needed to run;
their git-blob ids were verified at copy time).

## Attribution
- **Parakeet TDT 0.6B v2** by NVIDIA, licensed CC-BY-4.0; MLX conversion by mlx-community. Used unmodified.
- **openWakeWord** by David Scripka (code Apache-2.0; pretrained models CC BY-NC-SA 4.0). Non-commercial use only.
- **Kokoro-82M** by hexgrad (Apache-2.0); ONNX export by thewh1teagle.
- **Silero VAD** by Silero Team (MIT). **Whisper** by OpenAI (MIT), ggml conversion by ggerganov.

## Licence consequences (decisions D2, D3, D4)
- The wake-word model is **non-commercial**. It is never part of this repository, public or private; everyone downloads it
  themselves. Commercial use needs another model (alternatives: sherpa-onnx KWS, Apache-2.0, lower detection; or a
  custom-trained model), which means revisiting decision D2.
- Piper (GPL-3.0) is not used (D3).
- Python packages and their versions: `voice/requirements-voice.txt`.
