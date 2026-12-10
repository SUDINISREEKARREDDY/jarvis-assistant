"""The live voice session (Run 6, S2): microphone → state machine → backend → speaker.

CODE ONLY so far: the engineer never runs it, nothing is installed by it, and in tests both devices are fakes
(the audio library stays blocked). The Product Owner starts it in the guided live session
(``voice/run_voice.sh --live``, see voice/LIVE_EVAL.md part B), which refuses unless ``preflight`` passes:
``JARVIS_VOICE_ALLOW_MICROPHONE=1``, the pinned live library installed by ``voice/live_setup.sh`` (checked from
its metadata and marker; the library itself is NOT imported here), the models and the backend's voice token.

* Activation: push-to-talk by default (Return opens one listening window, like a wake word would, and the
  utterance ends by voice-activity endpointing); the wake word "Hey JARVIS" only with ``activation`` set to
  ``wake_word`` or ``both``. A wake or a key press only opens a listening window; it never acts by itself.
* Hard Stop in every form: the web UI's Stop (``/voice/control`` → the daemon's command long-poll), the spoken
  "stop listening", and the key ``s``. All three close the microphone, flush the speaker and cancel the turn.
  Resume only by the UI or the key ``r``, never by voice.
* Echo: ``headphones`` (full duplex), or ``half_duplex`` for speakers: no utterance capture while speaking (the
  state machine), a raised wake threshold for barge-in, the reply ends only when the speaker has played out
  (the daemon waits for it), and input frames are dropped for ``guard_after_sentence_s`` afterwards.
* State is visible through the existing ``/voice/status`` (the daemon's status loop) and the macOS
  microphone indicator (the input stream is really closed when muted).
* Shutdown (key ``q``, end of input, SIGINT/SIGTERM): Stop, then the open voice session is ended and decided
  No (nothing is ever saved without an explicit yes), then the speaker and microphone are closed.
* Audio is RAM-only; this module writes nothing to disk and logs counts and states only.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
import threading
from pathlib import Path
from typing import AsyncIterator, Callable, Dict, List, Optional

from voice.backend_client import BackendError
from voice.state import State

log = logging.getLogger("jarvis.voice.live")

KEYS: Dict[str, str] = {"": "talk", "t": "talk", "s": "stop_listening", "x": "stop_speaking", "r": "resume",
                        "e": "end_conversation", "q": "quit"}
HELP = ("Keys (then Return): Return alone = talk · s = Stop listening (closes the microphone) · "
        "x = stop speaking · r = resume listening · e = end the conversation · q = quit")
MARKER = ".jarvis-live-setup"
REQUIREMENTS = Path(__file__).resolve().parent / "requirements-voice-live.txt"


class NoWake:
    """The wake detector when the wake word is off (push-to-talk only): never fires, loads no model."""

    def process(self, frame) -> float:
        return 0.0

    def reset(self) -> None:
        pass


def pinned_version(req_path: Path = REQUIREMENTS, library: str = "sounddevice") -> Optional[str]:
    for line in req_path.read_text().splitlines():
        if line.startswith(f"{library}=="):
            return line.split("==", 1)[1].split()[0].rstrip("\\").strip()
    return None


def _installed_version(library: str) -> Optional[str]:
    from importlib import metadata                     # reads the dist-info only; never imports the library

    try:
        return metadata.version(library)
    except metadata.PackageNotFoundError:
        return None


def preflight(cfg, *, prefix: str = sys.prefix, version_of: Callable[[str], Optional[str]] = _installed_version,
              token_reader: Optional[Callable[[], str]] = None, models_check=None) -> List[str]:
    """Everything that must hold before the live session may open a device. Returns the problems (empty = ok)."""
    from voice.audio_io import MicSource

    problems: List[str] = []
    if cfg.allow_microphone is not True:
        problems.append("JARVIS_VOICE_ALLOW_MICROPHONE=1 is not set (only for the Product Owner's live session)")
    want = pinned_version()
    if not os.path.isfile(os.path.join(prefix, MARKER)):
        problems.append("the live audio library was not installed by voice/live_setup.sh (marker missing)")
    have = version_of(MicSource.LIBRARY)
    if have is None or have != want:
        problems.append(f"the audio library must be the pinned version {want} (found {have or 'none'})")
    if models_check is not None:
        bad = models_check()
        if bad:
            problems.append(f"voice models missing or wrong ({len(bad)} problem(s)); run voice/run_voice.sh --check")
    if token_reader is not None:
        try:
            token_reader()
        except (OSError, PermissionError, ValueError):
            problems.append("the backend's voice token is unreadable: start the backend with JARVIS_VOICE_ENABLED=true")
    return problems


async def stdin_lines() -> AsyncIterator[str]:
    """Lines typed in the terminal (a daemon thread reads them, so a pending read never blocks shutdown)."""
    loop = asyncio.get_running_loop()
    q: "asyncio.Queue[Optional[str]]" = asyncio.Queue()

    def put(item: Optional[str]) -> None:
        try:
            loop.call_soon_threadsafe(q.put_nowait, item)
        except RuntimeError:                           # the loop is gone: the session already ended
            pass

    def reader() -> None:
        for line in sys.stdin:
            put(line)
        put(None)

    threading.Thread(target=reader, name="jarvis-voice-keys", daemon=True).start()
    while True:
        line = await q.get()
        if line is None:
            return
        yield line


class LiveSession:
    """Wires a ``MicSource``, a ``SpeakerSink`` and a ``VoiceDaemon`` (whose sink is the speaker) together."""

    def __init__(self, daemon, mic, speaker, *, cfg, status_interval_s: float = 2.0,
                 command_wait_s: float = 10.0) -> None:
        self.d, self.mic, self.speaker = daemon, mic, speaker
        self.status_interval_s, self.command_wait_s = status_interval_s, command_wait_s
        self.half_duplex = cfg.echo_mode == "half_duplex"
        self.guard_s = float(cfg.guard_after_sentence_s)
        self.push_to_talk = cfg.activation in ("push_to_talk", "both")
        self.counters: Dict[str, int] = {"frames": 0, "guard_dropped": 0, "keys": 0, "ignored_keys": 0}
        self.ready: Optional[asyncio.Event] = None
        self.stop_event: Optional[asyncio.Event] = None
        self.shut_down = False
        daemon.on_input = self.on_input

    def on_input(self, open_: bool) -> None:
        """The daemon opens the input on resume and closes it on Stop: the real stream follows."""
        if open_:
            self.mic.open()
        else:
            self.mic.close()

    async def handle_key(self, line: str) -> bool:
        """One typed line. False means quit."""
        action = KEYS.get(line.strip().lower())
        self.counters["keys"] += 1
        if action is None:
            self.counters["ignored_keys"] += 1
            return True
        if action == "quit":
            return False
        if action == "talk":
            if self.push_to_talk:
                await self.d.push_to_talk()
            else:
                self.counters["ignored_keys"] += 1
            return True
        await self.d.control(action, "hotkey")
        return True

    def request_stop(self) -> None:
        if self.stop_event is not None:
            self.stop_event.set()

    def _in_echo_guard(self) -> bool:
        """Half duplex: True for ``guard_s`` after the daemon left SPEAKING (the room still rings with our own
        voice). Read from the state machine's own transitions, so it does not depend on when frames arrive."""
        if not self.half_duplex or self.d.sm.state == State.SPEAKING:
            return False
        for t in reversed(self.d.sm.history[-8:]):
            if t.source == State.SPEAKING:
                return self.d.sm.clock() < t.at + self.guard_s
        return False

    async def _pump(self) -> None:
        while not self.stop_event.is_set():
            if not self.mic.is_open:
                await self.d.apply(self.d.sm.tick())
                await asyncio.sleep(0.05)
                continue
            frame = await asyncio.to_thread(self.mic.read)
            if frame is None:
                await asyncio.sleep(0)
                continue
            if self._in_echo_guard():
                frame.fill(0)
                self.counters["guard_dropped"] += 1
                continue
            self.counters["frames"] += 1
            await self.d.process_frame(frame)
            frame.fill(0)

    async def _keys(self, keys: AsyncIterator[str]) -> None:
        try:
            async for line in keys:
                if not await self.handle_key(line):
                    break
        finally:
            self.stop_event.set()

    async def run(self, keys: Optional[AsyncIterator[str]] = None, *, install_signals: bool = False,
                  start_listening: bool = False) -> None:
        loop = asyncio.get_running_loop()
        self.ready, self.stop_event = asyncio.Event(), asyncio.Event()
        sigs = (signal.SIGINT, signal.SIGTERM) if install_signals else ()
        for sig in sigs:
            loop.add_signal_handler(sig, self.stop_event.set)
        tasks: List[asyncio.Future] = []
        try:
            self.speaker.open()
            self.d._running = True
            tasks = [asyncio.ensure_future(self.d.status_loop(self.status_interval_s)),
                     asyncio.ensure_future(self.d.control_loop(self.command_wait_s)),
                     asyncio.ensure_future(self._pump())]
            if keys is not None:
                tasks.append(asyncio.ensure_future(self._keys(keys)))
            if start_listening:
                await self.d.control("resume", "hotkey")
            self.ready.set()
            await self.stop_event.wait()
        finally:
            for sig in sigs:
                loop.remove_signal_handler(sig)
            await self.shutdown(tasks)

    async def shutdown(self, tasks: List[asyncio.Future]) -> None:
        """Stop → end the open session with No → stop the loops → close the speaker and the microphone."""
        try:
            await self.d.control("stop_listening", "hotkey")       # mic closed, output flushed, turn cancelled
            sid, self.d.session_id = self.d.session_id, None
            if sid is not None:
                try:
                    r = await self.d.client.end(sid)
                    if r.get("state") == "ended" and r.get("question"):
                        await self.d.client.decide(sid, False)     # shutting down is never a yes
                except BackendError as e:
                    log.warning("session end at shutdown failed code=%s", e.code)
            try:
                await self.d.client.push_status(self.d.status())   # the UI sees "muted", microphone closed
            except BackendError:
                pass
        finally:
            self.d._running = False
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.d.wait_turn()
            self.d._clear_buffers()
            self.speaker.close()
            self.mic.close()
            self.shut_down = True
            log.info("live session closed frames=%d keys=%d", self.counters["frames"], self.counters["keys"])


__all__ = ["HELP", "KEYS", "LiveSession", "NoWake", "pinned_version", "preflight", "stdin_lines"]
