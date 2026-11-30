from pathlib import Path
from typing import Any, Optional, Union
from omegaconf import OmegaConf, DictConfig, ListConfig
import os


def sciencehands_base_segment() -> str:
    """The ``.sciencehands`` base segment for this agent instance.

    Role-scoped (``.sciencehands/<ROLE>``) when the instance embodies a team
    Identity — the ``SCIENCEHANDS_IDENTITY`` env is set by the daemon for
    identity-bearing cosolvers. Flat (``.sciencehands``) for generic cosolvers
    and swe-agents (which have no Role and accrue no shared memory). Under this
    base live ``issue_<N>/`` task dirs and, when role-scoped, ``memory.md``.
    """
    identity = os.environ.get("SCIENCEHANDS_IDENTITY", "").strip()
    return f".sciencehands/{identity}" if identity else ".sciencehands"


class ScienceHandsIssueConfig:
    """Configuration manager using OmegaConf.

    The project.root is the 'workspace'.
    It is the absolute path of the repo on the local filesystem.
    The repo is the specific git repository being worked on.

    Keeping these separate is helpful for containerized environment
    setups where we mount a base directory as the project root,
    and have ScienceHands agents clone into a git repo as a subdirectory of that base directory.
    """

    _instance = None
    _config: Optional[Union[DictConfig, ListConfig]] = None
    _config_path: Optional[Path] = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialize()
        return cls._instance

    def _initialize(self, issue_number: Optional[int] = None):
        """Initialize configuration with OmegaConf."""
        # Default configuration schema
        default_config = {
            "repo": {"owner": None, "name": None, "full": None, "issue_number": None, "identity": None},
            "project": {
                "root": os.environ.get("PROJECT_ROOT", "/workspace/project"),
                "branch": None,
            },
            "paths": {
                "research": None,
            },
            "initialized_at": None,
        }

        self._config = OmegaConf.create(default_config)
        project_root = self.get("project.root")

        # Try to load existing config file
        self._config_path = self._find_config_file(issue_number)
        if self._config_path and self._config_path.exists():
            loaded_config = OmegaConf.load(self._config_path)
            self._config = OmegaConf.merge(self._config, loaded_config)
            OmegaConf.update(self._config, "project.root", project_root)

        # No environment variables here - they'll come from tool calls
        OmegaConf.resolve(self._config)

    def initialize_from_context(
        self,
        repo: Optional[str] = None,
        branch: Optional[str] = None,
        issue_number: Optional[int] = None
    ):
        """Update config with context passed from ScienceHands agent."""
        updates = {}
        # the path to the GitHub repo in the environment
        PROJECT_ROOT = os.environ.get("PROJECT_ROOT", "/workspace/project")

        if repo and "/" in repo:
            owner, name = repo.split("/", 1)
            # Record the real team Identity (from the daemon-set env), so the committed
            # config.yaml truthfully reflects whether this instance embodies an Identity
            # (matches the .sciencehands/<identity>/ path) — empty for a generic cosolver.
            updates["repo"] = {
                "owner": owner,
                "name": name,
                "full": repo,
                "identity": os.environ.get("SCIENCEHANDS_IDENTITY", "").strip() or None,
            }
            updates["project.root"] = f"{PROJECT_ROOT}"
        else:
            raise ValueError("Invalid repo format. Expected 'owner/name'.")

        if branch:
            updates["project.branch"] = branch
        if issue_number:
            updates["repo.issue_number"] = issue_number
            updates["paths.research"] = (
                f"{PROJECT_ROOT}/{sciencehands_base_segment()}/issue_{issue_number}"
            )
        if updates:
            self.update(updates)

    def _find_config_file(self, issue_number: Optional[int] = None) -> Optional[Path]:
        """Find the issue config only inside the current repository and identity."""
        if not issue_number:
            issue_number = self.get("repo.issue_number")
            if not issue_number:
                return None
        project_root = Path(
            self.get("project.root", os.environ.get("PROJECT_ROOT", "/workspace/project"))
        )
        config_path = (
            project_root
            / sciencehands_base_segment()
            / f"issue_{issue_number}"
            / "config.yaml"
        )
        return config_path if config_path.is_file() else None

    def exists(self) -> bool:
        """Check if config has been initialized with a repo."""
        return self.get("repo.full") is not None

    def get(self, key: str, default: Any = None) -> Any:
        """Get config value using dot notation.
        Example: config.get('repo.name')
        """
        # Ensure _config is not None before passing to OmegaConf.select to satisfy type checkers.
        if self._config is None:
            return default

        try:
            return OmegaConf.select(self._config, key, default=default)
        except Exception:
            return default

    def set(self, key: str, value: Any):
        """Set config value using dot notation.
        Example: config.set('repo.name', 'my-repo')
        """
        if self._config is None:
            self._config = OmegaConf.create({})
        OmegaConf.update(self._config, key, value)

    def load_for_issue(self, issue_number: str) -> None:
        """Load and merge config tracked by the checked-out issue branch."""
        self._config_path = self._find_config_file(issue_number)
        if self._config_path is not None:
            loaded_config = OmegaConf.load(self._config_path)
            if self._config is None:
                self._config = OmegaConf.create({})
            self._config = OmegaConf.merge(self._config, loaded_config)

    def update(self, updates: dict):
        """Update config with dictionary or nested updates.
        Example: config.update({'repo.name': 'my-repo', 'repo.owner': 'my-org'})
        or: config.update({'repo': {'name': 'my-repo', 'owner': 'my-org'}})
        """
        if self._config is None:
            self._config = OmegaConf.create({})

        if any("." in k for k in updates.keys()):
            # Handle dot notation updates
            for key, value in updates.items():
                OmegaConf.update(self._config, key, value)
        else:
            # Handle nested dictionary updates
            update_config = OmegaConf.create(updates)
            self._config = OmegaConf.merge(self._config, update_config)

        # self.save()

        self.save()

    def save(self, issue_number: Optional[int] = None):
        """Save configuration to YAML file."""
        if not issue_number:
            issue_number = self.get("repo.issue_number")
            if not issue_number:
                return # Cannot save without issue number
            
        if not self._config_path:
            # Create in default location
            project_root = self.get(
                "project.root", os.environ.get("PROJECT_ROOT", "/workspace/project")
            )
            self._config_path = (
                Path(project_root) / sciencehands_base_segment() / f"issue_{issue_number}" / "config.yaml"
            )
            self._config_path.parent.mkdir(parents=True, exist_ok=True)

        OmegaConf.save(self._config, self._config_path)

    def to_dict(self) -> Any:
        """Convert config to plain dictionary or list/primitive depending on config structure."""
        return OmegaConf.to_container(self._config, resolve=True)

    def to_yaml(self) -> str:
        """Convert config to YAML string."""
        return OmegaConf.to_yaml(self._config)

    # Convenience properties
    @property
    def repo_name(self) -> Optional[str]:
        return self.get("repo.name")

    @property
    def repo_owner(self) -> Optional[str]:
        return self.get("repo.owner")

    @property
    def repo_full(self) -> Optional[str]:
        """Get owner/name format."""
        full = self.get("repo.full")
        if full:
            return full
        owner = self.repo_owner
        name = self.repo_name
        if owner and name:
            return f"{owner}/{name}"
        return None

    @property
    def project_root(self) -> str:
        return self.get("project.root", "/workspace/project")

    @property
    def branch(self) -> Optional[str]:
        return self.get("project.branch")


# Global instance
config = ScienceHandsIssueConfig()
