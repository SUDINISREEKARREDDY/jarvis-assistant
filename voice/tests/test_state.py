"""The §4.3 state machine: transitions, timeouts, Stop in every state, confirmation rules."""
from __future__ import annotations

import pytest

from voice.commands import Command, classify
from voice.config import VoiceConfig
from voice.state import Action, InvalidEvent, State, VoiceStateMachine, is_allowlisted_yes


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def sm(clock):
    return VoiceStateMachine.from_config(VoiceConfig(), clock)


def to_thinking(sm, clock):
    sm.enable("ui")
    sm.wake(0.9)
    clock.advance(0.2)
    sm.tick()
    sm.speech_start()
    sm.speech_end()
    sm.transcript("what time is it", 0.9)
    assert sm.state == State.THINKING


def test_starts_muted_with_input_closed(sm):
    assert sm.state == State.MUTED and not sm.input_open and not sm.wake_active


def test_full_happy_path(sm, clock):
    assert sm.enable("ui") == [Action.OPEN_INPUT]
    assert sm.state == State.STANDBY and sm.wake_active and not sm.stt_active
    assert sm.wake(0.49) == [] and sm.state == State.STANDBY       # below threshold
    assert sm.wake(0.5) == [Action.PLAY_CHIME] and sm.state == State.WAKE_DETECTED
    clock.advance(0.19)
    assert sm.tick() == [] and sm.state == State.WAKE_DETECTED
    clock.advance(0.02)
    sm.tick()
    assert sm.state == State.LISTENING and sm.stt_active
    sm.speech_start()
    assert sm.state == State.ENDPOINTING
    sm.speech_end()
    assert sm.state == State.TRANSCRIBING
    assert sm.transcript("what time is it", 0.95) == [Action.CLEAR_BUFFERS]
    assert sm.state == State.THINKING
    sm.reply_started()
    assert sm.state == State.SPEAKING
    sm.reply_done()
    assert sm.state == State.FOLLOW_UP and sm.stt_active
    sm.speech_start()                                                # follow-up needs no wake word
    assert sm.state == State.ENDPOINTING


def test_wake_alone_never_acts(sm):
    """A wake event only opens a listening window: it yields the chime and nothing else."""
    sm.enable("ui")
    acts = sm.wake(0.99)
    assert acts == [Action.PLAY_CHIME]
    assert not {Action.CANCEL_TURN, Action.DECIDE_SAVE_YES, Action.DECIDE_SAVE_NO} & set(acts)


@pytest.mark.parametrize("state_name,timeout,target", [
    ("LISTENING", 6.0, State.STANDBY), ("FOLLOW_UP", 8.0, State.STANDBY),
    ("TRANSCRIBING", 5.0, State.STANDBY), ("ERROR", 3.0, State.STANDBY),
])
def test_timeouts(clock, state_name, timeout, target):
    sm = VoiceStateMachine.from_config(VoiceConfig(), clock)
    sm.enable("ui")
    sm._go(State[state_name], "test")
    clock.advance(timeout - 0.01)
    sm.tick()
    assert sm.state == State[state_name]
    clock.advance(0.02)
    sm.tick()
    assert sm.state == target


def test_transcribe_timeout_apologises(sm, clock):
    sm.enable("ui")
    sm._go(State.TRANSCRIBING, "test")
    clock.advance(5.0)
    assert Action.SAY_NOT_CAUGHT in sm.tick()


def test_endpointing_cap_30s(sm, clock):
    sm.enable("ui")
    sm.wake(0.9)
    clock.advance(0.3)
    sm.tick()
    sm.speech_start()
    clock.advance(29.9)
    assert sm.tick() == []
    clock.advance(0.2)
    assert sm.tick() == [Action.SAY_TRUNCATED]
    assert sm.state == State.TRANSCRIBING


def test_empty_or_low_confidence_transcript_returns_to_standby(sm, clock):
    sm.enable("ui")
    for text, conf in (("", 0.9), ("   ", None), ("hello", 0.2)):
        sm._go(State.TRANSCRIBING, "test")
        acts = sm.transcript(text, conf)
        assert sm.state == State.STANDBY and Action.SAY_NOT_CAUGHT in acts


@pytest.mark.parametrize("state", list(State))
@pytest.mark.parametrize("source", ["ui", "hotkey", "voice", "api"])
def test_stop_from_every_state_mutes_and_closes_input(clock, state, source):
    sm = VoiceStateMachine.from_config(VoiceConfig(), clock)
    sm._go(state, "test")
    acts = sm.stop(source)
    assert sm.state == State.MUTED and not sm.input_open
    assert acts[0] == Action.CLOSE_INPUT and Action.FLUSH_OUTPUT in acts and Action.CLEAR_BUFFERS in acts
    if state in (State.THINKING, State.SPEAKING):
        assert Action.CANCEL_TURN in acts
    if state == State.AWAITING_CONFIRMATION:
        assert Action.DECIDE_SAVE_NO in acts and Action.DECIDE_SAVE_YES not in acts


def test_resume_only_by_ui_or_hotkey_never_voice(sm):
    sm.enable("ui")
    sm.stop("voice")
    with pytest.raises(InvalidEvent):
        sm.enable("voice")
    with pytest.raises(InvalidEvent):
        sm.enable("api")
    assert sm.state == State.MUTED
    assert sm.enable("hotkey") == [Action.OPEN_INPUT] and sm.state == State.STANDBY
    assert sm.enable("ui") == []                                   # already enabled


def test_voice_stop_listening_command_is_a_rule_and_mutes(sm):
    """'JARVIS, stop listening' is recognised by rules (not the LLM) and drives the same hard Stop."""
    sm.enable("ui")
    assert classify("JARVIS, stop listening") == Command.STOP_LISTENING
    acts = sm.stop("voice")
    assert sm.state == State.MUTED and Action.CLOSE_INPUT in acts


def test_hotkey_stop_and_resume_cycle(sm):
    """The hotkey is specified at state level (a native helper or a Shortcuts action calls it later)."""
    sm.enable("hotkey")
    sm.stop("hotkey")
    assert sm.state == State.MUTED
    sm.enable("hotkey")
    assert sm.state == State.STANDBY


def test_wake_ignored_when_muted_or_busy(sm, clock):
    assert sm.wake(0.99) == [] and sm.state == State.MUTED
    to_thinking(sm, clock)
    assert sm.wake(0.99) == [] and sm.state == State.THINKING


# ------------------------------------------------------------------ barge-in and echo modes
def test_barge_in_by_wake_while_speaking_headphones(sm, clock):
    to_thinking(sm, clock)
    sm.reply_started()
    assert sm.current_wake_threshold == 0.5 and sm.stt_active      # full duplex with headphones
    acts = sm.wake(0.6)
    assert acts == [Action.FLUSH_OUTPUT, Action.CANCEL_TURN] and sm.state == State.LISTENING


def test_half_duplex_raises_threshold_and_disables_stt(clock):
    sm = VoiceStateMachine.from_config(VoiceConfig(echo_mode="half_duplex"), clock)
    to_thinking(sm, clock)
    sm.reply_started()
    assert sm.current_wake_threshold == 0.8 and not sm.stt_active
    assert sm.wake(0.7) == [] and sm.state == State.SPEAKING        # below the raised threshold
    assert sm.wake(0.85) == [Action.FLUSH_OUTPUT, Action.CANCEL_TURN] and sm.state == State.LISTENING
    assert sm.current_wake_threshold == 0.5


@pytest.mark.parametrize("source", ["ui", "hotkey", "voice"])
def test_barge_in_by_ui_hotkey_or_voice_goes_to_standby(sm, clock, source):
    to_thinking(sm, clock)
    acts = sm.barge_in(source)                                     # also works while thinking
    assert acts == [Action.FLUSH_OUTPUT, Action.CANCEL_TURN] and sm.state == State.STANDBY


def test_barge_in_outside_a_reply_does_nothing(sm):
    sm.enable("ui")
    assert sm.barge_in("ui") == [] and sm.state == State.STANDBY


def test_empty_reply_goes_to_follow_up(sm, clock):
    to_thinking(sm, clock)
    sm.reply_done()
    assert sm.state == State.FOLLOW_UP


def test_error_then_standby(sm, clock):
    to_thinking(sm, clock)
    acts = sm.error("busy")
    assert sm.state == State.ERROR and sm.last_error == "busy" and Action.FLUSH_OUTPUT in acts
    clock.advance(3.0)
    sm.tick()
    assert sm.state == State.STANDBY


def test_invalid_events_raise(sm):
    with pytest.raises(InvalidEvent):
        sm.chime_done()
    with pytest.raises(InvalidEvent):
        sm.speech_end()
    with pytest.raises(InvalidEvent):
        sm.reply_started()
    with pytest.raises(InvalidEvent):
        sm.ask_confirmation()                                      # muted


# ------------------------------------------------------------------ save confirmation (D12)
@pytest.mark.parametrize("text", ["yes", "Yes.", "YES!", "Yes, save it.", "save it", "Save the conversation."])
def test_allowlisted_yes_inside_window_saves(sm, clock, text):
    sm.enable("ui")
    sm.ask_confirmation("save")
    clock.advance(9.5)
    yes, acts = sm.confirmation_answer(text, 0.9)
    assert yes is True and acts[0] == Action.DECIDE_SAVE_YES and sm.state == State.STANDBY


@pytest.mark.parametrize("text", ["no", "No thanks", "yes but not now", "yeah", "sure", "ok", "yes please",
                                  "save it later", "I said yes", "maybe", "", "Hey Jarvis yes", "yes yes",
                                  "don't save it", "save"])
def test_anything_else_is_no(sm, text):
    sm.enable("ui")
    sm.ask_confirmation("save")
    yes, acts = sm.confirmation_answer(text, 0.99)
    assert yes is False and acts[0] == Action.DECIDE_SAVE_NO


def test_low_or_missing_confidence_yes_is_no(sm):
    sm.enable("ui")
    for conf in (0.3, None):
        sm.ask_confirmation("save")
        yes, _ = sm.confirmation_answer("yes", conf)
        assert yes is False


def test_yes_after_the_window_is_no(sm, clock):
    sm.enable("ui")
    sm.ask_confirmation("save")
    clock.advance(10.01)
    yes, acts = sm.confirmation_answer("yes", 0.99)                # late answer (tick not yet run)
    assert yes is False and acts[0] == Action.DECIDE_SAVE_NO


def test_silence_timeout_is_no(sm, clock):
    sm.enable("ui")
    sm.ask_confirmation("save")
    clock.advance(10.0)
    assert sm.tick() == [Action.DECIDE_SAVE_NO, Action.CLEAR_BUFFERS]
    assert sm.state == State.STANDBY


def test_yes_outside_awaiting_confirmation_never_counts(sm, clock):
    sm.enable("ui")
    yes, acts = sm.confirmation_answer("yes", 0.99)
    assert yes is False and acts == []
    to_thinking(sm, clock)
    yes, acts = sm.confirmation_answer("yes, save it", 0.99)
    assert yes is False and acts == [] and sm.state == State.THINKING


def test_speech_during_confirmation_does_not_extend_the_window(sm, clock):
    sm.enable("ui")
    sm.ask_confirmation("save")
    clock.advance(9.0)
    sm.speech_start()
    assert sm.state == State.AWAITING_CONFIRMATION
    clock.advance(1.5)
    yes, _ = sm.confirmation_answer("yes", 0.99)
    assert yes is False                                            # 10.5 s after the question


def test_barge_in_during_confirmation_is_not_a_yes(sm):
    sm.enable("ui")
    sm.ask_confirmation("save")
    acts = sm.error("barge_in")
    assert Action.DECIDE_SAVE_NO in acts and Action.DECIDE_SAVE_YES not in acts


def test_allowlist_function():
    assert is_allowlisted_yes("Yes, save it!") and is_allowlisted_yes("save the conversation")
    assert not is_allowlisted_yes("yes, but") and not is_allowlisted_yes("yes save it now")


def test_transition_history_and_callback(clock):
    seen = []
    sm = VoiceStateMachine.from_config(VoiceConfig(), clock, on_change=lambda a, b, r: seen.append((a, b, r)))
    sm.enable("ui")
    sm.stop("api")
    assert [(a.value, b.value, r) for a, b, r in seen] == [("muted", "standby", "enable:ui"),
                                                          ("standby", "muted", "stop:api")]
    assert len(sm.history) == 2
