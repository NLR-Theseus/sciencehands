from __future__ import annotations

import json
import time
from pathlib import Path

from sciencehands.app.app import _log_aggregated_token_usage
from sciencehands.app.data_models import AgentRole, AgentSession, SessionStatus


def _session(session_id: str, workspace_dir: str) -> AgentSession:
    return AgentSession(
        session_id=session_id,
        role=AgentRole.COADVISOR,
        repo="owner/repo",
        status=SessionStatus.RUNNING,
        tmux_session_name=session_id,
        workspace_dir=workspace_dir,
    )


def _session_mgr(active_sessions: list[AgentSession]):
    class _Registry:
        def all_active(self):
            return active_sessions

    class _Mgr:
        registry = _Registry()

    return _Mgr()


def test_log_aggregated_token_usage_sums_multiple_live_snapshots(
    tmp_path: Path, capsys
):
    ws1 = tmp_path / "s1"
    ws2 = tmp_path / "s2"
    ws1.mkdir()
    ws2.mkdir()
    now = time.time()
    (ws1 / "usage.json").write_text(
        json.dumps(
            {
                "ts": now,
                "combined": {
                    "prompt_tokens": 10,
                    "completion_tokens": 20,
                    "cache_read_tokens": 1,
                    "cache_write_tokens": 2,
                    "reasoning_tokens": 3,
                    "cost": 0.1,
                },
            }
        )
    )
    (ws2 / "usage.json").write_text(
        json.dumps(
            {
                "ts": now,
                "combined": {
                    "prompt_tokens": 5,
                    "completion_tokens": 7,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                    "reasoning_tokens": 1,
                    "cost": 0.2,
                },
            }
        )
    )

    _log_aggregated_token_usage(_session_mgr([_session("s1", str(ws1)), _session("s2", str(ws2))]))
    out = capsys.readouterr().out
    assert "token usage across 2 active session(s)" in out
    assert "p=15" in out
    assert "c=27" in out
    assert "$=0.3000" in out


def test_log_aggregated_token_usage_marks_stale_snapshot(tmp_path: Path, capsys):
    ws = tmp_path / "s1"
    ws.mkdir()
    (ws / "usage.json").write_text(
        json.dumps(
            {
                "ts": time.time() - 1000,
                "combined": {"prompt_tokens": 1, "completion_tokens": 1, "cost": 0.01},
            }
        )
    )
    _log_aggregated_token_usage(_session_mgr([_session("s1", str(ws))]))
    out = capsys.readouterr().out
    assert "STALE" in out


def test_log_aggregated_token_usage_skips_corrupt_snapshot(tmp_path: Path, capsys):
    ws = tmp_path / "s1"
    ws.mkdir()
    (ws / "usage.json").write_text("{bad")
    _log_aggregated_token_usage(_session_mgr([_session("s1", str(ws))]))
    out = capsys.readouterr().out
    assert "snapshot read error" in out


def test_log_aggregated_token_usage_handles_missing_snapshot(tmp_path: Path, capsys):
    ws = tmp_path / "s1"
    ws.mkdir()
    _log_aggregated_token_usage(_session_mgr([_session("s1", str(ws))]))
    out = capsys.readouterr().out
    assert "no snapshot yet" in out
