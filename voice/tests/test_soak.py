"""Run 8 W3: the long voice runs. ``slow`` (deselected by default); run them with

    voice-env/bin/python -m pytest -p no:cacheprovider -m slow -s voice/tests/test_soak.py

Seeds are fixed, so every run repeats the same cases. ``test_short_soak`` is the quick version in the normal suite."""
from __future__ import annotations

import asyncio
import json
import logging
import time

import pytest

from fuzz_voice import fuzz_commands, fuzz_sse, fuzz_state
from soak_voice import MAX_TURNS, Soak

CASES = 20_000


def report(name: str, started: float, result) -> None:
    print(f"\nSOAK {name}: {time.perf_counter() - started:.1f} s {json.dumps(result)}")


def check_memory(mem, *, limit: int = 40_000) -> None:
    """No growth trend: the lowest of the last third is not above the lowest of the second third by ``limit`` bytes."""
    third = len(mem) // 3
    grown = min(mem[2 * third:]) - min(mem[third:2 * third])
    assert grown < limit, (grown, mem)


def test_short_soak():
    s = Soak(811)
    r = asyncio.run(s.run(240, samples=3))
    assert r["turns"] > 30 and r["transitions"] > 200


@pytest.mark.slow
@pytest.mark.parametrize("seed", [811, 812])
def test_two_hour_conversation(seed):
    t = time.perf_counter()
    logging.disable(logging.CRITICAL)                  # pytest keeps every log record, which would look like a leak
    try:
        r = asyncio.run(Soak(seed).run(7200))
    finally:
        logging.disable(logging.NOTSET)
    top = r.pop("top")
    report(f"conversation seed={seed}", t, r)
    assert r["simulated_s"] >= 7200 and r["turns"] > 1000 and r["counters"]["cancels"] > 100
    assert {"tts_error", "stt_error", "long", "end_yes", "end_silence", "mute_voice", "hold_ptt"} <= set(r["steps"])
    check_memory(r["memory_bytes"])
    assert "history.append" not in "".join(top)


@pytest.mark.slow
def test_session_cap_is_respected_over_a_thousand_turns():
    async def go():
        s = Soak(813)
        await s.d.control("resume", "ui")
        for _ in range(1000):
            await s.utter("what is two plus two")
            await s.settle()
        return s
    t = time.perf_counter()
    s = asyncio.run(go())
    report("session cap", t, {"turns": s.d.counters["turns"], "sessions": s.client.n, "session_full": s.client.session_full})
    assert s.client.max_turns_seen == MAX_TURNS and s.client.session_full == 4 and s.client.n == 5
    assert s.d.counters["turns"] == 1000 and s.d.counters["errors"] == 0             # the next session starts silently
    assert len(s.d.latencies) <= 200 and len(s.d.sm.history) <= 200


@pytest.mark.slow
@pytest.mark.parametrize("name,fn,seed", [("commands", fuzz_commands, 8101), ("state", fuzz_state, 8102),
                                          ("sse", fuzz_sse, 8103)])
def test_long_fuzz(name, fn, seed):
    t = time.perf_counter()
    seen = fn(seed, CASES)
    report(f"fuzz {name} seed={seed} cases={CASES}", t, seen)
    assert len(seen) >= 3
