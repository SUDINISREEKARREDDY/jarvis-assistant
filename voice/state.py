"""The voice conversation state machine of plan §4.3, as pure logic.

No audio, no I/O, no threads: the conversation loop feeds it events and carries
out the returned actions. Time comes from an injected clock (seconds, float), so
every timeout is testable.

States and timeouts (plan §4.3):
  muted                 — startup default; Stop control. Leaves only by UI click or hotkey (never by voice).
  standby               — listening for "Hey JARVIS" only.
  wake_detected  0.2 s  — the chime; a wake event NEVER triggers an action by itself (decision D1).
  listening      6 s    — waiting for speech; none → standby.
  endpointing    30 s   — speech in progress; 700 ms of silence or the 30 s cap ends it.
  transcribing   5 s    — STT; empty or low confidence → standby ("Sorry, I didn't catch that").
  thinking              — the turn was sent; first sentence → speaking.
  speaking              — reply audio; done → follow_up; barge-in → listening / standby.
  follow_up      8 s    — speech continues the conversation without a wake word; else standby.
  awaiting_confirmation 10 s → No — only the exact allowlisted phrases count as Yes (decision D12).
  error          3 s    — then standby. "Stop listening", "stop" and "goodbye" are heard here too (Run 9); anything
                          else that is said is ignored. Speech that has begun may finish (at most 3 s more).

Stop (UI, hotkey, voice command, API) always goes to ``muted`` and returns the
actions CLOSE_INPUT (the input stream is really closed), FLUSH_OUTPUT and
CANCEL_TURN. Resuming from ``muted`` needs the UI or the hotkey.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, List, Optional, Tuple


class State(str, Enum):
    MUTED = "muted"
    STANDBY = "standby"
    WAKE_DETECTED = "wake_detected"
    LISTENING = "listening"
    ENDPOINTING = "endpointing"
    TRANSCRIBING = "transcribing"
    THINKING = "thinking"
    SPEAKING = "speaking"
    FOLLOW_UP = "follow_up"
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    ERROR = "error"


class Action(str, Enum):
    OPEN_INPUT = "open_input"          # open the audio input stream
    CLOSE_INPUT = "close_input"        # really close it (Stop / mute)
    PLAY_CHIME = "play_chime"
    FLUSH_OUTPUT = "flush_output"      # stop playback now, drop queued sentences
    CANCEL_TURN = "cancel_turn"        # POST /sessions/{id}/cancel
    CLEAR_BUFFERS = "clear_buffers"    # zero the utterance/pre-roll buffers
    SAY_NOT_CAUGHT = "say_not_caught"  # "Sorry, I didn't catch that."
    SAY_TRUNCATED = "say_truncated"    # the 30 s cap cut the utterance
    DECIDE_SAVE_NO = "decide_save_no"
    DECIDE_SAVE_YES = "decide_save_yes"


STOP_SOURCES = ("ui", "hotkey", "voice", "api")
ERROR_SPEECH_GRACE_S = 3.0                        # the error hold waits this long for speech that has begun
HISTORY_MAX = 200                                  # transitions kept for diagnosis
RESUME_SOURCES = ("ui", "hotkey")                 # never "voice" (plan §4.1)
BARGE_SOURCES = ("wake", "ui", "hotkey", "voice")

# Spoken save confirmation (plan §4.3, decision D12): the WHOLE utterance must be one of these.
YES_PHRASES = frozenset({"yes", "yes save it", "save it", "save the conversation"})


def normalise_phrase(text: str) -> str:
    t = text.lower().replace("’", "'")
    t = re.sub(r"[^a-z' ]+", " ", t)
    return " ".join(t.split())


def is_allowlisted_yes(text: str) -> bool:
    return normalise_phrase(text) in YES_PHRASES


@dataclass
class Transition:
    at: float
    source: State
    target: State
    reason: str


class InvalidEvent(RuntimeError):
    """An event that is not allowed in the current state (ignored by the loop, logged by code)."""


@dataclass
class VoiceStateMachine:
    clock: Callable[[], float]
    chime_s: float = 0.2
    listen_timeout_s: float = 6.0
    max_utterance_s: float = 30.0
    transcribe_timeout_s: float = 5.0
    follow_up_s: float = 8.0
    confirm_window_s: float = 10.0
    error_hold_s: float = 3.0
    echo_mode: str = "headphones"
    wake_threshold: float = 0.5
    wake_threshold_speaking: float = 0.8
    stt_min_confidence: float = 0.5
    state: State = State.MUTED
    entered_at: float = 0.0
    history: List[Transition] = field(default_factory=list)
    confirmation_kind: Optional[str] = None
    last_error: Optional[str] = None
    error_speech: bool = False                     # someone is speaking during the error hold
    on_change: Optional[Callable[[State, State, str], None]] = None

    @classmethod
    def from_config(cls, cfg, clock: Callable[[], float], **kw) -> "VoiceStateMachine":
        return cls(clock=clock, chime_s=cfg.chime_s, listen_timeout_s=cfg.listen_timeout_s,
                   max_utterance_s=cfg.max_utterance_s, transcribe_timeout_s=cfg.transcribe_timeout_s,
                   follow_up_s=cfg.follow_up_s, confirm_window_s=cfg.confirm_window_s,
                   error_hold_s=cfg.error_hold_s, echo_mode=cfg.echo_mode,
                   wake_threshold=cfg.wake_threshold, wake_threshold_speaking=cfg.wake_threshold_speaking,
                   stt_min_confidence=cfg.stt_min_confidence, **kw)

    def __post_init__(self) -> None:
        self.entered_at = self.clock()

    # ------------------------------------------------------------------ helpers
    def _go(self, target: State, reason: str) -> None:
        src = self.state
        self.state = target
        self.error_speech = False
        self.entered_at = self.clock()
        self.history.append(Transition(self.entered_at, src, target, reason))
        if len(self.history) > HISTORY_MAX:                # bounded: the daemon may run for days (Run 8, W3)
            del self.history[:-HISTORY_MAX]
        if target != State.AWAITING_CONFIRMATION:
            self.confirmation_kind = None
        if self.on_change is not None:
            self.on_change(src, target, reason)

    def _require(self, *states: State) -> None:
        if self.state not in states:
            raise InvalidEvent(f"event not allowed in state {self.state.value}")

    @property
    def elapsed(self) -> float:
        return self.clock() - self.entered_at

    @property
    def deadline(self) -> Optional[float]:
        t = {State.WAKE_DETECTED: self.chime_s, State.LISTENING: self.listen_timeout_s,
             State.ENDPOINTING: self.max_utterance_s, State.TRANSCRIBING: self.transcribe_timeout_s,
             State.FOLLOW_UP: self.follow_up_s, State.AWAITING_CONFIRMATION: self.confirm_window_s,
             State.ERROR: self.error_hold_s + (ERROR_SPEECH_GRACE_S if self.error_speech else 0.0)}.get(self.state)
        return None if t is None else self.entered_at + t

    @property
    def input_open(self) -> bool:
        """Whether the input stream should be open at all (closed only when muted)."""
        return self.state != State.MUTED

    @property
    def wake_active(self) -> bool:
        """Whether the wake-word detector runs (standby; and during speaking for 'Hey JARVIS, stop')."""
        return self.state in (State.STANDBY, State.SPEAKING)

    @property
    def current_wake_threshold(self) -> float:
        if self.state == State.SPEAKING and self.echo_mode == "half_duplex":
            return self.wake_threshold_speaking
        return self.wake_threshold

    @property
    def stt_active(self) -> bool:
        """STT/VAD capture for an utterance. Off while speaking in half-duplex (no self-listening)."""
        if self.state == State.SPEAKING:
            return self.echo_mode == "headphones"
        return self.state in (State.LISTENING, State.ENDPOINTING, State.FOLLOW_UP,
                              State.AWAITING_CONFIRMATION, State.ERROR)

    # ------------------------------------------------------------------ control
    def enable(self, source: str) -> List[Action]:
        """Resume from muted. Only the UI or the hotkey may do this, never voice."""
        if source not in RESUME_SOURCES:
            raise InvalidEvent("resume is allowed only from the UI or the hotkey")
        if self.state != State.MUTED:
            return []
        self._go(State.STANDBY, f"enable:{source}")
        return [Action.OPEN_INPUT]

    def stop(self, source: str) -> List[Action]:
        """Hard Stop listening (UI button, hotkey, voice command, API). Always ends in muted."""
        if source not in STOP_SOURCES:
            raise InvalidEvent("unknown stop source")
        prev = self.state
        actions = [Action.CLOSE_INPUT, Action.FLUSH_OUTPUT, Action.CLEAR_BUFFERS]
        if prev in (State.THINKING, State.SPEAKING):
            actions.insert(2, Action.CANCEL_TURN)
        if prev == State.AWAITING_CONFIRMATION:
            actions.append(Action.DECIDE_SAVE_NO)          # stopping is never a yes
        if prev != State.MUTED:
            self._go(State.MUTED, f"stop:{source}")
        return actions

    # ------------------------------------------------------------------ audio events
    def wake(self, score: float) -> List[Action]:
        if self.state == State.STANDBY:
            if score < self.current_wake_threshold:
                return []
            self._go(State.WAKE_DETECTED, "wake")
            return [Action.PLAY_CHIME]
        if self.state == State.SPEAKING:
            if score < self.current_wake_threshold:
                return []
            return self.barge_in("wake")
        return []

    def chime_done(self) -> List[Action]:
        self._require(State.WAKE_DETECTED)
        self._go(State.LISTENING, "chime_done")
        return []

    def speech_start(self) -> List[Action]:
        if self.state == State.AWAITING_CONFIRMATION:
            return []                 # the answer is captured inside the window; the window is NOT extended
        if self.state == State.ERROR:
            self.error_speech = True  # only for the control commands; the hold is extended once, by a fixed time
            return []
        if self.state in (State.LISTENING, State.FOLLOW_UP):
            self._go(State.ENDPOINTING, "speech_start")
            return []
        raise InvalidEvent(f"speech_start in {self.state.value}")

    def error_speech_done(self) -> None:
        """The speech heard during the error hold was no command: the normal hold applies again."""
        self.error_speech = False

    def speech_end(self, truncated: bool = False) -> List[Action]:
        self._require(State.ENDPOINTING)
        self._go(State.TRANSCRIBING, "endpoint_cap" if truncated else "endpoint")
        return [Action.SAY_TRUNCATED] if truncated else []

    def transcript(self, text: str, confidence: Optional[float]) -> List[Action]:
        """The STT result for the utterance. Empty / low confidence → standby with an apology."""
        self._require(State.TRANSCRIBING)
        conf_ok = confidence is None or confidence >= self.stt_min_confidence
        if not text.strip() or not conf_ok:
            self._go(State.STANDBY, "not_caught")
            return [Action.CLEAR_BUFFERS, Action.SAY_NOT_CAUGHT]
        self._go(State.THINKING, "transcribed")
        return [Action.CLEAR_BUFFERS]

    def reply_started(self) -> List[Action]:
        self._require(State.THINKING)
        self._go(State.SPEAKING, "first_sentence")
        return []

    def reply_done(self) -> List[Action]:
        if self.state == State.THINKING:          # an empty reply: nothing was spoken
            self._go(State.FOLLOW_UP, "reply_empty")
            return []
        self._require(State.SPEAKING)
        self._go(State.FOLLOW_UP, "reply_done")
        return []

    def barge_in(self, source: str) -> List[Action]:
        """Interrupt a reply: stop playback, cancel the turn. Wake → listening; UI/hotkey/voice → standby. In the error
        state the same (not for a wake word) silences the error notice and ends the hold."""
        if source not in BARGE_SOURCES:
            raise InvalidEvent("unknown barge-in source")
        if self.state not in (State.SPEAKING, State.THINKING) and not (self.state == State.ERROR and source != "wake"):
            return []
        self._go(State.LISTENING if source == "wake" else State.STANDBY, f"barge_in:{source}")
        return [Action.FLUSH_OUTPUT, Action.CANCEL_TURN]

    def end_conversation(self) -> List[Action]:
        """The conversation ended without a save question (zero turns, or no session)."""
        if self.state in (State.MUTED,):
            return []
        self._go(State.STANDBY, "end")
        return [Action.CLEAR_BUFFERS]

    def ask_confirmation(self, kind: str = "save") -> List[Action]:
        """The save question (or a Tier 3+ action) was spoken; the 10 s window starts now."""
        if self.state == State.MUTED:
            raise InvalidEvent("cannot ask while muted")
        self._go(State.AWAITING_CONFIRMATION, f"ask:{kind}")
        self.confirmation_kind = kind
        return []

    def confirmation_answer(self, text: str, confidence: Optional[float]) -> Tuple[bool, List[Action]]:
        """Decide a spoken answer. Yes ONLY for an allowlisted whole-utterance phrase, inside the window,
        with confidence at or above the threshold. Everything else is No."""
        if self.state != State.AWAITING_CONFIRMATION:
            return False, []                      # a "yes" outside the window never counts
        in_window = self.clock() < self.entered_at + self.confirm_window_s
        conf_ok = confidence is not None and confidence >= self.stt_min_confidence
        yes = in_window and conf_ok and is_allowlisted_yes(text)
        self._go(State.STANDBY, "confirm_yes" if yes else "confirm_no")
        return yes, [Action.DECIDE_SAVE_YES if yes else Action.DECIDE_SAVE_NO, Action.CLEAR_BUFFERS]

    def error(self, code: str) -> List[Action]:
        if self.state == State.MUTED:
            return []
        self.last_error = code
        prev = self.state
        self._go(State.ERROR, f"error:{code}")
        acts = [Action.FLUSH_OUTPUT, Action.CLEAR_BUFFERS]
        if prev == State.AWAITING_CONFIRMATION:
            acts.append(Action.DECIDE_SAVE_NO)
        return acts

    # ------------------------------------------------------------------ time
    def tick(self) -> List[Action]:
        """Apply the state's timeout, if it has passed."""
        d = self.deadline
        if d is None or self.clock() < d:
            return []
        s = self.state
        if s == State.WAKE_DETECTED:
            return self.chime_done()
        if s == State.LISTENING:
            self._go(State.STANDBY, "listen_timeout")
            return [Action.CLEAR_BUFFERS]
        if s == State.ENDPOINTING:
            return self.speech_end(truncated=True)
        if s == State.TRANSCRIBING:
            self._go(State.STANDBY, "transcribe_timeout")
            return [Action.CLEAR_BUFFERS, Action.SAY_NOT_CAUGHT]
        if s == State.FOLLOW_UP:
            self._go(State.STANDBY, "follow_up_timeout")
            return [Action.CLEAR_BUFFERS]
        if s == State.AWAITING_CONFIRMATION:
            self._go(State.STANDBY, "confirm_timeout")
            return [Action.DECIDE_SAVE_NO, Action.CLEAR_BUFFERS]   # silence/timeout = No
        if s == State.ERROR:
            self._go(State.STANDBY, "error_done")
            return [Action.CLEAR_BUFFERS]
        return []


__all__ = ["Action", "InvalidEvent", "State", "Transition", "VoiceStateMachine", "YES_PHRASES",
           "is_allowlisted_yes", "normalise_phrase"]
