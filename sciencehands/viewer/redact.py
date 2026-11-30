"""Secret scrubbing for anything the viewer renders.

The conversation event store and ``meta.json`` carry real credentials (the
encrypted LLM ``api_key``, and GitHub tokens that leak into command echoes), so
every string and config value goes through here before it reaches HTML or JSON.
"""

from __future__ import annotations

import re
from typing import Any

REDACTED = "[REDACTED]"

# Key names whose *values* are never safe to show, regardless of content.
_SECRET_KEY_RE = re.compile(
    r"(api[_-]?key|token|secret|password|passwd|credential|authorization)", re.I
)
_TOKEN_COUNT_KEYS = {
    "max_tokens", "max_input_tokens", "max_output_tokens", "max_completion_tokens",
    "prompt_tokens", "completion_tokens", "input_tokens", "output_tokens",
    "total_tokens", "reasoning_tokens", "cached_tokens", "cache_read_tokens",
    "cache_write_tokens",
}

# Value shapes that must be scrubbed wherever they appear in free text.
_VALUE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Stateless App installation tokens (GitHub, 2026) are JWTs of a few hundred characters:
    # ``ghs_`` then base64url segments joined by dots, so ``.``, ``-`` and ``_``
    # all appear. Matching only alphanumerics left them wholly unredacted.
    (re.compile(r"gh[pousr]_[A-Za-z0-9._\-]{16,}"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"x-access-token:[^@\s]+@"), "x-access-token:[REDACTED]@"),
    (re.compile(r"sk-[A-Za-z0-9_\-]{16,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"Bearer\s+[A-Za-z0-9._\-]{12,}"), "Bearer [REDACTED]"),
    (re.compile(r"x-api-key=[^,\s\"']+", re.I), "x-api-key=[REDACTED]"),
    (re.compile(r"(?<=x-api-key:)\s*[^,\s\"']+", re.I), "[REDACTED]"),
    (re.compile(r"(?<=x-access-token:)\s*[^,\s\"']+", re.I), "[REDACTED]"),
    # Fernet blob, e.g. the encrypted api_key persisted in meta.json.
    (re.compile(r"gAAAAA[A-Za-z0-9_\-=]{20,}"), "[REDACTED_ENCRYPTED]"),
]


def redact_text(text: str) -> str:
    for pattern, replacement in _VALUE_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def redact_obj(obj: Any) -> Any:
    """Recursively redact a JSON-ish structure by key name and value shape."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for key, value in obj.items():
            if key in _TOKEN_COUNT_KEYS and isinstance(value, (int, float)):
                out[key] = value
            elif isinstance(key, str) and _SECRET_KEY_RE.search(key):
                out[key] = REDACTED if value is not None else None
            else:
                out[key] = redact_obj(value)
        return out
    if isinstance(obj, list):
        return [redact_obj(v) for v in obj]
    if isinstance(obj, str):
        return redact_text(obj)
    return obj
