import json
import subprocess

import pytest

from sciencehands import health, init_team, setup_wizard


class FakeCommands:
    def __init__(self, *, missing=(), changed=(), update_error="", install_error=""):
        self.missing = set(missing)
        self.changed = set(changed)
        self.update_error = update_error
        self.install_error = install_error
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        if argv[0] == "git" and argv[3:5] == ["submodule", "status"]:
            path = argv[-1]
            state = "-" if path in self.missing else "+" if path in self.changed else " "
            return subprocess.CompletedProcess(argv, 0, f"{state}{'a' * 40} {path}\n", "")
        if argv[0] == "git":
            if self.update_error:
                return subprocess.CompletedProcess(argv, 1, "", self.update_error)
            self.missing.difference_update(argv[8:])
            return subprocess.CompletedProcess(argv, 0, "", "")
        if self.install_error:
            return subprocess.CompletedProcess(argv, 1, "", self.install_error)
        return subprocess.CompletedProcess(argv, 0, "", "")


@pytest.fixture
def checkout(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "sciencehands").mkdir()
    return tmp_path


def prompter(answer):
    said, prompts = [], []

    def ask(prompt):
        prompts.append(prompt)
        return answer

    return setup_wizard.Prompter(ask=ask, say=said.append), said, prompts


def test_init_offers_to_initialize_then_installs_default_team(checkout):
    odr, contrib = [path for _, path in health.SUBMODULES]
    run = FakeCommands(missing=[odr, contrib])
    p, said, prompts = prompter("y")
    assert init_team.prepare({}, p, root=checkout, run=run)
    assert len(prompts) == 1
    update = next(call for call in run.calls if call[0] == "git" and call[4] == "update")
    assert update[8:] == [odr, contrib]
    install = run.calls[-1]
    assert install[install.index("--variation") + 1] == "SH_DEFAULT_TEAM_0"
    assert any("installed team SH_DEFAULT_TEAM_0" in line for line in said)


def test_configured_team_replaces_an_existing_team(checkout):
    active = checkout / "sciencehands" / "_active_team.json"
    active.write_text(json.dumps({"variation_id": "SH_DEFAULT_TEAM_0"}))
    run = FakeCommands()
    p, _, prompts = prompter("")
    assert init_team.prepare({"SCIENCEHANDS_TEAM": "SH_CFD_TEAM_0"}, p, root=checkout, run=run)
    assert prompts == []
    assert run.calls[-1][run.calls[-1].index("--variation") + 1] == "SH_CFD_TEAM_0"


def test_existing_selected_team_is_not_reinstalled(checkout):
    (checkout / "sciencehands" / "_active_team.json").write_text(
        json.dumps({"variation_id": "SH_CFD_TEAM_0"})
    )
    run = FakeCommands()
    p, said, _ = prompter("")
    assert init_team.prepare({"SCIENCEHANDS_TEAM": "SH_CFD_TEAM_0"}, p, root=checkout, run=run)
    assert all(call[0] == "git" for call in run.calls)
    assert any("already installed" in line for line in said)


def test_declined_submodule_initialization_does_not_install_team(checkout):
    run = FakeCommands(missing=[health.SUBMODULES[1][1]])
    p, said, prompts = prompter("n")
    assert not init_team.prepare({}, p, root=checkout, run=run)
    assert len(prompts) == 1
    assert not any(call[0] != "git" or call[4] == "update" for call in run.calls)
    assert any("requires an initialized contrib" in line for line in said)


def test_submodule_failure_is_reported(checkout):
    run = FakeCommands(missing=[health.SUBMODULES[1][1]], update_error="network unavailable")
    p, said, _ = prompter("y")
    assert not init_team.prepare({}, p, root=checkout, run=run)
    assert any("network unavailable" in line for line in said)


def test_team_installer_failure_is_reported(checkout):
    run = FakeCommands(install_error="team not found")
    p, said, _ = prompter("")
    assert not init_team.prepare({"SCIENCEHANDS_TEAM": "bad"}, p, root=checkout, run=run)
    assert any("team not found" in line for line in said)


def test_missing_nested_submodule_with_changed_parent_is_not_updated(checkout):
    odr, contrib = [path for _, path in health.SUBMODULES]

    def run(argv, **kwargs):
        if argv[0] == "git" and argv[3:5] == ["submodule", "status"] and argv[-1] == odr:
            output = f"+{'a' * 40} {odr}\n-{'b' * 40} {odr}/nested\n"
            return subprocess.CompletedProcess(argv, 0, output, "")
        return commands(argv, **kwargs)

    commands = FakeCommands(missing=[contrib])
    p, said, _ = prompter("y")
    assert init_team.prepare({}, p, root=checkout, run=run)
    update = next(call for call in commands.calls if call[0] == "git" and call[4] == "update")
    assert update[8:] == [contrib]
    assert any("not updating submodules with differing" in line for line in said)


def test_malformed_team_metadata_is_reported(checkout):
    (checkout / "sciencehands" / "_active_team.json").write_text("{")
    run = FakeCommands()
    p, said, _ = prompter("")
    assert not init_team.prepare({}, p, root=checkout, run=run)
    assert any("cannot read installed team metadata" in line for line in said)


def test_prepare_skips_pip_install(tmp_path):
    p, said, _ = prompter("")
    assert init_team.prepare({}, p, root=tmp_path, run=FakeCommands())
    assert any("requires a Git checkout" in line for line in said)
