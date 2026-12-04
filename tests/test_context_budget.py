"""Context planner (design §8): estimator, fixed parts, history selection, retry plan."""
import pytest

from backend import context
from backend.context import (MEMORY_HEADER, MSG_OVERHEAD, PROMPT_BUDGET, REDACTION_NOTICE,
                             REQUEST_OVERHEAD, IncompleteConversation, OverflowInfo, PromptPlan,
                             StoredTurn, Turn, build_candidates, estimate_tokens, fixed_estimate,
                             memory_tokens, plan_first, plan_retry, select_history, turns_from_rows)
from backend.ollama_service import SYSTEM_PROMPT


@pytest.mark.parametrize("text,expected", [
    ("", 0), ("a", 1), ("abc", 1), ("abcd", 2), ("x" * 300, 100),
    ("నమస్తే", 18),                                       # 6 Telugu code points × 3 bytes
    ("中文", 6), ("😀", 4),
    ("\U0001F468‍\U0001F469‍\U0001F467", 18),    # ZWJ family: 3×4 + 2×3 bytes
    ("hi 😀", 1 + 4),
])
def test_estimator(text, expected):
    assert estimate_tokens(text) == expected


def test_memory_tokens():
    assert memory_tokens(["abc"]) == estimate_tokens("- abc") + 1
    assert memory_tokens([]) == 0


def test_fixed_estimate_counts_every_component():
    assert fixed_estimate("sys", "hello") == (REQUEST_OVERHEAD + estimate_tokens("sys") + MSG_OVERHEAD
                                              + estimate_tokens("hello") + MSG_OVERHEAD)


def test_no_memories_no_history_is_exactly_p0():
    plan = plan_first([], [], "Hi")
    assert plan.messages() == [{"role": "system", "content": SYSTEM_PROMPT},
                               {"role": "user", "content": "Hi"}]


def test_memory_block_format_and_order():
    plan = plan_first(["first fact", "second fact"], [], "q")
    assert plan.system == SYSTEM_PROMPT + MEMORY_HEADER + "\n- first fact\n- second fact"
    assert plan.memories == 2


def test_memories_rescanned_in_prompt():
    plan = plan_first(["token ghp_" + "a" * 36], [], "q")
    assert "[REDACTED:github_token]" in plan.system and "ghp_" not in plan.system


def test_redaction_notice_from_any_candidate():
    turns = [StoredTurn("u1", "a1"), StoredTurn("u0 [REDACTED:jwt]", "a0", redacted=True)]
    plan = plan_first([], turns, "q")
    assert plan.system.endswith(REDACTION_NOTICE)
    assert plan_first([], [StoredTurn("u", "a")], "q").system == SYSTEM_PROMPT


def test_history_rescan_catches_unredacted_rows():
    turns = [StoredTurn("my key is sk-" + "b" * 40, "ok")]
    plan = plan_first([], turns, "q")
    msgs = plan.messages()
    assert "sk-bbbb" not in str(msgs) and "[REDACTED:openai_key]" in msgs[1]["content"]
    assert plan.system.endswith(REDACTION_NOTICE)


def test_history_newest_contiguous_whole_turns():
    small = [StoredTurn(f"u{i}", f"a{i}") for i in range(5)]          # newest first
    big = StoredTurn("x" * 9000, "y")                                   # can't fit
    plan = plan_first([], small[:2] + [big] + small[2:], "q")
    assert [t.user for t in plan.history] == ["u1", "u0"]               # stops at the misfit
    msgs = plan.messages()
    assert [m["content"] for m in msgs[1:]] == ["u1", "a1", "u0", "a0", "q"]


def test_turns_that_can_never_fit_are_not_rescanned(monkeypatch):
    seen = []
    real = context.prompt_safe
    monkeypatch.setattr(context, "prompt_safe", lambda t: (seen.append(t), real(t))[1])
    turns = [StoredTurn("recent", "reply")] + [StoredTurn("z" * 9000, "w")] + \
        [StoredTurn("old", "older")]
    build_candidates(turns)
    assert seen == ["recent", "reply"]


def test_trailing_user_row_raises():
    with pytest.raises(IncompleteConversation):
        turns_from_rows([("user", "unanswered", 0), ("assistant", "a", 0), ("user", "u", 0)])
    with pytest.raises(IncompleteConversation):
        turns_from_rows([("assistant", "a", 0), ("assistant", "b", 0)])
    assert turns_from_rows([("assistant", "a", 1), ("user", "u", 0)]) == [StoredTurn("u", "a", True)]


def test_over_budget_fixed_part_still_sent_without_history():
    plan = plan_first([], [StoredTurn("u", "a")], "x" * 9000)
    assert plan.history == () and plan.messages()[-1]["content"] == "x" * 9000


def test_eight_thousand_emoji_plan_has_no_history():
    plan = plan_first([], [StoredTurn("u", "a")], "\U0001F600" * 8000)
    assert plan.history == () and len(plan.messages()) == 2


# --------------------------------------------------------------------- retry
def _turn(est):
    chars = (est - 2 * MSG_OVERHEAD) // 2 * 3
    t = Turn("u" * chars, "a" * chars, False)
    assert t.est == est
    return t


def _plan(n_turns, fixed=438, est=200):
    turns = tuple(_turn(est) for _ in range(n_turns))
    return PromptPlan("sys", "cur", turns, turns, fixed)


def test_worked_example():
    failed = _plan(12)
    assert failed.total_est == 2838
    retry = plan_retry(failed, OverflowInfo(prompt_tokens=4310))
    assert len(retry.history) == 5
    assert retry.system == failed.system and retry.current == failed.current


def test_retry_without_counts_drops_all_history():
    assert plan_retry(_plan(3), OverflowInfo()).history == ()


def test_retry_always_strictly_fewer_turns():
    failed = _plan(3, fixed=100, est=100)
    retry = plan_retry(failed, OverflowInfo(prompt_tokens=10))          # k clamps to 1.25
    assert len(retry.history) <= 2


def test_retry_with_no_history_is_impossible():
    assert plan_retry(_plan(0), OverflowInfo(prompt_tokens=9999)) is None


def test_retry_when_fixed_part_dominates():
    assert plan_retry(_plan(2, fixed=2900), OverflowInfo(prompt_tokens=8000)).history == ()


def test_budget_constant():
    assert PROMPT_BUDGET == 4096 - 1024 - 128 == 2944


def test_select_history_respects_max_turns():
    turns = [_turn(100) for _ in range(5)]
    assert len(select_history(turns, 10_000, max_turns=2)) == 2
