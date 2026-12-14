"""M8: what counts as a JWT-like token for the exit redactor (rule R7, revised 2026-12-14).

``tests/jwt-vectors.json`` is a byte-identical copy of
``docs/design/probes/m8/jwt-vectors.json``. A token starts with ``eyJ``, goes on with at
least 4 base64url characters and is followed by two or more dot-separated segments; every
further dot-separated segment belongs to the token and a segment after the first may be
empty (an encrypted token whose key is not carried in it). A token is not immediately next
to a letter, digit or underscore on either side. The whole token is masked, never a part.

The redaction entry the engine calls before formatting (``redact_value``) must:

- return a vector with ``redacted: false`` exactly as it went in;
- change a vector with ``redacted: true``, and leave none of its token segments of 6 or
  more characters in the output (masking only the first three segments is not enough).

The input is the concatenation of ``parts``: a string, or ``{"repeat": [unit, times]}``.
An entry of ``tokens`` is a string, or a list of parts to join. Every vector runs as a
plain string and as a string field of a result object.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from debug_agent import redaction
from debug_agent.redaction import redact_value

VECTORS = json.loads(Path(__file__).with_name("jwt-vectors.json").read_text(encoding="utf-8"))["vectors"]
MIN_SEGMENT = 6  # a dot-separated segment of this length or more must not survive


def _join(parts) -> str:
    out = []
    for part in parts:
        if isinstance(part, dict):
            unit, times = part["repeat"]
            out.append(unit * times)
        else:
            out.append(part)
    return "".join(out)


def _surviving_segments(output: str, tokens: list) -> list[str]:
    """Token segments of MIN_SEGMENT or more characters that are still in *output*."""
    survivors = []
    for entry in tokens:
        token = entry if isinstance(entry, str) else _join(entry)
        for segment in token.split("."):
            if len(segment) >= MIN_SEGMENT and segment in output:
                survivors.append(segment[:24] + "...")
    return survivors


def _check(vector: dict, text: str, output: str) -> None:
    if vector["redacted"]:
        assert output != text, f"not redacted: {output[:120]!r}"
        survivors = _surviving_segments(output, vector["tokens"])
        assert not survivors, f"token segments still in the output: {survivors}"
    else:
        assert output == text, f"changed although redacted is false: {output[:120]!r}"


@pytest.mark.parametrize("vector", VECTORS, ids=[v["name"] for v in VECTORS])
def test_m8_jwt_vector(vector):
    text = _join(vector["parts"])

    _check(vector, text, redact_value(text))

    wrapped = {"note": text}
    out_obj = redact_value(wrapped)
    assert list(out_obj) == ["note"], out_obj
    _check(vector, text, out_obj["note"])


def test_m8_jwt_pattern_is_the_shared_python_spelling():
    """Python has lookaround, so its pattern is the ``pattern_python`` spelling of rule R7."""
    spec = json.loads(Path(__file__).with_name("jwt-vectors.json").read_text(encoding="utf-8"))
    assert redaction._JWT_RE.pattern == spec["pattern_python"]
