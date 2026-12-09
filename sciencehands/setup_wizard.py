"""``sciencehands init``: ask for the settings a first launch needs, write them, check them.

A front end for the settings files, not a second place settings live: it writes the
same ``KEY='value'`` files ``sciencehands start`` reads, which can be edited by hand
afterwards.

Two files get written, from one set of answers, so nobody hand-maintains a second
one: the host settings file, and ``secrets.env`` — which is bind-mounted into every
agent container and which a run cannot start without. Each answer goes to the file
that needs it; a host-only secret never reaches ``secrets.env``. Only asks for what a newcomer cannot guess — credentials and the LLM
endpoint — and writes only what differs from a default or was already in the file,
so later changes to a default still reach everyone who accepted it.
"""

from __future__ import annotations

import getpass
import ipaddress
import json
import os
import platform
import stat
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterator, Mapping, Optional

from sciencehands import github_host as ghhost
from sciencehands import settings as st

CLEAR = "-"
APP_KEYS = (
    "SCIENCEHANDS_GH_APP_CLIENT_ID",
    "SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH",
    "SCIENCEHANDS_GH_APP_INSTALLATION_ID",
    "SCIENCEHANDS_APP_SLUG",
)
SUGGESTED_SLUG = "sciencehands-app"
HPC_KEYS = (
    "HPC_BACKEND", "SFAPI_SYSTEM", "SFAPI_KEY_PATH", "SFAPI_CLIENT_ID",
    "NERSC_ACCOUNT", "NERSC_PARTITION", "NERSC_CONSTRAINT", "NERSC_QOS",
)

Verifier = Callable[[Dict[str, str], str], str]


ProxyDiscovery = Callable[[Callable[[str], None]], Optional[str]]


def _linux_proxy_url(
    say: Callable[[str], None],
    *,
    system: Optional[str] = None,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    environ: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """The LiteLLM URL containers reach on native Linux Docker, or None elsewhere."""
    environ = os.environ if environ is None else environ
    if (system or platform.system()) != "Linux":
        return None
    try:
        endpoint = json.loads(run(
            ["docker", "context", "inspect", "--format", "{{json .Endpoints.docker.Host}}"],
            check=True, capture_output=True, text=True, timeout=30,
        ).stdout)
        if not environ.get("DOCKER_CONTEXT"):
            endpoint = environ.get("DOCKER_HOST") or endpoint
        if not isinstance(endpoint, str) or not endpoint.startswith("unix://"):
            say("    Remote Docker daemon: enter a proxy URL reachable from its containers.")
            return None
        info = run(
            ["docker", "info", "--format", "{{json .SecurityOptions}}|{{.OperatingSystem}}"],
            check=True, capture_output=True, text=True, timeout=30,
        ).stdout
        security_options, _, operating_system = info.partition("|")
        if "docker desktop" in operating_system.lower():
            return None
        if "rootless" in " ".join(json.loads(security_options) or []):
            say("    Rootless Docker: enter a proxy URL reachable from both the host and containers.")
            return None
        gateway = run(
            ["docker", "network", "inspect", "bridge", "--format",
             "{{(index .IPAM.Config 0).Gateway}}"],
            check=True, capture_output=True, text=True, timeout=30,
        ).stdout.strip()
        address = ipaddress.ip_address(gateway)
        host = f"[{address}]" if address.version == 6 else str(address)
        say("    Native Linux Docker detected. Bind the proxy to the Docker bridge so")
        say("    containers can reach it without exposing it to your network:")
        say(f"      litellm --config litellm/config.yaml --host {address}")
        say("    The host firewall must allow access from Docker containers.")
        return f"http://{host}:4000/"
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        detail = exc.stderr.strip() if isinstance(exc, subprocess.CalledProcessError) and exc.stderr else str(exc)
        say(f"    Could not discover the Docker bridge gateway: {detail}")
        say("    Enter a proxy URL reachable from both the host and Docker containers.")
        return None


@dataclass
class Prompter:
    ask: Callable[[str], str] = input
    ask_secret: Callable[[str], str] = getpass.getpass
    say: Callable[[str], None] = print

    def yes(self, question: str, default: bool) -> bool:
        hint = "[Y/n]" if default else "[y/N]"
        try:
            answer = self.ask(f"{question} {hint} ").strip().lower()
        except EOFError:
            return False
        return default if not answer else answer in ("y", "yes")


class Wizard:
    def __init__(
        self, target: Path, res: st.Resolution, prompter: Prompter,
        discover_proxy: ProxyDiscovery = _linux_proxy_url,
    ):
        self.target = target
        self.discover_proxy = discover_proxy
        self.res = res
        self.p = prompter
        self.in_file = st.read_env_file(target)
        self.secrets_file = next(
            path for label, path in res.files if label == "secrets.env"
        )
        #: key -> new value, or None to remove it from the file.
        self.updates: Dict[str, Optional[str]] = {}
        #: The same, for secrets.env (what agents read inside the container).
        self.secrets_updates: Dict[str, Optional[str]] = {}
        self.app_auth = False
        self.configure_sfapi = False

    def current(self, name: str) -> str:
        """What start would use now if the file line did not change."""
        if name in self.updates:
            return self.updates[name] or ""
        return self.in_file.get(name) or self.res.get(name)

    def _hint(self, name: str, suggested: Optional[str], secret: bool) -> str:
        if name in self.in_file:
            shown = st.mask(self.in_file[name]) if secret else self.in_file[name]
            return f"keep {shown}"
        source = self.res.source(name)
        if source == "secrets.env" and not secret:
            return f"keep {self.res.get(name)} from secrets.env"
        if source and source != "default":
            return f"keep using the value from {source}"
        default = self.res.get(name) if source == "default" else ""
        return suggested or default or "skip"

    def field(
        self, name: str, label: str, *, suggested: Optional[str] = None,
        persist_suggested: bool = False, required: bool = False,
    ) -> str:
        setting = st.BY_NAME[name]
        hint = self._hint(name, suggested, setting.secret)
        if required and hint == "skip":
            hint = "required"
        prompt = f"  {label} [{hint}]: "
        raw = (self.p.ask_secret(prompt) if setting.secret else self.p.ask(prompt)).strip()
        if raw == CLEAR:
            self.updates[name] = None
            return ""
        if not raw:
            if suggested and name not in self.in_file and (
                not self.res.source(name)
                or (persist_suggested and self.res.source(name) == "default")
            ):
                self.updates[name] = suggested
            return self.current(name)
        value = st.expand_value(setting, raw)
        if setting.path:
            value = str(Path(value).resolve())
        # Leave a default unpinned only if another settings layer isn't overriding it.
        if (
            name not in self.in_file
            and setting.default is not None
            and value == st.expand_value(setting, setting.default)
            and value == self.res.get(name)
        ):
            return value
        self.updates[name] = value
        return value

    def remove(self, *names: str) -> None:
        for name in names:
            if name in self.in_file:
                self.updates[name] = None

    # -- sections -----------------------------------------------------------

    def github_host(self) -> str:
        """Which GitHub instance; asks for a runner label only off github.com.

        Asked first, so the credentials that follow are understood to belong to
        that instance and the access check at the end calls its API.
        """
        name = ghhost.HOST_ENV
        host = ghhost.normalize_host(
            self.field(name, "GitHub host (github.com, or your Enterprise Server host)")
        )
        if self.updates.get(name) is not None:
            # Store the bare host, and do not pin the default by typing it out.
            if host == ghhost.DEFAULT_HOST and name not in self.in_file:
                del self.updates[name]
            else:
                self.updates[name] = host
        if not ghhost.is_dotcom(host):
            self.p.say(
                "    Enterprise Server has no GitHub-hosted runners. Give the label of your\n"
                "    own runners: the runner or scale-set name, or a list such as\n"
                "    '[self-hosted, linux]'. It goes into the team workflow of each repo\n"
                "    set up from now on; repos already set up keep the label they have."
            )
            self.field("SCIENCEHANDS_TEAM_RUNS_ON", "Actions runner label")
        return host

    def github(self) -> None:
        self.p.say("\n=== GitHub ===")
        host = self.github_host()
        if not ghhost.is_dotcom(host):
            self.p.say(f"    The App below must be registered on {host}, not github.com.")
        # The agents always act as a GitHub App, never as a person, so the App's
        # Client ID and key are required. Without them, say how to get them and
        # carry on: the closing settings check reports the gap, and the rest of the
        # file (LLM, tokens) is still worth writing.
        if not self.current("SCIENCEHANDS_GH_APP_CLIENT_ID"):
            self.p.say(
                "    ScienceHands' agents act as a GitHub App, a bot of their own. Enter your\n"
                "    App's Client ID, or press Enter and get App settings first, with one of:\n"
                "      sciencehands github-app join FILE --key KEY.pem   your team's App\n"
                "      sciencehands github-app create                   register one (no org needed)"
            )
        self.app_auth = bool(self.field("SCIENCEHANDS_GH_APP_CLIENT_ID", "App Client ID"))
        if self.app_auth:
            while True:
                path = self.field(
                    "SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH", "Private key (.pem) path",
                    required=True,
                )
                if not path:
                    self.p.say("    A private key is required for the App.")
                    continue
                key = Path(path)
                if not key.is_file():
                    self.p.say(f"    No such file: {key}")
                    self.updates.pop("SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH", None)
                    continue
                if key.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO) and self.p.yes(
                    f"    {key} is readable by other users. chmod 600 it?", True
                ):
                    os.chmod(key, 0o600)
                break
            self.field("SCIENCEHANDS_APP_SLUG", "App slug", suggested=SUGGESTED_SLUG)
            self.field("SCIENCEHANDS_GH_APP_INSTALLATION_ID", "Installation id (optional)")
        else:
            self.p.say(
                "    No GitHub App yet: ScienceHands will not start until one is set up. Run\n"
                "    one of the commands above, then `sciencehands init` again."
            )

    def llm(self) -> None:
        self.p.say("\n=== LLM (LiteLLM proxy) ===")
        self.field("LLM_MODEL", "Model")
        suggested = None
        source = self.res.source("LLM_BASE_URL")
        if "LLM_BASE_URL" not in self.in_file and source == "default":
            suggested = self.discover_proxy(self.p.say)
        elif (
            "LLM_BASE_URL" not in self.in_file
            and source == "secrets.env"
        ):
            discovered = self.discover_proxy(self.p.say)
            if discovered and discovered != self.current("LLM_BASE_URL"):
                current = self.current("LLM_BASE_URL")
                if self.p.yes(
                    f"    Keep using {current} from secrets.env, or switch to "
                    f"{discovered} (recommended on native Linux)? Switch?",
                    False,
                ):
                    self.updates["LLM_BASE_URL"] = discovered
                    self.secrets_updates["LLM_BASE_URL"] = discovered
                    self.field("LLM_API_KEY", "API key")
                    return
        self.field(
            "LLM_BASE_URL", "Proxy URL, as seen from a container",
            suggested=suggested, persist_suggested=True,
        )
        self.field("LLM_API_KEY", "API key")

    def agent_server(self) -> None:
        self.p.say("\n=== Agent server ===")
        self.field("SCIENCEHANDS_AGENT_SERVER_IMAGE", "Agent server image")

    def superfacility(self) -> None:
        self.p.say("\n=== Optional Superfacility API credentials ===")
        self.configure_sfapi = self.p.yes(
            "Configure an SFAPI credentials directory for HPC?", bool(self.current("SFAPI_KEY_PATH"))
        )
        if self.configure_sfapi:
            if self.current("HPC_BACKEND") != "sfapi":
                self.updates["HPC_BACKEND"] = "sfapi"
            is_new_sfapi = not self.current("SFAPI_KEY_PATH")
            self.field(
                "SFAPI_KEY_PATH", "SFAPI credentials directory (clientid.txt and priv_key.pem)",
                suggested=str(Path.home() / ".superfacility"),
            )
            self.field("NERSC_ACCOUNT", "Slurm account (optional)")
            # Perlmutter selects nodes by constraint and queues by QoS; it has no
            # partition to pick. The debug QoS starts short test jobs quickly.
            self.field("NERSC_PARTITION", "Slurm partition (optional)")
            self.field("NERSC_CONSTRAINT", "Slurm constraint (optional)", suggested="gpu" if is_new_sfapi else None)
            self.field("NERSC_QOS", "Slurm QoS (optional)", suggested="debug" if is_new_sfapi else None)

    def optional_tokens(self) -> None:
        self.p.say(
            "\n=== Optional host-only tokens (never put these in secrets.env) ==="
        )
        self.field("HUMAN_ADVISOR_GH_TOKEN", "Simulated research advisor's own GitHub token")
        self.p.say(
            "    The operator admin token is never given to agents. ScienceHands uses it\n"
            "    only to add the Team Renderer App to the repo's ruleset bypass list and\n"
            "    for `reset-repo`'s deletions. Without it, `github-app create --renderer`\n"
            "    and `reset-repo` use your own `gh` login, so leave it empty if that login\n"
            "    has admin on the repo."
        )
        self.field(
            "SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN",
            "Operator admin token (renderer ruleset bypass, reset-repo)",
        )

    def agent_file(self) -> None:
        """What agents need, written to secrets.env from the answers already given.

        Only the settings marked ``agent`` in ``settings.py``; anything else already in
        the file (AWS credentials, TAVILY_API_KEY, or other custom entries) is
        left untouched by ``update_env_file``.
        """
        target = self.secrets_file
        in_file = st.read_env_file(target)
        for name in st.agent_env_keys():
            if name in HPC_KEYS and not self.configure_sfapi:
                continue
            if name in HPC_KEYS and name in self.updates and self.updates[name] is None:
                if name in in_file:
                    self.secrets_updates[name] = None
                continue
            if name == "GH_TOKEN":
                # The daemon mints the App's installation token every hour and hands it
                # to agents. A static token here is a leftover from the old
                # personal-token setup; remove it so it cannot become the identity
                # agents act as.
                for stale in ("GH_TOKEN", "GITHUB_TOKEN"):
                    if in_file.get(stale):
                        self.secrets_updates[stale] = None
                continue
            value = self.current(name)
            if value and value != in_file.get(name):
                self.secrets_updates[name] = value

    def summary(self) -> bool:
        blocks = [
            (self.target, "", self.updates),
            (self.secrets_file, " — mounted into every agent container",
             self.secrets_updates),
        ]
        if not any(updates for _, _, updates in blocks):
            self.p.say(f"\nNothing to change in {self.target} or {self.secrets_file}.")
            return False
        for path, note, updates in blocks:
            if not updates:
                continue
            self.p.say(f"\nChanges to {path}{note}:")
            for name, value in updates.items():
                if value is None:
                    self.p.say(f"  - {name}")
                else:
                    shown = st.mask(value) if st.is_secret_name(name) else value
                    self.p.say(f"  + {name}={shown}")
        return self.p.yes("Write them?", True)


@contextmanager
def _github_host_from(env: Mapping[str, str]) -> Iterator[None]:
    """Point this process's GitHub calls at the host the settings name.

    The GitHub helpers read the host from os.environ, but a host chosen in a
    settings file only reaches the daemon's environment. Without this the access
    check would ask api.github.com about an Enterprise repo and report the App
    as not installed.
    """
    keys = (ghhost.HOST_ENV, "GH_HOST", ghhost.API_BASE_ENV)
    saved = {k: os.environ.get(k) for k in keys}
    try:
        for k in keys:
            if env.get(k):
                os.environ[k] = env[k]
            else:
                os.environ.pop(k, None)
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def verify_github(env: Dict[str, str], repo: str) -> str:
    """One authenticated call proving the credentials can see ``repo``."""
    from sciencehands.github import gh_get

    client_id = env.get("SCIENCEHANDS_GH_APP_CLIENT_ID")
    if client_id:
        from sciencehands.app.gh_app_auth import (
            mint_installation_token, mint_jwt, resolve_installation_id, verify_app,
        )

        pem = Path(env["SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH"]).read_text()
        jwt = mint_jwt(client_id, pem)
        # First, so a Client ID and key that do not belong together say so,
        # rather than surfacing as "not installed" or a bare 401.
        verify_app(jwt, client_id)
        pinned = env.get("SCIENCEHANDS_GH_APP_INSTALLATION_ID")
        installation = int(pinned) if pinned else resolve_installation_id(jwt, repo)
        token, _ = mint_installation_token(jwt, installation)
        gh_get(f"/repos/{repo}", token)
        return f"App installation {installation} can access {repo}"
    from sciencehands.settings import NO_GITHUB_APP_HELP

    raise RuntimeError("no GitHub App configured. " + NO_GITHUB_APP_HELP)


def run_init(
    target: Path,
    *,
    repo: Optional[str] = None,
    env_file: Optional[Path] = None,
    prompter: Optional[Prompter] = None,
    preflight: Optional[Callable[..., list]] = None,
    verify: Verifier = verify_github,
    discover_proxy: ProxyDiscovery = _linux_proxy_url,
    health: Optional["HealthCheck"] = None,
) -> int:
    p = prompter or Prompter()
    wizard = Wizard(target, st.resolve(env_file=env_file), p, discover_proxy)
    p.say(
        f"Writing host settings to: {target}\n\n"
        f"Enter keeps what is in [brackets]; '{CLEAR}' removes a value from this file. "
        "Secrets are not echoed.\n\n"
        "!!! Values already exported in your shell still win over this file. !!!"
    )
    wizard.github()
    wizard.llm()
    wizard.agent_server()
    wizard.superfacility()
    wizard.optional_tokens()
    wizard.agent_file()
    written = bool(wizard.updates) or bool(wizard.secrets_updates)
    if wizard.summary():
        if wizard.updates:
            st.update_env_file(target, wizard.updates)
            p.say(f"Wrote {target} (mode 600).")
        if wizard.secrets_updates:
            st.update_env_file(wizard.secrets_file, wizard.secrets_updates)
            p.say(f"Wrote {wizard.secrets_file} (mode 600) — what agents read.")
    elif written:
        p.say("Not written.")
        return 1

    # A target outside the normal search path is what --env-file is for.
    searched = {st.user_env_file().resolve()}
    extra = None if target.resolve() in searched else target
    res = st.resolve(env_file=extra or env_file)
    if health is not None:
        from sciencehands.init_team import prepare
    else:
        prepare = None
    if not check_setup(
        res, repo, p, preflight=preflight, verify=verify, health=health,
        ask_repo=repo is None, prepare=prepare,
    ):
        return 1
    hint = f" --env-file {target}" if extra else ""
    p.say(f"\nReady: sciencehands start{hint} --repo OWNER/REPO")
    return 0


HealthCheck = Callable[..., int]


def check_setup(
    res: st.Resolution,
    repo: Optional[str],
    p: Prompter,
    *,
    preflight: Optional[Callable[..., list]] = None,
    verify: Verifier = verify_github,
    health: Optional[HealthCheck] = None,
    ask_repo: bool = False,
    prepare: Optional[Callable[[Dict[str, str], Prompter], bool]] = None,
) -> bool:
    """Settings checks, GitHub access, then the health checks. True when all pass.

    The order is cheapest and most basic first, and a failure stops the rest:
    later checks would only fail again for the same reason.
    """
    errors, warnings = st.check(res)
    if preflight is not None:
        secrets_file = next(
            path for label, path in res.files if label == "secrets.env"
        )
        errors += preflight(secrets_file=secrets_file)
    p.say("\n=== Checks ===")
    for w in warnings:
        p.say(f"  [!] warning: {w}")
    for e in errors:
        p.say(f"  [x] error:   {e}")
    if not errors and not warnings:
        p.say("  settings ok")

    if ask_repo:
        repo = p.ask(
            "\n---\nRepo to test GitHub access against (OWNER/REPO, Enter to skip): "
        ).strip()
    if errors:
        return False
    env = st.launch_env(res)
    with _github_host_from(env):
        if repo:
            try:
                p.say(f"  [+] ok: {verify(env, repo)}")
            except Exception as e:  # GhAppAuthError, RuntimeError from gh_get, a bad pem
                p.say(f"  [x] error:   GitHub access check failed: {e}")
                return False
        prepared = prepare(env, p) if prepare is not None else True
        failures = health(env, repo or None, say=p.say) if health is not None else 0
        if not prepared or failures:
            return False
    return True
