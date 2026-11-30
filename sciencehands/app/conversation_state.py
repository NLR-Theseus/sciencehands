"""The per-session record of *which* agent a persisted conversation was built with.

The agent server restores the saved agent for an existing conversation id; the
freshly built one is never sent (``RemoteConversation.__init__`` assembles the
``agent`` payload only on the create path). So changing a model, prompt, tool
list, MCP server or team overlay has no effect on a resumed session. Only the
model case is loud, because LiteLLM rejects an unknown alias with a 400 — every
other kind of drift is silent.

This module holds the small state file that makes drift detectable, plus the
*epoch* that resolves it. Epoch 0 reproduces the historical conversation id
exactly; bumping it derives a different id, which the server 404s and therefore
creates fresh. The previous conversation stays on disk under its own id, so a
reset archives by construction — nothing is renamed and nothing is deleted.

Deliberately free of heavy imports: ``base_runner`` and the CLI both read it,
and the CLI must not drag in the agent stack to edit one JSON file.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from sciencehands.app import file_state

CONVERSATION_STATE_FILENAME = ".sciencehands_state.json"
CONVERSATIONS_DIRNAME = "agent_conversations"

#: Bump when the digest inputs change meaning, so a state file written by an
#: older version is adopted rather than compared against a differently-computed
#: digest (which would refuse to start for no real reason).
AGENT_SPEC_DIGEST_VERSION = 1

#: Field name -> what to call it in an operator-facing drift report.
_FIELD_LABELS = {
    "llm_model": "llm.model",
    "llm_base_url": "llm.base_url",
    "team_variation": "team.variation",
    "agent_config_digest": "role config",
    "identity": "identity",
    "identity_class": "identity class",
    "container_package_root": "package root",
    "execution_environment": "execution environment",
    "role": "role",
}


class ConversationSpecMismatch(RuntimeError):
    """A persisted conversation was built from a different agent spec.

    Raised before any completion is attempted, because the runner's agent would
    be silently discarded in favour of the saved one.
    """


def canonical_digest(value: Any) -> str:
    """SHA-256 of a value's canonical JSON form.

    Sorted keys and no whitespace so the same inputs digest identically across
    processes; ``default=str`` keeps an exotic YAML scalar (a date, say) from
    raising instead of hashing.
    """
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def read_state(conv_dir: Path) -> dict:
    """Read epoch state; damaged existing state must not select a retired epoch."""
    try:
        data = json.loads(
            (conv_dir / CONVERSATION_STATE_FILENAME).read_text(encoding="utf-8")
        )
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Cannot read conversation state in {conv_dir}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"Invalid conversation state in {conv_dir}")
    current_epoch(data)
    return data


def write_state(
    conv_dir: Path,
    *,
    epoch: int,
    spec_fields: Optional[dict] = None,
    resets: Optional[list] = None,
) -> dict:
    """Write the state file atomically and return what was written.

    Atomic because a crash mid-write would otherwise leave a truncated file that
    reads as "no state", silently adopting whatever spec came next.

    ``spec_fields=None`` records an epoch with no spec — which is what a reset
    leaves behind, so the next runner adopts the spec it actually builds with.
    """
    payload: dict = {"epoch": epoch}
    if spec_fields is not None:
        payload["spec_digest"] = canonical_digest(spec_fields)
        payload["spec_fields"] = spec_fields
    if resets:
        payload["resets"] = resets
    path = conv_dir / CONVERSATION_STATE_FILENAME
    file_state.atomic_write(path, payload)
    return payload


def current_epoch(state: dict) -> int:
    """Missing first-run epochs are zero; existing epochs must be nonnegative integers."""
    epoch = state.get("epoch", 0)
    if type(epoch) is not int or epoch < 0:
        raise RuntimeError(f"Invalid conversation epoch: {epoch!r}")
    return epoch


def conversation_key(session_key: str, epoch: int) -> str:
    """The string the conversation UUID is derived from.

    Epoch 0 reproduces the pre-epoch derivation byte for byte, so upgrading does
    not hand every live session a new id.
    """
    return f"sciencehands/{session_key}" + ("" if epoch == 0 else f"#{epoch}")


def describe_drift(saved: dict, current: dict) -> str:
    """Name the fields that changed, one per line.

    Naming them is the whole point of the guard: a changed model announces
    itself as a LiteLLM 400, but a changed prompt, tool list or overlay is
    otherwise invisible.
    """
    lines = []
    for key in sorted({*saved, *current}):
        if key == "version":
            continue
        before, after = saved.get(key), current.get(key)
        if before == after:
            continue
        label = _FIELD_LABELS.get(key, key)
        if key == "agent_config_digest":
            lines.append(f"  {label:<22} changed")
        else:
            lines.append(f"  {label:<22} {before!r} -> {after!r}")
    return "\n".join(lines) or "  (no individual field differs; digest version changed)"


def record_reset(conv_dir: Path) -> dict:
    """Bump the epoch, dropping the recorded spec so the next run adopts a fresh one.

    Appends an audit entry rather than replacing one, so a session reset three
    times shows all three — each naming the spec it retired, which is what makes
    a later "when did this stop running sonnet?" answerable. Nothing on disk is
    moved or removed: the previous conversation keeps its own id.
    """
    state = read_state(conv_dir)
    previous = current_epoch(state)
    entry = {
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "from_epoch": previous,
        "to_epoch": previous + 1,
    }
    saved_fields = state.get("spec_fields")
    if isinstance(saved_fields, dict):
        # What the retired conversation was built with, so the audit line is
        # readable without digging the old store out.
        entry["retired_spec"] = {
            k: saved_fields.get(k)
            for k in ("llm_model", "team_variation", "identity_class")
            if saved_fields.get(k) is not None
        }
    resets = state.get("resets")
    resets = [*resets, entry] if isinstance(resets, list) else [entry]
    return write_state(conv_dir, epoch=previous + 1, spec_fields=None, resets=resets)
