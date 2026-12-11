"""Run 8 W3: short seeded fuzz runs of the voice side (the long ones are ``slow``, see test_soak.py)."""
from __future__ import annotations

from fuzz_voice import fuzz_commands, fuzz_sse, fuzz_state


def test_command_classifier():
    seen = fuzz_commands(801, 3000)
    assert {"stop_listening", "stop_speaking", "end_conversation", "remember_refused", "yes", "none"} <= set(seen)


def test_state_machine_sequences():
    seen = fuzz_state(802, 1500)
    assert len(seen) >= 12, seen                               # every state was reached, and refusals happened


def test_sse_reader():
    seen = fuzz_sse(803, 1000)
    assert min(seen.values()) > 10, seen
