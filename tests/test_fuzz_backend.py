"""Run 8 W3: short seeded fuzz runs of the backend side, and the defects the long runs found."""
from __future__ import annotations

import pytest

from backend.ollama_service import strip_reasoning
from fuzz_backend import fuzz_calculator, fuzz_router, fuzz_schema, fuzz_think_filter, live_view, quiet


def test_think_filter():
    seen = fuzz_think_filter(821, 3000)
    assert min(seen.values()) > 100, seen


def test_router():
    seen = quiet(fuzz_router, 822, 3000)
    assert {"calculate", "convert_units", "chat", "refused", "open_application"} <= set(seen), seen


def test_schema_validator():
    seen = fuzz_schema(823, 3000)
    assert seen["bad_schema"] == 3000 and min(seen["accepted"], seen["refused"]) > 300, seen


def test_calculator():
    seen = fuzz_calculator(824, 3000)
    assert min(seen.values()) > 100, seen


@pytest.mark.parametrize("size", [1, 2, 5, 100])
@pytest.mark.parametrize("text,listed", [("İİİ secret</think>Answer.", False), ("İzmir <think>secret</think> done", True),
                                         ("İİİİ a < b", True), ("İ</THINK>İ<think>x</think>İ.", False)])
def test_letters_that_change_length_in_lower_case_do_not_shift_the_cut(text, listed, size):
    """Run 8 (found by fuzzing): "İ".lower() is two characters, so an index from ``lower()`` cut the live text wrongly."""
    chunks = [text[i:i + size] for i in range(0, len(text), size)]
    assert "".join(live_view(chunks, listed)) == strip_reasoning(text)
