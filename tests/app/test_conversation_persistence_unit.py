#!/usr/bin/env python3
"""
Host-side unit tests for base_runner._conversation_persistence.

These are hermetic (no Docker/agent-server): they verify the parts of the
function that run on the host — directory creation & permissions, the stale-dir
wipe when no secret key exists, secret-key persistence/reuse, the OH_* env vars,
the deterministic conversation id, and the disable flag. The Docker end-to-end
mount behavior is covered separately by
tests/app/test_conversation_persistence_integration.py (integration/docker).

Regression focus (recent base_runner.py changes):
  * bind-mounted dirs are granted to the agent-server's uid=10001 so it can write
    (missing grant → PermissionError → 500 on POST /api/conversations);
  * when no secret key is present, pre-existing conversation dirs (encrypted with
    a now-unknown key) are wiped so the server starts fresh instead of raising
    AuthenticationError on resume.
"""

from __future__ import annotations

import stat
import uuid
from pathlib import Path

import pytest

from sciencehands.app.base_runner import _conversation_persistence

SESSION_KEY = "sh_cosolver_acme__lab__issue42"


@pytest.fixture(autouse=True)
def _clean_persist_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate the OH_* / persist env vars this function reads & writes."""
    for var in ("SCIENCEHANDS_PERSIST_CONVERSATIONS", "OH_CONVERSATIONS_PATH", "OH_SECRET_KEY"):
        monkeypatch.delenv(var, raising=False)


def _mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


def test_returns_deterministic_id_and_volume_mount(tmp_path: Path) -> None:
    conv_id, volume = _conversation_persistence(str(tmp_path), SESSION_KEY)

    # Deterministic: derived from the session key via uuid5.
    expected = uuid.uuid5(uuid.NAMESPACE_URL, f"sciencehands/{SESSION_KEY}")
    assert conv_id == expected

    host_dir = tmp_path / "agent_conversations"
    assert volume == f"{host_dir}:/sciencehands/conversations"
    # Env the in-container server reads is set.
    import os

    assert os.environ["OH_CONVERSATIONS_PATH"] == "/sciencehands/conversations"
    assert os.environ["OH_SECRET_KEY"]  # non-empty


def test_precreates_conversation_subdir_by_hex(tmp_path: Path) -> None:
    conv_id, _ = _conversation_persistence(str(tmp_path), SESSION_KEY)
    subdir = tmp_path / "agent_conversations" / conv_id.hex
    assert subdir.is_dir()
    # Keyed by .hex (no dashes) — the convention the agent-server uses.
    assert "-" not in conv_id.hex


def _agent_can_write(p: Path) -> bool:
    """Whether uid 10001 can create entries in ``p``, by mode or ACL."""
    import shutil
    import subprocess

    from sciencehands.app.container_access import AGENT_UID

    if _mode(p) & 0o003 == 0o003:
        return True
    if shutil.which("getfacl") is None:
        return False
    acl = subprocess.run(["getfacl", "-pn", str(p)], capture_output=True, text=True).stdout
    return f"user:{AGENT_UID}:rwx" in acl and "mask::rwx" in acl


def test_both_conversation_dirs_are_writable_by_the_container_uid(tmp_path: Path) -> None:
    """Both the parent conversations dir and the per-conversation subdir must be
    writable by the agent-server (uid=10001)."""
    conv_id, _ = _conversation_persistence(str(tmp_path), SESSION_KEY)
    host_dir = tmp_path / "agent_conversations"
    assert _agent_can_write(host_dir)
    assert _agent_can_write(host_dir / conv_id.hex)


def test_secret_key_persisted_and_reused_across_calls(tmp_path: Path) -> None:
    _conversation_persistence(str(tmp_path), SESSION_KEY)
    key_file = tmp_path / "agent_conversations" / ".oh_secret_key"
    assert key_file.is_file()
    first_key = key_file.read_text().strip()
    assert first_key

    # A second call (same workspace) must reuse the same key, not regenerate it.
    import os

    _conversation_persistence(str(tmp_path), SESSION_KEY)
    assert key_file.read_text().strip() == first_key
    assert os.environ["OH_SECRET_KEY"] == first_key


def test_undecryptable_conversation_is_stepped_over_not_wiped(tmp_path: Path) -> None:
    """A pre-existing conversation dir with NO secret key was encrypted with a
    key we no longer have, so the server must not try to resume it.

    This used to `rmtree` the dir. It now bumps the epoch instead: the derived
    conversation id changes, so the server starts fresh, and the undecryptable
    store stays on disk to be inspected. Same recovery, nothing destroyed —
    which is the rule the rest of the reset path follows.
    """
    from sciencehands.app import conversation_state as cs

    host_dir = tmp_path / "agent_conversations"
    host_dir.mkdir(parents=True)
    stale = host_dir / "deadbeefcafebabe"
    stale.mkdir()
    (stale / "events.jsonl").write_text('{"stale": true}')
    # No .oh_secret_key present -> undecryptable state.

    conv_id, _ = _conversation_persistence(str(tmp_path), SESSION_KEY)

    assert stale.is_dir(), "the old store is evidence, not garbage"
    assert (stale / "events.jsonl").read_text() == '{"stale": true}'
    assert (host_dir / ".oh_secret_key").is_file()
    assert (host_dir / conv_id.hex).is_dir()
    assert conv_id.hex != stale.name, "the fresh conversation must not reuse the id"
    assert cs.current_epoch(cs.read_state(host_dir)) == 1


def test_existing_key_preserves_conversation_dirs(tmp_path: Path) -> None:
    """When a secret key IS present, existing conversation dirs are NOT wiped —
    that's the resume path (decryptable state is kept)."""
    host_dir = tmp_path / "agent_conversations"
    host_dir.mkdir(parents=True)
    (host_dir / ".oh_secret_key").write_text("a" * 64)
    prior = host_dir / "0123456789abcdef"
    prior.mkdir()
    (prior / "events.jsonl").write_text('{"kept": true}')

    _conversation_persistence(str(tmp_path), SESSION_KEY)

    # Prior conversation state survives because the key can still decrypt it.
    assert prior.is_dir()
    assert (prior / "events.jsonl").read_text() == '{"kept": true}'


def test_disabled_returns_none_and_sets_no_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """SCIENCEHANDS_PERSIST_CONVERSATIONS=0 disables persistence entirely."""
    monkeypatch.setenv("SCIENCEHANDS_PERSIST_CONVERSATIONS", "0")
    conv_id, volume = _conversation_persistence(str(tmp_path), SESSION_KEY)
    assert conv_id is None
    assert volume is None
    # No directory created when disabled.
    assert not (tmp_path / "agent_conversations").exists()
