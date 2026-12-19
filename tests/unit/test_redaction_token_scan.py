"""The linear three-segment token scanner must match the reference regex
byte for byte and stay linear — the O(n^2) pattern stalled checkpoint
redaction for minutes on large journals (2026-12-15 review, H27 follow-up).
"""
import random
import time

from hanni.logs.redaction import (
    _THREE_SEGMENT_TOKEN,
    _redact_three_segment,
    redact_text,
)

REF = lambda s: _THREE_SEGMENT_TOKEN.sub('[REDACTED:token]', s)  # noqa: E731


def test_scanner_matches_reference_on_fuzzed_and_boundary_text():
    alpha = ['a', 'x', 'y', '9', '_', '-', '.', ' ', '=', '"', "'", 'k']
    random.seed(1234)
    cases = [
        'a' * 30 + '.' + 'b' * 6 + '.' + 'c' * 40,
        'a' * 23 + '.' + 'b' * 6 + '.' + 'c' * 27,
        'a' * 24 + '.' + 'b' * 7 + '.' + 'c' * 27,
        'a' * 24 + '.' + 'b' * 6 + '.' + 'c' * 26,
        'pre ' + 'a' * 30 + '.' + 'b' * 6 + '.' + 'c' * 30 + ' post',
        '....' + 'x' * 30 + '.' + 'y' * 6 + '.' + 'z' * 30 + '.' + 'w' * 6,
        'token=' + 'a' * 40 + '.' + 'b' * 6 + '.' + 'c' * 30,
        '',
    ]
    for index in range(800):
        cases.append(''.join(random.choice(alpha) for _ in range(random.randint(0, 300))))
        parts = []
        for _ in range(random.randint(1, 6)):
            parts.append('x' * random.choice([0, 5, 23, 24, 25, 40, 300]))
            parts.append('.' * random.randint(0, 2))
        cases.append(''.join(parts))
    for text in cases:
        assert _redact_three_segment(text) == REF(text), repr(text[:80])


def test_real_token_is_redacted_and_ordinary_text_survives():
    token = 'eyJhbGciOiJIUzI1NiJ9eyJh' + '.' + 'abcdef' + '.' + 'X' * 40
    assert '[REDACTED:token]' in _redact_three_segment(token)
    assert _redact_three_segment('config.value=1') == 'config.value=1'


def test_long_runs_redact_in_linear_time():
    started = time.monotonic()
    redact_text('x' * 200_000)
    assert time.monotonic() - started < 2.0
