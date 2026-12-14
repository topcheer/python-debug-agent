"""M8 rule R: the redactor stays fast on long strings (``docs/design/m8-rules.md``, R).

The redaction entry the engine calls before formatting is ``redact_value``, the first
line of ``DebugEngine._serialize_tool_result``. R3 holds it to 200 ms per case on the R2
inputs, with L2 at most 5 times L1 (linear growth).

The PEM path is pinned as well. It used to be two regex substitutions; the lazy
``[\\s\\S]*?`` between a BEGIN and an END header rescanned the rest of the string for
every BEGIN header it could not close, so a long string that repeats the header took
time proportional to headers times length: 2.5 seconds for 256,000 characters (2000
lines), four times slower each time the input doubled.
"""

from __future__ import annotations

import json
import random
import re
import statistics
import time

import pytest

from debug_agent import redaction
from debug_agent.redaction import REDACTED, redact_value

BAR_SECONDS = 0.2  # R3: every case within 200 ms
LINEAR_BAR = 5.0  # R3: L2 takes at most 5 times L1

# The header marker is written in two halves so that secret scanners do not take it for
# a key (same convention as the PEM fixture in test_secret_redaction.py).
_BEGIN_L = "-----BEGIN "
_END_L = "-----END "
_HEADER_R = "PRIVATE KEY-----"


def _begin(kind: str = "") -> str:
    return f"{_BEGIN_L}{kind}{_HEADER_R}"


def _end(kind: str = "") -> str:
    return f"{_END_L}{kind}{_HEADER_R}"


def _r2_inputs() -> dict[str, object]:
    """The R2 inputs, built fresh so no run sees an already redacted value."""
    return {
        "L1": {"pad": "x" * 15000},
        "L2": {"pad": "x" * 50000},
        "L3": {"pad": "eyJhbGciOiJIUzI1NiJ9." + "AbCdEfGh12" * 1500 + "." + "Zx9Yy8Xx7Ww6" * 12},
        "A": {"rows": [{"id": i, "p": "x" * 100} for i in range(2000)]},
    }


def _expected_output(name: str, value):
    """L3 is a JWT-like token under the M8 ruling (three segments, the second not ``eyJ``),
    so it is masked; the other three inputs hold no secret and come back as the same object."""
    if name == "L3":
        return {"pad": REDACTED}
    return value


def _median_ms(value, runs: int = 5) -> float:
    redact_value(value)  # R1: warm process, the first run is not counted
    samples = []
    for _ in range(runs):
        start = time.perf_counter()
        redact_value(value)
        samples.append((time.perf_counter() - start) * 1000)
    return statistics.median(samples)


@pytest.mark.parametrize("name", ["L1", "L2", "L3", "A"])
def test_m8_r_r2_input_is_within_the_bar(name):
    """R2/R3: each long-string input goes through redact_value in at most 200 ms."""
    value = _r2_inputs()[name]
    assert redact_value(value) == _expected_output(name, value)
    assert _median_ms(value) <= BAR_SECONDS * 1000


def test_m8_r_long_string_cost_grows_linearly():
    """R3: L2 (50,000 characters) takes at most 5 times L1 (15,000 characters)."""
    inputs = _r2_inputs()
    l1 = _median_ms(inputs["L1"], runs=15)
    l2 = _median_ms(inputs["L2"], runs=15)
    assert l2 <= LINEAR_BAR * l1


def _begin_flood(lines: int) -> str:
    return (_begin() + "x" * 100 + "\n") * lines


def test_m8_r_pem_begin_flood_is_masked_in_linear_time():
    """A string that repeats the BEGIN header without an END is masked once, in linear time.

    Before the fix this took about 2.5 seconds (2000 lines, 256,000 characters) because
    the lazy regex rescanned the rest of the string for every header.
    """
    flood = _begin_flood(2000)
    assert len(flood) > 250_000

    start = time.perf_counter()
    assert redact_value(flood) == REDACTED
    elapsed = time.perf_counter() - start
    assert elapsed <= BAR_SECONDS

    # The same text as a JSON document (a tool result that carries the log as a field).
    wrapped = json.dumps({"log": flood, "lines": 2000})
    start = time.perf_counter()
    out = redact_value(wrapped)
    elapsed = time.perf_counter() - start
    assert json.loads(out) == {"log": REDACTED, "lines": 2000}
    assert elapsed <= BAR_SECONDS


# The two substitutions the redactor used before M8: complete blocks first (each BEGIN
# takes the nearest END after it), then every BEGIN left without an END hides the rest
# of the string. The current implementation must give exactly these results.
_HEADER = "[" + "A-Z0-9 ]*"  # the key type inside a header
_ORACLE_BLOCK = re.compile(
    _BEGIN_L + _HEADER + _HEADER_R + r"[\s\S]*?" + _END_L + _HEADER + _HEADER_R
)
_ORACLE_TRUNCATED = re.compile(_BEGIN_L + _HEADER + _HEADER_R + r"[\s\S]*$")


def _oracle(text: str) -> str:
    return _ORACLE_TRUNCATED.sub(REDACTED, _ORACLE_BLOCK.sub(REDACTED, text))


def test_m8_r_pem_masking_keeps_the_result_of_the_two_regexes():
    assert redaction._redact_pem_blocks("") == ""
    assert redaction._redact_pem_blocks("no key here") == "no key here"

    begin, end = _begin("RSA "), _end("RSA ")
    handcrafted = [
        f"pre {begin}\nMIIB\n{end} post",
        f"{begin}\nA\n{end}\n{begin}\nB\n{end}",
        f"pre {begin}\nMIIB",  # truncated: no END follows
        f"{begin}\nA\n{begin}\nB\n{end}",  # the first BEGIN takes the (only) END
        f"{begin}\nA\n{begin}\nB",  # first BEGIN has no END: everything after it is masked
        f"{end}\n{begin}\nA\n{end}",
        f"{end} only",
        f"{_begin('ENCRYPTED ')}\nA\n{_end('ENCRYPTED ')}",
        _begin()[:-1],  # one dash short: not a header
        begin,  # header at the very end
    ]
    for text in handcrafted:
        assert redaction._redact_pem_blocks(text) == _oracle(text), text
        assert redaction.redact_string(text) == _oracle(text), text

    tokens = [
        _begin(),
        _begin("RSA "),
        _begin("EC "),
        _begin("OPENSSH "),
        _end(),
        _end("RSA "),
        _end("EC "),
        _BEGIN_L,
        " " + _HEADER_R,
        _END_L,
        "----",
        " ",
        "\n",
        "abc",
        "MIIBVAIBADANBg",
        "[REDACTED]",
    ]
    rng = random.Random(20261214)
    for _ in range(4000):
        text = "".join(rng.choice(tokens) for _ in range(rng.randint(0, 10)))
        assert redaction._redact_pem_blocks(text) == _oracle(text), repr(text)
