"""`sciencehands config set` / `config unset`, and choice-valued settings."""

from __future__ import annotations

import pytest

from sciencehands import cli
from sciencehands import settings as st

KEY = "SCIENCEHANDS_TRIGGER_MIN_ASSOCIATION"


def run(monkeypatch, *argv: str) -> int:
    monkeypatch.setattr("sys.argv", ["sciencehands", *argv])
    return cli.main()


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, isolated_settings_files):
    isolated_settings_files.mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv(KEY, raising=False)


def test_set_writes_the_user_file_and_normalizes_case(monkeypatch, capsys):
    assert run(monkeypatch, "config", "set", KEY.lower(), "collaborator") == 0
    assert st.read_env_file(st.user_env_file())[KEY] == "COLLABORATOR"
    assert "Set SCIENCEHANDS_TRIGGER_MIN_ASSOCIATION=COLLABORATOR" in capsys.readouterr().out


def test_set_keeps_other_lines(monkeypatch):
    st.user_env_file().write_text("# mine\nLLM_MODEL='litellm_proxy/x'\n")
    assert run(monkeypatch, "config", "set", "SCIENCEHANDS_TRIGGER_RATE_LIMIT", "10") == 0
    text = st.user_env_file().read_text()
    assert "# mine" in text and "LLM_MODEL='litellm_proxy/x'" in text
    assert "SCIENCEHANDS_TRIGGER_RATE_LIMIT='10'" in text


def test_set_honors_env_file(monkeypatch, tmp_path):
    target = tmp_path / "other.env"
    assert run(monkeypatch, "--env-file", str(target), "config", "set", KEY, "OWNER") == 0
    assert st.read_env_file(target)[KEY] == "OWNER"
    assert not st.user_env_file().exists()


@pytest.mark.parametrize(
    "key,value",
    [(KEY, "EVERYONE"), ("SCIENCEHANDS_TRIGGER_RATE_LIMIT", "-1"), ("NOT_A_SETTING", "1")],
)
def test_set_rejects_bad_input_without_writing(monkeypatch, capsys, key, value):
    assert run(monkeypatch, "config", "set", key, value) == 2
    assert not st.user_env_file().exists()
    assert "error:" in capsys.readouterr().err


def test_unknown_key_suggests_the_near_miss(monkeypatch, capsys):
    run(monkeypatch, "config", "set", "SCIENCEHANDS_TRIGGER_RATE_LIMT", "3")
    assert "Did you mean SCIENCEHANDS_TRIGGER_RATE_LIMIT?" in capsys.readouterr().err


def test_secrets_are_refused(monkeypatch, capsys):
    assert run(monkeypatch, "config", "set", "LLM_API_KEY", "sk-123") == 2
    assert "shell history" in capsys.readouterr().err
    assert not st.user_env_file().exists()


def test_unset_removes_the_line(monkeypatch, capsys):
    run(monkeypatch, "config", "set", KEY, "OWNER")
    assert run(monkeypatch, "config", "unset", KEY) == 0
    assert KEY not in st.read_env_file(st.user_env_file())
    assert "default: CONTRIBUTOR" in capsys.readouterr().out


def test_shell_export_is_warned_about(monkeypatch, capsys):
    monkeypatch.setenv(KEY, "NONE")
    assert run(monkeypatch, "config", "set", KEY, "OWNER") == 0
    assert "exported in this shell" in capsys.readouterr().err


def test_choice_setting_is_checked_like_numeric_ones(monkeypatch):
    assert st.choice_errors({KEY: "member"}) == []
    assert st.choice_errors({KEY: "bogus"})
    monkeypatch.setenv(KEY, "member")
    assert st.choice_env(KEY) == "MEMBER"
    monkeypatch.setenv(KEY, "bogus")
    with pytest.raises(ValueError, match=KEY):
        st.choice_env(KEY)
    monkeypatch.delenv(KEY)
    assert st.choice_env(KEY) == "CONTRIBUTOR"
    res = st.resolve(environ={KEY: "bogus"})
    errors, _ = st.check(res)
    assert any(KEY in e for e in errors)
