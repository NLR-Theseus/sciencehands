import sys

from sciencehands import cli
from sciencehands.viewer import server


def test_viewer_command_works_without_a_repo(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "serve", lambda **kwargs: calls.append(kwargs))
    monkeypatch.setattr(cli, "_resolve_repo", lambda *_: (_ for _ in ()).throw(AssertionError("repo not required")))
    monkeypatch.setattr(sys, "argv", ["sciencehands", "viewer", "--port", "8765",
                                  "--archive-root", "/tmp/bench"])
    assert cli.main() == 0
    assert calls[0]["port"] == 8765
    assert calls[0]["archive_root"] == "/tmp/bench"