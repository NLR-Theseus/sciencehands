from __future__ import annotations

import base64
import json

import pytest

from sciencehands.viewer.redact import redact_text


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _stateless_installation_token() -> str:
    """A token shaped like GitHub's stateless ``ghs_`` format: ghs_ + a JWT."""
    header = _b64(json.dumps({"alg": "ES256", "typ": "JWT"}).encode())
    payload = _b64(json.dumps({"iss": "123", "exp": 1_900_000_000, "pad": "x" * 200}).encode())
    signature = _b64(bytes(range(256))[:64]) + "-_"
    return f"ghs_{header}.{payload}.{signature}"


@pytest.mark.parametrize(
    "token",
    [
        "ghs_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8",  # classic 40-char token
        "ghp_" + "Zz9" * 12,
        _stateless_installation_token(),
    ],
    ids=["classic-ghs", "classic-ghp", "stateless-ghs"],
)
def test_github_tokens_are_redacted_whole(token: str) -> None:
    text = f"export GH_TOKEN={token}\nremote: https://github.com/o/r"
    out = redact_text(text)
    assert token not in out
    # No fragment of the token survives, not even the part after the first dot.
    for part in token.removeprefix("ghs_").removeprefix("ghp_").split("."):
        assert part not in out
    assert out == "export GH_TOKEN=[REDACTED_GH_TOKEN]\nremote: https://github.com/o/r"


def test_stateless_token_is_long() -> None:
    assert len(_stateless_installation_token()) > 300
