"""Secret scanner (design §9): rules, spans, merging, bounds and adversarial timing."""
import random
import re
import statistics
import time

import pytest

from backend import secret_scanner as ss
from backend.limits import MAX_SCAN_CHARS
from backend.secret_scanner import (RULE_NAMES, Finding, RedactedText, ScanInputTooLarge,
                                    first_rule, prompt_safe, redact, scan)

N = MAX_SCAN_CHARS


def _rules(text):
    return [f.rule for f in scan(text)]


def _card(prefix, length):
    """A synthetic number with a valid Luhn check digit."""
    body = prefix + "0" * (length - len(prefix) - 1)
    for d in "0123456789":
        if ss._luhn(body + d):
            return body + d


POSITIVE = {
    "private_key": ["-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----",
                    "-----BEGIN OPENSSH PRIVATE KEY-----\nb3Blbn\n-----END OPENSSH PRIVATE KEY-----"],
    "aws_access_key": ["key AKIA" + "ABCDEFGHIJKLMNOP", "ASIA" + "Z" * 16],
    "aws_secret_key": ["aws_secret_access_key=" + "a" * 40, "AWS_SECRET_ACCESS_KEY : '" + "B/+" * 13 + "c'"],
    "github_token": ["ghp_" + "a" * 36, "token gho_" + "Z9" * 20],
    "github_pat": ["github_pat_" + "a" * 22, "github_pat_" + "A_b" * 30],
    "anthropic_key": ["sk-ant-" + "a" * 32, "sk-ant-api03-" + "x" * 40],
    "openai_key": ["sk-" + "a" * 32, "sk-proj-" + "B_" * 20],
    "slack_token": ["xoxb-" + "1234567890", "xoxp-12-34-abcdefghij"],
    "slack_webhook": ["https://hooks.slack.com/services/" + "T" * 20,
                      "https://hooks.slack.com/services/T00/B00/" + "x" * 24],
    "google_api_key": ["AIza" + "a" * 35, "key=AIza" + "B_-" * 11 + "zz"],
    "stripe_key": ["sk_live_" + "a" * 24, "rk_live_" + "Z9" * 15],
    "jwt": ["eyJ" + "a" * 10 + ".eyJ" + "b" * 10 + "." + "c" * 10,
            "Bearer-less eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2QT4"],
    "bearer_token": ["Authorization: Bearer " + "a" * 20, "bearer\t" + "x.y~z+/" * 4],
    "url_credentials": ["https://user:pa55word@example.com/x", "postgres://admin:s3cr3t@db:5432/app"],
    "payment_card": [_card("4", 16), _card("37", 15)[:4] + " " + _card("37", 15)[4:]],
    "credential_assignment": ["password: hunter2!", "my API key is abc123def"],
}

NEGATIVE = [
    "my password manager is 1Password",
    "my wifi password is in the drawer",
    "the password is required",
    "commit 3f1c2b9a7d4e5f60718293a4b5c6d7e8f9012345 fixed it",
    "sk-test",
    "id 123e4567-e89b-12d3-a456-426614174000",
    "on 2026-11-24T10:15:30.123Z",
    "call +1 (555) 123-4567",
    "4111111111111112",                              # fails Luhn
    "1234567812345670",                              # Luhn-valid but no card prefix
    "[REDACTED:github_token]",
    "[REDACTED:aws_secret_key] and [REDACTED:credential_assignment]",
]


def test_rule_list_is_complete():
    assert set(POSITIVE) == set(RULE_NAMES) and len(RULE_NAMES) == 16


@pytest.mark.parametrize("rule,text", [(r, t) for r, ts in POSITIVE.items() for t in ts])
def test_positive(rule, text):
    assert rule in _rules(text), (rule, _rules(text))


@pytest.mark.parametrize("text", NEGATIVE)
def test_negative(text):
    assert scan(text) == []


@pytest.mark.parametrize("text,kept", [
    ("password: hunter2!", "password: "),
    ("aws_secret_access_key=" + "a" * 40, "aws_secret_access_key="),
    ("Authorization: Bearer " + "a" * 20, "Authorization: Bearer "),
    ("https://user:pa55word@example.com/x", "https://"),
])
def test_value_only_rules_keep_context(text, kept):
    red, rules = redact(text)
    assert red.startswith(kept) and "[REDACTED:" in red and rules


def test_exact_span_for_whole_match_rule():
    text = "before ghp_" + "a" * 36 + " after"
    assert redact(text)[0] == "before [REDACTED:github_token] after"


def test_long_tokens_fully_redacted():
    for tok in ("ghp_" + "a" * 300, "sk-" + "b" * 1000, "github_pat_" + "c" * 500):
        red, _ = redact("x " + tok + " y")
        assert red == "x [REDACTED:" + red.split("[REDACTED:")[1].split("]")[0] + "] y"
        assert "a" * 10 not in red and "b" * 10 not in red and "c" * 10 not in red


def test_private_key_without_end_redacts_to_end():
    red, _ = redact("note\n-----BEGIN PRIVATE KEY-----\nMIIEvgIBADAN\nmore")
    assert red == "note\n[REDACTED:private_key]"


def test_two_private_keys_two_spans_and_trailing_text_kept():
    k = "-----BEGIN EC PRIVATE KEY-----\nabc\n-----END EC PRIVATE KEY-----"
    red, rules = redact(f"{k} middle {k} tail")
    assert red == "[REDACTED:private_key] middle [REDACTED:private_key] tail"
    assert rules == ["private_key", "private_key"]


def test_overlaps_merge_named_by_earliest():
    findings = ss._merge([Finding("jwt", 5, 20), Finding("bearer_token", 0, 10),
                          Finding("openai_key", 30, 40)])
    assert findings == [Finding("bearer_token", 0, 20), Finding("openai_key", 30, 40)]


def test_redaction_is_idempotent_and_deterministic():
    text = " ".join(t for ts in POSITIVE.values() for t in ts)
    once, _ = redact(text)
    assert redact(once)[0] == once and redact(text)[0] == once
    assert isinstance(once, RedactedText)


def test_prompt_safe_and_first_rule():
    assert prompt_safe("hello") == ("hello", False)
    assert prompt_safe("password=abc123!")[1] is True
    assert first_rule("my token ghp_" + "a" * 36) == "github_token"
    assert first_rule("nothing here") is None


def test_input_bound():
    scan("x" * N)
    with pytest.raises(ScanInputTooLarge) as e:
        scan("s3cret" + "x" * N)
    assert "s3cret" not in str(e.value) and "x" not in str(e.value)


# --------------------------------------------------------------------- timing
def _fill(unit):
    return (unit * (N // len(unit) + 1))[:N]


ADVERSARIAL = [
    "a" * N, "0" * N, " " * N, "\n" * N, _fill("aZ9_-./+:@= \t"),
    _fill("-----BEGIN "), "-----BEGIN " + _fill("A ")[: N - 11], _fill("-----BEGIN PRIVATE KEY-----"),
    _fill("AKIA"), _fill("aws_secret_access_key= "), "aws_secret_access_key" + " " * (N - 21),
    _fill("ghp_"), "ghp_" + "a" * (N - 4), _fill("github_pat_"),
    _fill("sk-"), "sk-" + "a" * (N - 3), _fill("sk-ant-"),
    _fill("xoxb-"), _fill("https://hooks.slack.com/services/"), _fill("AIza"), _fill("sk_live_"),
    _fill("eyJ"), _fill("eyJaaaaaaaaaaa."), "eyJ" + "a" * 49990 + ".eyJ" + "a" * (N - 49997),
    _fill("bearer "), "bearer" + " " * (N - 6),
    _fill("a://"), _fill("a://x:"), "http://" + "x" * (N - 7), "a://u:" + "p" * (N - 6),
    _fill("1 "), _fill("4111-"), "4" * N,
    _fill("password "), _fill("password:"), _fill("password is "), "password" + " " * (N - 8),
    "password=" + "x" * (N - 9), _fill("Bearer x"), _fill("ghp_a "), _fill("://@:"), _fill("-----END "),
]

_PIECES = ["sk-", "ghp_", "github_pat_", "eyJ", ".", "AKIA", "aws_secret_access_key=", "password ",
           "is ", ":", "=", "bearer ", "://", "@", "-----BEGIN ", "PRIVATE KEY-----", "-----END ",
           "AIza", "xoxb-", "sk_live_", "4111 ", "-", " ", "\t", "\n", "a" * 40, "0" * 19, "Z9_"]


def _fuzz(seed):
    rnd = random.Random(seed)
    out, size = [], 0
    while size < N:
        p = rnd.choice(_PIECES) * rnd.randint(1, 50)
        out.append(p)
        size += len(p)
    return "".join(out)[:N]


def _once_ms(fn, text):
    t = time.perf_counter()
    fn(text)
    return (time.perf_counter() - t) * 1000


def _bounded_ms(fn, text, limit):
    """One timed run; if it exceeds the limit, decide on the median of 3 (filters scheduler noise)."""
    ms = _once_ms(fn, text)
    if ms > limit:
        ms = statistics.median([ms, _once_ms(fn, text), _once_ms(fn, text)])
    return ms


def _per_rule_fns():
    fns = {"private_key": ss._private_keys}
    for rule, rx, group, check in ss._RULES:
        def run(text, rx=rx, check=check):
            for m in rx.finditer(text):
                if check is not None:
                    check(m)
        fns[rule] = run
    return fns


def test_adversarial_inputs_are_exact_size():
    assert len(ADVERSARIAL) == 42 and all(len(t) == N for t in ADVERSARIAL)


def test_timing_bounds():
    fns = _per_rule_fns()
    corpus = ADVERSARIAL + [_fuzz(20261124 + i) for i in range(200)]
    worst = {}
    for text in corpus:
        for rule, fn in fns.items():
            ms = _bounded_ms(fn, text, 50)
            worst[rule] = max(worst.get(rule, 0.0), ms)
            assert ms <= 50, (rule, ms)
        total = _bounded_ms(scan, text, 250)
        assert total <= 250, total
    assert set(worst) == set(RULE_NAMES)
