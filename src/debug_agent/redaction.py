"""Unified secret redaction for all debug agent tool outputs and inspectors.

Implements the cross-agent M3 contract:
- Always-on exit redaction (no disable switch, no opt-out env var).
- Case/separator/camelCase-insensitive key-name matching with metadata exemptions.
- Value-pattern redaction across all strings (including nested JSON strings).
- Unified ``[REDACTED]`` placeholder that never leaks prefix, suffix, or length.
- 8-char SHA-256 hash helper for session identifiers (never raw session IDs).
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from collections import ChainMap, defaultdict, deque
from typing import Any

REDACTED = "[REDACTED]"


class SafeDigest(str):
    """Short non-reversible digest (e.g. 8-char SHA-256 hex prefix) for session IDs.

    Because ``session_id`` is a sensitive key root for arbitrary tools, returning
    a ``SafeDigest`` from ``get_active_sessions`` lets the exit redactor preserve
    the safe 8-char hash while still masking raw ``session_id`` strings elsewhere.
    """


def hash_identifier(value: Any) -> SafeDigest:
    """Return the first 8 lowercase hex characters of SHA-256(str(value))."""
    digest = hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:8]
    return SafeDigest(digest)


# ─── Key-name rules (M3 rules 2 & 3) ─────────────────────────────────────────

_CAMEL_BOUNDARY_1 = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_BOUNDARY_2 = re.compile(r"([a-z0-9])([A-Z])")
_SEP_RE = re.compile(r"[^a-zA-Z0-9]+")

_METADATA_TOKENS = frozenset({
    "count",
    "size",
    "length",
    "enabled",
    "present",
    "type",
    "name",
    "ttl",
    "expiry",
    "max",
    "min",
    "limit",
    "timeout",
    "age",
    "status",
    "policy",
    "algorithm",
    "configured",
    "required",
    "rotation",
})
_METADATA_PREFIXES = frozenset({"has", "is"})

_SENSITIVE_TOKENS = frozenset({
    "password",
    "passwords",
    "passwd",
    "pwd",
    "secret",
    "secrets",
    "token",
    "tokens",
    "credential",
    "credentials",
    "authorization",
    "cookie",
    "cookies",
    "jwt",
    "bearer",
    "dsn",
})

_SENSITIVE_COMPACT_ROOTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "apikey",
    "accesskey",
    "privatekey",
    "signingkey",
    "encryptionkey",
    "credential",
    "authorization",
    "setcookie",
    "cookie",
    "sessionid",
    "connectionstring",
    "clientsecret",
    "accountkey",
    "sharedaccesskey",
)


def _tokenize_key(key: str) -> list[str]:
    s = _CAMEL_BOUNDARY_1.sub(r"\1_\2", str(key))
    s = _CAMEL_BOUNDARY_2.sub(r"\1_\2", s)
    return [tok.lower() for tok in _SEP_RE.split(s) if tok]


def is_sensitive_key(key: str) -> bool:
    """Return True when *key* names a secret (and not a metadata descriptor)."""
    tokens = _tokenize_key(key)
    if not tokens:
        return False
    if tokens[0] in _METADATA_PREFIXES:
        return False
    if any(tok in _METADATA_TOKENS for tok in tokens):
        return False
    if any(tok in _SENSITIVE_TOKENS for tok in tokens):
        return True
    compact = "".join(tokens)
    return any(root in compact for root in _SENSITIVE_COMPACT_ROOTS)


# ─── Value-pattern rules (M3 rule 4) ─────────────────────────────────────────

# Headers of a PEM private key block. The blocks are paired by _redact_pem_blocks in one
# left-to-right pass instead of a lazy ``[\s\S]*?`` regex, which rescanned the rest of the
# string for every BEGIN header it could not close (quadratic on a long string that
# repeats the header; M8 rule R).
_PEM_BEGIN_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_PEM_END_RE = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY-----")

_SENSITIVE_HEADER_LINE_RE = re.compile(
    r"(?im)^([ \t]*(?:Authorization|Proxy-Authorization|Cookie|Set-Cookie|X-API-Key)[ \t]*:[ \t]*)"
    r"(?!\[REDACTED\][ \t]*$)(.+)$"
)

# A JWT-like token (rule R7, revised on 2026-12-14): starts with ``eyJ``, goes on with at
# least 4 base64url characters and is followed by two or more dot-separated segments.
# Every further dot-separated segment belongs to the token, and a segment after the first
# may be empty (an encrypted token whose key is not carried in it has an empty second
# segment). A token is not immediately next to a letter, digit or underscore on either
# side (a hyphen or a dot next to it does not stop the redaction). The second segment need
# not start with ``eyJ``. The whole token is masked, never a part of it (vectors in
# docs/design/probes/m8/jwt-vectors.json).
_JWT_RE = re.compile(
    r"(?<![A-Za-z0-9_])eyJ[A-Za-z0-9_-]{4,}(?:\.[A-Za-z0-9_-]*){2,}(?![A-Za-z0-9_])"
)

_SECRET_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"sk-[A-Za-z0-9_-]{10,}"
    r"|ghp_[A-Za-z0-9]{10,}"
    r"|github_pat_[A-Za-z0-9_]{10,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{16,}"
    r"|xox[a-zA-Z]-[A-Za-z0-9-]{8,}"
    r"|glpat-[A-Za-z0-9_-]{10,}"
    r"|hvs\.[A-Za-z0-9_-]{10,}"
    r")"
)

_URL_CRED_RE = re.compile(
    r"\b([a-zA-Z][a-zA-Z0-9+.-]{0,31}://)(?!\[REDACTED\]@)([^\s/@:]*:[^\s/@]+)@"
)

_CONN_STR_SECRET_RE = re.compile(
    r"(?i)(\b(?:password|pwd|accountkey|sharedaccesskey)\s*=\s*)"
    r"(?!\[REDACTED\])(?:\"[^\"]*\"|'[^']*'|[^;\s,\"')\}]+)"
)

_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:access_token|api_key|apikey|token|secret|password|passwd|pwd|key|"
    r"auth|signature|sig|client_secret|session_id|jwt)=)"
    r"(?!\[REDACTED\])([^&#\s\"']+)"
)

_BEARER_RE = re.compile(
    r"(?i)\b(Bearer)\s+(?!\[REDACTED\])([A-Za-z0-9._~+/=-]{6,})"
)

_BASIC_RE = re.compile(
    r"(?<![A-Za-z0-9])(Basic)\s+(?!\[REDACTED\])(?!(?:[A-Z]?[a-z]+)(?:\s|$|[.,;]))"
    r"([A-Za-z0-9._~+/:=-]{4,})"
)

_CACHE_KEY_PREFIX_RE = re.compile(r"^([A-Za-z0-9_.-]{1,64}?)([:=])(.+)$")
_CACHE_KEY_SENSITIVE_PREFIXES = frozenset({"session", "sess", "sid", "auth"})


def _redact_pem_blocks(s: str) -> str:
    """Mask every PEM private key block, and any BEGIN header left without an END.

    Same result as replacing each ``BEGIN ... END`` block (a BEGIN takes the nearest
    END after it) and then every remaining BEGIN header together with the rest of the
    string. Each header is found once, so the work is linear in the length of *s*.
    """
    begin = _PEM_BEGIN_RE.search(s)
    if begin is None:
        return s
    parts: list[str] = []
    copied = 0
    while begin is not None:
        end = _PEM_END_RE.search(s, begin.end())
        parts.append(s[copied:begin.start()])
        parts.append(REDACTED)
        if end is None:
            return "".join(parts)
        copied = end.end()
        begin = _PEM_BEGIN_RE.search(s, copied)
    parts.append(s[copied:])
    return "".join(parts)


def _redact_raw_text(text: str) -> str:
    """Apply all value-pattern redactions to a plain string (idempotent)."""
    s = text
    if "PRIVATE KEY-----" in s:
        s = _redact_pem_blocks(s)
    if ":" in s:
        s = _SENSITIVE_HEADER_LINE_RE.sub(rf"\1{REDACTED}", s)
    if "eyJ" in s:
        s = _JWT_RE.sub(REDACTED, s)
    s = _SECRET_PREFIX_RE.sub(REDACTED, s)
    if "://" in s and "@" in s:
        s = _URL_CRED_RE.sub(rf"\1{REDACTED}@", s)
    if "=" in s:
        s = _CONN_STR_SECRET_RE.sub(rf"\1{REDACTED}", s)
        if "?" in s or "&" in s:
            s = _QUERY_SECRET_RE.sub(rf"\1{REDACTED}", s)
    if " " in s or "\t" in s:
        s = _BEARER_RE.sub(rf"\1 {REDACTED}", s)
        s = _BASIC_RE.sub(rf"\1 {REDACTED}", s)
    return s


def redact_string(text: str) -> str:
    """Redact secrets inside a string, parsing JSON objects/arrays when valid."""
    if isinstance(text, SafeDigest) or not text:
        return text
    stripped = text.strip()
    if (stripped.startswith("{") and stripped.endswith("}")) or (
        stripped.startswith("[") and stripped.endswith("]")
    ):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, (dict, list)):
            redacted, count = redact_value_with_count(parsed)
            if count > 0:
                return json.dumps(redacted, ensure_ascii=False)
            return text
    return _redact_raw_text(text)


def redact_cache_key(key: Any) -> Any:
    """Redact secret-like cache keys while leaving normal keys readable."""
    if not isinstance(key, str):
        return redact_value(key)
    s = redact_string(key)
    m = _CACHE_KEY_PREFIX_RE.match(s)
    if m:
        prefix, sep, rest = m.group(1), m.group(2), m.group(3)
        if rest != REDACTED and (
            prefix.lower() in _CACHE_KEY_SENSITIVE_PREFIXES or is_sensitive_key(prefix)
        ):
            return f"{prefix}{sep}{REDACTED}"
    return s


def _rebuild_dict(orig: dict[Any, Any], items: list[tuple[Any, Any]]) -> Any:
    """Rebuild a dict or dict subclass (e.g. OrderedDict, defaultdict) preserving its type."""
    if type(orig) is dict:
        return dict(items)
    if isinstance(orig, defaultdict):
        try:
            return type(orig)(orig.default_factory, items)
        except TypeError:
            return dict(items)
    try:
        return type(orig)(items)
    except TypeError:
        return dict(items)


def redact_value_with_count(value: Any) -> tuple[Any, int]:
    """Recursively redact secrets in *value*, returning ``(redacted, masked_count)``.

    Identity guarantee: any subtree where no value is masked is returned as the
    exact original object (``result is value``), preserving all container and
    scalar types without mutating inputs.

    Type-preserving rebuilds (only on affected paths):
    - ``dict`` subclasses (e.g. ``OrderedDict``, ``defaultdict``): rebuilt with
      the same class; falls back to plain ``dict`` if its constructor rejects
      an ``items`` iterable.
    - ``namedtuple``: checked by field name and value, rebuilt via
      ``type(obj)(*values)``; falls back to plain ``tuple`` on ``TypeError``.
    - ``list`` / ``tuple`` / ``set`` / ``frozenset`` / ``deque`` / ``ChainMap``:
      rebuilt with the same class (preserving ``deque.maxlen``); falls back to
      the corresponding built-in/stdlib container on ``TypeError``.
    - ``dataclass`` instances: checked by field name and value, rebuilt via
      ``dataclasses.replace``; falls back to a plain ``dict`` of redacted fields
      if ``replace`` fails (e.g. ``init=False`` or custom ``__init__``).
    - ``bytes`` / ``bytearray``: returned as-is when clean; degrades to a
      redacted UTF-8 ``str`` when a secret is masked inside the bytes.
    """
    if isinstance(value, SafeDigest):
        return value, 0
    if value is None or isinstance(value, (bool, int, float)):
        return value, 0
    if isinstance(value, str):
        redacted = redact_string(value)
        if redacted == value:
            return value, 0
        return redacted, 1
    if isinstance(value, (bytes, bytearray)):
        decoded = value.decode("utf-8", errors="replace")
        redacted = redact_string(decoded)
        if redacted == decoded:
            return value, 0
        return redacted, 1
    if isinstance(value, dict):
        items: list[tuple[Any, Any]] = []
        count = 0
        changed = False
        for k, v in value.items():
            if isinstance(v, SafeDigest):
                items.append((k, v))
            elif is_sensitive_key(str(k)):
                if v is None or isinstance(v, bool):
                    items.append((k, v))
                else:
                    items.append((k, REDACTED))
                    count += 1
                    changed = True
            else:
                rv, sub_count = redact_value_with_count(v)
                items.append((k, rv))
                count += sub_count
                if sub_count > 0 or rv is not v:
                    changed = True
        if not changed:
            return value, 0
        return _rebuild_dict(value, items), count
    if isinstance(value, ChainMap):
        new_maps: list[Any] = []
        count = 0
        changed = False
        for m in value.maps:
            rm, sub_count = redact_value_with_count(m)
            new_maps.append(rm)
            count += sub_count
            if sub_count > 0 or rm is not m:
                changed = True
        if not changed:
            return value, 0
        try:
            return type(value)(*new_maps), count
        except TypeError:
            return ChainMap(*new_maps), count
    if isinstance(value, list):
        out_list: list[Any] = []
        count = 0
        changed = False
        for item in value:
            rv, sub_count = redact_value_with_count(item)
            out_list.append(rv)
            count += sub_count
            if sub_count > 0 or rv is not item:
                changed = True
        if not changed:
            return value, 0
        if type(value) is list:
            return out_list, count
        try:
            return type(value)(out_list), count
        except TypeError:
            return out_list, count
    if isinstance(value, tuple):
        fields = getattr(value, "_fields", None)
        out_items: list[Any] = []
        count = 0
        changed = False
        if isinstance(fields, tuple) and len(fields) == len(value):
            for fname, item in zip(fields, value):
                if isinstance(item, SafeDigest):
                    out_items.append(item)
                elif is_sensitive_key(str(fname)):
                    if item is None or isinstance(item, bool):
                        out_items.append(item)
                    else:
                        out_items.append(REDACTED)
                        count += 1
                        changed = True
                else:
                    rv, sub_count = redact_value_with_count(item)
                    out_items.append(rv)
                    count += sub_count
                    if sub_count > 0 or rv is not item:
                        changed = True
            if not changed:
                return value, 0
            try:
                return type(value)(*out_items), count
            except TypeError:
                return tuple(out_items), count
        for item in value:
            rv, sub_count = redact_value_with_count(item)
            out_items.append(rv)
            count += sub_count
            if sub_count > 0 or rv is not item:
                changed = True
        if not changed:
            return value, 0
        if type(value) is tuple:
            return tuple(out_items), count
        try:
            return type(value)(out_items), count
        except TypeError:
            return tuple(out_items), count
    if isinstance(value, deque):
        out_dq: list[Any] = []
        count = 0
        changed = False
        for item in value:
            rv, sub_count = redact_value_with_count(item)
            out_dq.append(rv)
            count += sub_count
            if sub_count > 0 or rv is not item:
                changed = True
        if not changed:
            return value, 0
        try:
            return type(value)(out_dq, maxlen=value.maxlen), count
        except TypeError:
            return deque(out_dq, maxlen=value.maxlen), count
    if isinstance(value, (set, frozenset)):
        out_set: list[Any] = []
        count = 0
        changed = False
        for item in value:
            rv, sub_count = redact_value_with_count(item)
            out_set.append(rv)
            count += sub_count
            if sub_count > 0 or rv is not item:
                changed = True
        if not changed:
            return value, 0
        fallback_cls = frozenset if isinstance(value, frozenset) else set
        try:
            return type(value)(out_set), count
        except TypeError:
            return fallback_cls(out_set), count
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        all_fields: dict[str, Any] = {}
        updates: dict[str, Any] = {}
        count = 0
        changed = False
        non_init_changed = False
        for f in dataclasses.fields(value):
            try:
                fval = getattr(value, f.name)
            except AttributeError:
                continue
            if isinstance(fval, SafeDigest):
                rv = fval
            elif is_sensitive_key(f.name):
                if fval is None or isinstance(fval, bool):
                    rv = fval
                else:
                    rv = REDACTED
                    count += 1
                    changed = True
                    if f.init:
                        updates[f.name] = rv
                    else:
                        non_init_changed = True
            else:
                rv, sub_count = redact_value_with_count(fval)
                count += sub_count
                if sub_count > 0 or rv is not fval:
                    changed = True
                    if f.init:
                        updates[f.name] = rv
                    else:
                        non_init_changed = True
            all_fields[f.name] = rv
        if not changed:
            return value, 0
        if not non_init_changed:
            try:
                return dataclasses.replace(value, **updates), count
            except TypeError:
                pass
        return all_fields, count
    return value, 0


def redact_value(value: Any) -> Any:
    """Recursively redact secrets in *value* while preserving clean subtrees and container types.

    See :func:`redact_value_with_count` for identity and type-fallback details.
    """
    redacted, _ = redact_value_with_count(value)
    return redacted
