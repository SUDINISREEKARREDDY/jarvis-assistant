"""Developer demo (Run 4, M3): one real voice conversation on FILES, end to end. Not part of the daemon.

    voice-env/bin/python -m voice.demo_file_conversation [--out results.json] [--idle-gate] [--model NAME]

* Input: Phase 0 synthetic clips (read-only, JARVIS_VOICE_TESTDATA, default voice-scratch/audio): a natural
  "Hey Jarvis" clip, then two questions; "goodbye JARVIS" is synthesised in RAM; then silence (= No, so
  nothing is saved). No microphone; nothing is played aloud (MemorySink); no audio file is written.
* Pipeline: real openWakeWord, Silero VAD, Parakeet, Kokoro; the real JARVIS backend in-process (ASGI, no
  port) with a temporary database that is deleted afterwards; the real local Ollama, client use only. The reply
  model is qwen3:4b unless ``--model`` (Run 7) names another installed one.
* Measures per reply: end of speech → first synthesised audio ready (seconds, wall clock).
* ``--idle-gate`` waits (polling /api/ps once a minute, up to 60 minutes) until Ollama has no model busy
  with another client; if Ollama is not running or never idle, the demo is skipped (exit code 3).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

import httpx
import numpy as np

from voice.audio_io import FRAME_SAMPLES, SAMPLE_RATE, ArraySource, MemorySink, read_wav, resample_linear, to_int16

OLLAMA = "http://127.0.0.1:11434"
MODEL = "qwen3:4b"
WAKE_CLIP = "wake/pos/say_Samantha_180.wav"
QUESTIONS = ["stt/s02_Samantha_160.wav"]                    # "What is the capital of Australia?"


def ollama_state(model: str = MODEL) -> str:
    """'missing' (not running / model absent), 'busy' (a model is loaded by someone) or 'idle'."""
    try:
        with httpx.Client(base_url=OLLAMA, trust_env=False, follow_redirects=False, timeout=3) as c:
            tags = c.get("/api/tags").json()
            if not any(m.get("name") == model for m in tags.get("models", [])):
                return "missing"
            ps = c.get("/api/ps").json()
    except (httpx.HTTPError, ValueError):
        return "missing"
    return "busy" if ps.get("models") else "idle"


def idle_gate(max_minutes: int = 60, model: str = MODEL) -> str:
    for minute in range(max_minutes + 1):
        st = ollama_state(model)
        print(f"idle gate t+{minute} min: {st}", flush=True)
        if st in ("idle", "missing"):
            return st
        if minute < max_minutes:
            time.sleep(60)
    return "busy"


def clip(testdata: Path, rel: str) -> np.ndarray:
    pcm, sr = read_wav(str(testdata / rel))
    return pcm if sr == SAMPLE_RATE else to_int16(resample_linear(pcm.astype(np.float32) / 32768.0, sr, SAMPLE_RATE))


def silence(seconds: float) -> np.ndarray:
    return np.zeros(int(seconds * SAMPLE_RATE), dtype=np.int16)


def frames_of(pcm: np.ndarray):
    n = len(pcm) // FRAME_SAMPLES
    return [pcm[i * FRAME_SAMPLES:(i + 1) * FRAME_SAMPLES] for i in range(n)]


async def run_demo(out_path: str | None, *, ollama_transport=None, quiet: bool = False, model: str = MODEL) -> dict:
    """``ollama_transport`` replaces the real Ollama (tests); None = the real local Ollama."""
    from backend.config import Settings
    from backend.main import create_app
    from voice.backend_client import BackendClient
    from voice.config import load_config
    from voice.daemon import VoiceDaemon
    from voice.stt import ParakeetSTT
    from voice.tts import KokoroTTS
    from voice.vad import SileroVAD
    from voice.wake import OpenWakeWordDetector

    cfg = load_config()
    m = cfg.models
    testdata = Path(os.environ.get("JARVIS_VOICE_TESTDATA",
                                   Path(__file__).resolve().parents[2] / "voice-scratch" / "audio"))
    tts = KokoroTTS(m / "kokoro", voice=cfg.tts_voice)
    goodbye_f, goodbye_sr = tts.synth("Goodbye Jarvis.")
    goodbye = to_int16(resample_linear(goodbye_f, goodbye_sr, SAMPLE_RATE))

    tmp = tempfile.mkdtemp(prefix="jarvis-voice-demo-")
    os.chmod(tmp, 0o700)
    try:
        db = os.path.join(os.path.realpath(tmp), "data", "jarvis.db")
        app = create_app(Settings(db_path=db, voice_enabled=True, primary_model=model, fallback_model=None,
                                  request_timeout=120),
                         transport=ollama_transport)
        async with app.router.lifespan_context(app):
            client = BackendClient("http://127.0.0.1:8001", token=app.state.voice.token,
                                   transport=httpx.ASGITransport(app=app), timeout_s=150)
            clock = {"t": 0.0}
            daemon = VoiceDaemon(cfg, client=client, wake=OpenWakeWordDetector(m / "oww"),
                                 vad=SileroVAD(m / "vad" / "silero_vad.onnx"), stt=ParakeetSTT(m / "parakeet-tdt-0.6b-v2"),
                                 tts=tts, sink=MemorySink(), clock=lambda: clock["t"])
            words_heard: list = []
            real_transcribe = daemon.stt.transcribe

            def transcribe(pcm):
                tr = real_transcribe(pcm)
                words_heard.append(tr.text)
                return tr

            daemon.stt.transcribe = transcribe
            spoken: list = []
            real_synth = tts.synth

            def synth(sentence):
                spoken.append(sentence)
                return real_synth(sentence)

            daemon.tts.synth = synth

            async def feed(pcm):
                for f in frames_of(pcm):
                    clock["t"] += FRAME_SAMPLES / SAMPLE_RATE
                    await daemon.process_frame(f)
                    if daemon._turn is not None and not daemon._turn.done():
                        await daemon.wait_turn()           # the user waits for the reply

            await daemon.control("resume", "ui")
            states: list = []
            notify = daemon.sm.on_change

            def on_change(src, dst, reason):
                states.append(dst.value)
                notify(src, dst, reason)

            daemon.sm.on_change = on_change
            started = time.perf_counter()
            await feed(np.concatenate([silence(0.5), clip(testdata, WAKE_CLIP), silence(0.4)]))
            for q in QUESTIONS:
                await feed(np.concatenate([clip(testdata, q), silence(1.2)]))
            await feed(np.concatenate([goodbye, silence(1.2)]))
            await feed(silence(10.6))                      # no answer: No
            await daemon.wait_turn()
            total = time.perf_counter() - started
            conversations = (await httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                                     base_url="http://127.0.0.1:8001").get("/conversations")).json()
            await client.aclose()
        result = {
            "model": model, "turns": daemon.counters["turns"], "counters": daemon.counters,
            "latencies": daemon.latencies, "words_heard": words_heard, "sentences_spoken": len(spoken),
            "spoken": spoken, "states": states, "saved_conversations": len(conversations.get("items", [])),
            "wall_seconds": round(total, 2),
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    result["temp_dir_removed"] = not os.path.exists(tmp)
    if not quiet:
        print(json.dumps(result, indent=2))
    if out_path:
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(result, f, indent=2)
    return result


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out")
    ap.add_argument("--idle-gate", action="store_true")
    ap.add_argument("--model", default=MODEL, help=f"installed Ollama model for the replies (default {MODEL})")
    a = ap.parse_args(argv)
    st = idle_gate(model=a.model) if a.idle_gate else ollama_state(a.model)
    if st != "idle":
        print(f"SKIPPED: Ollama is {st} (needs a running, idle Ollama with {a.model}; client use only).")
        return 3
    result = asyncio.run(run_demo(a.out, model=a.model))
    return 0 if result["turns"] >= 1 and result["saved_conversations"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
