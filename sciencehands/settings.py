"""Host settings for the ScienceHands daemon: what they are and where they come from.

``scripts/run_app.sh`` used to be both the list of settings and the place people
typed their values into — a tracked file, so the values ended up in forks of it.
This module is the list; the values live in settings files outside the repo, and
``sciencehands start`` / ``sciencehands init`` / ``sciencehands config show`` read
them through here.

Where a value comes from, highest precedence first:

1. the shell — anything already exported when the command runs
2. ``--env-file PATH``
3. ``$XDG_CONFIG_HOME/sciencehands/.env`` (``~/.config/sciencehands/.env``)
4. ``secrets.env`` at the repo root — agent-safe settings only, see below
5. the defaults declared here

Every source is anchored: your shell, a path you typed, your config dir, this
checkout. None of them depend on the directory you happen to run from, so a
command resolves the same wherever you stand. Settings for one run go in
``--env-file PATH``, where the path is visible in the command you ran.

An empty value means unset at every layer, the way ``${VAR:-default}`` treats it in
shell: a copied template full of ``KEY=`` lines must not blank out the defaults.

Two files, two jobs — you do not need both. ``secrets.env`` already exists for the
agents: it is bind-mounted into every agent container. The settings file above
(``sciencehands init`` writes ``~/.config/sciencehands/.env``) is host-side and holds
what the *daemon* needs. Any setting may come from either, or from your shell. The
one rule is that a host-only secret must never sit in ``secrets.env``: found there it
is *not* applied, only reported, because every agent can already read it.

Deliberately free of daemon imports: ``session_manager`` imports it to decide what
reaches runner processes, and the CLI imports it on every command.
"""

from __future__ import annotations

import difflib
import math
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Literal, Mapping, MutableMapping, Optional, Tuple

from sciencehands import paths

#: Kept as the checkout root for backwards compatibility with callers that still
#: import it; None under a pip install, where there is no checkout. New code should
#: use ``paths.PACKAGE_ROOT`` (files in the wheel) or ``paths.sciencehands_home()``
#: (this deployment's own files) — see ``sciencehands/paths.py``.
PROJECT_ROOT = paths.repo_root() or paths.PACKAGE_ROOT.parent
#: Points at a LiteLLM proxy config outside this checkout. Read straight from the
#: settings layers rather than declared below: resolving LLM_MODEL needs it.
LITELLM_CONFIG_ENV = "SCIENCEHANDS_LITELLM_CONFIG"
#: Marks an error that a settings file cannot fix, because the offending value is
#: exported in the shell and outranks every file. `start` checks for it before
#: offering `init`, which writes a file and would therefore change nothing.
SHELL_OVERRIDE_HINT = "`sciencehands init` cannot change it"
#: How a proxy-served model is addressed (litellm strips this before routing).
LITELLM_PREFIX = "litellm_proxy/"


@dataclass(frozen=True)
class Setting:
    name: str
    group: str
    help: str
    default: Optional[str] = None
    #: Masked in output; its presence in a world-readable settings file is flagged.
    secret: bool = False
    #: Never belongs in secrets.env, which is mounted into every agent container.
    host_only: bool = False
    #: Agents read this one *inside* the container, out of secrets.env — it is not in
    #: base_runner's forward_env, so the host process environment does not carry it in.
    #: ``sciencehands init`` writes these, so nobody hand-maintains a second file.
    agent: bool = False
    #: Written into each runner's launch.sh. A runner is started by tmux, and a tmux
    #: server that was already running hands its OWN environment to new sessions, not
    #: the daemon's — so anything a runner reads has to be passed explicitly.
    runner: bool = False
    #: When non-empty, only runners of these roles receive it.
    runner_roles: Tuple[str, ...] = ()
    #: Expand ``~`` and ``$VAR`` in the value.
    path: bool = False
    #: Older names to fall back to once the real name is unset everywhere.
    aliases: Tuple[str, ...] = ()
    numeric_type: Literal["int", "float"] | None = None
    minimum: int | float = 1
    maximum: int | float | None = None
    exclusive_minimum: bool = False
    allow_infinity: bool = False
    #: When non-empty, the only accepted values (compared case-insensitively).
    choices: Tuple[str, ...] = ()


#: The agent-server image sessions run in, unless SCIENCEHANDS_AGENT_SERVER_IMAGE
#: overrides it. The ONE place the version is pinned: docs and examples use a
#: <VERSION> placeholder and point here. Bump it after publishing a new image
#: with docker/build.sh; tags: https://github.com/orgs/NLR-Theseus/packages/container/package/agent-server-source-theseus
DEFAULT_AGENT_SERVER_IMAGE = "ghcr.io/nlr-theseus/agent-server-source-theseus:0.1.0-alpha"

#: What to do when no GitHub App is configured. ScienceHands' agents always act as
#: a GitHub App (a bot identity of their own); a personal access token is not
#: supported, since the agents would act as that person.
NO_GITHUB_APP_HELP = (
    "ScienceHands needs a GitHub App: set SCIENCEHANDS_GH_APP_CLIENT_ID and "
    "SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH. To join your team's App, run "
    "`sciencehands github-app join FILE --key KEY.pem` with the settings from "
    "`sciencehands github-app share`; to register one (no organization needed), run "
    "`sciencehands github-app create`."
)

SETTINGS: Tuple[Setting, ...] = (
    # --- GitHub -------------------------------------------------------------
    Setting(
        "SCIENCEHANDS_GITHUB_HOST", "GitHub",
        "GitHub host the daemon and agents talk to: github.com (default), a GitHub "
        "Enterprise Server such as github.nlr.gov, or a <tenant>.ghe.com tenant. "
        "REST/GraphQL endpoints, clone URLs, comment links and the gh CLI follow it.",
        default="github.com", runner=True, aliases=("GH_HOST",),
    ),
    Setting(
        "GITHUB_API_BASE", "GitHub",
        "Override the REST API base derived from SCIENCEHANDS_GITHUB_HOST, for an "
        "instance whose API is not at the usual path. Leave unset normally.",
        runner=True,
    ),
    Setting(
        "SCIENCEHANDS_GH_APP_CLIENT_ID", "GitHub",
        "GitHub App Client ID (your team's App: `sciencehands github-app join`; or "
        "`sciencehands github-app create`). Required, with the private key.",
    ),
    Setting(
        "SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH", "GitHub",
        "Path to your App private key (.pem). Keep it chmod 600, outside the repo.",
        host_only=True, path=True,
    ),
    Setting(
        "SCIENCEHANDS_GH_APP_INSTALLATION_ID", "GitHub",
        "Pin the App installation id to skip the per-start lookup.",
        numeric_type="int",
    ),
    Setting(
        "SCIENCEHANDS_APP_SLUG", "GitHub",
        "App slug (e.g. sciencehands-app). Required, so the daemon can recognize "
        "its own '<slug>[bot]' comments.",
    ),
    Setting(
        "GH_TOKEN", "GitHub",
        "Set internally to the App's current installation token, which the daemon "
        "mints and hands to runners and agents. Not a setting to fill in: personal "
        "access tokens are not supported.",
        secret=True, runner=True, agent=True, aliases=("GITHUB_TOKEN",),
    ),
    Setting(
        "SCIENCEHANDS_TEAM_RENDER_APP_ID", "GitHub",
        "App id of the Team Renderer App; required for team management "
        "(`sciencehands github-app create --renderer`, or `join` for a team's "
        "existing App). No default.",
        numeric_type="int",
    ),
    Setting(
        "SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN", "GitHub",
        "Optional operator admin token, never given to agents: adds the renderer App "
        "to ruleset bypass lists and does reset-repo's deletions, so the App can stay "
        "non-admin. Without it, reset-repo uses your gh login and the daemon tries "
        "the App's token.",
        secret=True, host_only=True,
    ),
    Setting(
        "SCIENCEHANDS_TEAM_RUNS_ON", "GitHub",
        "runs-on label written into the team-render workflow the daemon installs in "
        "each repo. GitHub Enterprise Server has no hosted runners, so name your own "
        "runner or scale set there (e.g. theseus-runners, or '[self-hosted, linux]').",
        default="ubuntu-latest",
    ),
    # --- LLM ----------------------------------------------------------------
    Setting(
        "LLM_MODEL", "LLM",
        "Fallback model id; role profiles may override it. Defaults to the first model "
        "the LiteLLM proxy config serves — there is no model this app requires.",
        runner=True, agent=True,
    ),
    Setting(
        "LLM_API_KEY", "LLM", "LiteLLM API key.",
        default="sk-1234", secret=True, runner=True, agent=True,
    ),
    Setting(
        "LLM_BASE_URL", "LLM", "LiteLLM proxy URL, as seen from inside a container.",
        default="http://host.docker.internal:4000/", runner=True, agent=True,
    ),
    # --- Agent server -------------------------------------------------------
    Setting(
        "SCIENCEHANDS_AGENT_SERVER_IMAGE", "Agent server",
        "Agent-server image each session runs in.",
        default=DEFAULT_AGENT_SERVER_IMAGE,
        runner=True,
    ),
    Setting(
        "SCIENCEHANDS_AGENT_SERVER_PORT", "Agent server",
        "Base host port; reserves 999 session offsets and 49 fallback ports.",
        default="8010", runner=True, numeric_type="int", maximum=64487,
    ),
    Setting(
        "SCIENCEHANDS_RUN_TIMEOUT_SECONDS", "Agent server",
        "Host wait timeout in positive seconds, or inf for unlimited waits.",
        runner=True, numeric_type="float", minimum=0, exclusive_minimum=True,
        allow_infinity=True,
    ),
    Setting(
        "SCIENCEHANDS_RUNTIME_STATUS", "Agent server",
        "Append fresh compression, iteration, and host wait budgets to agent requests.",
        default="true", runner=True, agent=True,
    ),
    Setting(
        "MCP_TOOL_TIMEOUT_SECONDS", "Agent server",
        "Per-tool MCP timeout inside the container. Raise for long tools like ODR.",
        default="3600", runner=True, numeric_type="int",
    ),
    Setting(
        "SCIENCEHANDS_CONDENSER_MAX_SIZE_OVERRIDE", "Agent server",
        "Override the condenser's max event count (at least 7).",
        default="40", runner=True, numeric_type="int", minimum=7,
    ),
    Setting(
        "SCIENCEHANDS_CONDENSER_MAX_TOKENS_OVERRIDE", "Agent server",
        "Override the condenser's max token budget.", runner=True, numeric_type="int",
    ),
    Setting(
        "SCIENCEHANDS_PERSIST_CONVERSATIONS", "Agent server",
        "Set to 0 to stop persisting conversations across restarts (also disables "
        "leaked-container attribution).", runner=True,
    ),
    # --- Agent team ---------------------------------------------------------
    Setting(
        "SCIENCEHANDS_TEAM", "Agent team",
        "Agent-team variation installed from the sciencehands-awesome-contrib "
        "overlay, e.g. SH_DEFAULT_TEAM_0 or SH_CFD_TEAM_0. The daemon installs it "
        "at startup, and sciencehands init installs it during setup.",
        default="SH_DEFAULT_TEAM_0", runner=True,
    ),
    # --- Paths --------------------------------------------------------------
    Setting(
        "SCIENCEHANDS_HOME", "Paths",
        "This deployment's own directory: where secrets.env, litellm/config.yaml "
        "and .superfacility are looked for. Defaults to the checkout root when "
        "running from a clone, else the working directory — set it when "
        "sciencehands is pip-installed into another project.",
        runner=True, path=True,
    ),
    Setting(
        "SCIENCEHANDS_RUN_ROOT", "Paths", "Per-session workspaces.",
        default=paths.DEFAULT_RUN_ROOT, runner=True, path=True,
    ),
    Setting(
        "SCIENCEHANDS_SESSION_REGISTRY", "Paths",
        "Session registry JSON. Default: one per repo, <run root>/repos/OWNER__REPO/sessions.json "
        "(the old shared <run root>/sessions.json is migrated per repo on its daemon's first start).",
        runner=True, path=True,
    ),
    Setting(
        "STATE_PATH", "Paths",
        "Daemon poller state JSON. Default: one per repo and role under "
        "<run root>/repos/OWNER__REPO/.",
        path=True,
    ),
    Setting(
        "SCIENCEHANDS_CONTROL_DIR", "Paths",
        "Run-control files written by pause/stop/resume.",
        default="~/.sciencehands_control", runner=True, path=True,
    ),
    Setting(
        "SCIENCEHANDS_AUTH_DIR", "Paths",
        "Where the rotating App token is published (mounted into agents).",
        default="~/.sciencehands_auth", runner=True, path=True,
    ),
    Setting(
        "SFAPI_KEY_PATH", "Paths",
        "Host path to Superfacility API credentials, mounted into agents for HPC.",
        agent=True, path=True,
    ),
    # --- HPC ---------------------------------------------------------------
    Setting(
        "HPC_BACKEND", "HPC", "HPC MCP backend.", default="sfapi", agent=True,
    ),
    Setting(
        "SFAPI_SYSTEM", "HPC", "Superfacility target system.",
        default="perlmutter", agent=True,
    ),
    Setting(
        "SFAPI_CLIENT_ID", "HPC",
        "Superfacility client ID when SFAPI_KEY_PATH points directly to a PEM file.",
        agent=True,
    ),
    Setting("NERSC_ACCOUNT", "HPC", "Default Slurm account.", agent=True),
    Setting("NERSC_PARTITION", "HPC", "Default Slurm partition.", agent=True),
    Setting("NERSC_CONSTRAINT", "HPC", "Default Slurm constraint.", agent=True),
    Setting("NERSC_QOS", "HPC", "Default Slurm quality of service.", agent=True),
    # --- Simulated research advisor -----------------------------------------
    Setting(
        "HUMAN_ADVISOR_GH_TOKEN", "Simulated research advisor",
        "Separate GitHub identity for the advisor, so its comments are not the bot's. "
        "Reaches only the advisor's runner.",
        secret=True, host_only=True, runner=True,
        runner_roles=("simulated_research_advisor",),
    ),
    Setting(
        "SCIENCEHANDS_HUMAN_ADVISOR_AUTO_LABEL", "Simulated research advisor",
        "1 = label every open Issue so the advisor is looped in automatically.",
        default="0",
    ),
    # --- Tracing (see `sciencehands start --enable-otel`) --------------------
    Setting(
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "Tracing",
        "OTLP endpoint reachable from Docker (e.g. http://<host LAN IP>:4318).",
        runner=True,
    ),
    Setting(
        "OTEL_EXPORTER_OTLP_TRACES_HEADERS", "Tracing", "OTLP exporter headers.",
        secret=True, runner=True,
    ),
    Setting(
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL", "Tracing", "OTLP protocol.", runner=True,
    ),
    Setting("OTEL_SERVICE_NAME", "Tracing", "Service name on traces.", runner=True),
    Setting(
        "SCIENCEHANDS_TRIGGER_RATE_LIMIT", "Daemon",
        "Most triggers (comments, mentions, labelled issues or PRs) the daemon accepts "
        "from one GitHub user per minute; the rest are dropped with a reply asking the "
        "user to wait. 0 turns the limit off.",
        default="5", numeric_type="int", minimum=0,
    ),
    Setting(
        "SCIENCEHANDS_TRIGGER_MIN_ASSOCIATION", "Daemon",
        "Least-trusted GitHub role whose posts can trigger agents, by the post's "
        "author_association: OWNER, MEMBER, COLLABORATOR, CONTRIBUTOR (has a merged "
        "commit or PR), or NONE (anyone). On a public repo anything looser than "
        "COLLABORATOR counts as COLLABORATOR.",
        default="CONTRIBUTOR",
        choices=("OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR", "NONE"),
    ),
    Setting(
        "REQUEST_TIMEOUT", "Daemon", "HTTP request timeout in positive finite seconds.",
        default="15", numeric_type="float", minimum=0, exclusive_minimum=True,
    ),
)

BY_NAME: Dict[str, Setting] = {s.name: s for s in SETTINGS}

_INTEGER_VALUE = re.compile(r"[+-]?[0-9]+\Z")
_FLOAT_VALUE = re.compile(
    r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z"
)


def parse_numeric(name: str, value: str) -> int | float:
    """Parse a declared numeric setting, rejecting nonfinite or out-of-range input."""
    setting = BY_NAME[name]
    if setting.numeric_type is None:
        raise ValueError(f"{name} is not a numeric setting")
    text = value.strip()
    constraint = (
        f"{'integer' if setting.numeric_type == 'int' else 'number'} "
        f"{'>' if setting.exclusive_minimum else '>='} {setting.minimum}"
    )
    if setting.maximum is not None:
        constraint += f" and <= {setting.maximum}"
    constraint += " or positive infinity (inf)" if setting.allow_infinity else " (finite)"
    error = f"{name} must be {constraint}; got {value!r}"
    if setting.allow_infinity and text.lower() in {"inf", "+inf", "infinity", "+infinity"}:
        return math.inf
    pattern = _INTEGER_VALUE if setting.numeric_type == "int" else _FLOAT_VALUE
    if not pattern.fullmatch(text):
        raise ValueError(error)
    try:
        number = int(text) if setting.numeric_type == "int" else float(text)
    except ValueError as exc:
        raise ValueError(error) from exc
    if (
        (isinstance(number, float) and not math.isfinite(number))
        or (
            number <= setting.minimum
            if setting.exclusive_minimum
            else number < setting.minimum
        )
        or (setting.maximum is not None and number > setting.maximum)
    ):
        raise ValueError(error)
    return number


def numeric_errors(values: Mapping[str, str]) -> List[str]:
    errors: List[str] = []
    for name, value in values.items():
        setting = BY_NAME.get(name)
        if setting is not None and setting.numeric_type is not None and value:
            try:
                parse_numeric(name, value)
            except ValueError as exc:
                errors.append(str(exc))
    return errors


def choice_errors(values: Mapping[str, str]) -> List[str]:
    errors: List[str] = []
    for name, value in values.items():
        setting = BY_NAME.get(name)
        if setting is not None and setting.choices and value:
            if value.strip().upper() not in setting.choices:
                errors.append(
                    f"{name} must be one of {', '.join(setting.choices)}; got {value!r}"
                )
    return errors


def choice_env(name: str) -> str:
    """Read a declared choice setting from the environment, upper-cased."""
    value = (os.environ.get(name) or BY_NAME[name].default or "").strip()
    errors = choice_errors({name: value})
    if errors:
        raise ValueError(errors[0])
    return value.upper()


def validate_numeric_values(values: Mapping[str, str]) -> None:
    errors = numeric_errors(values)
    if errors:
        raise ValueError("\n".join(errors))


def numeric_env(name: str, default: str | None = None) -> int | float:
    """Read and validate a numeric environment value, including direct-script use."""
    fallback = default if default is not None else BY_NAME[name].default
    value = os.environ.get(name) or fallback
    if value is None:
        raise ValueError(f"{name} is not set")
    return parse_numeric(name, value)


_SECRET_NAME = re.compile(r"TOKEN|SECRET|PASSWORD|API_KEY|PRIVATE|_KEY$")

#: Env vars the daemon and runners read that are deliberately NOT settings — they are
#: daemon flags with env defaults (``--tag``, ``--state``, …) or test/debug switches. They
#: pass through to the daemon like any other unknown key; this set only stops the
#: did-you-mean hint from calling them typos. SCIENCEHANDS_TAG scores 0.91 against
#: SCIENCEHANDS_TEAM, so without this anyone setting the tag is told they misspelled the
#: team.
KNOWN_UNDECLARED = frozenset({
    "SCIENCEHANDS_TAG", "SCIENCEHANDS_MENTION", "SCIENCEHANDS_BOT_LOGIN",
    "SCIENCEHANDS_ABLATE_TOOLS", "SCIENCEHANDS_SUPPRESS_EVENTS",
    "SCIENCEHANDS_RUNNER_SCRIPT", "SCIENCEHANDS_GH_TOKEN_FILE", LITELLM_CONFIG_ENV,
    "SECRETS_FILE", "SANDBOX_VOLUMES",
    "REQUEST_TIMEOUT", "DEBUG", "DRY_RUN",
})


def agent_env_keys() -> List[str]:
    """Settings agents read from ``secrets.env`` inside the container."""
    return [s.name for s in SETTINGS if s.agent]


def runner_env_keys(role: Optional[str] = None) -> List[str]:
    """Settings a runner process of ``role`` must be handed explicitly."""
    return [
        s.name for s in SETTINGS
        if s.runner and (not s.runner_roles or role in s.runner_roles)
    ]


# ---------------------------------------------------------------------------
# Where settings files are. Looked up at call time so tests can redirect them.
# ---------------------------------------------------------------------------


def user_env_file() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base).expanduser() / "sciencehands" / ".env"


def secrets_env_file() -> Path:
    """The agent-facing settings file, in this deployment's own directory.

    Not package data: it holds one deployment's credentials and is bind-mounted
    into every agent container. Under a pip install there is nothing sensible in
    ``site-packages``, so it follows ``SCIENCEHANDS_HOME``.
    """
    return paths.sciencehands_home() / "secrets.env"


def litellm_config_path() -> Path:
    """The LiteLLM proxy config this deployment runs.

    ``SCIENCEHANDS_LITELLM_CONFIG`` overrides it, for a proxy configured somewhere
    else. Otherwise it is this deployment's own file, not package data — it names
    endpoints and keys for one installation.
    """
    return paths.sciencehands_home() / "litellm" / "config.yaml"


def litellm_model_names(path: Path) -> List[str]:
    """``model_name`` entries that config serves, in order — ``[]`` if unreadable.

    These are the names the proxy answers to; agents address them as
    ``litellm_proxy/<model_name>``. Which models exist is per-developer (everyone
    edits their own ``litellm/config.yaml``), so this is read rather than assumed.
    """
    if not path.is_file():
        return []
    try:
        import yaml
    except ImportError:  # pragma: no cover - pyyaml is a declared dependency
        return []
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return []
    if not isinstance(data, dict):
        return []
    names = []
    for entry in data.get("model_list") or []:
        name = entry.get("model_name") if isinstance(entry, dict) else None
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
    return names


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


@dataclass
class Resolved:
    value: str
    source: str


@dataclass
class Resolution:
    #: Declared settings that have a value, by name.
    values: Dict[str, Resolved] = field(default_factory=dict)
    #: Undeclared keys found in settings files; passed to the daemon unvalidated.
    extras: Dict[str, Resolved] = field(default_factory=dict)
    #: (label, path) of every file consulted, highest precedence first.
    files: List[Tuple[str, Path]] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    #: The LiteLLM proxy config consulted, and the models it serves.
    litellm_config: Optional[Path] = None
    litellm_models: List[str] = field(default_factory=list)

    def get(self, name: str) -> str:
        r = self.values.get(name) or self.extras.get(name)
        return r.value if r else ""

    def source(self, name: str) -> Optional[str]:
        r = self.values.get(name) or self.extras.get(name)
        return r.source if r else None


def display_path(path: Path) -> str:
    home = str(Path.home())
    text = str(path)
    if text == home or text.startswith(home + os.sep):
        return "~" + text[len(home):]
    return text


_SINGLE_QUOTED = re.compile(r"^\s*(?:export\s+)?[^=\s]+\s*=\s*'")


def _parse(path: Path) -> Tuple[Dict[str, str], List[int]]:
    """``(non-empty values, line numbers that are not KEY=value)``.

    Quoting follows the shell, so the same file means the same thing to ``source``:
    a single-quoted value is literal, while unquoted and double-quoted values
    expand ``${VAR}`` and ``${VAR:-default}`` (from earlier lines, then the
    environment). python-dotenv's own reader expands inside single quotes too —
    a token containing ``${`` would come back altered — so this reads bindings
    through its parser and decides per line.
    """
    if not path.is_file():
        return {}, []
    import io

    from dotenv.parser import parse_stream
    from dotenv.variables import parse_variables

    values: Dict[str, str] = {}
    bad: List[int] = []
    for binding in parse_stream(io.StringIO(path.read_text())):
        if binding.error:
            bad.append(binding.original.line)
            continue
        if binding.key is None or binding.value is None:
            continue
        if _SINGLE_QUOTED.match(binding.original.string):
            values[binding.key] = binding.value
        else:
            env = {**os.environ, **values}
            values[binding.key] = "".join(
                atom.resolve(env) for atom in parse_variables(binding.value)
            )
    return {k: v for k, v in values.items() if v}, bad


def read_env_file(path: Path) -> Dict[str, str]:
    """Non-empty ``KEY=value`` pairs from a dotenv-style file ({} if absent).

    ``export KEY=value`` lines are accepted, so a file written for ``source``
    works unchanged.
    """
    return _parse(path)[0]


def expand_value(setting: Optional[Setting], value: str) -> str:
    if setting and setting.path:
        return os.path.expanduser(os.path.expandvars(value))
    return value


def _mode_warning(label: str, path: Path, data: Mapping[str, str]) -> Optional[str]:
    holds_secret = any(
        (BY_NAME[k].secret if k in BY_NAME else bool(_SECRET_NAME.search(k)))
        for k in data
    )
    try:
        mode = path.stat().st_mode
    except OSError:
        return None
    if holds_secret and mode & (stat.S_IRWXG | stat.S_IRWXO):
        return (
            f"{display_path(path)} holds secrets but is readable by other users; "
            f"run: chmod 600 {path}"
        )
    return None


def resolve(
    env_file: Optional[Path] = None, environ: Optional[Mapping[str, str]] = None
) -> Resolution:
    """Work out every setting's value and where it came from. Reads, never writes."""
    environ = os.environ if environ is None else environ
    res = Resolution()

    layers: List[Tuple[str, Dict[str, str]]] = [
        ("shell", {k: v for k, v in environ.items() if v})
    ]
    candidates: List[Tuple[str, Path]] = []
    if env_file is not None:
        candidates.append(("--env-file", Path(env_file).expanduser()))
    candidates.append(("user", user_env_file()))
    for label, path in candidates:
        res.files.append((label, path))
        if label == "--env-file" and not path.is_file():
            res.warnings.append(f"--env-file {path} does not exist")
        data, bad = _parse(path)
        shown = display_path(path)
        if bad:
            res.warnings.append(
                f"{shown}: could not read line(s) {', '.join(map(str, bad))} — "
                "expected KEY=value"
            )
        warn = _mode_warning(label, path, data)
        if warn:
            res.warnings.append(warn)
        layers.append((shown, data))
        for key, value in data.items():
            if key in BY_NAME:
                continue
            if key not in res.extras:
                res.extras[key] = Resolved(value, shown)
            if key not in KNOWN_UNDECLARED and not any(key in s.aliases for s in SETTINGS):
                close = difflib.get_close_matches(key, list(BY_NAME), n=1, cutoff=0.85)
                if close:
                    res.warnings.append(
                        f"{key} in {shown} is not a known setting — did you mean {close[0]}?"
                    )

    configured_home = next(
        (data["SCIENCEHANDS_HOME"] for _, data in layers if data.get("SCIENCEHANDS_HOME")),
        None,
    )
    deployment_home = (
        Path(expand_value(BY_NAME["SCIENCEHANDS_HOME"], configured_home))
        if configured_home
        else None
    )
    secrets_path = (
        deployment_home / "secrets.env"
        if deployment_home is not None
        else secrets_env_file()
    )
    res.files.append(("secrets.env", secrets_path))
    secrets = read_env_file(secrets_path)
    leaked = sorted(k for k in secrets if k in BY_NAME and BY_NAME[k].host_only)
    if leaked:
        res.warnings.append(
            f"{display_path(secrets_path)} sets {', '.join(leaked)}, but that file is mounted into "
            f"every agent container, so agents can read it. Not applied from there: "
            f"move it to {user_env_file()} and remove it from secrets.env."
        )
    agent_safe = {
        k: v for k, v in secrets.items()
        if (k in BY_NAME and not BY_NAME[k].host_only)
        or any(k in s.aliases and not s.host_only for s in SETTINGS)
    }
    layers.append(("secrets.env", agent_safe))

    # Shell values for undeclared keys are already in the environment; only file
    # extras need carrying, and a shell value for one of them still wins.
    for key in list(res.extras):
        if environ.get(key):
            res.extras[key] = Resolved(environ[key], "shell")

    raw_config = next(
        (data[LITELLM_CONFIG_ENV] for _, data in layers if data.get(LITELLM_CONFIG_ENV)), ""
    )
    res.litellm_config = (
        Path(os.path.expanduser(os.path.expandvars(raw_config)))
        if raw_config
        else (
            deployment_home / "litellm" / "config.yaml"
            if deployment_home is not None
            else litellm_config_path()
        )
    )
    res.litellm_models = litellm_model_names(res.litellm_config)

    for s in SETTINGS:
        found = None
        for name in (s.name, *s.aliases):
            for label, data in layers:
                if data.get(name):
                    via = "" if name == s.name else f" (as {name})"
                    found = Resolved(expand_value(s, data[name]), f"{label}{via}")
                    break
            if found:
                break
        if found is None and s.default is not None:
            found = Resolved(expand_value(s, s.default), "default")
        if found is not None:
            res.values[s.name] = found

    # SCIENCEHANDS_SESSION_REGISTRY and STATE_PATH get no default here: theirs
    # depends on the repo (<run root>/repos/OWNER__REPO/...), which the daemon
    # works out itself. A default resolved here would be exported by launch_env
    # and read by the daemon as an explicit override, pinning every repo to one
    # shared file again.

    # LLM_MODEL last, because its fallback is data, not a constant: whichever model
    # the proxy config serves first. A hardcoded one is a model somebody's proxy does
    # not serve, and that surfaces as a 400 deep inside an agent run.
    if "LLM_MODEL" not in res.values and res.litellm_models:
        res.values["LLM_MODEL"] = Resolved(
            LITELLM_PREFIX + res.litellm_models[0],
            f"first model in {display_path(res.litellm_config)}",
        )
    return res


def check(res: Resolution) -> Tuple[List[str], List[str]]:
    """``(errors, warnings)`` for a resolution. Errors block ``sciencehands start``."""
    errors: List[str] = []
    for name, resolved in res.values.items():
        values = {name: resolved.value}
        for error in numeric_errors(values) + choice_errors(values):
            errors.append(f"{error} (from {resolved.source})")
    warnings = list(res.warnings)

    client_id = res.get("SCIENCEHANDS_GH_APP_CLIENT_ID")
    key_path = res.get("SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH")
    if bool(client_id) != bool(key_path):
        missing = "SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH" if client_id else "SCIENCEHANDS_GH_APP_CLIENT_ID"
        errors.append(
            f"GitHub App auth is half-configured: {missing} is not set "
            "(ScienceHands needs both)."
        )
    elif client_id:
        key = Path(key_path)
        if not key.is_file():
            errors.append(f"SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH: no such file: {key}")
        elif key.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            warnings.append(
                f"the App private key is readable by other users; run: chmod 600 {key}"
            )
        if not res.get("SCIENCEHANDS_APP_SLUG"):
            errors.append(
                "SCIENCEHANDS_APP_SLUG is not set: without it the daemon cannot "
                "recognize its own '<slug>[bot]' comments and replies to itself."
            )
    else:
        errors.append("no GitHub App configured. " + NO_GITHUB_APP_HELP)

    model = res.get("LLM_MODEL")
    config_shown = display_path(res.litellm_config) if res.litellm_config else "a LiteLLM config"
    served = res.litellm_models
    if not model:
        errors.append(
            f"LLM_MODEL is not set, and no models could be read from {config_shown}. "
            f"Set LLM_MODEL to {LITELLM_PREFIX}<model_name> (a model_name your LiteLLM "
            "proxy config serves), or point SCIENCEHANDS_LITELLM_CONFIG at that config."
        )
    elif served and model.startswith(LITELLM_PREFIX):
        wanted = model[len(LITELLM_PREFIX):]
        if wanted not in served:
            # Naming the source matters more here than anywhere else: `start`
            # offers `init` as the fix, and `init` writes a FILE. A value exported
            # in the shell outranks every file, so init runs, reports success, and
            # the same error comes back — with nothing saying why.
            source = res.source("LLM_MODEL")
            if source == "shell":
                how = (
                    " It is exported in your shell, which outranks every settings "
                    f"file — {SHELL_OVERRIDE_HINT}. Run "
                    "`unset LLM_MODEL`, or export one of the above."
                )
            else:
                how = f" It comes from {source}."
            close = difflib.get_close_matches(wanted, served, n=1, cutoff=0.6)
            did_you_mean = f" Did you mean {LITELLM_PREFIX}{close[0]}?" if close else ""
            errors.append(
                f"LLM_MODEL is {model}, but {config_shown} does not serve {wanted!r} — "
                f"the proxy would reject it mid-run. It serves: {', '.join(served)}."
                f"{did_you_mean}{how}"
            )
    elif model and not served:
        warnings.append(
            f"LLM_MODEL is {model}; {config_shown} could not be read, so the model name "
            "was not checked against what your proxy serves."
        )
    return errors, warnings


#: Names the settings the operator exported in the shell that started the daemon.
#: Everything else in the daemon's environment came from a settings file or a
#: default, and may therefore be re-read when a session launches — see
#: ``runner_env``. Without this marker the daemon cannot tell the two apart,
#: because ``launch_env`` bakes both into its environment identically.
SHELL_PINNED_ENV = "SCIENCEHANDS_SHELL_PINNED"
#: The ``--env-file`` the daemon was started with, so a re-resolve consults it too.
ENV_FILE_ENV = "SCIENCEHANDS_ENV_FILE"


def launch_env(
    res: Resolution,
    environ: Optional[Mapping[str, str]] = None,
    env_file: Optional[Path] = None,
) -> Dict[str, str]:
    """The complete environment to start the daemon with.

    Defaults are exported too: several settings (LLM_MODEL, the image) have no
    fallback in the daemon itself.

    Also records which settings were shell-pinned and which ``--env-file`` was
    used, so the daemon can refresh file-sourced settings for each new session
    without discarding what the operator explicitly exported.
    """
    env = dict(os.environ if environ is None else environ)
    for name, r in {**res.extras, **res.values}.items():
        env[name] = r.value
    # `load_github_token` prefers GITHUB_TOKEN; a stale one left in the shell must
    # not outrank the token actually chosen. run_app.sh did the same.
    env["GITHUB_TOKEN"] = env.get("GH_TOKEN", "")
    env[SHELL_PINNED_ENV] = ",".join(
        sorted(
            name
            for name, r in {**res.extras, **res.values}.items()
            # An alias set in the shell (`GH_HOST=… sciencehands start`) is labelled
            # "shell (as GH_HOST)"; it is just as much an explicit choice.
            if r.source == "shell" or r.source.startswith("shell (as ")
        )
    )
    env[ENV_FILE_ENV] = str(env_file) if env_file else ""
    validate_numeric_values(env)
    return env


def runner_env(
    keys: List[str], environ: Optional[Mapping[str, str]] = None
) -> Dict[str, str]:
    """What to hand a runner for ``keys``, re-reading settings files as it goes.

    The daemon owns a terminal for hours; settings files change under it. Reading
    them again here is what makes `stop` → edit → `resume` pick up a new
    LLM_MODEL without restarting the daemon.

    A setting the operator exported in the shell that started the daemon still
    wins — that was an explicit choice for this run, and a file must not quietly
    override it. Anything undeclared (PATH, HOME, …) comes from the environment
    unchanged.
    """
    environ = os.environ if environ is None else environ
    marker = environ.get(SHELL_PINNED_ENV)
    if marker is None:
        # No marker means this daemon was not started by `sciencehands start`, so
        # nothing recorded where its values came from — the documented
        # `python sciencehands/app/app.py` path, and the tests. Refreshing here
        # would override a deliberately exported environment with file defaults,
        # so keep the historical behaviour and pass the environment through.
        out = {k: v for k in keys if (v := environ.get(k)) is not None}
        validate_numeric_values(out)
        return out

    pinned = {n for n in marker.split(",") if n}
    env_file = environ.get(ENV_FILE_ENV) or None
    # environ={} so the daemon's own copy of a setting cannot masquerade as a
    # shell value and shadow the file we are trying to re-read.
    fresh = resolve(env_file=Path(env_file) if env_file else None, environ={})

    out: Dict[str, str] = {}
    for key in keys:
        if key not in pinned and (key in fresh.values or key in fresh.extras):
            out[key] = fresh.get(key)
            continue
        val = environ.get(key)
        if val is not None:
            out[key] = val
    validate_numeric_values(out)
    return out


def apply_to_environ(res: Resolution, environ: MutableMapping[str, str]) -> None:
    """Fill unset variables with values from settings files — not defaults.

    For the commands that talk to a running daemon (status, pause, reset-repo):
    they must look in the same registry and control dir it was started with, but
    every path they read already falls back to the same default on its own. Numeric
    settings are validated at launch and runner boundaries, not while resolving
    paths for control commands.
    """
    updates = {
        name: r.value for name, r in {**res.extras, **res.values}.items()
        if r.source not in ("default", "shell") and not environ.get(name)
    }
    environ.update(updates)


def mask(value: str) -> str:
    if not value:
        return ""
    return f"{value[:4]}…{value[-4:]}" if len(value) >= 16 else "****"


def is_secret_name(name: str) -> bool:
    return BY_NAME[name].secret if name in BY_NAME else bool(_SECRET_NAME.search(name))


# ---------------------------------------------------------------------------
# Writing (sciencehands init)
# ---------------------------------------------------------------------------

_LINE_KEY = re.compile(r"^\s*(export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


def update_env_file(path: Path, updates: Mapping[str, Optional[str]]) -> None:
    """Set (value) or remove (None / "") keys in a settings file, keeping the rest.

    Comments, ordering, and keys this does not touch survive. Values are single-
    quoted, which both python-dotenv and ``source`` read literally — so a token
    containing ``$`` is not expanded by either. Written 0600; a new parent
    directory is created 0700.
    """
    for key, value in updates.items():
        if value and ("'" in value or "\n" in value):
            raise ValueError(f"{key}: values may not contain a single quote or newline")
    set_values = {key: value for key, value in updates.items() if value}
    validate_numeric_values(set_values)
    errors = choice_errors(set_values)
    if errors:
        raise ValueError("\n".join(errors))

    lines = path.read_text().splitlines() if path.exists() else []
    pending = dict(updates)
    out: List[str] = []
    for line in lines:
        m = _LINE_KEY.match(line)
        if not m or m.group(2) not in pending:
            out.append(line)
            continue
        value = pending.pop(m.group(2))
        if value:
            out.append(f"{m.group(1) or ''}{m.group(2)}='{value}'")
    for key, value in pending.items():
        if value:
            out.append(f"{key}='{value}'")

    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(out) + ("\n" if out else ""))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
