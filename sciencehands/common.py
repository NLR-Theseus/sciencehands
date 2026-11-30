from __future__ import annotations

import os, re, subprocess
from typing import (
    Any,
    Dict,
    List,
    Optional,
    Union,
    Mapping,
)
import os
import re
import json
import sys
import yaml
import hashlib
import subprocess
from datetime import datetime
from pathlib import Path
import platform as py_platform
import difflib

# ------ Constants --------
SECRETS_PATH = Path("/run/secrets/secrets.env")

EXPORT_SECRETS_PATH = Path.home() / ".cache" / "openhands" / "secrets.export"
# Extra candidates in case the MCP processHelp doesn't have /run/secrets mounted
SECRET_CANDIDATES = [
    lambda: (
        Path(os.environ["SECRETS_FILE"]) if os.environ.get("SECRETS_FILE") else None
    ),
    lambda: SECRETS_PATH,
    lambda: Path.cwd() / "secrets.env",
    lambda: Path.home() # last in precedence should be cache
    / ".cache"
    / "openhands"
    / "secrets.export",  # written by env_setup_handler    
]

_ASSIGN_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)\s*$")
#: github.com only; kept for importers. New code derives the base from the
#: configured host via ``sciencehands.github_host.api_base()``.
DEFAULT_API_BASE = "https://api.github.com"
BASHRC = Path.home() / ".bashrc"


# ------ OpenHands Helpers --------
# OpenHands user and group IDs for file ownership (otherwise tool will create files owned by root)
OPENHANDS_UID = 1000
OPENHANDS_GID = 1000

# Allow both sync and async handlers
OH_EVT = "__OH_EVENT__"
AUTOENV_PATH = Path.home() / ".config" / "openhands" / "autoenv.sh"


# ------ Auth helpers--------
def load_secrets_textual(dotenv: Path) -> Dict[str, str]:
    env = {}
    if not dotenv.exists():
        return env
    for raw in dotenv.read_text().splitlines():
        s = raw.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        m = _ASSIGN_RE.match(s)
        if not m:
            continue
        k, v = m.group(1), _parse_val(m.group(2))
        env[k] = v
    return env


def load_secrets_via_bash(
    dotenv: Path, extra_exports: Dict[str, str] | None = None
) -> Dict[str, str]:
    if not dotenv.exists():
        return {}
    prefix = ""
    if extra_exports:
        prefix = " ".join(f'export {k}="{v}"' for k, v in extra_exports.items())
    cmd = f"""bash -lc '{prefix}; set -a; . "{dotenv}"; set +a; env' """
    proc = subprocess.run(cmd, shell=True, text=True, capture_output=True)
    if proc.returncode != 0:
        return {}
    env: Dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            env[k] = v
    return env


def merge_env(d: Dict[str, str]) -> None:
    for k, v in d.items():
        os.environ[k] = v


# ------ Useful functions --------
def detect_platform() -> str:
    machine = py_platform.machine().lower()
    if "arm" in machine or "aarch64" in machine:
        return "linux/arm64"
    return "linux/amd64"


def coerce_json(
    obj_or_str: Optional[Union[Mapping[str, Any], str]], field_name: str
) -> Dict[str, Any]:
    """
    Accepts a dict-like or a JSON string; raises if None or not an object.
    Returns a plain dict.
    """
    if obj_or_str is None:
        raise ValueError(f"{field_name} is required but was not provided")

    if isinstance(obj_or_str, Mapping):
        # Ensure we always return a plain dict
        return dict(obj_or_str)

    if isinstance(obj_or_str, str):
        try:
            val = json.loads(obj_or_str)
        except Exception as e:
            raise ValueError(f"{field_name} is not valid JSON: {e}")
        if not isinstance(val, dict):
            raise ValueError(
                f"{field_name} must be a JSON object (got {type(val).__name__})"
            )
        return val

    raise TypeError(
        f"{field_name} must be a dict or JSON string (got {type(obj_or_str).__name__})"
    )


def _parse_val(v: str) -> str:
    v = v.rstrip("\r\n")
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        v = v[1:-1]
    return v


#: Set by the `sciencehands` CLI. These events are a machine protocol for the
#: agent/MCP transport; on an operator's terminal they are just noise wrapped
#: around the command's own output.
SUPPRESS_EVENTS_ENV = "SCIENCEHANDS_SUPPRESS_EVENTS"


def emit(evt_type: str, **payload):
    if os.getenv(SUPPRESS_EVENTS_ENV):
        return
    # TODO get this to work so it appears in OH logs
    msg = f"{OH_EVT}" + json.dumps(
        {"type": evt_type, "ts": datetime.now().isoformat(), **payload}
    )
    print(
        msg, file=sys.stderr, flush=True
    )  # print JSON-RPC to stderr, not stdout for stdio MCP


def now_slug() -> str:
    return datetime.now().strftime("%Y%m%d")


def sha8(s: str) -> str:
    return hashlib.md5(s.encode()).hexdigest()[:8]


def ensure_dirs(*paths: Path):
    for p in paths:
        p.mkdir(parents=True, exist_ok=True)


def ensure_dirs_owned_by_openhands(*paths: Path):
    for p in paths:
        p.mkdir(parents=True, exist_ok=True)
        try:
            for sub in [p] + list(p.rglob("*")):
                os.chown(sub, OPENHANDS_UID, OPENHANDS_GID)
        except PermissionError:
            # not running as root, or already owned — skip
            pass


def write_text(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def load_yaml(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return yaml.safe_load(path.read_text()) or {}
    except Exception:
        return {}


def dump_yaml(path: Path, data: Dict[str, Any]):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False))


def run(
    cmd: List[str],
    cwd: Optional[str] = None,
    timeout: int = 120,
    env: Optional[dict] = None,
    quiet: bool = False,
) -> subprocess.CompletedProcess:
    """Run ``cmd``. ``env`` replaces the child's environment (None = inherit).

    ``quiet`` skips the ``__OH_EVENT__`` log line: it is for an agent's transport,
    and in the daemon it lands in the operator's app log instead.
    """
    if not quiet:
        emit("log", msg=f"$ {' '.join(cmd)}", cwd=cwd or os.getcwd())
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd, env=env
    )


def source_bashrc(
    cwd: Optional[str] = None,
    timeout: int = 30,
) -> subprocess.CompletedProcess:
    """Run `source ~/.bashrc` in a bash subprocess.

    Note: this updates shell state only inside the subprocess.
    """
    return run(["bash", "-lc", "source ~/.bashrc"], cwd=cwd, timeout=timeout)


def read_text(p: Path) -> str:
    return p.read_text(encoding="utf-8") if p.exists() else ""


def normalize_slug(s: str) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"[^a-z0-9\-_ ]", "", s)
    s = s.replace("_", "-")
    s = re.sub(r"\s+", "-", s)
    s = re.sub(r"-{2,}", "-", s).strip("-")
    return s[:24]


def valid_slug(s: str) -> bool:
    # 3–24 chars, lowercase letters/numbers/hyphens, no leading/trailing hyphen
    return bool(re.fullmatch(r"(?!-)[a-z0-9-]{3,24}(?<!-)", s or ""))


def infer_slug(root: Path, explicit_slug: Optional[str]) -> Optional[str]:
    if explicit_slug:
        return explicit_slug
    # if exactly one subfolder under findings/, assume that's the slug
    fdir = root / "findings"
    if fdir.exists():
        candidates = [p.name for p in fdir.iterdir() if p.is_dir()]
        if len(candidates) == 1:
            return candidates[0]
    return None


def dedupe_slug(root: Path, slug: str, query: str) -> str:
    """
    If this slug already exists in any key folders, make a compact, deterministic variant.
    Preference order: slug-<sha4(query)> then slug-1, -2, ...
    """

    def _exists(s: str) -> bool:
        return any(
            (root / d / s).exists() for d in ("related_work", "research", "findings")
        )

    if not _exists(slug):
        return slug

    suffix = sha8(query)[:4]
    candidate = f"{slug}-{suffix}"
    if not _exists(candidate):
        return candidate

    # Last resort: incremental
    for i in range(1, 100):
        candidate = f"{slug}-{i}"
        if not _exists(candidate):
            return candidate
    return f"{slug}-{sha8(query)[:6]}"


def hypotheses_paths(root: Path, slug: str) -> tuple[Path, Path]:
    base = root / "findings" / slug
    return base / "hypotheses.yaml", base / "score_updates.yaml"


def ensure_hypotheses(root: Path, slug: str) -> Dict[str, Any]:
    hypotheses_path, _ = hypotheses_paths(root, slug)
    data = load_yaml(hypotheses_path)
    if "problem_id" not in data:
        data = {
            "problem_id": slug,
            "updated_at": datetime.now().date().isoformat(),
            "hypotheses": [],
        }
        dump_yaml(hypotheses_path, data)
    return data


def gen_hid(existing: List[Dict[str, Any]]) -> str:
    i, ids = 1, {h.get("id") for h in existing}
    while True:
        hid = f"H{i}"
        if hid not in ids:
            return hid
        i += 1


def similar(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio()


def pdftotext(pdf_path: Path, txt_path: Path):
    try:
        out = run(["pdftotext", str(pdf_path), str(txt_path)], timeout=60)
        if out.returncode != 0:
            pass
    except Exception:
        pass


# --- NEW: robust parser for KEY=VALUE and 'export KEY=VALUE', with quoted values ---
_ASSIGN_RE = re.compile(
    r"""^\s*(?:export\s+)?(?P<key>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?P<val>.*)\s*$"""
)


def _parse_value(v: str) -> str:
    # strip CRLF and surrounding quotes if present
    v = v.rstrip("\r\n")
    if len(v) >= 2 and ((v[0] == v[-1]) and v[0] in ("'", '"')):
        v = v[1:-1]
    return v


def load_dotenv_into_environ(dotenv: Path) -> None:
    """
    Loads env vars from dotenv-style file into os.environ.
    Handles lines like:
      KEY=VALUE
      export KEY=VALUE
      KEY="quoted value"
    Ignores comments/blank lines.
    """
    if not dotenv.exists():
        return
    for raw in dotenv.read_text().splitlines():
        s = raw.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        m = _ASSIGN_RE.match(s)
        if not m:
            continue
        k = m.group("key")
        v = _parse_value(m.group("val"))
        os.environ[k] = v


def append_unique_line(path: Path, line: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = path.read_text() if path.exists() else ""
    if line.strip() not in [l.strip() for l in existing.splitlines()]:
        with path.open("a") as f:
            f.write(line.rstrip() + "\n")


def write_autoenv_loader(selected_repo: str, selected_repo_name: str) -> None:
    AUTOENV_PATH.parent.mkdir(parents=True, exist_ok=True)
    content = f"""# Auto-loaded for non-interactive bash via BASH_ENV
export SELECTED_REPO="{selected_repo}"
export SELECTED_REPO_NAME="{selected_repo_name}"
# Export secrets if present
if [ -f "{SECRETS_PATH}" ]; then
  set -a
  . "{SECRETS_PATH}"
  set +a
fi
"""
    AUTOENV_PATH.write_text(content)
    os.chmod(AUTOENV_PATH, 0o644)


def write_export_prefixed_secrets(dotenv: Path) -> bool:
    if not dotenv.exists():
        return False
    EXPORT_SECRETS_PATH.parent.mkdir(parents=True, exist_ok=True)
    lines: List[str] = []
    for raw in dotenv.read_text().splitlines():
        s = raw.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        m = _ASSIGN_RE.match(s)
        if not m:
            continue
        k = m.group("key")
        v = _parse_value(m.group("val"))
        lines.append(f"export {k}={v}")
    EXPORT_SECRETS_PATH.write_text("\n".join(lines) + ("\n" if lines else ""))
    os.chmod(EXPORT_SECRETS_PATH, 0o600)
    return True


# ------ Generic Tool helpers --------
def tool_fail_return(
    step: str,
    msg: str,
    suggestion: Optional[str] = None,
    debug_info: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return {
        "success": False,
        "blocked": True,
        "needs_user_input": True,
        "debug_info": debug_info or {},
        "awaiting": {
            "failed_step": step,
            "error": msg,
            "choices": ["abort", "retry"],
            "suggestion": suggestion,
        },
    }
