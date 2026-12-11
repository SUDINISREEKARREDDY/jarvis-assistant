"""Developer demo (Run 4, M3): one real voice conversation on FILES, end to end. Not part of the daemon.

    voice-env/bin/python -m voice.demo_file_conversation [--out results.json] [--idle-gate] [--model NAME]
                                                         [--passthrough] [--extra-question TEXT]

* Input: Phase 0 synthetic clips (read-only, JARVIS_VOICE_TESTDATA, default voice-scratch/audio): a natural
  "Hey Jarvis" clip, then two questions; "goodbye JARVIS" is synthesised in RAM; then silence (= No, so
  nothing is saved). No microphone; nothing is played aloud (MemorySink); no audio file is written.
* Pipeline: real openWakeWord, Silero VAD, Parakeet, Kokoro; the real JARVIS backend in-process (ASGI, no
  port) with a temporary database that is deleted afterwards; the real local Ollama, client use only. The reply
  model is qwen3:4b unless ``--model`` (Run 7) names another installed one.
* Measures per reply: end of speech → first synthesised audio ready (seconds, wall clock).
* Run 8: the daemon reaches the in-process backend through ``StreamingASGITransport``, which hands each response
  chunk over as the backend sends it, as the real socket does (httpx's ``ASGITransport`` delivers a body only at
  its end, which hid streaming in earlier demos). ``--passthrough`` lists the reply model in
  ``stream_passthrough_models`` (E7: sentence streaming; only for a model known not to reason).
  ``--extra-question TEXT`` synthesises one more question in RAM (like "goodbye") and asks it after the clips, so a
  reply of several sentences is measured too (at most 120 characters; nothing is written).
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
from typing import AsyncIterator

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


class _BodyStream(httpx.AsyncByteStream):
    def __init__(self, queue: "asyncio.Queue", task: "asyncio.Task") -> None:
        self._queue, self._task = queue, task

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            chunk = await self._queue.get()
            if chunk is None:
                return
            yield chunk

    async def aclose(self) -> None:
        if not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass


class StreamingASGITransport(httpx.AsyncBaseTransport):
    """Dev/test only: like ``httpx.ASGITransport`` but each ``http.response.body`` chunk is delivered at once."""

    def __init__(self, app) -> None:
        self.app = app

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": request.method,
            "scheme": request.url.scheme, "path": request.url.path, "raw_path": request.url.raw_path.split(b"?")[0],
            "query_string": request.url.query, "root_path": "",
            "headers": [(k.lower(), v) for k, v in request.headers.raw],
            "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8001),
        }
        sent_body = False
        disconnected = asyncio.Event()
        queue: asyncio.Queue = asyncio.Queue()
        started: asyncio.Future = asyncio.get_running_loop().create_future()

        async def receive():
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": body, "more_body": False}
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                started.set_result(message)
            elif message["type"] == "http.response.body":
                if message.get("body"):
                    await queue.put(message["body"])
                if not message.get("more_body", False):
                    await queue.put(None)

        async def run():
            try:
                await self.app(scope, receive, send)
            except Exception as exc:                       # surface app errors to the waiting client
                if not started.done():
                    started.set_exception(exc)
            finally:
                disconnected.set()
                await queue.put(None)
                if not started.done():
                    started.set_exception(RuntimeError("app sent no response"))

        task = asyncio.create_task(run())
        start = await started
        return httpx.Response(start["status"], headers=start.get("headers", []), stream=_BodyStream(queue, task),
                              request=request)


async def run_demo(out_path: str | None, *, ollama_transport=None, quiet: bool = False, model: str = MODEL,
                   passthrough: bool = False, extra_question: str | None = None) -> dict:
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
    extra = None
    if extra_question:
        extra_f, extra_sr = tts.synth(extra_question[:120])
        extra = to_int16(resample_linear(extra_f, extra_sr, SAMPLE_RATE))

    tmp = tempfile.mkdtemp(prefix="jarvis-voice-demo-")
    os.chmod(tmp, 0o700)
    try:
        db = os.path.join(os.path.realpath(tmp), "data", "jarvis.db")
        app = create_app(Settings(db_path=db, voice_enabled=True, primary_model=model, fallback_model=None,
                                  request_timeout=120, stream_passthrough_models=(model,) if passthrough else ()),
                         transport=ollama_transport)
        async with app.router.lifespan_context(app):
            client = BackendClient("http://127.0.0.1:8001", token=app.state.voice.token,
                                   transport=StreamingASGITransport(app), timeout_s=150)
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
            if extra is not None:
                await feed(np.concatenate([extra, silence(1.2)]))
            await feed(np.concatenate([goodbye, silence(1.2)]))
            await feed(silence(10.6))                      # no answer: No
            await daemon.wait_turn()
            total = time.perf_counter() - started
            conversations = (await httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                                     base_url="http://127.0.0.1:8001").get("/conversations")).json()
            await client.aclose()
        result = {
            "model": model, "passthrough": passthrough, "extra_question": extra_question,
            "turns": daemon.counters["turns"], "counters": daemon.counters,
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
    ap.add_argument("--passthrough", action="store_true",
                    help="Run 8 (E7): stream the reply sentence by sentence (only for a model that does not reason)")
    ap.add_argument("--extra-question", help="one more question, synthesised in RAM (max 120 characters)")
    a = ap.parse_args(argv)
    if a.extra_question is not None and not 0 < len(a.extra_question) <= 120:
        ap.error("--extra-question must be 1-120 characters")
    st = idle_gate(model=a.model) if a.idle_gate else ollama_state(a.model)
    if st != "idle":
        print(f"SKIPPED: Ollama is {st} (needs a running, idle Ollama with {a.model}; client use only).")
        return 3
    result = asyncio.run(run_demo(a.out, model=a.model, passthrough=a.passthrough, extra_question=a.extra_question))
    return 0 if result["turns"] >= 1 and result["saved_conversations"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
