
import os
from collections.abc import Sequence
from importlib.resources import files
from pathlib import Path
from typing import Optional

from pydantic import model_validator

from openhands.sdk import Agent, LLM, AgentContext, LLMSummarizingCondenser, Tool
from openhands.sdk.context.condenser import llm_summarizing_condenser
from openhands.sdk.context.condenser.base import (
    CondensationRequirement,
    NoCondensationAvailableException,
)
from openhands.sdk.context.condenser.llm_summarizing_condenser import Reason
from openhands.sdk.context.condenser.utils import (
    get_suffix_length_for_token_reduction,
    get_total_token_count,
)
from openhands.sdk.context.prompts import render_template
from openhands.sdk.context.skills import Skill, load_skills_from_dir
from openhands.sdk.context.view import View
from openhands.sdk.event.base import LLMConvertibleEvent
from openhands.sdk.event.condenser import Condensation
from openhands.sdk.event.llm_convertible import SystemPromptEvent
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.logger import get_logger
from openhands.sdk.subagent import register_agent
from openhands.tools.delegate import DelegateTool
from openhands.sdk.tool import list_registered_tools, register_tool
from openhands.sdk.utils import maybe_truncate
from openhands.tools.file_editor import FileEditorTool
from openhands.tools.task_tracker import TaskTrackerTool
from openhands.tools.terminal import TerminalTool

from sciencehands import settings
from sciencehands.mcp_config import (
    configure_odr_models,
    build_mcp_config_agent,
    build_mcp_config_subagent,
)
from sciencehands.openhands_patches import (
    apply_mcp_data_envelope_unwrap,
    apply_odr_usage_accounting,
    apply_llm_restore_metrics_telemetry_sync,
    apply_llm_registry_telemetry_callbacks
)

# TODO: Add logger to this file

# Per-model condenser token budgets (~92% of each model's effective context
# window). Keys correspond to model_name entries in litellm/config.yaml. The
# resolver below matches by substring so bedrock-prefixed names ("bedrock/...")
# still hit the right row.
_CONDENSER_MAX_TOKENS_BY_MODEL: dict[str, int] = {
    "claude-sonnet-4-6": 920000,  # 1M context
    "us.anthropic.claude-sonnet-4-5-20250929-v1:0": 920000,  # 1M context
    "us.anthropic.claude-haiku-4-5-20251001-v1:0": 184000,  # 200K context
    "gpt-5-mini": 368000,  # 400K context
    "gpt-5.4": 368000,  # 400K context (treat as gpt-5 family)
}
# Conservative fallback for any model not enumerated above.
_CONDENSER_MAX_TOKENS_DEFAULT = 184000


def _configured_model(
    config: dict,
    field: str,
    *,
    context: str,
) -> Optional[str]:
    """Read an optional model field, rejecting ambiguous YAML values."""
    if field not in config:
        return None
    value = config[field]
    if not isinstance(value, str) or not value or value != value.strip():
        raise RuntimeError(
            f"Invalid {field} in {context}; expected a non-empty string "
            "without surrounding whitespace"
        )
    return value


def _configured_positive_int(
    config: dict,
    field: str,
    *,
    context: str,
) -> Optional[int]:
    """Read an optional positive-int field, rejecting ambiguous YAML values."""
    if field not in config:
        return None
    value = config[field]
    # bool is an int subclass, so `field: true` would otherwise read as 1.
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise RuntimeError(
            f"Invalid {field} in {context}; expected a positive integer, "
            f"got {value!r}"
        )
    return value


def _with_model(
    llm: LLM,
    model: Optional[str],
    max_output_tokens: Optional[int] = None,
) -> LLM:
    model_changed = model is not None and model != llm.model
    tokens_changed = (
        max_output_tokens is not None and max_output_tokens != llm.max_output_tokens
    )
    if not model_changed and not tokens_changed:
        return llm
    # Limits that follow from the model: drop them so the SDK re-derives them for
    # the new one, unless the config pinned an explicit value.
    derived_fields = {"max_input_tokens", "max_output_tokens", "temperature"}
    values = {
        name: getattr(llm, name)
        for name in type(llm).model_fields
        if name != "model"
        and name not in derived_fields
    }
    if max_output_tokens is not None:
        values["max_output_tokens"] = max_output_tokens
    elif not model_changed:
        values["max_output_tokens"] = llm.max_output_tokens
    if not model_changed:
        values["max_input_tokens"] = llm.max_input_tokens
        values["temperature"] = llm.temperature
    print(f"[agents._with_model] rebuilding LLM for model={model or llm.model} "
          f"max_output_tokens={values.get('max_output_tokens')}")
    return type(llm)(model=model or llm.model, **values)


def _condenser_max_tokens_for(llm: LLM) -> int:
    """Pick a max_tokens budget for the condenser based on llm.model.

    The env var ``SCIENCEHANDS_CONDENSER_MAX_TOKENS_OVERRIDE`` short-circuits
    the per-model lookup. Useful for forcing the condenser to fire during
    end-to-end verification (e.g. set it to 40000 for a quick test run).
    """
    override = os.environ.get("SCIENCEHANDS_CONDENSER_MAX_TOKENS_OVERRIDE")
    if override:
        return int(
            settings.parse_numeric("SCIENCEHANDS_CONDENSER_MAX_TOKENS_OVERRIDE", override)
        )
    name = (llm.model or "").lower()
    # Longest key first so e.g. "claude-sonnet-4-6" doesn't accidentally win
    # over a more specific bedrock entry.
    for key in sorted(_CONDENSER_MAX_TOKENS_BY_MODEL, key=len, reverse=True):
        if key.lower() in name:
            return _CONDENSER_MAX_TOKENS_BY_MODEL[key]
    return _CONDENSER_MAX_TOKENS_DEFAULT


# Default in the SDK is 240 events; we expose an override so a short run can
# trip Reason.EVENTS without burning a million tokens first.
#
# Note: LLMSummarizingCondenser validates ``keep_first < max_size // 2``,
# so the lowest legal override with our keep_first=2 is 7. Values below
# are rejected by settings validation.
_CONDENSER_MAX_SIZE_DEFAULT = 240
_CONDENSER_MAX_SIZE_MIN_LEGAL = 7  # for keep_first=2 (see SDK validator)


def _condenser_max_size() -> int:
    override = os.environ.get("SCIENCEHANDS_CONDENSER_MAX_SIZE_OVERRIDE")
    if override:
        return int(
            settings.parse_numeric("SCIENCEHANDS_CONDENSER_MAX_SIZE_OVERRIDE", override)
        )
    return _CONDENSER_MAX_SIZE_DEFAULT


def _default_condenser_prompt_path() -> str:
    """Return the OpenHands SDK's built-in summarizing prompt path."""
    return str(
        Path(llm_summarizing_condenser.__file__).resolve().parent
        / "prompts"
        / "summarizing_prompt.j2"
    )


def _resolve_condenser_prompt_path(
    package_root: Path,
    role: str,
    prompt_filename: Optional[str] = None,
) -> Optional[str]:
    """Resolve an optional custom condenser prompt filename.

    Returns ``None`` when no custom ``prompt_filename`` is configured so the
    condenser falls back to the OpenHands SDK's built-in summarizing prompt.
    When provided:
    - An absolute path is returned as-is.
    - A bare filename (e.g. ``"summarizing_prompt.aa.j2"``) resolves under
      ``sciencehands/agents/prompts/<role>/``.
    - A multi-part relative path (e.g. ``"shared/summarizing_prompt.aa.j2"`` or
      ``"cosolver/custom.aa.j2"``) resolves under ``sciencehands/agents/prompts/``.
    """
    if not prompt_filename:
        return None
    path = Path(prompt_filename)
    if path.is_absolute():
        return str(path)
    prompts_root = package_root / "agents" / "prompts"
    if len(path.parts) > 1:
        return str(prompts_root / path)
    return str(prompts_root / role / path)


_condenser_logger = get_logger(__name__)


def _leading_system_prompt_index(
    events: Sequence[LLMConvertibleEvent],
) -> int | None:
    """Index of the first ``SystemPromptEvent`` in ``events``, or ``None``.

    The agent loop guarantees the ``SystemPromptEvent`` sits at the head of the
    view (index 0), so condensation must never forget it -- otherwise the
    condensed view would open with a non-system message and violate the
    "system before first user" invariant.
    """
    for i, event in enumerate(events):
        if isinstance(event, SystemPromptEvent):
            return i
    return None


class ScienceHandsSummarizingCondenser(LLMSummarizingCondenser):
    """LLMSummarizingCondenser subclass that renders a configurable prompt template
    and backports key condensation / hard-context-reset fixes from openhands-sdk 1.58.1.

    Condensation requirements and fallback behavior (via ``RollingCondenser.condense``):

    - **Normal rolling condensation (``get_condensation``)**:
      Attempted first whenever any trigger fires. Preserves the first ``keep_first``
      events (and never forgets the leading ``SystemPromptEvent``), keeps a tail suffix
      sized to bring the view back to ~50% of ``max_size`` / ``max_tokens``, and summarizes
      the middle slice along atomic tool-call boundaries (``view.manipulation_indices``).
      Requires at least ``minimum_progress`` (default 10%) of the view to be forgotten,
      otherwise raises ``NoCondensationAvailableException``.

    - **Soft condensation requirement (``CondensationRequirement.SOFT``)**:
      - *Trigger*: ``Reason.EVENTS`` only (``len(view) > max_size``, while still under
        ``max_tokens`` and with no pending ``CondensationRequest``).
      - *On failure*: If ``get_condensation`` raises ``NoCondensationAvailableException``
        (e.g., an active tool loop spans almost the entire view so no valid atomic split
        exists), ``condense()`` returns the uncondensed ``view`` and defers condensation
        to a later step once the tool loop completes.

    - **Hard condensation requirement (``CondensationRequirement.HARD``) & Hard Context Reset**:
      - *Triggers*:
        1. ``Reason.TOKENS``: total tokens in ``view.events`` exceed ``max_tokens``.
        2. ``Reason.REQUEST``: an explicit ``CondensationRequest`` event is in the view
           (emitted by the agent loop after catching ``LLMContextWindowExceedError``).
      - *On failure -> ``hard_context_reset``*: If ``get_condensation`` raises
        ``NoCondensationAvailableException`` (either because no valid atomic boundary
        meets ``minimum_progress`` or because the summarization LLM call itself failed),
        ``condense()`` falls back to ``hard_context_reset(view)``.
      - *What ``hard_context_reset`` does*: Ignores ``keep_first`` and atomic manipulation
        boundaries, preserves only the leading ``SystemPromptEvent`` (index 0), and
        summarizes **all** subsequent events in the view into a single summary inserted
        at offset 1. If the summarization LLM call fails (e.g., events are too large for
        the summarizer's context window), it retries up to ``hard_context_reset_max_retries``
        (default 5) times, truncating each event string's max length by
        ``hard_context_reset_context_scaling`` (0.8x) on each retry.
    """

    prompt_filename: str | None = None

    @model_validator(mode="after")
    def _disable_streaming_for_summary(self):
        # Summaries are consumed whole with no on_token callback. Disable
        # streaming once on the condenser's LLM copy so every summary path is
        # covered while preserving usage_id/metrics.
        if getattr(self.llm, "stream", False) and not getattr(
            self.llm, "requires_streaming", False
        ):
            self.llm = self.llm.model_copy(update={"stream": False})
        return self

    def condensation_requirement(
        self, view: View, agent_llm: LLM | None = None
    ) -> CondensationRequirement | None:
        reasons = self.get_condensation_reasons(view, agent_llm)
        if reasons == set():
            return None

        # Backported from openhands-sdk 1.58.1: token pressure is a HARD
        # requirement so that when normal rolling condensation cannot find a
        # valid boundary (e.g. a long tool loop or a giant observation),
        # RollingCondenser.condense() falls back to hard_context_reset()
        # instead of returning the uncondensed view.
        if Reason.TOKENS in reasons or Reason.REQUEST in reasons:
            return CondensationRequirement.HARD

        if reasons.issubset({Reason.EVENTS}):
            return CondensationRequirement.SOFT

        return None

    def _generate_condensation(
        self,
        forgotten_events: Sequence[LLMConvertibleEvent],
        summary_offset: int,
        max_event_str_length: int | None = None,
    ) -> Condensation:
        assert len(forgotten_events) > 0, "No events to condense."

        event_strings = [
            maybe_truncate(str(forgotten_event), truncate_after=max_event_str_length)
            for forgotten_event in forgotten_events
        ]

        prompt_path = self.prompt_filename or _default_condenser_prompt_path()
        prompt = render_template(
            os.path.dirname(prompt_path),
            os.path.basename(prompt_path),
            events=event_strings,
        )

        messages = [Message(role="user", content=[TextContent(text=prompt)])]
        try:
            llm_response = self.llm.completion(messages=messages)
        except Exception as e:
            # Backported from openhands-sdk 1.58.1: wrap LLM failures in
            # NoCondensationAvailableException so RollingCondenser.condense()
            # routes HARD condensation failures into hard_context_reset()'s
            # event-truncation retry loop.
            raise NoCondensationAvailableException(
                f"Summarization LLM call failed: {e}"
            ) from e

        summary = None
        if llm_response.message.content:
            first_content = llm_response.message.content[0]
            if isinstance(first_content, TextContent):
                summary = first_content.text

        return Condensation(
            forgotten_event_ids=[event.id for event in forgotten_events],
            summary=summary,
            summary_offset=summary_offset,
            llm_response_id=llm_response.id,
        )

    def _get_forgotten_events(
        self, view: View, agent_llm: LLM | None = None
    ) -> tuple[Sequence[LLMConvertibleEvent], int]:
        reasons = self.get_condensation_reasons(view, agent_llm=agent_llm)
        assert reasons != set(), "No condensation reasons found."

        suffix_events_to_keep: set[int] = set()

        if Reason.REQUEST in reasons:
            target_size = len(view) // 2
            suffix_events_to_keep.add(target_size - self.keep_first - 1)

        if Reason.EVENTS in reasons:
            target_size = self.max_size // 2
            suffix_events_to_keep.add(target_size - self.keep_first - 1)

        if Reason.TOKENS in reasons:
            assert self.max_tokens is not None
            assert agent_llm is not None

            total_tokens = get_total_token_count(view.events, agent_llm)
            tokens_to_reduce = total_tokens - (self.max_tokens // 2)

            suffix_events_to_keep.add(
                get_suffix_length_for_token_reduction(
                    events=view.events[self.keep_first :],
                    llm=agent_llm,
                    token_reduction=tokens_to_reduce,
                )
            )

        events_from_tail = min(suffix_events_to_keep)
        naive_end = len(view) - events_from_tail

        # Backported from openhands-sdk 1.58.1: never forget the leading
        # SystemPromptEvent even if keep_first == 0.
        protected_prefix = self.keep_first
        system_idx = _leading_system_prompt_index(view.events)
        if system_idx is not None:
            protected_prefix = max(protected_prefix, system_idx + 1)

        forgetting_start = view.manipulation_indices.find_next(protected_prefix)
        forgetting_end = view.manipulation_indices.find_next(naive_end)

        forgotten_events = view[forgetting_start:forgetting_end]
        return forgotten_events, forgetting_start

    def hard_context_reset(
        self,
        view: View,
        agent_llm: LLM | None = None,  # noqa: ARG002
    ) -> Condensation | None:
        """Perform a hard context reset by summarizing all events after the
        leading ``SystemPromptEvent`` (backported from openhands-sdk 1.58.1).
        """
        system_idx = _leading_system_prompt_index(view.events)
        preserve = (system_idx + 1) if system_idx is not None else 0
        forgotten_events = view.events[preserve:]
        summary_offset = preserve

        if not forgotten_events:
            return None

        max_event_str_length: int | None = None
        attempts_remaining: int = self.hard_context_reset_max_retries

        while attempts_remaining > 0:
            try:
                return self._generate_condensation(
                    forgotten_events=forgotten_events,
                    summary_offset=summary_offset,
                    max_event_str_length=max_event_str_length,
                )
            except Exception as e:
                if max_event_str_length is None:
                    max_event_str_length = max(
                        len(str(event)) for event in view.events
                    )
                assert max_event_str_length is not None
                max_event_str_length = int(
                    max_event_str_length * self.hard_context_reset_context_scaling
                )
                _condenser_logger.warning(
                    f"Hard context reset summarization failed with exception: {e}. "
                    f"Reducing max event size to {max_event_str_length} and retrying."
                )

            attempts_remaining -= 1

        _condenser_logger.error(
            "Hard context reset summarization failed after multiple attempts."
        )
        return None


def _build_default_condenser(
    llm: LLM,
    model: Optional[str] = None,
    max_output_tokens: Optional[int] = None,
    prompt_filename: Optional[str] = None,
) -> ScienceHandsSummarizingCondenser:
    """Default condenser applied to every Agent built in this module.

    Uses a copy of the agent's LLM with usage_id='condenser' so token spend on
    summarization is reported separately, and a per-model max_tokens budget so
    we condense before each model's context window fills up.

    The two ``SCIENCEHANDS_CONDENSER_*_OVERRIDE`` env vars let you force the
    condenser into firing at low thresholds for verification runs without
    editing code:
      - ``SCIENCEHANDS_CONDENSER_MAX_TOKENS_OVERRIDE`` (token budget)
      - ``SCIENCEHANDS_CONDENSER_MAX_SIZE_OVERRIDE`` (event-count budget)
    """
    condenser_llm = _with_model(llm, model, max_output_tokens).model_copy(
        update={"usage_id": "condenser"}
    )
    return ScienceHandsSummarizingCondenser(
        llm=condenser_llm,
        max_tokens=_condenser_max_tokens_for(condenser_llm),
        max_size=_condenser_max_size(),
        keep_first=2,
        prompt_filename=prompt_filename,
    )


def _relocate_path(path: str, host_root: Path, container_root: Path) -> str:
    try:
        relative = Path(path).resolve().relative_to(host_root)
    except ValueError:
        return path
    return str(container_root / relative)


def _load_skills(root: Path, host_root: Path, container_root: Path) -> dict:
    """Wrapper for ``load_skills_from_dir`` that relocates paths for the agent.

    Load a skill pack or a single SKILL.md directory from ``root``, rewritten for the agent.
    Skill *content* is read here and ships in the agent spec, but ``source`` and
    ``resources.skill_root`` are rendered into the prompt as the location the agent
    should read from — so they must name the container's copy, not the host's.
    """
    if (root / "SKILL.md").is_file():
        skill = Skill.load(root / "SKILL.md")
        skills = {skill.name: skill}
    else:
        _, _, skills = load_skills_from_dir(str(root))
    if host_root == container_root:
        return skills

    relocated = {}
    for name, skill in skills.items():
        updates: dict = {}
        if skill.source:
            updates["source"] = _relocate_path(skill.source, host_root, container_root)
        if skill.resources is not None:
            updates["resources"] = skill.resources.model_copy(
                update={
                    "skill_root": _relocate_path(
                        skill.resources.skill_root, host_root, container_root
                    )
                }
            )
        relocated[name] = skill.model_copy(update=updates) if updates else skill
    return relocated


def _safe_contributed_path(team_root: Path, relative_path: str) -> Path:
    path = Path(relative_path)
    if path.is_absolute() or ".." in path.parts:
        raise RuntimeError(
            f"Unsafe contributed team path for identity class config: {relative_path!r}"
        )
    resolved = (team_root / path).resolve(strict=False)
    try:
        resolved.relative_to(team_root.resolve())
    except ValueError as error:
        raise RuntimeError(
            f"Contributed team path escapes team root: {relative_path!r}"
        ) from error
    return resolved


def _contributed_identity_class_path(
    host_root: Path,
    role: str,
    identity_class: str,
) -> Path | None:
    from sciencehands.common import load_yaml

    teams_root = (
        host_root.parent
        / "third_party"
        / "sciencehands-awesome-contrib"
        / "agent_teams"
    )
    if not teams_root.is_dir():
        return None

    requested_variation = os.getenv("SCIENCEHANDS_TEAM", "").strip()
    matches: list[Path] = []
    for manifest_path in sorted(teams_root.glob("*/team_config.yaml")):
        manifest = load_yaml(manifest_path)
        if not isinstance(manifest, dict) or manifest.get("role") != role:
            continue
        identity_classes = manifest.get("identity_classes")
        if not isinstance(identity_classes, dict):
            continue
        entry = identity_classes.get(identity_class)
        if not isinstance(entry, dict):
            continue
        if requested_variation:
            variations = manifest.get("variations")
            variation = (
                variations.get(requested_variation)
                if isinstance(variations, dict)
                else None
            )
            identities = variation.get("identities", []) if isinstance(variation, dict) else []
            if identity_class not in identities:
                continue
        config_value = entry.get("config")
        if not isinstance(config_value, str) or not config_value:
            continue
        config_path = _safe_contributed_path(manifest_path.parent, config_value)
        if config_path.is_file():
            matches.append(config_path)

    if not matches:
        return None
    if len(matches) > 1:
        joined = ", ".join(str(path) for path in matches)
        raise RuntimeError(
            f"identity_class '{identity_class}' is ambiguous across contributed "
            f"team manifests; set SCIENCEHANDS_TEAM to select one: {joined}"
        )
    return matches[0]


def _identity_class_path(
    host_root: Path,
    role: str,
    identity_class: str,
) -> Path | None:
    installed_path = host_root / "agents" / "config" / role / f"{identity_class}.yaml"
    if installed_path.is_file():
        return installed_path
    return _contributed_identity_class_path(host_root, role, identity_class)


def register_subagents(
    project_root: str,
    subagent_factory: callable,
    agent_config: dict,
    role: str,
    package_root: Path,
    inherited_condenser_model: Optional[str] = None,
    host_root: Optional[Path] = None,
) -> None:
    """Register all sub-agents defined in a role config.

    For example, if the role is "cosolver", this function will look for a key
    "cosolver_subagents" in the agent_config and register each subagent defined there.
    These sub-agents are used by the "cosolver" agent for parallel subtask delegation.

    Args:
        project_root: project root (container path).
        subagent_factory: Default factory function that creates an Agent given
            (llm, mcp_config, system_prompt_filename, skills_dir).
        agent_config: Parsed role config dictionary.
        role: Role name used to resolve role-specific defaults.
        package_root: Root of the sciencehands package as the agent-server resolves it.
        inherited_condenser_model: Optional model name to use for all subagents'
            condensers unless overridden in the subagent definition.
        host_root: Root of the sciencehands package on this filesystem, where skills
            are read from. Defaults to package_root (same tree when not in Docker).
    """
    subagent_list_key = f"{role}_subagents"
    subagent_defs = agent_config.get(subagent_list_key, [])
    if not isinstance(subagent_defs, list) or not subagent_defs:
        raise RuntimeError(f"No subagent definitions found under '{subagent_list_key}'")

    validated_defs = []
    names = set()
    for entry in subagent_defs:
        if not isinstance(entry, dict):
            raise RuntimeError(
                f"Invalid entry under '{subagent_list_key}': {entry!r}"
            )
        name = entry.get("name")
        if not isinstance(name, str) or not name or name != name.strip():
            raise RuntimeError(
                f"Invalid name under '{subagent_list_key}': {name!r}"
            )
        if name in names:
            raise RuntimeError(
                f"Duplicate subagent name under '{subagent_list_key}': {name!r}"
            )
        names.add(name)
        context = f"subagent '{name}'"
        if "mcp_profile" in entry:
            raise RuntimeError(
                f"Unsupported mcp_profile in {context}; declare mcpServers directly"
            )
        if "mcpServers" in entry and not isinstance(entry["mcpServers"], dict):
            raise RuntimeError(f"Invalid mcpServers in {context}; expected type dict")
        agent_model = _configured_model(entry, "model", context=context)
        condenser_model = _configured_model(
            entry, "condenser_model", context=context
        )
        agent_cap = _configured_positive_int(
            entry, "max_output_tokens", context=context
        )
        condenser_cap = _configured_positive_int(
            entry, "condenser_max_output_tokens", context=context
        )
        condenser_prompt = _configured_model(
            entry, "condenser_prompt", context=context
        )
        if "system_prompt" not in entry:
            raise RuntimeError(f"Missing system_prompt in {context}")
        validated_defs.append(
            (
                entry,
                agent_model,
                condenser_model,
                agent_cap,
                condenser_cap,
                condenser_prompt,
            )
        )

    system_prompt_dir = package_root / "agents" / "prompts" / role
    skills_host_root = host_root or package_root
    default_condenser_prompt_path = _resolve_condenser_prompt_path(
        package_root, role
    )

    for (
        entry,
        agent_model,
        entry_condenser_model,
        entry_agent_cap,
        entry_condenser_cap,
        entry_condenser_prompt,
    ) in validated_defs:
        name = entry["name"]
        description = entry.get("description", "")
        sp_filename = entry.get("system_prompt")
        mcpServers = entry.get("mcpServers")
        if sp_filename and system_prompt_dir:
            sp_path: Optional[str] = f"{system_prompt_dir}/{sp_filename}"
        else:
            sp_path = None
        entry_condenser_prompt_path = (
            _resolve_condenser_prompt_path(
                package_root, role, entry_condenser_prompt
            )
            if entry_condenser_prompt
            else default_condenser_prompt_path
        )

        if mcpServers:
            entry_mcp = build_mcp_config_subagent(
                agent_config=agent_config,
                mcp_servers=mcpServers,
                project_root=project_root,
                package_root=str(package_root),
            )
        else:
            entry_mcp = None

        # Per-subagent skills: if the entry declares `skills_dir`, load those SKILL.md's
        # so the sub-agent (e.g. cfd_worker -> skills/cfd_worker) is built with them in its
        # AgentContext. Sub-agents without a skills_dir keep an empty context (unchanged).
        entry_skills = None
        entry_skills_dir = entry.get("skills_dir", None)
        if entry_skills_dir:
            try:
                entry_skills = list(
                    _load_skills(
                        skills_host_root / entry_skills_dir,
                        skills_host_root,
                        package_root,
                    ).values()
                )
            except Exception as _skill_err:  # never block registration on a bad skills dir
                print(
                    f"Warning: could not load skills_dir '{entry_skills_dir}' for "
                    f"subagent '{name}': {_skill_err}"
                )

        def _make_factory(
            mcp: dict,
            sp: Optional[str],
            subagent_name: str,
            model: Optional[str],
            condenser_model: Optional[str],
            skills: Optional[list] = None,
            max_output_tokens: Optional[int] = None,
            condenser_max_output_tokens: Optional[int] = None,
            condenser_prompt_filename: Optional[str] = None,
            has_explicit_condenser_prompt: bool = False,
        ):
            def factory(llm: LLM) -> Agent:
                effective_llm = _with_model(llm, model, max_output_tokens)
                agent = subagent_factory(
                    llm=effective_llm,
                    mcp_config=mcp,
                    system_prompt_filename=sp,
                    skills=skills,
                )
                if (
                    condenser_model is None
                    and condenser_max_output_tokens is None
                    and not has_explicit_condenser_prompt
                ):
                    condenser = agent.condenser
                elif agent.condenser is None:
                    condenser = _build_default_condenser(
                        effective_llm,
                        condenser_model,
                        condenser_max_output_tokens,
                        prompt_filename=condenser_prompt_filename,
                    )
                elif isinstance(agent.condenser, LLMSummarizingCondenser):
                    condenser_llm = _with_model(
                        agent.condenser.llm,
                        condenser_model,
                        condenser_max_output_tokens,
                    )
                    updates: dict = {
                        "llm": condenser_llm,
                        "max_tokens": _condenser_max_tokens_for(
                            condenser_llm
                        ),
                    }
                    if (
                        has_explicit_condenser_prompt
                        and isinstance(
                            agent.condenser, ScienceHandsSummarizingCondenser
                        )
                    ):
                        updates["prompt_filename"] = condenser_prompt_filename
                    condenser = agent.condenser.model_copy(update=updates)
                else:
                    raise RuntimeError(
                        f"Subagent '{subagent_name}' condenser does not support "
                        "condenser_model overrides"
                    )
                if condenser is not agent.condenser:
                    agent = agent.model_copy(update={"condenser": condenser})
                configured_mcp = configure_odr_models(
                    agent.mcp_config,
                    model=agent.llm.model,
                    condenser_model=(
                        condenser.llm.model
                        if isinstance(condenser, LLMSummarizingCondenser)
                        else agent.llm.model
                    ),
                    api_key=agent.llm.api_key.get_secret_value(),
                    base_url=agent.llm.base_url,
                )
                if configured_mcp is not agent.mcp_config:
                    agent = agent.model_copy(update={"mcp_config": configured_mcp})
                return agent
            return factory

        effective_condenser_model = (
            entry_condenser_model
            if entry_condenser_model is not None
            else inherited_condenser_model
        )

        from openhands.sdk.subagent import registry as _subagent_registry

        with _subagent_registry._registry_lock:
            _subagent_registry._agent_factories.pop(name, None)
        register_agent(
            name=name,
            factory_func=_make_factory(
                entry_mcp,
                sp_path,
                name,
                agent_model,
                effective_condenser_model,
                entry_skills,
                entry_agent_cap,
                entry_condenser_cap,
                entry_condenser_prompt_path,
                entry_condenser_prompt is not None,
            ),
            description=description,
        )

    # TODO: Patrick - does this add DelegateTool if its missing from config yaml?
    if DelegateTool.name not in list_registered_tools():
        register_tool(DelegateTool.name, DelegateTool)


class ScienceHandsAgent:
    """Config-driven OpenHands agent builder.

        Path roots used by this builder:
            - project_root: the repository workspace the agent should operate on. In
                Docker runs this is usually a container path such as
                /workspace/project/<repo>; in local runs it may be a host path. It is
                passed into MCP configs and prompts as the target project, not as the
                ScienceHands package location.
            - docker_volume: optional container-visible ScienceHands package root.
                When set, it becomes package_root. Use it when the agent-server will
                render prompt paths or MCP command paths inside a container.
            - package_root: the ScienceHands package root as the agent-server should
                see it. It equals docker_volume when docker_volume is provided; otherwise
                it equals host_root for non-Docker/local construction.
            - host_root: the ScienceHands package root on the filesystem running this
                Python process. Configs and skill files are read from here before any
                paths embedded into the agent spec are rewritten to package_root.

        In local runs host_root == package_root. In Docker runs they usually differ:
        host_root is the checkout or installed package on the host, while
        package_root is the generic image path or developer overlay mount inside the
        agent-server container. project_root is independent of both and points at
        the repository being solved.
    """

    def __init__(
        self,
        role: str,
        execution_environment: str,
        agent_config: dict,
        project_root: str = "./workspace",
        docker_volume: str = "",
        identity_class: Optional[str] = None,
        identity: Optional[str] = None,
        host_root: Path | None = None,
    ) -> None:
        """
        Args:
            role: Agent role corresponding to a subdirectory under sciencehands/agents/config/
            execution_environment: Config execution_environment to use for this agent (e.g., "default_no_docker
            project_root: Repository workspace path the agent works in. This is
                independent from the ScienceHands package roots; in Docker it is
                normally a container path such as /workspace/project/<repo>, and
                locally it may be the host checkout path.
            docker_volume: Optional container-visible ScienceHands package root.
                When provided, package_root is set to this value so prompt and
                MCP paths embedded in the agent spec resolve inside the
                agent-server container. When omitted, package_root equals
                host_root.
            agent_config: Dictionary containing the agent configuration
            identity_class: Capability template this instance is built from — an
                Identity Class file `config/<role>/<identity_class>.yaml`. When set, its
                `prompt` is layered onto the role's base system prompt.
            identity: The team-member name this instance embodies (e.g.
                `FishSpeciationLiteratureAgent`). Surfaced in the prompt so the agent
                refers to itself by name; None for a generic instance.
            host_root: Optional ScienceHands package root for files read by this
                Python process. Defaults to importlib.resources.files("sciencehands").
                In the agent-server container this may be the mounted developer
                overlay root, so config and skill reads match package_root.
        """
        self.role = role
        self.execution_environment = execution_environment
        self.project_root = project_root
        self.config = agent_config
        self.identity_class = identity_class
        self.identity = identity
        # host_root: where this process reads config/skills from.
        # package_root: the same tree as the agent-server resolves it (a docker mount).
        self.host_root = Path(host_root).resolve() if host_root is not None else Path(str(files("sciencehands"))).resolve()
        self.package_root = Path(docker_volume) if docker_volume != "" else self.host_root

        # Load the Identity Class capability overlay once: config/<role>/<class>.yaml
        # may declare `prompt`, `skills_dir`, `openhands_tools`,
        # `mcpServers`, and `omit_prompt_includes`. When present, `skills_dir` and
        # `openhands_tools` REPLACE the base execution_environment's (so a class can *drop* defaults
        # it doesn't need, e.g. a Literature Agent omitting coding tools); `mcpServers`
        # are merged on; `omit_prompt_includes` drops base shared prompt sections.
        # Empty {} for a generic instance (no identity_class).
        self.identity_overlay: dict = {}
        if identity_class:
            from sciencehands.common import load_yaml

            ic_path = _identity_class_path(self.host_root, role, identity_class)
            if ic_path is not None:
                self.identity_overlay = load_yaml(ic_path) or {}
            else:
                expected_path = (
                    self.host_root
                    / "agents"
                    / "config"
                    / role
                    / f"{identity_class}.yaml"
                )
                raise FileNotFoundError(
                    f"[ScienceHandsAgent] identity_class '{identity_class}' file not "
                    f"found ({expected_path})."
                )

    def _validate_execution_environment(self, execution_environment: str) -> None:
        execution_environment_cfg = self.config.get(execution_environment)
        if not isinstance(execution_environment_cfg, dict) or not execution_environment_cfg:
            raise RuntimeError(
                f"Profile '{execution_environment}' not found for role '{self.role}' in {self.config}"
            )

    def _configured_models(self) -> tuple[Optional[str], Optional[str]]:
        profile = self.config.get(self.execution_environment, {})
        profile_context = (
            f"role '{self.role}' profile '{self.execution_environment}'"
        )
        agent_model = _configured_model(
            profile, "model", context=profile_context
        )
        condenser_model = _configured_model(
            profile, "condenser_model", context=profile_context
        )

        if self.identity_overlay:
            identity_context = f"identity class '{self.identity_class}'"
            identity_model = _configured_model(
                self.identity_overlay, "model", context=identity_context
            )
            identity_condenser_model = _configured_model(
                self.identity_overlay,
                "condenser_model",
                context=identity_context,
            )
            if identity_model is not None:
                agent_model = identity_model
            if identity_condenser_model is not None:
                condenser_model = identity_condenser_model

        return agent_model, condenser_model

    def effective_agent_model(self, fallback_model: Optional[str]) -> Optional[str]:
        """Return the model the agent will use, including configured overrides."""
        configured_agent_model, _ = self._configured_models()
        return configured_agent_model or fallback_model

    def _configured_output_token_caps(self) -> tuple[Optional[int], Optional[int]]:
        """Explicit (agent, condenser) output-token caps; None means let the SDK derive."""
        profile = self.config.get(self.execution_environment, {})
        profile_context = (
            f"role '{self.role}' profile '{self.execution_environment}'"
        )
        agent_cap = _configured_positive_int(
            profile, "max_output_tokens", context=profile_context
        )
        condenser_cap = _configured_positive_int(
            profile, "condenser_max_output_tokens", context=profile_context
        )

        if self.identity_overlay:
            identity_context = f"identity class '{self.identity_class}'"
            identity_cap = _configured_positive_int(
                self.identity_overlay, "max_output_tokens", context=identity_context
            )
            identity_condenser_cap = _configured_positive_int(
                self.identity_overlay,
                "condenser_max_output_tokens",
                context=identity_context,
            )
            if identity_cap is not None:
                agent_cap = identity_cap
            if identity_condenser_cap is not None:
                condenser_cap = identity_condenser_cap

        return agent_cap, condenser_cap

    def _configured_condenser_prompt_path(self) -> Optional[str]:
        profile = self.config.get(self.execution_environment, {})
        profile_context = (
            f"role '{self.role}' profile '{self.execution_environment}'"
        )
        condenser_prompt = _configured_model(
            profile, "condenser_prompt", context=profile_context
        )
        if self.identity_overlay:
            identity_context = f"identity class '{self.identity_class}'"
            identity_condenser_prompt = _configured_model(
                self.identity_overlay,
                "condenser_prompt",
                context=identity_context,
            )
            if identity_condenser_prompt is not None:
                condenser_prompt = identity_condenser_prompt
        return _resolve_condenser_prompt_path(
            self.package_root, self.role, condenser_prompt
        )

    def _build_agent_context(self) -> AgentContext:
        # An Identity Class's `skills_dir` REPLACES the execution_environment's when present, so a
        # class can load only its specialist skills (or none, via an empty list).
        # Accepts a string or a list. Absent -> inherit the execution_environment's skills.
        overlay_dir = self.identity_overlay.get("skills_dir", None)
        if overlay_dir is not None:
            skills_dirs = overlay_dir if isinstance(overlay_dir, list) else [overlay_dir]
        else:
            skills_dirs = self.config.get(self.execution_environment, {}).get("skills_dir", [])
            if not isinstance(skills_dirs, list) or not skills_dirs:
                skills_dirs = [f"skills/{self.role}"]

        loaded_skills: dict = {}
        for d in skills_dirs:
            if not d:
                continue
            p = self.host_root / d
            if not p.exists():
                print(f"[ScienceHandsAgent] skills_dir not found, skipping: {p}")
                continue
            loaded_skills.update(_load_skills(p, self.host_root, self.package_root))
        return AgentContext(skills=list(loaded_skills.values()))

    def _build_prompt(self) -> tuple[str, dict]:
        prompt_cfg = self.config.get(self.execution_environment, {}).get("system_prompt", {})
        if not isinstance(prompt_cfg, dict):
            raise RuntimeError(
                f"Invalid system_prompt config in {self.config}; expected mapping"
            )

        prompt_filename = prompt_cfg.get("filename", "system_prompt.aa.j2")
        prompt_path = str(
            self.package_root / "agents" / "prompts" / self.role / prompt_filename
        )

        prompt_kwargs = prompt_cfg.get("kwargs", {}) or {}
        if not isinstance(prompt_kwargs, dict):
            raise RuntimeError(
                f"Invalid system_prompt.kwargs in {self.config}; expected mapping"
            )
        # ensure security_policy_filename is always present in kwargs
        if "security_policy_filename" not in prompt_kwargs:
            prompt_kwargs["security_policy_filename"] = str(
                self.package_root
                / "agents"
                / "prompts"
                / "shared"
                / "security_policy.aa.j2"
            )

        shared = self.package_root / "agents" / "prompts" / "shared"
        # Persona templates live under the role's own `personas/` subdir (not
        # `shared/`), so `persona_filename` resolves there. Every other string
        # kwarg is a shared include and is resolved under `shared/`.
        personas = self.package_root / "agents" / "prompts" / self.role / "personas"

        for key, value in prompt_kwargs.items():
            if not isinstance(value, str):
                continue
            base = personas if key == "persona_filename" else shared
            prompt_kwargs[key] = str(base / value)

        # Capability wiring (Identity Class overlay):
        #  - `prompt` -> the base prompt's optional
        #    `{% include identity_class_prompt_filename %}` (empty string = none, so
        #    the include's guard is defined but falsy).
        #  - `omit_prompt_includes` -> drop base shared sections (e.g. `coding_filename`)
        #    by nulling their kwargs; the base prompt guards each include with `{% if %}`.
        # Set after the filename transform so these are not rewritten into shared/.
        # The team-member name (for the agent to refer to itself by), empty for a
        # generic instance. Rendered value, not a file path -> set post-transform.
        prompt_kwargs["identity_name"] = self.identity or ""
        prompt_kwargs["autonomous_mode"] = self.config.get("autonomous_mode", False)
        prompt_kwargs["identity_class_prompt_filename"] = ""
        class_prompt = self.identity_overlay.get("prompt")
        if class_prompt:
            prompt_kwargs["identity_class_prompt_filename"] = str(
                self.package_root / "agents" / "prompts" / self.role / class_prompt
            )
        for key in self.identity_overlay.get("omit_prompt_includes", []) or []:
            if key in prompt_kwargs:
                prompt_kwargs[key] = ""

        return prompt_path, prompt_kwargs

    def _build_tools(self) -> list[Tool]:
        # An Identity Class's `openhands_tools` REPLACES the execution_environment's when present,
        # so a class can drop base tools it doesn't need (e.g. a Literature Agent
        # omitting `terminal`). Absent -> inherit the execution_environment's tools.
        tool_entries = self.identity_overlay.get("openhands_tools")
        if tool_entries is None:
            tool_entries = self.config.get(self.execution_environment, {}).get("openhands_tools", [])
        if not isinstance(tool_entries, list) or not tool_entries:
            return []

        tool_names = []
        for entry in tool_entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                raise RuntimeError(
                    f"Invalid openhands_tools entry in {self.config}: {entry!r}"
                )
            raw_name = entry["name"]
            tool_names.append(raw_name)

        return [Tool(name=name) for name in tool_names]

    def _build_mcp(self) -> dict:
        """Expected MCP YAML structure:
        <execution_environment>:
            mcpServers:
                <server_name>:
                    command: <command to launch MCP server>
                    args: [list of command args]
                    timeout: <optional startup timeout in seconds>
                    tools:
                        <tool_name>: { name: <openhands Tool name to map to> }
                ...
        """
        mcp_config = build_mcp_config_agent(
            agent_config=self.config,
            execution_environment=self.execution_environment,
            project_root=self.project_root,
            identity=self.identity or "",
            package_root=str(self.package_root),
        )

        # Identity Class overlay: merge in any class-declared MCP servers (with the
        # same placeholder substitution), adding specialist tools on top of the
        # execution_environment's. Class-level servers must target the active execution environment.
        extra_servers = self.identity_overlay.get("mcpServers")
        if extra_servers:
            from sciencehands.mcp_config import _format_placeholders, mcp_root_for

            replacements = {
                "project_root": self.project_root,
                "agent_name": (self.role or "").capitalize(),
                "ablate_args": "",
                "identity": self.identity or "",
                "package_root": str(self.package_root),
                "mcp_root": mcp_root_for(str(self.package_root)),
            }
            mcp_config.setdefault("mcpServers", {}).update(
                _format_placeholders(extra_servers, replacements)
            )

        servers = mcp_config.get("mcpServers", {})
        if not isinstance(servers, dict) or not servers or servers == {}:
            print(
                f"Warning: No MCP servers configured for role '{self.role}' execution_environment '{self.execution_environment}' in {self.config}"
            )
            mcp_config = None
        return mcp_config

    def build_mcp_config(self, execution_environment: Optional[str] = None) -> dict:
        """Build MCP config for a selected execution_environment in this role config."""
        selected_execution_environment = execution_environment or self.execution_environment
        self._validate_execution_environment(selected_execution_environment)
        mcp_config = build_mcp_config_agent(
            execution_environment=selected_execution_environment,
            project_root=self.project_root,
            agent_config=self.config,
            identity=self.identity or "",
            package_root=str(self.package_root),
        )
        servers = mcp_config.get("mcpServers", {})
        if not isinstance(servers, dict) or not servers or servers == {}:
            print(
                f"Warning: No MCP servers configured for role '{self.role}' execution_environment '{selected_execution_environment}' in {self.config}"
            )
            mcp_config = None
        return mcp_config

    def _register_subagents_from_config(
        self,
        subagent_factory: Optional[callable] = None,
        workspace_root: Optional[str] = None,
        project_root: Optional[str] = None,
        inherited_condenser_model: Optional[str] = None,
    ) -> None:
        """Register subagents declared in this role config using the global helper."""
        subagent_list_key = f"{self.role}_subagents"
        subagent_defs = self.config.get(subagent_list_key, [])
        if not isinstance(subagent_defs, list) or not subagent_defs:
            print(
                f"No subagent definitions found under '{subagent_list_key}' in {self.config}"
            )
            return 
        
        if subagent_factory is None:
            condenser_prompt_path = _resolve_condenser_prompt_path(
                self.package_root, self.role
            )

            def _default_subagent_factory(
                llm: LLM,
                mcp_config: dict,
                system_prompt_filename: Optional[str],
                skills=None,
            ) -> Agent:
                tools = [
                    Tool(name=TerminalTool.name),
                    Tool(name=FileEditorTool.name),
                    Tool(name=TaskTrackerTool.name),
                ]
                condenser = _build_default_condenser(
                    llm, prompt_filename=condenser_prompt_path
                )
                agent_context = (
                    AgentContext(skills=skills)
                    if skills
                    else AgentContext(system_message_suffix="")
                )
                kwargs = dict(
                    system_prompt_filename=system_prompt_filename,
                    llm=llm,
                    tools=tools,
                    agent_context=agent_context,
                    condenser=condenser,
                )
                if mcp_config:
                    kwargs["mcp_config"] = mcp_config
                return Agent(**kwargs)

            subagent_factory = _default_subagent_factory

        effective_project_root = project_root or workspace_root or self.project_root

        register_subagents(
            project_root=effective_project_root,
            subagent_factory=subagent_factory,
            agent_config=self.config,
            role=self.role,
            package_root=self.package_root,
            host_root=self.host_root,
            inherited_condenser_model=inherited_condenser_model,
        )

    def create(self, llm: LLM) -> Agent:
        """Create an OpenHands Agent from role config and the provided LLM."""
        settings.validate_numeric_values(os.environ)
        apply_mcp_data_envelope_unwrap()
        apply_odr_usage_accounting()
        apply_llm_restore_metrics_telemetry_sync()
        apply_llm_registry_telemetry_callbacks()
        configured_agent_model, configured_condenser_model = (
            self._configured_models()
        )
        configured_agent_cap, configured_condenser_cap = (
            self._configured_output_token_caps()
        )
        condenser_prompt_path = self._configured_condenser_prompt_path()
        agent_llm = _with_model(llm, configured_agent_model, configured_agent_cap)
        prompt_path, prompt_kwargs = self._build_prompt()
        tools = self._build_tools()
        mcp_config = self._build_mcp()
        agent_context = self._build_agent_context()
        condenser = _build_default_condenser(
            agent_llm,
            configured_condenser_model,
            configured_condenser_cap,
            prompt_filename=condenser_prompt_path,
        )
        mcp_config = configure_odr_models(
            mcp_config,
            model=agent_llm.model,
            condenser_model=condenser.llm.model,
            api_key=agent_llm.api_key.get_secret_value(),
            base_url=agent_llm.base_url,
        )

        if self.role == "cosolver":
            self._register_subagents_from_config(
                inherited_condenser_model=configured_condenser_model
            )

        if mcp_config:
            return Agent(
                system_prompt_filename=prompt_path,
                security_policy_filename=prompt_kwargs["security_policy_filename"],
                system_prompt_kwargs=prompt_kwargs,
                llm=agent_llm,
                tools=tools,
                mcp_config=mcp_config,
                agent_context=agent_context,
                condenser=condenser,
            )
        else:  # mcp_config is None
            return Agent(
                system_prompt_filename=prompt_path,
                security_policy_filename=prompt_kwargs["security_policy_filename"],
                system_prompt_kwargs=prompt_kwargs,
                llm=agent_llm,
                tools=tools,
                agent_context=agent_context,
                condenser=condenser,
            )
