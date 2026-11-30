"""A missing session registry is reported once, not on every reload.

The daemon reloads the registry several times per poll cycle, so on a new repo
(no ``sessions.json`` until the first agent starts) a per-reload message filled
the output.
"""

import json

from sciencehands.app.session_manager import SessionRegistry


def _missing_lines(out: str) -> int:
    return sum("starting fresh" in line for line in out.splitlines())


def test_missing_registry_is_reported_once(tmp_path, capsys):
    registry = SessionRegistry(tmp_path / "sessions.json")
    for _ in range(5):
        registry.refresh()
    assert _missing_lines(capsys.readouterr().out) == 1


def test_missing_again_after_the_file_existed_is_reported_again(tmp_path, capsys):
    path = tmp_path / "sessions.json"
    registry = SessionRegistry(path)
    path.write_text(json.dumps({"sessions": {}}))
    registry.refresh()
    path.unlink()
    registry.refresh()
    registry.refresh()
    assert _missing_lines(capsys.readouterr().out) == 2
