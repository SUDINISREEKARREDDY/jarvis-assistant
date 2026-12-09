"""The voice daemon: wake → listen → transcribe → stream a reply → speak, over the session API (plan §4.1–4.3).

Audio comes from an ``AudioSource`` (files in Run 4; the microphone only after the Product Owner's approval)
in 80 ms frames. Engines (wake, VAD, STT, TTS) are injected, so the whole loop runs in tests with fakes and
in the developer demo script with the real models on files.

Rules kept here:
* Wake only opens a listening window; it never acts by itself.
* Control words ("stop listening", "goodbye JARVIS", …) are matched by rules, never by the LLM.
* Stop (UI, hotkey, voice) closes the input, flushes the output, cancels the turn; resume is never by voice.
* Barge-in stops playback at once and cancels the backend turn (``POST /sessions/{id}/cancel``), so an
  interrupted reply is not kept.
* Saving needs an allowlisted spoken Yes inside 10 s (or the UI); everything else is No.
* Buffers are RAM-only and cleared after each utterance; no audio is written anywhere.
* Logs carry states, codes and timings only.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

import numpy as np

from voice.audio_io import SAMPLE_RATE, AudioSink, AudioSource
from voice.backend_client import BackendClient, BackendError
from voice.commands import REMEMBER_REPLY, Command, classify
from voice.ringbuffer import RingBuffer, UtteranceBuffer
from voice.state import Action, InvalidEvent, State, VoiceStateMachine
from voice.stt import filter_transcript, rms_dbfs
from voice.tts import SentenceSplitter, speakable
from voice.vad import CHUNK, Endpointer

log = logging.getLogger("jarvis.voice.daemon")

SPOKEN = {
    "not_caught": "Sorry, I didn't catch that.",
    "truncated": "That was a long one, so I stopped listening after thirty seconds.",
    "busy": "I'm busy with another reply. Please try again in a moment.",
    "model": "I can't get an answer from the language model right now.",
    "backend": "I can't reach the assistant right now.",
    "error": "Sorry, something went wrong.",
    "too_long": "That message is too long for me.",
    "saved": "Saved.",
    "not_saved": "Okay, I didn't save it.",
    "save_failed": "I couldn't save it. Nothing was saved.",
}
AGENT_CONFIRM_REFUSED = "I can't do that by voice yet."
_BUSY = {"session_busy", "busy", "conversation_busy", "too_many_sessions", "voice_busy"}
_MODEL = {"ollama_unavailable", "ollama_timeout", "ollama_error", "ollama_bad_response", "model_not_found",
          "context_overflow"}
_RESTART = {"session_not_found", "session_ended", "session_full"}
SEED_CHUNKS = 10                       # ~320 ms of audio before the detected speech start


def chime(sample_rate: int = 24000, seconds: float = 0.2) -> np.ndarray:
    t = np.arange(int(sample_rate * seconds)) / sample_rate
    env = np.minimum(1.0, np.minimum(t, seconds - t) * 40)
    return (0.2 * np.sin(2 * np.pi * 880 * t) * env).astype(np.float32)


class VoiceDaemon:
    def __init__(self, cfg, *, client: BackendClient, wake, vad, stt, tts, sink: AudioSink,
                 clock: Callable[[], float] = time.monotonic,
                 on_input: Optional[Callable[[bool], None]] = None,
                 perf: Callable[[], float] = time.perf_counter) -> None:
        self.cfg = cfg
        self.client = client
        self.wake_engine, self.vad, self.stt, self.tts, self.sink = wake, vad, stt, tts, sink
        self.clock, self.perf = clock, perf
        self.on_input = on_input
        self.sm = VoiceStateMachine.from_config(cfg, clock, on_change=self._on_change)
        self.endpointer = Endpointer(threshold=cfg.vad_threshold, silence_ms=cfg.endpoint_silence_ms)
        self.preroll = RingBuffer(int(cfg.preroll_s * SAMPLE_RATE))
        self.utt = UtteranceBuffer(cfg.max_utterance_s)
        self._recent: List[np.ndarray] = []
        self._pending = np.zeros(0, dtype=np.int16)
        self._capturing = False
        self.session_id: Optional[str] = None
        self._turn: Optional[asyncio.Task] = None
        self.input_open = False
        self.seq = 0
        self._changed = asyncio.Event()
        self._speech_end_at: Optional[float] = None
        self.latencies: List[Dict[str, float]] = []     # end of speech → first audio, per reply (seconds)
        self.counters: Dict[str, int] = {"turns": 0, "barge_ins": 0, "saves_yes": 0, "saves_no": 0,
                                         "not_caught": 0, "errors": 0, "cancels": 0, "tools": 0}
        self._running = False

    # ------------------------------------------------------------------ status
    def _on_change(self, src: State, dst: State, reason: str) -> None:
        self.seq += 1
        log.info("state %s -> %s (%s)", src.value, dst.value, reason.split(":")[0])
        self._changed.set()

    def status(self) -> Dict[str, Any]:
        st = self.sm.state
        return {
            "state": st.value, "mic_open": self.input_open, "speaking": st == State.SPEAKING,
            "echo_mode": self.cfg.echo_mode, "wake_engine": "openwakeword",
            "wake_threshold": float(self.sm.current_wake_threshold), "stt_engine": self.cfg.stt_engine,
            "tts_engine": self.cfg.tts_engine,
            "tts_voice": self.cfg.tts_voice if self.cfg.tts_engine == "kokoro" else self.cfg.say_voice,
            "error": self.sm.last_error if st == State.ERROR else None,
            "awaiting": "save" if st == State.AWAITING_CONFIRMATION else None,
            "seq": self.seq,
        }

    # ------------------------------------------------------------------ actions
    async def apply(self, actions: List[Action]) -> None:
        for a in actions:
            if a == Action.OPEN_INPUT:
                self._set_input(True)
            elif a == Action.CLOSE_INPUT:
                self._set_input(False)
            elif a == Action.FLUSH_OUTPUT:
                self.sink.flush()
            elif a == Action.CLEAR_BUFFERS:
                self._clear_buffers()
            elif a == Action.CANCEL_TURN:
                await self._cancel_turn()
            elif a == Action.PLAY_CHIME:
                self.sink.play(chime(), 24000)
            elif a == Action.SAY_NOT_CAUGHT:
                self.counters["not_caught"] += 1
                await self._say_fixed("not_caught")
            elif a == Action.SAY_TRUNCATED:
                await self._say_fixed("truncated")
            elif a in (Action.DECIDE_SAVE_YES, Action.DECIDE_SAVE_NO):
                await self._decide(a == Action.DECIDE_SAVE_YES)

    def _set_input(self, open_: bool) -> None:
        if self.input_open == open_:
            return
        self.input_open = open_
        if self.on_input is not None:
            self.on_input(open_)                        # really opens/closes the source
        self._changed.set()

    def _clear_buffers(self) -> None:
        self.utt.clear()
        self.preroll.clear()
        for r in self._recent:
            r.fill(0)
        self._recent.clear()
        self._pending = np.zeros(0, dtype=np.int16)
        self._capturing = False
        self.endpointer.reset()
        self.vad.reset()
        self.wake_engine.reset()

    async def _cancel_turn(self) -> None:
        t, self._turn = self._turn, None
        if self.session_id is not None and t is not None and not t.done():
            self.counters["cancels"] += 1
            try:
                await self.client.cancel(self.session_id)     # the backend drops the turn
            except BackendError as e:
                log.warning("cancel failed code=%s", e.code)
        if t is not None and not t.done() and t is not asyncio.current_task():
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)

    # ------------------------------------------------------------------ control (UI / hotkey)
    async def control(self, action: str, source: str = "ui") -> None:
        try:
            if action == "stop_listening":
                await self.apply(self.sm.stop(source))
            elif action == "resume":
                await self.apply(self.sm.enable(source))
            elif action == "stop_speaking":
                if self.sm.state in (State.SPEAKING, State.THINKING):
                    self.counters["barge_ins"] += 1
                await self.apply(self.sm.barge_in(source))
            elif action == "end_conversation":
                if self.sm.state in (State.SPEAKING, State.THINKING):
                    await self.apply(self.sm.barge_in(source))
                if self.sm.state not in (State.MUTED, State.AWAITING_CONFIRMATION):
                    self._start_turn(self._end_flow())
            else:
                log.warning("unknown control action ignored")
        except InvalidEvent:
            log.info("control %s ignored in state %s", action, self.sm.state.value)

    # ------------------------------------------------------------------ audio
    async def process_frame(self, frame: np.ndarray) -> None:
        """One 80 ms frame of int16 audio at 16 kHz."""
        if not self.input_open:
            return
        await self.apply(self.sm.tick())
        self.preroll.write(frame)
        if self.sm.wake_active:
            score = float(self.wake_engine.process(frame))
            if self.sm.state == State.SPEAKING and score >= self.sm.current_wake_threshold:
                self.counters["barge_ins"] += 1
            acts = self.sm.wake(score)
            if acts:
                await self.apply(acts)
                return
        if self.sm.state in (State.LISTENING, State.ENDPOINTING, State.FOLLOW_UP, State.AWAITING_CONFIRMATION):
            await self._vad_frame(frame)
        elif self._pending.size:
            self._pending = np.zeros(0, dtype=np.int16)
        await self.apply(self.sm.tick())

    async def _vad_frame(self, frame: np.ndarray) -> None:
        buf = np.concatenate([self._pending, np.asarray(frame, dtype=np.int16)])
        n = buf.size // CHUNK
        self._pending = buf[n * CHUNK:].copy()
        for i in range(n):
            chunk = buf[i * CHUNK:(i + 1) * CHUNK]
            prob = self.vad.chunk_prob(chunk.astype(np.float32) / 32768.0)
            ev = self.endpointer.feed(prob)
            if self._capturing:
                self.utt.append(chunk)
            else:
                self._recent.append(chunk.copy())
                if len(self._recent) > SEED_CHUNKS:
                    self._recent.pop(0).fill(0)
            if ev == "speech_start" and not self._capturing:
                self._capturing = True
                for r in self._recent:
                    self.utt.append(r)
                    r.fill(0)
                self._recent.clear()
                if self.sm.state in (State.LISTENING, State.FOLLOW_UP):
                    await self.apply(self.sm.speech_start())
            if self._capturing and (ev == "speech_end" or self.utt.full):
                buf.fill(0)
                await self._utterance_done(truncated=self.utt.full and ev != "speech_end")
                return
        buf.fill(0)

    async def _transcribe(self, pcm: np.ndarray):
        level = rms_dbfs(pcm)
        try:
            tr = await asyncio.wait_for(asyncio.to_thread(self.stt.transcribe, pcm),
                                        timeout=self.cfg.transcribe_timeout_s)
        except asyncio.TimeoutError:
            log.warning("transcription timed out")
            return "", None
        words = filter_transcript(tr.text, tr.confidence, level, min_confidence=self.cfg.stt_min_confidence)
        return words, tr.confidence

    async def _utterance_done(self, truncated: bool) -> None:
        pcm = self.utt.view().copy()
        self.utt.clear()
        self._capturing = False
        self.endpointer.reset()
        self.vad.reset()
        try:
            if self.sm.state == State.AWAITING_CONFIRMATION:
                words, conf = await self._transcribe(pcm)
                if self.sm.state != State.AWAITING_CONFIRMATION:     # Stop or timeout meanwhile
                    return
                yes, acts = self.sm.confirmation_answer(words, conf)
                await self.apply(acts)
                return
            if self.sm.state != State.ENDPOINTING:
                return
            self._speech_end_at = self.perf()
            await self.apply(self.sm.speech_end(truncated=truncated))
            words, conf = await self._transcribe(pcm)
            if self.sm.state != State.TRANSCRIBING:
                return
            acts = self.sm.transcript(words, conf)
            await self.apply(acts)
            if self.sm.state == State.THINKING:
                await self._handle_words(words)
        finally:
            pcm.fill(0)

    async def _handle_words(self, words: str) -> None:
        cmd = classify(words)
        if cmd == Command.STOP_LISTENING:
            await self.apply(self.sm.stop("voice"))
        elif cmd == Command.STOP_SPEAKING:
            await self.apply(self.sm.barge_in("voice"))
        elif cmd == Command.END_CONVERSATION:
            self._start_turn(self._end_flow())
        elif cmd == Command.REMEMBER_REFUSED:
            self._start_turn(self._fixed_reply(REMEMBER_REPLY))
        else:
            self._start_turn(self._agent_or_chat(words))

    async def _agent_or_chat(self, words: str) -> None:
        """Run 5: ask the backend agent first. A tool result is spoken (its speech is generic on failure, never
        raw error text) and creates no conversation; "chat", or any agent error, continues as a streamed chat
        turn exactly as before."""
        try:
            res = await self.client.agent(words)
        except BackendError as e:
            log.info("agent unavailable code=%s; chat", e.code)
            res = {"kind": "chat"}
        kind = res["kind"]
        if kind == "tool":
            self.counters["tools"] += 1
            await self._fixed_reply(res["speech"])
        elif kind == "confirm":                   # reserved for Tier 3; never acted on by voice in this build
            await self._fixed_reply(AGENT_CONFIRM_REFUSED)
        elif kind == "control":
            name = res["name"]
            if name == "stop_listening":
                await self.apply(self.sm.stop("voice"))
            elif name == "stop_speaking":
                await self.apply(self.sm.barge_in("voice"))
            elif name == "end_conversation":
                await self._end_flow()
            else:                                 # remember_refused and anything unknown: refuse, never act
                await self._fixed_reply(REMEMBER_REPLY)
        else:
            await self._chat_turn(words)

    def _start_turn(self, coro: Awaitable[None]) -> None:
        self._turn = asyncio.ensure_future(coro)

    async def wait_turn(self) -> None:
        t = self._turn
        if t is not None:
            await asyncio.gather(t, return_exceptions=True)

    # ------------------------------------------------------------------ speaking
    async def _speak(self, sentence: str, *, reply: bool) -> bool:
        """Synthesise and play one sentence. False if the reply was interrupted meanwhile."""
        s = speakable(sentence)
        if not s.strip():
            return True
        audio, sr = await asyncio.to_thread(self.tts.synth, s)
        if reply:
            if self.sm.state == State.THINKING:
                await self.apply(self.sm.reply_started())
                if self._speech_end_at is not None:
                    self.latencies.append({"end_of_speech_to_first_audio_s": round(self.perf() - self._speech_end_at, 3)})
                    self._speech_end_at = None
            if self.sm.state != State.SPEAKING:
                return False
        elif self.sm.state == State.MUTED:
            return False
        await asyncio.to_thread(self.sink.play, audio, sr)
        return True

    async def _say_fixed(self, key: str) -> None:
        await self._speak(SPOKEN[key], reply=False)

    async def _fixed_reply(self, sentence: str) -> None:
        if await self._speak(sentence, reply=True):
            await self.apply(self.sm.reply_done())

    async def _ensure_session(self) -> str:
        if self.session_id is None:
            self.session_id = await self.client.create_session()
        return self.session_id

    async def _chat_turn(self, words: str) -> None:
        try:
            for attempt in (1, 2):
                try:
                    await self._stream_reply(await self._ensure_session(), words)
                    return
                except BackendError as e:
                    if attempt == 1 and e.code in _RESTART:
                        log.info("session gone code=%s; starting a new one", e.code)
                        self.session_id = None
                        continue
                    raise
        except BackendError as e:
            await self._fail(e.code)

    async def _stream_reply(self, sid: str, words: str) -> None:
        splitter = SentenceSplitter()
        async for event, data in self.client.chat_stream(sid, words):
            if event == "delta":
                for s in splitter.feed(str(data.get("text", ""))):
                    if not await self._speak(s, reply=True):
                        return
            elif event == "done":
                self.counters["turns"] += 1
                for s in splitter.flush():
                    if not await self._speak(s, reply=True):
                        return
                if self.sm.state in (State.SPEAKING, State.THINKING):
                    await self.apply(self.sm.reply_done())
                return
            elif event == "error":
                raise BackendError(int(data.get("status", 500)), str(data.get("code", "error")))
            elif event == "cancelled":
                return

    async def _end_flow(self) -> None:
        try:
            if self.session_id is None:
                await self.apply(self.sm.end_conversation())
                return
            r = await self.client.end(self.session_id)
            if r.get("state") != "ended" or not r.get("question"):
                self.session_id = None                       # zero turns: discarded, nothing asked
                await self.apply(self.sm.end_conversation())
                return
            if self.sm.state == State.THINKING:
                await self.apply(self.sm.reply_started())
            try:
                spoken = await self._speak(str(r["question"]), reply=False)
            except asyncio.CancelledError:
                spoken = False                               # barge-in / Stop while asking: that is a No
                raise
            finally:
                if not spoken or self.sm.state == State.MUTED:
                    await asyncio.shield(self._decide(False, speak=False))
            if self.session_id is None:                      # decided No above
                return
            await self.apply(self.sm.ask_confirmation("save"))
        except BackendError as e:
            await self._fail(e.code)

    async def _decide(self, save: bool, *, speak: bool = True) -> None:
        sid, self.session_id = self.session_id, None
        if sid is None:
            return
        self.counters["saves_yes" if save else "saves_no"] += 1
        try:
            r = await self.client.decide(sid, save)
            ok = bool(r.get("saved")) if save else True
        except BackendError as e:
            log.warning("decision failed code=%s", e.code)
            ok = False
        if speak and self.sm.state != State.MUTED:
            await self._say_fixed(("saved" if ok else "save_failed") if save else "not_saved")

    async def _fail(self, code: str) -> None:
        self.counters["errors"] += 1
        log.warning("turn failed code=%s", code)
        key = ("busy" if code in _BUSY else "model" if code in _MODEL else "backend"
               if code == "backend_unreachable" else "too_long" if code == "message_too_long" else "error")
        if code in _RESTART:
            self.session_id = None
        await self.apply(self.sm.error(code))
        if self.sm.state == State.ERROR:
            await self._say_fixed(key)

    # ------------------------------------------------------------------ loops
    async def status_loop(self, interval_s: float = 2.0) -> None:
        """Push the status on every change and as a heartbeat every ``interval_s``."""
        while self._running:
            try:
                await self.client.push_status(self.status())
            except BackendError as e:
                log.debug("status push failed code=%s", e.code)
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), interval_s)
            except asyncio.TimeoutError:
                pass

    async def control_loop(self, wait_s: float = 10.0) -> None:
        while self._running:
            try:
                for action in await self.client.commands(wait_s):
                    await self.control(action, "ui")
            except BackendError as e:
                log.debug("command poll failed code=%s", e.code)
                await asyncio.sleep(1.0)

    async def run(self, source: AudioSource, *, realtime: bool = True,
                  frame_hook: Optional[Callable[[int], Awaitable[None]]] = None) -> None:
        """Feed ``source`` frame by frame; the status and control loops run alongside."""
        self._running = True
        loops = [asyncio.ensure_future(self.status_loop()), asyncio.ensure_future(self.control_loop())]
        try:
            for i, frame in enumerate(source.frames()):
                if frame_hook is not None:
                    await frame_hook(i)
                await self.process_frame(frame)
                await asyncio.sleep(0.08 if realtime else 0)
        finally:
            self._running = False
            await self._cancel_turn()
            for t in loops:
                t.cancel()
            await asyncio.gather(*loops, return_exceptions=True)
            self._clear_buffers()


def main() -> int:                                          # pragma: no cover - live use needs approval
    """Live entry point (``voice/run_voice.sh``). Refuses unless the microphone was explicitly allowed."""
    from voice.audio_io import MicSource, MicrophoneNotAllowed
    from voice.config import load_config

    cfg = load_config()
    logging.basicConfig(level=cfg.log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        MicSource(allow_microphone=cfg.allow_microphone)
    except MicrophoneNotAllowed:
        print("Voice daemon not started: microphone use is not enabled (JARVIS_VOICE_ALLOW_MICROPHONE=1 "
              "is required, after the approved macOS permission step). See docs/VOICE.md.")
        return 2
    print("Live microphone mode is prepared but not part of this build's approved scope. See voice/LIVE_EVAL.md.")
    return 2


if __name__ == "__main__":                                  # pragma: no cover
    raise SystemExit(main())
