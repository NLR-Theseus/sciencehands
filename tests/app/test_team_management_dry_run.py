from sciencehands.app.app import team_management_enabled_for_run


def test_team_management_enabled_when_not_dry_run() -> None:
    assert team_management_enabled_for_run({"enable_team_management": True}, False)


def test_team_management_disabled_in_dry_run() -> None:
    assert not team_management_enabled_for_run({"enable_team_management": True}, True)


def test_team_management_disabled_when_flag_not_enabled() -> None:
    assert not team_management_enabled_for_run({}, False)


def test_team_management_requires_the_renderer_app() -> None:
    import pytest

    from sciencehands.app.app import team_render_app_id

    assert team_render_app_id({"SCIENCEHANDS_TEAM_RENDER_APP_ID": " 53 "}) == "53"
    with pytest.raises(SystemExit, match="github-app create --renderer"):
        team_render_app_id({})


class _Resp:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


def test_team_management_requires_discussions(monkeypatch) -> None:
    import pytest

    from sciencehands.app.app import require_discussions

    monkeypatch.delenv("SCIENCEHANDS_GITHUB_HOST", raising=False)
    seen = {}

    def get(url, headers=None, timeout=None):
        seen.update(url=url, auth=headers["Authorization"])
        return _Resp(200, {"has_discussions": False})

    with pytest.raises(SystemExit) as error:
        require_discussions("o/r", "ghs_x", get=get)
    assert seen == {"url": "https://api.github.com/repos/o/r", "auth": "Bearer ghs_x"}
    assert "Discussions" in str(error.value)
    assert "https://github.com/o/r/settings" in str(error.value)


def test_discussions_on_or_unknown_lets_the_daemon_start(capsys) -> None:
    import requests

    from sciencehands.app.app import require_discussions

    require_discussions("o/r", "t", get=lambda *a, **k: _Resp(200, {"has_discussions": True}))
    # A failed lookup is not proof Discussions are off: warn and carry on.
    require_discussions("o/r", "t", get=lambda *a, **k: _Resp(502))

    def offline(*a, **k):
        raise requests.ConnectionError("offline")

    require_discussions("o/r", "t", get=offline)
    out = capsys.readouterr().out
    assert "HTTP 502" in out and "offline" in out
