"""M8: what counts as a JWT-like token for the exit redactor (leader's ruling, 2026-12-14).

``tests/jwt-vectors.json`` is a byte-identical copy of
``docs/design/probes/m8/jwt-vectors.json``. A token is redacted when it starts with
``eyJ``, has three or more base64url segments separated by dots (each at least four
characters) and is not immediately next to a letter, digit or underscore on either side
(a hyphen or a dot may precede it). The second segment need not start with ``eyJ``: the
key of an encrypted token does not.

The redaction entry the engine calls before formatting (``redact_value``) must change the
input exactly when the vector says ``redacted``. The input is the concatenation of
``parts``: a string, or ``{"repeat": [unit, times]}``. Every vector runs as a plain
string and as a string field of a result object.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from debug_agent.redaction import redact_value

VECTORS = json.loads(Path(__file__).with_name("jwt-vectors.json").read_text(encoding="utf-8"))["vectors"]


def _input(parts: list) -> str:
    out = []
    for part in parts:
        if isinstance(part, dict):
            unit, times = part["repeat"]
            out.append(unit * times)
        else:
            out.append(part)
    return "".join(out)


@pytest.mark.parametrize("vector", VECTORS, ids=[v["name"] for v in VECTORS])
def test_m8_jwt_vector(vector):
    text = _input(vector["parts"])
    want = vector["redacted"]

    out = redact_value(text)
    changed = out != text
    assert changed is want, f"plain string: redacted={changed}, want {want}: {out!r}"

    wrapped = {"note": text}
    out_obj = redact_value(wrapped)
    changed_obj = out_obj != wrapped
    assert changed_obj is want, f"string field: redacted={changed_obj}, want {want}: {out_obj!r}"

    if want:
        # The token itself is gone; whatever else the rules did, no header segment survives.
        assert "eyJhbGci" not in json.dumps(out_obj, ensure_ascii=False), out_obj
    else:
        # Nothing to mask: the original object comes back unchanged.
        assert out is text
        assert out_obj is wrapped
