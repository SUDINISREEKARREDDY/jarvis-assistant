"""Seeded random cases for the voice side (Run 8, W3). Standard library only; not collected as tests.

Each function runs ``cases`` cases from ``seed`` and raises AssertionError with the case's own seed on a violation, so
one failing case can be replayed alone. ``test_fuzz.py`` runs short versions, ``test_soak.py`` the long ones (slow)."""
from __future__ import annotations

import asyncio
import json
import random
import re
from typing import Dict, List, Tuple

import httpx

from backend.agent.router import control_normalise, RuleRouter
from voice.backend_client import BackendClient, BackendError
from voice.commands import _RULES, Command, classify, normalise
from voice.state import (Action, InvalidEvent, State, VoiceStateMachine, YES_PHRASES, is_allowlisted_yes,
                         normalise_phrase)

S = State
ODD = ["’", " ", " ", "\u0000", "​", "😀", "é", "٠", "İ", "ß", "\t", "\r\n", "…",
       "\\", "\"", "'", "%s", "{}", "<think>", "</think>", "\x85", "‮"]
WORDS = ("hey ok okay jarvis stop listening mute yourself talking cancel never mind be quiet shut up that's enough goodbye "
         "bye end the this conversation all save finish remember that i like tea yes it please what is time resume start "
         "unmute no nope").split()


def text_case(r: random.Random) -> str:
    kind = r.random()
    if kind < 0.25:                                              # a real phrase, decorated
        phrase = r.choice(sorted(r.choice(list(_RULES.values()))) + sorted(YES_PHRASES))
        return (r.choice(["", "hey jarvis ", "Jarvis, ", "OK Jarvis "]) + "".join(
            c.upper() if r.random() < 0.2 else c for c in phrase) + r.choice(["", ".", "!", "?!", " jarvis", "  "]))
    if kind < 0.75:
        ws = [r.choice(WORDS) for _ in range(r.randint(0, 12))]
        return r.choice([" ", "  ", ", ", "-"]).join(ws)
    return "".join(r.choice(ODD) if r.random() < 0.3 else chr(r.choice([r.randint(32, 126), r.randint(160, 0x24FF)]))
                   for _ in range(r.randint(0, 60)))


def fuzz_commands(seed: int, cases: int) -> Dict[str, int]:
    """The classifier never raises, is whole-utterance only, agrees with the backend's copy, and never resumes."""
    seen: Dict[str, int] = {}
    rules = RuleRouter()
    for i in range(cases):
        case = f"{seed}:{i}"
        t = text_case(random.Random(case))
        got = classify(t)
        n = normalise(t)
        assert normalise(n) == n or "jarvis" in n, (case, t)         # stable, except stacked "jarvis jarvis"
        if got is None:
            assert not any(n in p for p in _RULES.values()), (case, t)
        elif got == Command.REMEMBER_REFUSED:
            assert n.startswith("remember "), (case, t)
        else:
            assert n in _RULES[got], (case, t)
        assert control_normalise(t) == n, (case, t)
        backend = rules.route(t)
        assert (backend.name if backend.kind == "control" else None) == (got.value if got else None), (case, t)
        yes = is_allowlisted_yes(t)
        assert yes is (normalise_phrase(t) in YES_PHRASES), (case, t)
        key = got.value if got else ("yes" if yes else "none")
        seen[key] = seen.get(key, 0) + 1
    return seen


# ------------------------------------------------------------------ state machine
ANY = set(S) - {S.MUTED}
LEGAL: Dict[State, set] = {                                      # plan §4.3; "any" edges are added below
    S.MUTED: {S.STANDBY}, S.STANDBY: {S.WAKE_DETECTED}, S.WAKE_DETECTED: {S.LISTENING},
    S.LISTENING: {S.ENDPOINTING, S.STANDBY}, S.ENDPOINTING: {S.TRANSCRIBING},
    S.TRANSCRIBING: {S.THINKING, S.STANDBY}, S.THINKING: {S.SPEAKING, S.FOLLOW_UP, S.STANDBY, S.LISTENING},
    S.SPEAKING: {S.FOLLOW_UP, S.STANDBY, S.LISTENING}, S.FOLLOW_UP: {S.ENDPOINTING, S.STANDBY},
    S.AWAITING_CONFIRMATION: {S.STANDBY}, S.ERROR: {S.STANDBY}}
for _s in ANY:                                                   # Stop, an error, the end and a question: from anywhere
    LEGAL[_s] = LEGAL[_s] | {S.MUTED, S.ERROR, S.STANDBY, S.AWAITING_CONFIRMATION}


def check_transition(src: State, dst: State, reason: str) -> None:
    assert dst in LEGAL[src], f"illegal transition {src.value} -> {dst.value} ({reason})"
    if src == S.MUTED:
        assert reason in ("enable:ui", "enable:hotkey"), reason


FORWARD = {S.MUTED: [0], S.STANDBY: [2], S.WAKE_DETECTED: [3], S.LISTENING: [4], S.ENDPOINTING: [5],   # event numbers
           S.TRANSCRIBING: [6], S.THINKING: [7, 7, 8], S.SPEAKING: [8, 9, 10], S.FOLLOW_UP: [4, 10],
           S.AWAITING_CONFIRMATION: [11], S.ERROR: [1, 4, 9]}


def fuzz_state(seed: int, cases: int, steps: int = 40) -> Dict[str, int]:
    """``cases`` random event sequences: only legal transitions, Stop always mutes, only an allowlisted Yes inside the
    window saves, a timeout is applied on the next tick, muted leaves only by the UI or the hotkey."""
    seen: Dict[str, int] = {}
    for i in range(cases):
        case = f"{seed}:{i}"
        r = random.Random(case)
        now = [1000.0]
        sm = VoiceStateMachine(clock=lambda: now[0], echo_mode=r.choice(["headphones", "half_duplex"]),
                               on_change=check_transition)
        for _ in range(r.randint(1, steps)):
            now[0] += r.choice([0.0, 0.0, 0.01, 0.05, 0.1, 0.3, 1.0, 5.0, 6.1, 9.9, 10.0, 31.0]) * r.random()
            before, entered = sm.state, sm.entered_at
            # two of three events move the conversation forward, the rest are arbitrary
            ev = r.choice(FORWARD[before]) if r.random() < 0.67 else r.randrange(14)
            acts: List[Action] = []
            try:
                if ev == 0:
                    src = r.choice(["ui", "hotkey", "voice", "wake", "api", ""])
                    acts = sm.enable(src)
                    assert src in ("ui", "hotkey"), case
                elif ev == 1:
                    acts = sm.stop(r.choice(["ui", "hotkey", "voice", "api"]))
                    assert sm.state == S.MUTED and Action.CLOSE_INPUT in acts, case
                    assert (Action.CANCEL_TURN in acts) is (before in (S.THINKING, S.SPEAKING)), case
                    assert (Action.DECIDE_SAVE_NO in acts) is (before == S.AWAITING_CONFIRMATION), case
                elif ev == 2:
                    score = r.random()
                    th = sm.current_wake_threshold
                    acts = sm.wake(score)
                    assert bool(acts) is (score >= th and before in (S.STANDBY, S.SPEAKING)), case
                elif ev == 3:
                    acts = sm.chime_done()
                elif ev == 4:
                    acts = sm.speech_start()
                elif ev == 5:
                    acts = sm.speech_end(truncated=r.random() < 0.2)
                elif ev == 6:
                    acts = sm.transcript(r.choice(["", " ", "hello", text_case(r)]), r.choice([None, 0.0, 0.49, 0.5, 1.0]))
                elif ev == 7:
                    acts = sm.reply_started()
                elif ev == 8:
                    acts = sm.reply_done()
                elif ev == 9:
                    src = r.choice(["wake", "ui", "hotkey", "voice"])
                    acts = sm.barge_in(src)                            # Run 9: also ends the error hold (not a wake word)
                    assert bool(acts) is (before in (S.SPEAKING, S.THINKING) or before == S.ERROR and src != "wake"), case
                elif ev == 10:
                    acts = sm.ask_confirmation("save")
                elif ev == 11:
                    t, c = r.choice([r.choice(sorted(YES_PHRASES)), text_case(r)]), r.choice([None, 0.3, 0.5, 0.99])
                    yes, acts = sm.confirmation_answer(t, c)
                    allowed = (before == S.AWAITING_CONFIRMATION and now[0] < entered + sm.confirm_window_s
                               and c is not None and c >= 0.5 and normalise_phrase(t) in YES_PHRASES)
                    assert yes is allowed and (Action.DECIDE_SAVE_YES in acts) is allowed, (case, t, c)
                    if before == S.AWAITING_CONFIRMATION:
                        assert (Action.DECIDE_SAVE_NO in acts) is not allowed, case
                elif ev == 12:
                    acts = sm.error("x")
                else:
                    acts = sm.end_conversation()
            except InvalidEvent:
                assert sm.state == before, case                        # a refused event changes nothing
                seen["refused"] = seen.get("refused", 0) + 1
            if ev != 11:
                assert Action.DECIDE_SAVE_YES not in acts, case
            for _t in range(4):                                        # at most a few timeouts can chain
                acts = sm.tick()
                assert Action.DECIDE_SAVE_YES not in acts, case
                if sm.deadline is None or now[0] < sm.deadline:
                    break
            assert sm.deadline is None or now[0] < sm.deadline, case
            assert sm.input_open is (sm.state != S.MUTED), case
            assert (sm.confirmation_kind is not None) is (sm.state == S.AWAITING_CONFIRMATION), case
            seen[sm.state.value] = seen.get(sm.state.value, 0) + 1
    return seen


# ------------------------------------------------------------------ the SSE reader in voice/backend_client.py
TERMINAL = ("done", "error", "cancelled")


def _json_value(r: random.Random) -> Dict[str, object]:
    def s() -> str:
        return "".join(r.choice(ODD + ["\n", "data: ", "event: done", "\n\n"]) if r.random() < 0.35 else
                       chr(r.randint(32, 0x2FF)) for _ in range(r.randint(0, 12)))
    return {"text": s(), **({"n": r.randint(-5, 5)} if r.random() < 0.3 else {}), **({"x": [s(), None]} if r.random() < 0.2 else {})}


def _chunks(r: random.Random, data: bytes) -> List[bytes]:
    out, pos = [], 0
    while pos < len(data):
        n = r.choice([1, 2, 3, 7, 20, 200])
        out.append(data[pos:pos + n])
        pos += n
    return out


def fuzz_sse(seed: int, cases: int) -> Dict[str, int]:
    """Well-formed streams (written exactly as the backend writes them) are read back unchanged, whatever the chunk
    boundaries; damaged streams end in BackendError or a correct prefix, never in another exception."""
    seen = {"well_formed": 0, "damaged_ok": 0, "damaged_error": 0}
    body: List[List[bytes]] = [[]]

    def handler(request: httpx.Request) -> httpx.Response:
        parts = body[0]

        async def gen():
            for c in parts:
                yield c
        return httpx.Response(200, content=gen())

    async def read(client: BackendClient) -> Tuple[list, object]:
        out: list = []
        try:
            async for ev in client.chat_stream("0" * 32, "x"):
                out.append(ev)
        except BackendError as e:
            return out, e.code
        return out, None

    async def go() -> None:
        client = BackendClient("http://127.0.0.1:8001", transport=httpx.MockTransport(handler))
        for i in range(cases):
            case = f"{seed}:{i}"
            r = random.Random(case)
            events = [("start", {"session_id": "0" * 32, "turn": 1})]
            events += [("delta", _json_value(r)) for _ in range(r.randint(0, 6))]
            events.append((r.choice(TERMINAL), _json_value(r)))
            raw = "".join(f"event: {e}\ndata: {json.dumps(d, ensure_ascii=False, separators=(',', ':'))}\n\n"
                          for e, d in events).encode("utf-8", "surrogatepass")
            damaged = r.random() < 0.3
            if damaged:
                b = bytearray(raw)
                for _ in range(r.randint(1, 4)):
                    k = r.randrange(3)
                    at = r.randrange(len(b))
                    if k == 0:
                        b[at] = r.randrange(256)
                    elif k == 1:
                        del b[at:at + r.randint(1, 30)]
                    else:
                        b[at:at] = bytes(r.randrange(256) for _ in range(r.randint(1, 8)))
                    if not b:
                        b = bytearray(b"\n")
                raw = bytes(b)
            body[0] = _chunks(r, raw)
            got, err = await read(client)
            if not damaged:
                assert err is None and got == events, (case, err, events, got)
                seen["well_formed"] += 1
            else:
                assert err in (None, "bad_response", "stream_ended"), (case, err)
                assert all(isinstance(e, str) and isinstance(d, dict) for e, d in got) and (err is not None or got[-1][0] in TERMINAL), case
                seen["damaged_error" if err else "damaged_ok"] += 1
        await client.aclose()

    asyncio.run(go())
    return seen
