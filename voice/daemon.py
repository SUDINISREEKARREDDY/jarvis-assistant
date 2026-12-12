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
LATENCIES_MAX = 200                    # replies whose latency is kept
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
                try:
                    self.sink.play(chime(), 24000)
                except Exception as e:                       # a broken speaker must not end the daemon
                    log.warning("chime failed type=%s", type(e).__name__)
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
                if self.sm.state in (State.SPEAKING, State.THINKING, State.ERROR):
                    await self.apply(self.sm.barge_in(source))
                if self.sm.state not in (State.MUTED, State.AWAITING_CONFIRMATION):
                    self._start_turn(self._end_flow())
            else:
                log.warning("unknown control action ignored")
        except InvalidEvent:
            log.info("control %s ignored in state %s", action, self.sm.state.value)

    async def push_to_talk(self) -> None:
        """Run 6: a push-to-talk key press opens one listening window, exactly as a detected wake word does (the
        same transition and hooks); it never acts by itself. While a reply is playing it barges in first. Muted
        stays muted (resume is a separate, explicit action)."""
        if self.sm.state in (State.SPEAKING, State.THINKING):
            await self.control("stop_speaking", "hotkey")
        if self.sm.state == State.STANDBY:
            await self.apply(self.sm.wake(1.0))

    async def _await_playback(self) -> None:
        """Run 6: with a real speaker the reply has only been QUEUED when the last sentence is handed over; wait
        until it has played out (or a barge-in/Stop flushed it) before the follow-up window or the save window
        starts. Sinks without ``wait_drained`` (memory, null) return at once, as before."""
        wait = getattr(self.sink, "wait_drained", None)
        if wait is not None:
            await asyncio.to_thread(wait, 120.0)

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
        if self.sm.state in (State.LISTENING, State.ENDPOINTING, State.FOLLOW_UP, State.AWAITING_CONFIRMATION,
                             State.ERROR):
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
                if self.sm.state in (State.LISTENING, State.FOLLOW_UP, State.ERROR):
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
        except Exception as e:                               # type only, never the message; "I didn't catch that"
            log.error("transcription failed type=%s", type(e).__name__)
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
            if self.sm.state == State.ERROR:
                words, conf = await self._transcribe(pcm)
                unsure = conf is not None and conf < self.cfg.stt_min_confidence      # as in sm.transcript
                await self._error_command("" if unsure else words)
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

    async def _error_command(self, words: str) -> None:
        """Run 9: speech during the error hold. Only the three control commands count; anything else is ignored (no
        reply, no agent, no "I didn't catch that"). Stop listening counts even if the hold has just ended."""
        self.sm.error_speech_done()
        cmd = classify(words)
        if cmd == Command.STOP_LISTENING:
            await self.apply(self.sm.stop("voice"))
        elif self.sm.state != State.ERROR:
            return
        elif cmd == Command.STOP_SPEAKING:
            await self.apply(self.sm.barge_in("voice"))
        elif cmd == Command.END_CONVERSATION:
            await self.apply(self.sm.barge_in("voice"))      # silences the error notice first
            self._start_turn(self._end_flow())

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
        self._turn = asyncio.ensure_future(self._guarded(coro))

    async def _guarded(self, coro: Awaitable[None]) -> None:
        """Run 8: an unexpected failure in a turn (speech output, the speaker) ends that turn, not the daemon: the
        backend turn is cancelled (an unheard reply is not kept), then error -> standby. Type only in the log."""
        try:
            await coro
        except Exception as e:
            log.error("turn failed type=%s", type(e).__name__)
            await self._cancel_turn()
            await self._fail("speech_failed")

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
                    del self.latencies[:-LATENCIES_MAX]      # bounded: the daemon may run for days
                    self._speech_end_at = None
            if self.sm.state != State.SPEAKING:
                return False
        elif self.sm.state == State.MUTED:
            return False
        await asyncio.to_thread(self.sink.play, audio, sr)
        return True

    async def _say_fixed(self, key: str) -> None:
        """A short notice. If it cannot be spoken, the conversation goes on without it."""
        try:
            await self._speak(SPOKEN[key], reply=False)
        except Exception as e:
            log.error("notice not spoken type=%s", type(e).__name__)

    async def _fixed_reply(self, sentence: str) -> None:
        if await self._speak(sentence, reply=True):
            await self._await_playback()
            if self.sm.state in (State.SPEAKING, State.THINKING):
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
                await self._await_playback()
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
            spoken = False                                   # not asked aloud (barge-in, Stop, a failure) = No
            try:
                spoken = await self._speak(str(r["question"]), reply=False)
            finally:
                if not spoken or self.sm.state == State.MUTED:
                    await asyncio.shield(self._decide(False, speak=False))
            if self.session_id is None:                      # decided No above
                return
            await self._await_playback()                     # the 10 s answer window starts after the question
            if self.sm.state == State.MUTED or self.session_id is None:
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


def configure_logging(level: str) -> None:
    """One stderr handler on JARVIS's own ``jarvis.voice`` logger (idempotent), never on the root logger: httpx logs
    every request URL at INFO, and those URLs hold session ids (Run 8, W2). Other libraries keep Python's default
    (warnings only)."""
    root = logging.getLogger("jarvis.voice")
    root.setLevel(level)
    if not any(getattr(h, "_jarvis", False) for h in root.handlers):
        handler = logging.StreamHandler()
        handler._jarvis = True  # type: ignore[attr-defined]
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        root.addHandler(handler)
    root.propagate = False


def main(argv: Optional[List[str]] = None) -> int:          # pragma: no cover - live use needs the PO's session
    """Live entry point (``voice/run_voice.sh --live``, Run 6). Refuses unless ``voice.live.preflight`` passes
    (JARVIS_VOICE_ALLOW_MICROPHONE=1, the pinned live library, the models, the backend's voice token) AND the
    operator types YES. Then: microphone + speaker + this daemon + the backend client (``voice.live``)."""
    import argparse

    from voice.audio_io import MicSource, SpeakerSink
    from voice.backend_client import default_token_path, read_token
    from voice.check_models import check
    from voice.config import load_config
    from voice.live import HELP, LiveSession, NoWake, preflight, stdin_lines

    p = argparse.ArgumentParser(prog="voice/run_voice.sh --live", description="The live voice daemon.")
    p.add_argument("--echo", choices=("headphones", "speakers"), default=None,
                   help="headphones (default) or speakers (half duplex: no self-listening while speaking)")
    p.add_argument("--activation", choices=("push_to_talk", "wake_word", "both"), default=None,
                   help="push_to_talk (default: Return opens a listening window), wake_word or both")
    args = p.parse_args(argv)
    overrides: Dict[str, Any] = {}
    if args.echo:
        overrides["echo_mode"] = "half_duplex" if args.echo == "speakers" else "headphones"
    if args.activation:
        overrides["activation"] = args.activation
    cfg = load_config(**overrides)
    configure_logging(cfg.log_level)
    token_path = cfg.token_file or default_token_path()
    problems = preflight(cfg, token_reader=lambda: read_token(token_path),
                         models_check=lambda: check(cfg.models, quick=True))
    if problems:
        print("Live voice not started:")
        for x in problems:
            print(" -", x)
        print("See voice/LIVE_EVAL.md (part B).")
        return 2
    mic = MicSource(allow_microphone=cfg.allow_microphone)
    speaker = SpeakerSink(allow_audio=cfg.allow_microphone)
    print("This opens the MICROPHONE and the SPEAKER. Nothing is recorded to disk.")
    print(f"Echo: {cfg.echo_mode}. Activation: {cfg.activation}. Stop at any time: key s, the web UI's Stop, "
          "or say 'stop listening'.")
    if input("Type YES to start: ").strip() != "YES":
        print("Not started.")
        return 2
    from voice.stt import make_stt
    from voice.tts import make_tts
    from voice.vad import SileroVAD
    from voice.wake import OpenWakeWordDetector

    wake = OpenWakeWordDetector(cfg.models / "oww") if cfg.activation in ("wake_word", "both") else NoWake()
    stt = make_stt(cfg)
    client = BackendClient(cfg.backend_url, token=read_token(token_path), timeout_s=cfg.request_timeout_s)
    daemon = VoiceDaemon(cfg, client=client, wake=wake, vad=SileroVAD(cfg.models / "vad" / "silero_vad.onnx"),
                         stt=stt, tts=make_tts(cfg), sink=speaker)
    session = LiveSession(daemon, mic, speaker, cfg=cfg)
    print(HELP)
    print("Muted until you press r (or Resume in the web UI).")

    async def go() -> None:
        try:
            await session.run(stdin_lines(), install_signals=True)
        finally:
            await client.aclose()

    try:
        asyncio.run(go())
    finally:
        mic.close()                                           # the macOS microphone indicator turns off
        speaker.close()
        close = getattr(stt, "close", None)
        if close:
            close()
    print("Stopped. Counts:", {k: v for k, v in daemon.counters.items()})
    return 0


if __name__ == "__main__":                                  # pragma: no cover
    raise SystemExit(main())
