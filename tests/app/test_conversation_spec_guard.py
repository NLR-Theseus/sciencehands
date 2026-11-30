"""The guard that stops a resumed session from silently running a stale agent.

The agent server restores the agent a conversation was *created* with; the one
the runner builds on resume is never sent. These tests pin the two halves of the
fix: detecting that drift, and resolving it by epoch rather than by deleting.
"""

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from sciencehands import cli as cli_mod
from sciencehands import settings as st
from sciencehands.app import base_runner
from sciencehands.app import conversation_state as cs


def _spec(**overrides) -> dict:
    spec = base_runner._agent_spec_fields(
        role="coadvisor",
        execution_environment="default",
        container_package_root="/tmp/sciencehands/sciencehands",
        agent_config={"llm": {"temperature": 0.1}, "tools": ["a", "b"]},
        identity=None,
        identity_class=None,
        llm_model="litellm_proxy/gpt-5-mini",
        llm_base_url="http://host.docker.internal:4000",
        package_root=Path("/nonexistent"),
    )
    spec.update(overrides)
    return spec


def _persist(workspace: Path, spec: dict | None = None, session_key: str = "sh_coadvisor_x"):
    return base_runner._conversation_persistence(str(workspace), session_key, spec)


# ---- digest stability ------------------------------------------------------


def test_digest_is_stable_across_processes(tmp_path):
    """A digest that varies run to run would cry wolf on every restart.

    Two separate interpreters, because dict ordering and hash randomization are
    per-process — the exact way a naive implementation would drift.
    """
    script = textwrap.dedent(
        """
        from pathlib import Path
        from sciencehands.app import base_runner
        print(base_runner._agent_spec_fields(
            role="coadvisor",
            execution_environment="default",
            container_package_root="/x",
            agent_config={"z": 1, "a": {"n": [3, 2, 1]}, "m": "s"},
            identity=None, identity_class=None,
            llm_model="m", llm_base_url="u",
            package_root=Path("/nonexistent"),
        )["agent_config_digest"])
        """
    )
    runs = {
        subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, check=True
        ).stdout.strip()
        for _ in range(2)
    }
    assert len(runs) == 1, f"digest differed between processes: {runs}"


# ---- epoch 0 is the historical id ------------------------------------------


def test_epoch_zero_reproduces_the_pre_epoch_conversation_id(tmp_path):
    """Upgrading must not hand every live session a new conversation."""
    import uuid

    legacy = uuid.uuid5(uuid.NAMESPACE_URL, "sciencehands/sh_coadvisor_x")

    conversation_id, _ = _persist(tmp_path, _spec())

    assert conversation_id == legacy


# ---- the guard -------------------------------------------------------------


def test_matching_spec_resumes_the_same_conversation(tmp_path):
    first, _ = _persist(tmp_path, _spec())
    second, _ = _persist(tmp_path, _spec())

    assert first == second


def test_changed_model_refuses_and_names_the_field(tmp_path):
    _persist(tmp_path, _spec())

    with pytest.raises(cs.ConversationSpecMismatch) as excinfo:
        _persist(tmp_path, _spec(llm_model="litellm_proxy/claude-sonnet-4-6"))

    message = str(excinfo.value)
    assert "llm.model" in message
    assert "gpt-5-mini" in message and "claude-sonnet-4-6" in message
    assert "reset-conversation" in message, "the error must say how to recover"


def test_changed_team_overlay_is_caught_even_though_it_is_silent(tmp_path):
    """The case with no LiteLLM 400 to warn you: same config dict, new prompts."""
    _persist(tmp_path, _spec(team_variation="SH_DEFAULT_TEAM_0"))

    with pytest.raises(cs.ConversationSpecMismatch) as excinfo:
        _persist(tmp_path, _spec(team_variation="SH_CFD_TEAM_0"))

    assert "team.variation" in str(excinfo.value)


def test_changed_role_config_is_reported_without_leaking_its_contents(tmp_path):
    _persist(tmp_path, _spec())

    with pytest.raises(cs.ConversationSpecMismatch) as excinfo:
        _persist(tmp_path, _spec(agent_config_digest="deadbeef"))

    message = str(excinfo.value)
    assert "role config" in message and "changed" in message
    assert "deadbeef" not in message, "the digest is an implementation detail"


def test_a_store_predating_the_guard_is_adopted_not_refused(tmp_path):
    """Existing deployments have conversations with no state file."""
    conv_dir = tmp_path / cs.CONVERSATIONS_DIRNAME
    conv_dir.mkdir()
    (conv_dir / "deadbeef").mkdir()

    conversation_id, _ = _persist(tmp_path, _spec())

    assert conversation_id is not None
    assert cs.read_state(conv_dir)["spec_fields"]["llm_model"] == "litellm_proxy/gpt-5-mini"


def test_persistence_disabled_skips_the_guard_entirely(tmp_path, monkeypatch):
    monkeypatch.setenv("SCIENCEHANDS_PERSIST_CONVERSATIONS", "0")

    assert _persist(tmp_path, _spec()) == (None, None)


# ---- the missing-secret-key path no longer deletes -------------------------


def test_missing_secret_key_bumps_the_epoch_instead_of_deleting(tmp_path):
    """It used to rmtree the store. Same recovery, nothing destroyed."""
    first, _ = _persist(tmp_path, _spec())
    conv_dir = tmp_path / cs.CONVERSATIONS_DIRNAME
    evidence = conv_dir / first.hex / "events.json"
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text('{"kept": true}')
    (conv_dir / ".oh_secret_key").unlink()

    second, _ = _persist(tmp_path, _spec())

    assert second != first, "a fresh id is the point — the old state cannot decrypt"
    assert evidence.read_text() == '{"kept": true}', "the old store must survive"
    assert cs.current_epoch(cs.read_state(conv_dir)) == 1


def test_an_epoch_bump_survives_the_next_run(tmp_path):
    """The bump has to be written even when no spec is supplied.

    Without persisting it, the next run reads no state, recomputes epoch 0, and
    derives the very id whose store it just stepped over — silently resuming the
    undecryptable conversation it was trying to escape.
    """
    first, _ = _persist(tmp_path)
    conv_dir = tmp_path / cs.CONVERSATIONS_DIRNAME
    (conv_dir / first.hex).mkdir(parents=True, exist_ok=True)
    (conv_dir / ".oh_secret_key").unlink()

    second, _ = _persist(tmp_path)
    third, _ = _persist(tmp_path)

    assert second != first, "the bad store must be stepped over"
    assert third == second, "and stay stepped over on the run after that"


def test_first_run_without_a_key_does_not_waste_an_epoch(tmp_path):
    _persist(tmp_path, _spec())

    assert cs.current_epoch(cs.read_state(tmp_path / cs.CONVERSATIONS_DIRNAME)) == 0


# ---- reset -----------------------------------------------------------------


def test_reset_bumps_the_epoch_and_keeps_the_old_conversation(tmp_path):
    first, _ = _persist(tmp_path, _spec())
    conv_dir = tmp_path / cs.CONVERSATIONS_DIRNAME
    kept = conv_dir / first.hex
    kept.mkdir(parents=True, exist_ok=True)

    cs.record_reset(conv_dir)
    second, _ = _persist(tmp_path, _spec(llm_model="litellm_proxy/something-else"))

    assert second != first
    assert kept.is_dir(), "the retired conversation is archived by construction"


def test_reset_clears_the_saved_spec_so_the_next_run_adopts(tmp_path):
    _persist(tmp_path, _spec())
    conv_dir = tmp_path / cs.CONVERSATIONS_DIRNAME

    state = cs.record_reset(conv_dir)

    assert "spec_digest" not in state
    assert state["resets"][0]["from_epoch"] == 0
    assert state["resets"][0]["retired_spec"]["llm_model"] == "litellm_proxy/gpt-5-mini"


def test_resets_accumulate_rather_than_overwrite(tmp_path):
    _persist(tmp_path, _spec())
    conv_dir = tmp_path / cs.CONVERSATIONS_DIRNAME

    cs.record_reset(conv_dir)
    state = cs.record_reset(conv_dir)

    assert [(r["from_epoch"], r["to_epoch"]) for r in state["resets"]] == [(0, 1), (1, 2)]
    assert state["epoch"] == 2


def test_a_truncated_state_file_blocks_epoch_rollback(tmp_path):
    _persist(tmp_path, _spec())
    conv_dir = tmp_path / cs.CONVERSATIONS_DIRNAME
    (conv_dir / cs.CONVERSATION_STATE_FILENAME).write_text("{not json")

    with pytest.raises(RuntimeError, match="Cannot read conversation state"):
        _persist(tmp_path, _spec(llm_model="anything-at-all"))


# ---- the CLI command -------------------------------------------------------


def _registry(sessions: list[dict]) -> None:
    import os

    path = Path(os.environ["SCIENCEHANDS_SESSION_REGISTRY"])
    path.write_text(json.dumps({"sessions": {s["session_id"]: s for s in sessions}}))


def _session(tmp_path: Path, **overrides) -> dict:
    workspace = tmp_path / overrides.get("session_id", "sh_coadvisor_demo")
    workspace.mkdir(parents=True, exist_ok=True)
    session = {
        "session_id": "sh_coadvisor_demo",
        "role": "coadvisor",
        "repo": "owner/demo",
        "status": "stopped",
        "workspace_dir": str(workspace),
        "issue_number": None,
    }
    session.update(overrides)
    return session


def _run(monkeypatch, *argv) -> int:
    from sciencehands import cli

    monkeypatch.setattr("sys.argv", ["sciencehands", *argv])
    return cli.main()


def test_cli_rejects_an_ambiguous_target(tmp_path, monkeypatch, capsys):
    _registry([
        _session(tmp_path, session_id="sh_cosolver_demo__issue1", issue_number=1),
        _session(tmp_path, session_id="sh_cosolver_demo__issue2", issue_number=2),
    ])

    code = _run(monkeypatch, "reset-conversation", "--repo", "owner/demo", "--yes")

    assert code == 2, "ambiguity is its own exit code, not a generic failure"
    assert "--issue" in capsys.readouterr().err


def test_cli_bumps_the_epoch_and_prints_the_resume_command(tmp_path, monkeypatch, capsys):
    session = _session(tmp_path)
    _registry([session])
    workspace = Path(session["workspace_dir"])
    _persist(workspace, _spec())

    code = _run(monkeypatch, "reset-conversation", "--repo", "owner/demo", "--yes")

    assert code == 0
    conv_dir = workspace / cs.CONVERSATIONS_DIRNAME
    assert cs.current_epoch(cs.read_state(conv_dir)) == 1
    assert "sciencehands resume --repo owner/demo" in capsys.readouterr().out


def test_reset_revalidates_resources_after_confirmation(tmp_path, monkeypatch):
    session = _session(tmp_path)
    _registry([session])
    _persist(Path(session["workspace_dir"]), _spec())
    calls = iter([False, True])
    monkeypatch.setattr(cli_mod, "_container_is_running", lambda s: next(calls))
    monkeypatch.setattr(cli_mod, "_confirm", lambda prompt: True)
    assert _run(monkeypatch, "reset-conversation", "--repo", "owner/demo") == 1
    assert cs.current_epoch(cs.read_state(
        Path(session["workspace_dir"]) / cs.CONVERSATIONS_DIRNAME
    )) == 0


def test_reset_refuses_an_epoch_retired_by_a_concurrent_reset(tmp_path, monkeypatch, capsys):
    session = _session(tmp_path)
    _registry([session])
    conv_dir = Path(session["workspace_dir"]) / cs.CONVERSATIONS_DIRNAME
    _persist(Path(session["workspace_dir"]), _spec())
    monkeypatch.setattr(cli_mod, "_container_is_running", lambda s: False)

    def concurrent_reset(prompt):
        cs.record_reset(conv_dir)
        return True

    monkeypatch.setattr(cli_mod, "_confirm", concurrent_reset)
    assert _run(monkeypatch, "reset-conversation", "--repo", "owner/demo") == 1
    state = cs.read_state(conv_dir)
    assert cs.current_epoch(state) == 1
    assert [(e["from_epoch"], e["to_epoch"]) for e in state["resets"]] == [(0, 1)]
    assert "epoch changed from 0 to 1" in capsys.readouterr().err


def test_reset_refuses_a_session_resumed_during_confirmation(tmp_path, monkeypatch):
    session = _session(tmp_path)
    _registry([session])
    conv_dir = Path(session["workspace_dir"]) / cs.CONVERSATIONS_DIRNAME
    _persist(Path(session["workspace_dir"]), _spec())
    monkeypatch.setattr(cli_mod, "_container_is_running", lambda s: False)

    def resumed(prompt):
        _registry([{**session, "status": "running"}])
        return True

    monkeypatch.setattr(cli_mod, "_confirm", resumed)
    assert _run(monkeypatch, "reset-conversation", "--repo", "owner/demo") == 1
    assert cs.current_epoch(cs.read_state(conv_dir)) == 0


def test_cli_is_a_noop_when_there_is_nothing_persisted(tmp_path, monkeypatch, capsys):
    _registry([_session(tmp_path)])

    code = _run(monkeypatch, "reset-conversation", "--repo", "owner/demo", "--yes")

    assert code == 0, "nothing to do is success, not an error"
    assert "nothing to reset" in capsys.readouterr().out


def test_cli_scopes_to_one_cosolver_by_issue(tmp_path, monkeypatch):
    one = _session(tmp_path, session_id="sh_cosolver_demo__issue1", issue_number=1)
    two = _session(tmp_path, session_id="sh_cosolver_demo__issue2", issue_number=2)
    _registry([one, two])
    for s in (one, two):
        _persist(Path(s["workspace_dir"]), _spec(), session_key=s["session_id"])

    code = _run(monkeypatch, "reset-conversation", "--repo", "owner/demo",
                "--issue", "1", "--yes")

    assert code == 0
    assert cs.current_epoch(cs.read_state(Path(one["workspace_dir"]) / cs.CONVERSATIONS_DIRNAME)) == 1
    assert cs.current_epoch(cs.read_state(Path(two["workspace_dir"]) / cs.CONVERSATIONS_DIRNAME)) == 0


def test_cli_targets_one_swe_agent_by_session_id(tmp_path, monkeypatch, capsys):
    cosolver = _session(
        tmp_path, session_id="sh_cosolver_demo__issue415", issue_number=415
    )
    swe_agents = [
        _session(
            tmp_path,
            session_id=f"sh_swe_demo_{index}",
            role="swe-agent",
            issue_number=415,
        )
        for index in range(8)
    ]
    _registry([cosolver, *swe_agents])
    _persist(Path(cosolver["workspace_dir"]), _spec(), session_key=cosolver["session_id"])
    for session in swe_agents:
        _persist(
            Path(session["workspace_dir"]),
            _spec(),
            session_key=session["session_id"],
        )

    code = _run(
        monkeypatch, "reset-conversation", "--repo", "owner/demo",
        "--session-id", swe_agents[3]["session_id"], "--yes",
    )

    assert code == 0
    assert cs.current_epoch(
        cs.read_state(Path(cosolver["workspace_dir"]) / cs.CONVERSATIONS_DIRNAME)
    ) == 0
    for index, session in enumerate(swe_agents):
        assert cs.current_epoch(
            cs.read_state(
                Path(session["workspace_dir"]) / cs.CONVERSATIONS_DIRNAME
            )
        ) == (1 if index == 3 else 0)
    out = capsys.readouterr().out
    assert f"sciencehands resume --repo owner/demo --session-id {swe_agents[3]['session_id']}" in out
    assert "will not contain the original task history" in out
    assert "Prefer re-delegating the task with its context" in out


def test_cli_can_reset_a_single_swe_agent_by_issue(tmp_path, monkeypatch):
    session = _session(
        tmp_path, session_id="sh_swe_single", role="swe-agent", issue_number=415
    )
    _registry([session])
    _persist(Path(session["workspace_dir"]), _spec())
    monkeypatch.setattr(cli_mod, "_container_is_running", lambda s: False)

    code = _run(
        monkeypatch, "reset-conversation", "--repo", "owner/demo",
        "--issue", "415", "--yes",
    )

    assert code == 0
    assert cs.current_epoch(
        cs.read_state(Path(session["workspace_dir"]) / cs.CONVERSATIONS_DIRNAME)
    ) == 1


def test_cli_rejects_multiple_reset_selectors(tmp_path, monkeypatch):
    _registry([])

    with pytest.raises(SystemExit) as exc:
        _run(
            monkeypatch, "reset-conversation", "--repo", "owner/demo",
            "--issue", "415", "--session-id", "sh_swe_single", "--yes",
        )

    assert exc.value.code == 2


def test_cli_issue_with_multiple_swe_agents_is_ambiguous(tmp_path, monkeypatch, capsys):
    _registry([
        _session(
            tmp_path,
            session_id=f"sh_swe_demo_{index}",
            role="swe-agent",
            issue_number=415,
        )
        for index in range(2)
    ])

    code = _run(
        monkeypatch, "reset-conversation", "--repo", "owner/demo",
        "--issue", "415", "--yes",
    )

    assert code == 2
    err = capsys.readouterr().err
    assert "--session-id" in err
    assert "sh_swe_demo_0" in err and "sh_swe_demo_1" in err


def test_cli_session_id_cannot_target_another_repo(tmp_path, monkeypatch, capsys):
    session = _session(
        tmp_path, session_id="sh_swe_other", role="swe-agent", repo="other/repo"
    )
    _registry([session])
    _persist(Path(session["workspace_dir"]), _spec())

    code = _run(
        monkeypatch, "reset-conversation", "--repo", "owner/demo",
        "--session-id", "sh_swe_other", "--yes",
    )

    assert code == 1
    assert "no tracked session" in capsys.readouterr().err
    assert cs.current_epoch(
        cs.read_state(Path(session["workspace_dir"]) / cs.CONVERSATIONS_DIRNAME)
    ) == 0


def test_cli_session_id_refuses_live_swe_agent(tmp_path, monkeypatch, capsys):
    session = _session(
        tmp_path, session_id="sh_swe_live", role="swe-agent", issue_number=415
    )
    _registry([session])
    _persist(Path(session["workspace_dir"]), _spec())
    monkeypatch.setattr(cli_mod, "_container_is_running", lambda s: True)
    monkeypatch.setattr(cli_mod, "_daemon_is_running", lambda repo: True)

    code = _run(
        monkeypatch, "reset-conversation", "--repo", "owner/demo",
        "--session-id", "sh_swe_live", "--yes",
    )

    assert code == 1
    assert "sciencehands stop --repo owner/demo --issue 415" in capsys.readouterr().err
    assert cs.current_epoch(
        cs.read_state(Path(session["workspace_dir"]) / cs.CONVERSATIONS_DIRNAME)
    ) == 0


def test_cli_scopes_to_the_coadvisor_with_dedicated_flag(tmp_path, monkeypatch):
    coadvisor = _session(tmp_path)
    cosolver = _session(
        tmp_path, session_id="sh_cosolver_demo__issue1", role="cosolver", issue_number=1
    )
    _registry([coadvisor, cosolver])
    _persist(Path(coadvisor["workspace_dir"]), _spec(), session_key=coadvisor["session_id"])
    _persist(Path(cosolver["workspace_dir"]), _spec(), session_key=cosolver["session_id"])
    monkeypatch.setattr(cli_mod, "_container_is_running", lambda s: False)

    code = _run(
        monkeypatch, "reset-conversation", "--repo", "owner/demo",
        "--coadvisor", "--yes",
    )

    assert code == 0
    assert cs.current_epoch(
        cs.read_state(Path(coadvisor["workspace_dir"]) / cs.CONVERSATIONS_DIRNAME)
    ) == 1
    assert cs.current_epoch(
        cs.read_state(Path(cosolver["workspace_dir"]) / cs.CONVERSATIONS_DIRNAME)
    ) == 0


# ---- resume does not re-resolve settings -----------------------------------
#
# The other half of the same operator confusion: exporting LLM_MODEL and running
# `resume` looks like it should work. It cannot — the daemon relaunches runners
# from the environment it started with, so the export never crosses that
# boundary and the resume silently reuses the old model.


def _launcher(session: dict, model: str) -> None:
    (Path(session["workspace_dir"]) / "launch.sh").write_text(
        f"#!/usr/bin/env bash\nexport LLM_MODEL='{model}'\nexport HOME='/x'\n"
    )


def test_resume_warns_when_the_daemon_would_use_a_different_model(
    tmp_path, monkeypatch, capsys
):
    session = _session(tmp_path)
    _registry([session])
    _launcher(session, "litellm_proxy/claude-sonnet-4-6")
    monkeypatch.setenv("LLM_MODEL", "litellm_proxy/claude-haiku-4-5")

    assert _run(monkeypatch, "resume", "--repo", "owner/demo") == 0

    err = capsys.readouterr().err
    assert "claude-haiku-4-5" in err and "claude-sonnet-4-6" in err
    assert "reaches only this terminal" in err


def test_the_warning_says_how_to_fix_it(tmp_path, monkeypatch, capsys):
    """A warning that only names the problem leaves the operator where they started."""
    session = _session(tmp_path)
    _registry([session])
    _launcher(session, "litellm_proxy/claude-sonnet-4-6")
    monkeypatch.setenv("LLM_MODEL", "litellm_proxy/claude-haiku-4-5")

    _run(monkeypatch, "resume", "--repo", "owner/demo")

    err = capsys.readouterr().err
    assert "sciencehands stop --repo owner/demo" in err
    assert "sciencehands reset-conversation --repo owner/demo" in err, (
        "the live conversation keeps the old model even once the runner resolves a new one"
    )
    assert "sciencehands resume --repo owner/demo" in err


def test_no_warning_when_the_models_agree(tmp_path, monkeypatch, capsys):
    session = _session(tmp_path)
    _registry([session])
    _launcher(session, "litellm_proxy/claude-haiku-4-5")
    monkeypatch.setenv("LLM_MODEL", "litellm_proxy/claude-haiku-4-5")
    monkeypatch.setattr(cli_mod, "_daemon_is_running", lambda repo: True)

    _run(monkeypatch, "resume", "--repo", "owner/demo")

    assert "resolves LLM_MODEL" not in capsys.readouterr().err


@pytest.mark.parametrize("issue", [None, 415])
@pytest.mark.parametrize(
    "persistent_model",
    [None, "litellm_proxy/claude-haiku-4-5", "litellm_proxy/claude-sonnet-4-6"],
)
def test_resume_model_warning_includes_swe_agents(
    tmp_path, monkeypatch, capsys, issue, persistent_model
):
    wanted = "litellm_proxy/claude-haiku-4-5"
    swe_agent = _session(
        tmp_path, session_id="sh_swe_demo_issue415",
        role="swe-agent", issue_number=415,
    )
    _launcher(swe_agent, "litellm_proxy/swe-model")
    sessions = [swe_agent]
    if persistent_model is not None:
        cosolver = _session(
            tmp_path, session_id="sh_cosolver_demo__issue415",
            role="cosolver", issue_number=415,
        )
        _launcher(cosolver, persistent_model)
        sessions.append(cosolver)
    _registry(sessions)
    monkeypatch.setenv("LLM_MODEL", wanted)
    monkeypatch.setattr(cli_mod, "_daemon_is_running", lambda repo: True)
    argv = ["resume", "--repo", "owner/demo"]
    if issue is not None:
        argv.extend(["--issue", str(issue)])

    assert _run(monkeypatch, *argv) == 0

    err = capsys.readouterr().err
    assert "swe-model" in err
    assert "resolves LLM_MODEL" in err
    if persistent_model is not None and persistent_model != wanted:
        assert persistent_model in err


def test_no_warning_for_a_session_that_has_never_launched(tmp_path, monkeypatch, capsys):
    """No launch.sh means no runner env to disagree with."""
    _registry([_session(tmp_path)])
    monkeypatch.setenv("LLM_MODEL", "litellm_proxy/claude-haiku-4-5")
    monkeypatch.setattr(cli_mod, "_daemon_is_running", lambda repo: True)

    _run(monkeypatch, "resume", "--repo", "owner/demo")

    assert "resolves LLM_MODEL" not in capsys.readouterr().err


def test_pause_and_stop_do_not_warn(tmp_path, monkeypatch, capsys):
    """Only resume relaunches a runner, so only resume can pick up the wrong model."""
    session = _session(tmp_path)
    _registry([session])
    _launcher(session, "litellm_proxy/claude-sonnet-4-6")
    monkeypatch.setenv("LLM_MODEL", "litellm_proxy/claude-haiku-4-5")

    monkeypatch.setattr(cli_mod, "_daemon_is_running", lambda repo: True)

    _run(monkeypatch, "pause", "--repo", "owner/demo")
    _run(monkeypatch, "stop", "--repo", "owner/demo")

    assert "resolves LLM_MODEL" not in capsys.readouterr().err


def test_the_warning_scopes_to_the_issue_it_was_given(tmp_path, monkeypatch, capsys):
    one = _session(tmp_path, session_id="sh_cosolver_demo__issue1", issue_number=1)
    two = _session(tmp_path, session_id="sh_cosolver_demo__issue2", issue_number=2)
    _registry([one, two])
    _launcher(one, "litellm_proxy/claude-haiku-4-5")
    _launcher(two, "litellm_proxy/claude-sonnet-4-6")
    monkeypatch.setenv("LLM_MODEL", "litellm_proxy/claude-haiku-4-5")
    monkeypatch.setattr(cli_mod, "_daemon_is_running", lambda repo: True)

    _run(monkeypatch, "resume", "--repo", "owner/demo", "--issue", "1")

    assert "resolves LLM_MODEL" not in capsys.readouterr().err, (
        "issue #2's stale model is not issue #1's problem"
    )


# ---- settings files are re-read for each session launch --------------------


def _pinned(monkeypatch, *names) -> None:
    """Mark the daemon as CLI-started, pinning `names` to its own environment."""
    monkeypatch.setenv(st.SHELL_PINNED_ENV, ",".join(names))


def test_a_settings_file_edit_reaches_the_next_launch(tmp_path, monkeypatch):
    """The point of the whole exercise: stop -> edit -> resume picks up the change."""
    st.user_env_file().parent.mkdir(parents=True, exist_ok=True)
    st.user_env_file().write_text("LLM_MODEL=litellm_proxy/claude-haiku-4-5\n")
    monkeypatch.setenv("LLM_MODEL", "litellm_proxy/claude-sonnet-4-6")  # the daemon's stale copy
    _pinned(monkeypatch)

    env = st.runner_env(["LLM_MODEL"])

    assert env["LLM_MODEL"] == "litellm_proxy/claude-haiku-4-5"


def test_a_shell_pinned_setting_still_wins(tmp_path, monkeypatch):
    """`LLM_MODEL=x sciencehands start` was an explicit choice for this run."""
    st.user_env_file().parent.mkdir(parents=True, exist_ok=True)
    st.user_env_file().write_text("LLM_MODEL=litellm_proxy/claude-haiku-4-5\n")
    monkeypatch.setenv("LLM_MODEL", "litellm_proxy/claude-sonnet-4-6")
    _pinned(monkeypatch, "LLM_MODEL")

    env = st.runner_env(["LLM_MODEL"])

    assert env["LLM_MODEL"] == "litellm_proxy/claude-sonnet-4-6"


def test_no_marker_passes_the_environment_through_unchanged(tmp_path, monkeypatch):
    """A daemon started as `python sciencehands/app/app.py` recorded no provenance.

    Refreshing there would override a deliberately exported environment with file
    defaults, so the historical behaviour has to hold.
    """
    st.user_env_file().parent.mkdir(parents=True, exist_ok=True)
    st.user_env_file().write_text("LLM_MODEL=litellm_proxy/claude-haiku-4-5\n")
    monkeypatch.setenv("LLM_MODEL", "litellm_proxy/claude-sonnet-4-6")
    monkeypatch.delenv(st.SHELL_PINNED_ENV, raising=False)

    env = st.runner_env(["LLM_MODEL"])

    assert env["LLM_MODEL"] == "litellm_proxy/claude-sonnet-4-6"


def test_undeclared_keys_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("PATH", "/custom/bin")
    _pinned(monkeypatch)

    assert st.runner_env(["PATH"])["PATH"] == "/custom/bin"


def test_launch_env_records_which_settings_came_from_the_shell(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "litellm_proxy/from-shell")
    res = st.resolve(environ={"LLM_MODEL": "litellm_proxy/from-shell"})

    env = st.launch_env(res, environ={})

    assert "LLM_MODEL" in env[st.SHELL_PINNED_ENV].split(",")


def test_a_shell_alias_is_pinned_like_the_setting_itself(monkeypatch):
    """`GH_HOST=github.nlr.gov sciencehands start` must not revert to github.com per runner."""
    for name in ("SCIENCEHANDS_GITHUB_HOST", "GH_HOST"):
        monkeypatch.delenv(name, raising=False)
    shell = {"GH_HOST": "github.nlr.gov"}
    res = st.resolve(environ=shell)
    assert res.values["SCIENCEHANDS_GITHUB_HOST"].source == "shell (as GH_HOST)"

    launched = st.launch_env(res, environ=shell)
    assert "SCIENCEHANDS_GITHUB_HOST" in launched[st.SHELL_PINNED_ENV].split(",")

    # The runner refresh reads the files again without the shell; the pin keeps the host.
    for k, v in launched.items():
        monkeypatch.setenv(k, v)
    env = st.runner_env(st.runner_env_keys("coadvisor"))
    assert env["SCIENCEHANDS_GITHUB_HOST"] == "github.nlr.gov"


def test_an_api_base_override_reaches_every_runner(monkeypatch):
    """Undeclared keys never reach runners; the MCP servers would use the default API."""
    assert "GITHUB_API_BASE" in st.runner_env_keys("cosolver")
    st.user_env_file().parent.mkdir(parents=True, exist_ok=True)
    st.user_env_file().write_text("GITHUB_API_BASE=https://ghe.example/custom/api\n")
    _pinned(monkeypatch)

    assert st.runner_env(["GITHUB_API_BASE"])["GITHUB_API_BASE"] == "https://ghe.example/custom/api"


def test_a_daemon_pinned_model_says_restart_not_edit_the_file(
    tmp_path, monkeypatch, capsys
):
    """The loop with no exit: the daemon holds LLM_MODEL from its own shell.

    No settings-file edit and no amount of stop/reset/resume can change it, so
    advising a file edit here sends the operator round the cycle forever — which
    is exactly what happened in practice.
    """
    session = _session(tmp_path)
    _registry([session])
    (Path(session["workspace_dir"]) / "launch.sh").write_text(
        "#!/usr/bin/env bash\n"
        "export LLM_MODEL='litellm_proxy/claude-sonnet-4-6'\n"
        f"export {st.SHELL_PINNED_ENV}='GH_TOKEN,LLM_MODEL'\n"
    )
    monkeypatch.setenv("LLM_MODEL", "litellm_proxy/claude-haiku-4-5")

    _run(monkeypatch, "resume", "--repo", "owner/demo")

    err = capsys.readouterr().err
    assert "outranks settings files for its lifetime" in err
    assert "unset LLM_MODEL" in err
    assert "sciencehands start --repo owner/demo" in err
    assert "sciencehands init" not in err, "editing a file cannot help here"


def test_a_model_pinned_for_something_else_is_not_treated_as_pinned(
    tmp_path, monkeypatch, capsys
):
    """Only LLM_MODEL's own presence in the pinned list matters."""
    session = _session(tmp_path)
    _registry([session])
    (Path(session["workspace_dir"]) / "launch.sh").write_text(
        "#!/usr/bin/env bash\n"
        "export LLM_MODEL='litellm_proxy/claude-sonnet-4-6'\n"
        f"export {st.SHELL_PINNED_ENV}='GH_TOKEN'\n"
    )
    monkeypatch.setenv("LLM_MODEL", "litellm_proxy/claude-haiku-4-5")

    _run(monkeypatch, "resume", "--repo", "owner/demo")

    err = capsys.readouterr().err
    assert "reaches only this terminal" in err
    assert "outranks settings files" not in err


# ---- the refusal must never be a trap --------------------------------------
#
# `stop` writes a request; only the daemon carries out a hard stop (reaping the
# container and the tmux pane) and only the daemon moves the registry status.
# Refusing on a frozen registry with no daemon to unfreeze it is a loop with no
# exit: reset says "stop it", stop writes a file nobody reads, forever.


@pytest.fixture
def _no_docker(monkeypatch):
    """Docker cannot answer, so liveness falls back to the registry."""
    monkeypatch.setattr(cli_mod, "_container_is_running", lambda s: None)


def test_a_live_session_with_no_daemon_explains_the_way_out(
    tmp_path, monkeypatch, capsys, _no_docker
):
    _registry([_session(tmp_path, status="running")])
    monkeypatch.setattr(cli_mod, "_daemon_is_running", lambda repo: False)

    code = _run(monkeypatch, "reset-conversation", "--repo", "owner/demo", "--yes")

    err = capsys.readouterr().err
    assert code == 1
    assert "no daemon is running" in err
    assert "sciencehands start --repo owner/demo" in err, (
        "starting the daemon is the only thing that can carry out the stop"
    )


def test_a_live_session_with_a_daemon_still_says_stop_first(
    tmp_path, monkeypatch, capsys, _no_docker
):
    _registry([_session(tmp_path, status="running")])
    monkeypatch.setattr(cli_mod, "_daemon_is_running", lambda repo: True)

    code = _run(monkeypatch, "reset-conversation", "--repo", "owner/demo", "--yes")

    err = capsys.readouterr().err
    assert code == 1
    assert "sciencehands stop --repo owner/demo" in err
    assert "no daemon" not in err


def test_a_frozen_registry_with_a_dead_container_proceeds(tmp_path, monkeypatch, capsys):
    """A daemon that died mid-run leaves the status at `running` forever.

    The container is demonstrably gone, so nothing can be writing the store and
    there is no reason to refuse.
    """
    session = _session(tmp_path, status="running")
    _registry([session])
    _persist(Path(session["workspace_dir"]), _spec())
    monkeypatch.setattr(cli_mod, "_container_is_running", lambda s: False)

    code = _run(monkeypatch, "reset-conversation", "--repo", "owner/demo", "--yes")

    out = capsys.readouterr()
    assert code == 0
    assert "container is gone" in out.err, "say why the registry was overruled"
    conv_dir = Path(session["workspace_dir"]) / cs.CONVERSATIONS_DIRNAME
    assert cs.current_epoch(cs.read_state(conv_dir)) == 1


def test_a_running_container_is_refused_even_if_the_registry_says_stopped(
    tmp_path, monkeypatch, capsys
):
    """The container is what writes the store, so it outranks the registry both ways."""
    session = _session(tmp_path, status="stopped")
    _registry([session])
    _persist(Path(session["workspace_dir"]), _spec())
    monkeypatch.setattr(cli_mod, "_container_is_running", lambda s: True)
    monkeypatch.setattr(cli_mod, "_daemon_is_running", lambda repo: True)

    code = _run(monkeypatch, "reset-conversation", "--repo", "owner/demo", "--yes")

    assert code == 1, "a live container must not have its store edited underneath it"


# ---- pause/stop/resume say when nothing will act on them -------------------


def test_stop_without_a_daemon_says_it_will_not_be_torn_down(
    tmp_path, monkeypatch, capsys
):
    """The line that misled: "picked up within ~5s" when nothing is there to pick it up."""
    _registry([_session(tmp_path, status="running")])
    monkeypatch.setattr(cli_mod, "_daemon_is_running", lambda repo: False)

    assert _run(monkeypatch, "stop", "--repo", "owner/demo") == 0

    out = capsys.readouterr()
    assert "no daemon is running" in out.err
    assert "reaping the container" in out.err
    assert "sciencehands start --repo owner/demo" in out.err
    assert "picked up" not in out.out and "~1s" not in out.out


def test_resume_without_a_daemon_says_nothing_will_relaunch(
    tmp_path, monkeypatch, capsys
):
    _registry([_session(tmp_path, status="stopped")])
    monkeypatch.setattr(cli_mod, "_daemon_is_running", lambda repo: False)

    _run(monkeypatch, "resume", "--repo", "owner/demo")

    assert "nothing will relaunch a stopped session" in capsys.readouterr().err


def test_pause_without_a_daemon_notes_runners_still_hold(
    tmp_path, monkeypatch, capsys
):
    """A soft hold is enacted by the runners themselves, so it mostly works."""
    _registry([_session(tmp_path, status="running")])
    monkeypatch.setattr(cli_mod, "_daemon_is_running", lambda repo: False)

    _run(monkeypatch, "pause", "--repo", "owner/demo")

    err = capsys.readouterr().err
    assert "runners will still hold" in err
    assert "reaping" not in err, "nothing is reaped by a pause"


def test_the_normal_line_is_printed_when_a_daemon_exists(
    tmp_path, monkeypatch, capsys
):
    _registry([_session(tmp_path, status="running")])
    monkeypatch.setattr(cli_mod, "_daemon_is_running", lambda repo: True)

    _run(monkeypatch, "stop", "--repo", "owner/demo")

    out = capsys.readouterr()
    assert "~1s and ~5s" in out.out
    assert "no daemon" not in out.err
