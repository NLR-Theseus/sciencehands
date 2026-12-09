"""Setup health check: prove a first run will work, not just that settings exist.

Shared by ``sciencehands init`` (after it writes the settings) and
``sciencehands doctor`` (any time, for an existing setup). Each check reports
ok / error / warning / skipped with what to fix:

- GitHub permissions: the App's registered and accepted permissions (the same
  comparison as ``sciencehands github-app check``).
- The Team Renderer App id is set for team-management runs.
- The ODR and contrib submodules and their nested submodules are initialized.
- The agent-server image is present, pulling it if not.
- From inside that image (``health_probe``): one test completion against the
  configured LLM, and the ``odr`` MCP server and (when a team installed it) the
  ``hpc`` one starting and listing their tools. Run in the image because that is where agents run: the LLM URL is
  the proxy's address as seen from a container, and the MCP servers use the
  image's Python, the mounted ``secrets.env``, and copied HPC credentials.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

import requests
import yaml

from sciencehands import github_host as ghhost
from sciencehands import health_probe, paths

OK, ERROR, WARNING, SKIPPED = "ok", "error", "warning", "skipped"
_TAGS = {OK: "[+] ok:     ", ERROR: "[x] error:  ", WARNING: "[!] warning:", SKIPPED: "[-] skipped:"}

PROBE_PYTHON = "/agent-server/.venv/bin/python"
#: Where the host's HPC MCP server directory is mounted for the probe.
CONTAINER_HPC_DIR = "/opt/sciencehands-health/hpc"
#: Variables the probe needs, passed by name so their values stay out of argv.
PROBE_ENV = ("LLM_MODEL", "LLM_CONDENSER_MODEL", "LLM_API_KEY", "LLM_BASE_URL")
PROBE_TIMEOUT_S = 540
PULL_TIMEOUT_S = 1800

ODR_ARGV = [
    "bash", "-lc",
    f"cd /workspace && exec {PROBE_PYTHON} -u -m thes_mcp.third_party.odr.mcp_server",
]


@dataclass
class Result:
    name: str
    status: str
    detail: str

    def line(self) -> str:
        text = f"  {_TAGS[self.status]} {self.name}: {self.detail}"
        if self.status != ERROR:
            return text
        if sys.stdout.isatty() and not os.getenv("NO_COLOR"):
            text = f"\x1b[31m{text}\x1b[0m"
        return f"\n{text}\n"


Run = Callable[..., subprocess.CompletedProcess]

SUBMODULES = (
    ("odr", "thes_mcp/third_party/odr"),
    ("sciencehands-awesome-contrib", "third_party/sciencehands-awesome-contrib"),
)
SUBMODULE_TIMEOUT_S = 30


@dataclass
class SubmoduleStatus:
    result: Result
    missing: bool = False
    changed: bool = False


def submodule_status(root: Optional[Path], name: str, path: str, *, run: Run) -> SubmoduleStatus:
    label = f"Git submodule {name}"
    if root is None or not (root / ".git").exists():
        return SubmoduleStatus(Result(label, SKIPPED, "not running from a Git checkout"))
    try:
        status = run(
            ["git", "-C", str(root), "submodule", "status", "--recursive", "--", path],
            capture_output=True, text=True, timeout=SUBMODULE_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return SubmoduleStatus(Result(label, ERROR, f"could not check submodule: {e}"))
    if status.returncode != 0:
        detail = (status.stderr or "").strip() or f"git exited with code {status.returncode}"
        return SubmoduleStatus(Result(label, ERROR, f"could not check submodule: {detail}"))

    entries = []
    for line in (status.stdout or "").splitlines():
        fields = line[1:].split(maxsplit=2)
        if not line or line[0] not in " -+U" or len(fields) < 2:
            entries = []
            break
        entries.append((line[0], fields[1]))
    if not entries or entries[0][1] != path:
        return SubmoduleStatus(Result(label, ERROR, f"unexpected Git submodule status for {path}"))
    if any(state == "U" for state, _ in entries):
        return SubmoduleStatus(Result(label, ERROR, "submodule has unresolved merge conflicts"))
    missing = [item for state, item in entries if state == "-"]
    changed = [item for state, item in entries if state == "+"]
    if missing:
        detail = f"not initialized recursively ({', '.join(missing)})"
        if changed:
            detail += f"; different commits checked out ({', '.join(changed)})"
        else:
            detail += f"; run git submodule update --init --recursive -- {path}"
        return SubmoduleStatus(Result(label, WARNING, detail), missing=True, changed=bool(changed))
    if changed:
        return SubmoduleStatus(Result(
            label, WARNING, f"initialized, but checked out at a different commit ({', '.join(changed)})",
        ), changed=True)
    return SubmoduleStatus(Result(label, OK, "initialized recursively"))


def submodule_checks(root: Optional[Path], *, run: Run = subprocess.run) -> List[Result]:
    """Check recursive submodule initialization in a source checkout."""
    return [submodule_status(root, name, path, run=run).result for name, path in SUBMODULES]


# -- GitHub ---------------------------------------------------------------------


def github_permissions(
    env: Dict[str, str], repo: str, *, get: Callable = requests.get
) -> Result:
    """Whether the App and its installation hold what agents need on ``repo``."""
    name = "GitHub permissions"
    client_id = env.get("SCIENCEHANDS_GH_APP_CLIENT_ID")
    if client_id:
        from sciencehands.app import gh_app_auth, github_app_check

        said: List[str] = []
        try:
            status = github_app_check.run_check(
                repo=repo,
                client_id=client_id,
                private_key_pem=Path(env["SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH"]).read_text(),
                host=env.get(ghhost.HOST_ENV) or None,
                get=get,
                say=said.append,
            )
        except (gh_app_auth.GhAppAuthError, OSError, KeyError) as e:
            return Result(name, ERROR, str(e))
        if status:
            return Result(name, ERROR, "the App lacks permissions agents need:\n" + "\n".join(said))
        extra = [line for line in said if line.lstrip().startswith(("REMOVE", "LOWER TO"))]
        if extra:
            return Result(
                name, WARNING,
                f"the App has what agents need on {repo}, plus permissions it does not "
                "need (`sciencehands github-app check` shows where to remove them):\n"
                + "\n".join(extra),
            )
        return Result(name, OK, f"the App and its installation on {repo} have what agents need")

    from sciencehands.settings import NO_GITHUB_APP_HELP

    return Result(name, ERROR, "no GitHub App configured. " + NO_GITHUB_APP_HELP)


def team_renderer_app_id(env: Dict[str, str]) -> Result:
    """Whether the Team Renderer App id needed by team management is configured."""
    name = "Team Renderer App id"
    app_id = (env.get("SCIENCEHANDS_TEAM_RENDER_APP_ID") or "").strip()
    if not app_id:
        return Result(
            name, ERROR,
            "SCIENCEHANDS_TEAM_RENDER_APP_ID is not set. Set it in the host settings "
            "file or turn enable_team_management off.",
        )
    return Result(name, OK, f"SCIENCEHANDS_TEAM_RENDER_APP_ID is set ({app_id})")


# -- Image and in-container checks ---------------------------------------------


def image(image_ref: str, *, run: Run = subprocess.run, say: Callable[[str], None] = print) -> Result:
    """The agent-server image is present locally, pulling it if not."""
    name = "Agent-server image"
    inspect = run(["docker", "image", "inspect", image_ref], capture_output=True, text=True)
    if inspect.returncode == 0:
        return Result(name, OK, f"{image_ref} is present")
    say(f"  pulling {image_ref} (the first run needs it anyway) ...")
    try:
        pull = run(
            ["docker", "pull", image_ref], stderr=subprocess.PIPE, text=True,
            timeout=PULL_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return Result(name, ERROR, f"pulling {image_ref} took over {PULL_TIMEOUT_S}s")
    if pull.returncode != 0:
        why = (pull.stderr or "").strip().splitlines()[-1:] or ["docker pull failed"]
        return Result(
            name, ERROR,
            f"cannot pull {image_ref}: {why[0]}. Check SCIENCEHANDS_AGENT_SERVER_IMAGE, "
            "and log in to the registry if it is private (e.g. `docker login ghcr.io`).",
        )
    return Result(name, OK, f"pulled {image_ref}")


def hpc_server_dir(package_root: Path = paths.PACKAGE_ROOT) -> Optional[Path]:
    """Where a team install put the HPC MCP server on this host, if anywhere."""
    for candidate in (
        package_root.parent / "thes_mcp" / "third_party" / "hpc",
        package_root / "thes_mcp" / "third_party" / "hpc",
        package_root.parent / "thes_mcp" / "hpc",
    ):
        if (candidate / "mcp_server.py").is_file():
            return candidate
    return None


def hpc_configured(env: Dict[str, str]) -> bool:
    return bool(env.get("SFAPI_KEY_PATH") or env.get("SFAPI_CLIENT_ID")) or (
        (env.get("HPC_BACKEND") or "sfapi").lower() != "sfapi"
    )


def hpc_host_check(env: Dict[str, str], hpc_dir: Optional[Path]) -> Result:
    if hpc_dir is not None:
        return Result("HPC server on host", OK, f"found {hpc_dir / 'mcp_server.py'}")
    status = ERROR if hpc_configured(env) else SKIPPED
    return Result("HPC server on host", status, "not installed; install an HPC-capable team")


def hpc_team_check(env: Dict[str, str], root: Optional[Path]) -> Result:
    label = "HPC configured team"
    required = hpc_configured(env)
    unavailable = ERROR if required else SKIPPED
    team = env.get("SCIENCEHANDS_TEAM") or "SH_DEFAULT_TEAM_1"
    if root is None:
        return Result(label, SKIPPED, "team manifests unavailable outside a checkout")
    teams = root / "third_party" / "sciencehands-awesome-contrib" / "agent_teams"
    if not teams.is_dir():
        return Result(label, unavailable, "team manifests unavailable; initialize the contrib submodule")
    matches = []
    try:
        for manifest_path in sorted(teams.glob("*/team_config.yaml")):
            manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(manifest, dict) or not isinstance(manifest.get("variations"), dict):
                return Result(label, ERROR, f"invalid team manifest: {manifest_path}")
            if team in manifest["variations"]:
                matches.append(manifest)
    except (OSError, yaml.YAMLError) as e:
        return Result(label, ERROR, f"cannot read team manifests: {e}")
    if len(matches) != 1:
        return Result(label, unavailable, f"team variation {team} is missing or ambiguous in contrib manifests")
    manifest = matches[0]
    servers = manifest.get("mcp_servers", [])
    if not isinstance(servers, list) or not all(isinstance(s, dict) for s in servers):
        return Result(label, ERROR, f"invalid mcp_servers in team {team}")
    targets = [s.get("target") for s in servers if s.get("target") in ("third_party/hpc", "hpc")]
    provides = bool(targets)
    if not provides:
        return Result(label, unavailable, f"team {team} does not provide an HPC server")
    active_path = root / "sciencehands" / "_active_team.json"
    try:
        active = json.loads(active_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Result(label, unavailable, f"team {team} provides HPC but is not installed")
    except (OSError, ValueError) as e:
        return Result(label, ERROR, f"cannot read installed team metadata: {e}")
    if not isinstance(active, dict) or active.get("variation_id") != team \
            or active.get("team") != manifest.get("team"):
        return Result(label, unavailable, f"team {team} provides HPC but does not match the installed overlay")
    try:
        ownership = json.loads(
            (root / "sciencehands" / ".sciencehands-awesome-contrib.json").read_text(encoding="utf-8")
        )
    except FileNotFoundError:
        return Result(label, unavailable, f"team {team} has no installed overlay ownership metadata")
    except (OSError, ValueError) as e:
        return Result(label, ERROR, f"cannot read team ownership metadata: {e}")
    if not isinstance(ownership, dict) or ownership.get("variation_id") != team \
            or ownership.get("team") != manifest.get("team") \
            or not isinstance(ownership.get("installed_paths"), list) \
            or not any(f"thes_mcp/{target}" in ownership["installed_paths"] for target in targets):
        return Result(label, unavailable, f"team {team} does not own an installed HPC server")
    return Result(label, OK, f"team {team} provides HPC and matches the installed overlay")


def hpc_argv() -> List[str]:
    return [
        "bash", "-lc",
        "set -a && source /run/secrets/secrets.env && set +a && cd /workspace && "
        f"exec {PROBE_PYTHON} -u {CONTAINER_HPC_DIR}/mcp_server.py",
    ]


def installed_team_models(package: Path) -> List[str]:
    """Read model overrides from the installed configs, not the proxy catalog."""
    manifest = package / "_active_team.json"
    active = json.loads(manifest.read_text()) if manifest.exists() else {}
    if not isinstance(active, dict):
        raise ValueError(f"{manifest}: expected an object")
    configs = package / "agents" / "config"
    models = []

    def collect(section: dict, path: Path) -> None:
        if not isinstance(section, dict):
            raise ValueError(f"{path}: expected a model configuration mapping")
        for key in ("model", "condenser_model"):
            if key in section:
                model = section[key]
                if not isinstance(model, str) or not model.strip() or model != model.strip():
                    raise ValueError(f"{path}: invalid {key}")
                models.append(model)

    for role in ("coadvisor", "cosolver", "swe-agent"):
        filename = active["role_config"] if role == active.get("role") else "default.yaml"
        path = configs / role / filename
        cfg = yaml.safe_load(path.read_text())
        if not isinstance(cfg, dict):
            raise ValueError(f"{path}: expected a role configuration mapping")
        for profile in ("default", "default_no_docker"):
            collect(cfg.get(profile, {}), path)
        for child in cfg.get(f"{role}_subagents", []):
            collect(child, path)
        if role == active.get("role"):
            for identity in active["installed_identities"]:
                identity_path = configs / role / f"{identity}.yaml"
                collect(yaml.safe_load(identity_path.read_text()), identity_path)
    return models


def _probe_with_credentials(
    image_ref: str,
    mounts: Sequence[str],
    probe_env: Dict[str, str],
    copies: Sequence[tuple[Path, str]],
    *,
    run: Run,
    timeout: int = PROBE_TIMEOUT_S,
) -> tuple[subprocess.CompletedProcess, Optional[str]]:
    """Run the probe in a container holding copies of the HPC credentials.

    Returns the probe's process and, if the credentials could not be copied in,
    why. A failed copy only affects the HPC checks, so the probe still runs, as
    the agent runner still starts an agent. Docker setup failures, including
    timeouts, raise RuntimeError: they are about the container, not about any
    one check. Only the probe's own timeout escapes as TimeoutExpired.
    """
    from sciencehands.app import container_access

    argv = ["docker", "create", "--entrypoint", "/bin/sh"]
    for mount in mounts:
        argv += ["-v", mount]
    argv += [image_ref, "-c", "while :; do sleep 3600; done"]
    try:
        created = run(argv, check=True, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"docker create did not finish in {e.timeout}s") from e
    container_id = created.stdout.strip()
    if not container_id:
        raise RuntimeError("Docker did not return a health container ID")
    try:
        try:
            run(["docker", "start", container_id], check=True,
                capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired as e:
            raise RuntimeError(f"docker start did not finish in {e.timeout}s") from e
        copy_error = None
        try:
            container_access.copy_into_container(container_id, copies, run=run)
        except (OSError, RuntimeError, subprocess.SubprocessError) as e:
            copy_error = str(e)
        argv = ["docker", "exec", "-i"]
        for key in probe_env:
            argv += ["-e", key]
        argv += [container_id, PROBE_PYTHON, "-"]
        done = run(
            argv, input=Path(health_probe.__file__).read_text(),
            capture_output=True, text=True, timeout=timeout,
            env={**os.environ, **probe_env},
        )
        return done, copy_error
    finally:
        # Best effort: a failed cleanup must not replace the probe's outcome.
        try:
            run(["docker", "rm", "-f", container_id],
                capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.SubprocessError):
            pass


def in_container(
    env: Dict[str, str],
    image_ref: str,
    *,
    volumes: Sequence[str],
    hpc_dir: Optional[Path],
    copies: Sequence[tuple[Path, str]] = (),
    run: Run = subprocess.run,
) -> List[Result]:
    """LLM and MCP-server checks, run inside the agent-server image."""
    results: List[Result] = []
    servers = [{"name": f"odr in agent-server image [{image_ref}]", "argv": ODR_ARGV}]
    mounts = list(volumes)
    if hpc_dir is None:
        results.append(Result("MCP server hpc", SKIPPED, "host server is not installed"))
        results.append(Result("HPC credentials", SKIPPED, "host server is not installed"))
    else:
        servers.append({"name": "hpc", "argv": hpc_argv(), "hpc_smoke": hpc_configured(env)})
        if not hpc_configured(env):
            results.append(Result("HPC credentials", SKIPPED, "HPC is not configured"))
        mounts.append(f"{hpc_dir.resolve()}:{CONTAINER_HPC_DIR}:ro")

    probe_env = {k: env[k] for k in PROBE_ENV if env.get(k)}
    probe_env.setdefault("LLM_CONDENSER_MODEL", env.get("LLM_MODEL", ""))
    models = [probe_env.get("LLM_MODEL", "")]
    if probe_env.get("LLM_CONDENSER_MODEL"):
        models.append(probe_env["LLM_CONDENSER_MODEL"])
    try:
        models.extend(installed_team_models(paths.PACKAGE_ROOT))
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as e:
        results.append(Result("Installed team models", ERROR, str(e)))
    models = list(dict.fromkeys(m.removeprefix(health_probe.LITELLM_PREFIX) for m in models))
    timeout = PROBE_TIMEOUT_S + (len(models) - 1) * health_probe.LLM_TIMEOUT_S
    probe_env[health_probe.SPEC_ENV] = json.dumps({"llm": True, "models": models, "mcp": servers})
    argv = ["docker", "run", "--rm", "-i", "--entrypoint", PROBE_PYTHON]
    for key in probe_env:
        argv += ["-e", key]
    for mount in mounts:
        argv += ["-v", mount]
    argv += [image_ref, "-"]

    copy_error: Optional[str] = None
    try:
        if copies:
            done, copy_error = _probe_with_credentials(
                image_ref, mounts, probe_env, copies, run=run, timeout=timeout
            )
        else:
            done = run(
                argv,
                input=Path(health_probe.__file__).read_text(),
                capture_output=True,
                text=True,
                timeout=timeout,
                env={**os.environ, **probe_env},
            )
    except subprocess.TimeoutExpired as e:
        names = ["LLM"] + [f"MCP server {s['name']}" for s in servers]
        if hpc_dir is not None and hpc_configured(env):
            names.append("HPC credentials")
        return results + [
            Result(n, ERROR, f"the check did not finish in {e.timeout}s") for n in names
        ]
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        detail = getattr(e, "stderr", None) or str(e)
        results.append(Result("Agent-server container", ERROR, f"health probe failed: {detail}"))
        if hpc_dir is not None:
            results.append(Result("MCP server hpc", SKIPPED, "agent-server probe failed"))
            if hpc_configured(env):
                results.append(Result("HPC credentials", SKIPPED, "agent-server probe failed"))
        return results
    if copy_error is not None:
        # The probe's own HPC credentials result would only say the key is
        # missing; report why instead.
        results.append(Result(
            "HPC credentials", ERROR,
            f"could not copy them into the container: {copy_error}",
        ))
    for line in (done.stdout or "").splitlines():
        if line.startswith(health_probe.MARKER):
            reported = json.loads(line[len(health_probe.MARKER):])
            if copy_error is not None:
                reported = [r for r in reported if r["name"] != "HPC credentials"]
            return [Result(r["name"], r["status"], r["detail"]) for r in reported] + results
    tail = (done.stderr or done.stdout or "").strip()[-800:]
    results.append(Result(
        "Agent-server container", ERROR,
        f"the check could not run in {image_ref} (exit {done.returncode}): {tail}",
    ))
    if hpc_dir is not None:
        results.append(Result("MCP server hpc", SKIPPED, "agent-server probe failed"))
        if hpc_configured(env) and copy_error is None:
            results.append(Result("HPC credentials", SKIPPED, "agent-server probe failed"))
    return results


# -- All together ----------------------------------------------------------------


def run_checks(
    env: Dict[str, str],
    repo: Optional[str],
    *,
    say: Callable[[str], None] = print,
    run: Run = subprocess.run,
    get: Callable = requests.get,
    volumes: Optional[Callable[[Path], List[str]]] = None,
    copies: Optional[Callable[[], List[tuple[Path, str]]]] = None,
    hpc_dir: Optional[Callable[[], Optional[Path]]] = None,
) -> int:
    """Run every check, print each result, and return how many failed."""
    say("\n=== Health ===")
    results: List[Result] = []

    def report(result: Result) -> None:
        results.append(result)
        say(result.line())

    if repo:
        try:
            report(github_permissions(env, repo, get=get))
        except requests.RequestException as e:
            report(Result("GitHub permissions", ERROR, f"request failed: {e}"))
    else:
        report(Result("GitHub permissions", SKIPPED, "no repo given (use --repo OWNER/REPO)"))
    report(team_renderer_app_id(env))

    for result in submodule_checks(paths.repo_root(), run=run):
        report(result)

    host_hpc = (hpc_dir or hpc_server_dir)()
    report(hpc_host_check(env, host_hpc))
    report(hpc_team_check(env, paths.repo_root()))

    image_ref = env.get("SCIENCEHANDS_AGENT_SERVER_IMAGE", "")
    found = image(image_ref, run=run, say=say)
    report(found)
    if found.status != OK:
        report(Result("LLM and MCP servers", SKIPPED, "they run inside the image"))
        report(Result("MCP server hpc", SKIPPED, "agent-server image is unavailable"))
        report(Result("HPC credentials", SKIPPED, "agent-server image is unavailable"))
    else:
        if volumes is None:
            from sciencehands.app.base_runner import _agent_credential_volumes as volumes
        with tempfile.TemporaryDirectory(prefix="sciencehands-health-") as tmp:
            try:
                mounts = volumes(Path(tmp))
                credential_copies = []
                if host_hpc is not None:
                    if copies is None:
                        from sciencehands.app.base_runner import _agent_credential_copies as copies
                    credential_copies = copies()
            except (OSError, ValueError) as e:
                report(Result("Agent credentials", ERROR, str(e)))
                report(Result("MCP server hpc", SKIPPED, "agent credentials could not be mounted"))
                report(Result("HPC credentials", SKIPPED, "agent credentials could not be mounted"))
            else:
                for result in in_container(
                    env, image_ref, volumes=mounts,
                    hpc_dir=host_hpc, copies=credential_copies, run=run,
                ):
                    report(result)
    return sum(r.status == ERROR for r in results)
