from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest

EXCLUDED_BY_DEFAULT = "not (integration or docker or network or llm or slow)"
INTEGRATION_ONLY = "integration or docker or network or llm or slow"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-integration",
        action="store_true",
        default=False,
        help="Run integration categories (integration/docker/network/llm).",
    )
    parser.addoption(
        "--lifecycle-acceptance",
        action="store_true",
        default=False,
        help=(
            "Lifecycle acceptance gate: a skipped integration test fails, since "
            "skipped cases do not demonstrate acceptance."
        ),
    )
    parser.addoption(
        "--run-all-tests",
        action="store_true",
        default=False,
        help="Run all tests, including integration and slow categories.",
    )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "integration: Tests that rely on external services or system integrations.",
    )
    config.addinivalue_line(
        "markers",
        "docker: Tests that require a running Docker daemon or container runtime.",
    )
    config.addinivalue_line(
        "markers",
        "network: Tests that require network connectivity or local service endpoints.",
    )
    config.addinivalue_line(
        "markers",
        "llm: Tests that require an LLM provider, proxy, or related credentials.",
    )
    config.addinivalue_line(
        "markers",
        "slow: Tests that are intentionally long-running.",
    )
    config.addinivalue_line("markers", "viewer: Tests for the local prompt viewer.")

    explicit_markexpr = (config.option.markexpr or "").strip()
    run_all = bool(config.getoption("--run-all-tests"))
    run_integration = bool(config.getoption("--run-integration"))

    if not explicit_markexpr and not run_all:
        if run_integration:
            config.option.markexpr = INTEGRATION_ONLY
        else:
            config.option.markexpr = EXCLUDED_BY_DEFAULT


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call):
    outcome = yield
    report = outcome.get_result()
    if (
        report.skipped
        and item.config.getoption("--lifecycle-acceptance")
        and item.get_closest_marker("integration") is not None
    ):
        reason = report.longrepr[-1] if isinstance(report.longrepr, tuple) else report.longrepr
        report.outcome = "failed"
        report.longrepr = f"Lifecycle acceptance requires this case to run; it was skipped: {reason}"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    viewer_dir = Path(__file__).parent / "viewer"
    for item in items:
        if item.path.is_relative_to(viewer_dir):
            item.add_marker(pytest.mark.viewer)


def _remove_private_tmux_dir(path: Path) -> None:
    """Stop any tmux server a test started in ``path``, then delete it.

    Works on hosts without tmux: there is no server to stop, and the
    directory is removed either way.
    """
    import shutil
    import subprocess

    try:
        tmux = shutil.which("tmux")
        if tmux:
            subprocess.run(
                [tmux, "kill-server"],
                env={"PATH": os.environ.get("PATH", ""), "TMUX_TMPDIR": str(path)},
                capture_output=True,
                check=False,
            )
    except OSError:
        pass
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture(scope="session")
def _private_tmux_dir() -> Iterator[Path]:
    # Short and under /tmp: a tmux socket path must fit in ~104 bytes on macOS,
    # which pytest's tmp_path does not.
    import tempfile

    path = Path(tempfile.mkdtemp(prefix="sh-tmux-", dir="/tmp"))
    yield path
    _remove_private_tmux_dir(path)


@pytest.fixture(autouse=True)
def isolated_tmux_server(_private_tmux_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Send every real `tmux` call a test makes to a private server.

    The session manager shells out to tmux to check, create, and kill sessions,
    and a test that stubs only some of those reaches the operator's real server.
    tests/app/test_cost_tracker.py did: its sessions had no tmux name,
    `has-session -t ""` matched the most recent session, and `kill-session`
    killed a live coadvisor running alongside the suite. TMUX is cleared too,
    because inside a tmux pane it names the server to use and wins over
    TMUX_TMPDIR.
    """
    monkeypatch.setenv("TMUX_TMPDIR", str(_private_tmux_dir))
    monkeypatch.delenv("TMUX", raising=False)
    return _private_tmux_dir


@pytest.fixture(autouse=True)
def isolated_control_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep run-control writes out of the operator's home directory.

    `SessionManager.stop_session` and the daemon's reconcile loop write a
    real control file. Autouse so a test that stops a session cannot silently
    leave a hold behind in ~/.sciencehands_control and wedge a live daemon.
    """
    control_dir = tmp_path / "sciencehands_control"
    monkeypatch.setenv("SCIENCEHANDS_CONTROL_DIR", str(control_dir))
    return control_dir


@pytest.fixture(autouse=True)
def isolated_auth_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep tests isolated from any host ~/.sciencehands_auth token files."""
    auth_dir = tmp_path / "sciencehands_auth"
    monkeypatch.setenv("SCIENCEHANDS_AUTH_DIR", str(auth_dir))
    return auth_dir


@pytest.fixture(autouse=True)
def isolated_team_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests from inheriting an ambient SCIENCEHANDS_TEAM overlay."""
    monkeypatch.delenv("SCIENCEHANDS_TEAM", raising=False)


@pytest.fixture(autouse=True)
def isolated_subagent_registry() -> Iterator[None]:
    """Restore OpenHands's process-global subagent registry after each test."""
    import sys

    mod = sys.modules.get("openhands.sdk.subagent.registry")
    before = None
    if mod is not None:
        with mod._registry_lock:
            before = dict(mod._agent_factories)
    yield
    mod = sys.modules.get("openhands.sdk.subagent.registry")
    if mod is not None:
        with mod._registry_lock:
            mod._agent_factories.clear()
            if before is not None:
                mod._agent_factories.update(before)


@pytest.fixture(autouse=True)
def restored_live_env_defaults() -> Iterator[None]:
    """Undo any live-test env defaults applied by live_support.require_live_environment."""
    import sys

    yield
    mod = sys.modules.get("tests.live_support")
    if mod is not None:
        mod.restore_defaulted_live_env()


@pytest.fixture(autouse=True)
def isolated_session_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the registry readers at a scratch file.

    `sciencehands.cli` and `reset_repo.active_sessions` read the registry as plain
    JSON at the path in SCIENCEHANDS_SESSION_REGISTRY. Without this a test asserting
    "no live sessions" would pass or fail depending on what the operator happens to
    be running. SessionRegistry resolves this path at call time too.
    """
    registry = tmp_path / "sciencehands_sessions.json"
    monkeypatch.setenv("SCIENCEHANDS_SESSION_REGISTRY", str(registry))
    return registry


@pytest.fixture(autouse=True)
def isolated_settings_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep the operator's own settings files out of the suite.

    Every `sciencehands` command reads ~/.config/sciencehands/.env
    and the checkout's real secrets.env, and copies what it finds into os.environ.
    Without this a developer's GH_TOKEN would leak into tests that assert what
    happens without one — and pass or fail depending on whose laptop runs them.
    Returns the directory the three redirected paths live in (none exist yet).
    """
    from sciencehands import settings

    home = tmp_path / "settings_files"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "user_env_file", lambda: home / ".env")
    monkeypatch.setattr(settings, "secrets_env_file", lambda: home / "secrets.env")

    # LLM_MODEL falls back to the first model the LiteLLM proxy config serves, and
    # every developer edits their own litellm/config.yaml — so without this, results
    # would depend on whose machine ran the suite. Tests that care write their own.
    config = home / "litellm-config.yaml"
    config.write_text(
        "model_list:\n  - model_name: gpt-5-mini\n  - model_name: claude-sonnet-4-6\n"
    )
    monkeypatch.setattr(settings, "litellm_config_path", lambda: config)
    return home


@pytest.fixture
def temp_session_dir(tmp_path: Path) -> Path:
    workdir = tmp_path / "session"
    workdir.mkdir(parents=True, exist_ok=True)
    return workdir


@pytest.fixture
def github_client_mock() -> MagicMock:
    mock = MagicMock()
    mock.api_base = "https://api.github.com"
    return mock


@pytest.fixture
def env_overrides(monkeypatch: pytest.MonkeyPatch) -> Iterator:
    def _set(key: str, value: str | None) -> None:
        if value is None:
            monkeypatch.delenv(key, raising=False)
            return
        monkeypatch.setenv(key, value)

    yield _set


@pytest.fixture
def fresh_session_state() -> dict:
    return {
        "version": 2,
        "watermarks": {
            "issues_created_after": None,
            "prs_created_after": None,
            "issue_comments_after": None,
            "review_comments_after": None,
            "tags_checked_at": None,
        },
        "seen": {
            "issue_ids": [],
            "pr_ids": [],
            "comment_ids": [],
            "review_comment_ids": [],
            "tag_refs": [],
        },
        "meta": {},
    }
