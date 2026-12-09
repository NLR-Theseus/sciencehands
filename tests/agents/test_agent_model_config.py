from __future__ import annotations


from typing import Any

import pytest
from pydantic import SecretStr

from openhands.sdk import Agent, AgentContext, LLM

import sciencehands.agents as agents_module
from sciencehands.agents import ScienceHandsAgent, register_subagents


TEMPLATE_MODEL = "litellm_proxy/template-model"
PROFILE_MODEL = "litellm_proxy/gpt-5-mini"
IDENTITY_MODEL = "litellm_proxy/identity-model"
HAIKU_MODEL = (
    "litellm_proxy/us.anthropic.claude-haiku-4-5-20251001-v1:0"
)
SONNET_MODEL = "litellm_proxy/claude-sonnet-4-6"
SUBAGENT_MODEL = "litellm_proxy/subagent-model"


def _template_llm(*, model: str = TEMPLATE_MODEL, stream: bool = True) -> LLM:
    return LLM(
        model=model,
        api_key=SecretStr("test-secret"),
        base_url="https://proxy.invalid",
        usage_id="runner-agent",
        drop_params=True,
        stream=stream,
    )


def _config(**profile_values: Any) -> dict[str, Any]:
    return {
        "role": "coadvisor",
        "default": {
            "system_prompt": {"filename": "system_prompt.aa.j2"},
            **profile_values,
        },
    }


def _builder(config: dict[str, Any]) -> ScienceHandsAgent:
    return ScienceHandsAgent(
        role="coadvisor",
        execution_environment="default",
        project_root="/workspace",
        agent_config=config,
    )


def test_profile_selects_distinct_agent_and_condenser_models():
    builder = _builder(_config(model=PROFILE_MODEL, condenser_model=HAIKU_MODEL))
    agent = builder.create(_template_llm())

    assert agent.llm.model == PROFILE_MODEL
    assert agent.condenser.llm.model == HAIKU_MODEL
    assert agent.condenser.llm.usage_id == "condenser"
    assert builder.effective_agent_model(TEMPLATE_MODEL) == PROFILE_MODEL


def test_model_overrides_preserve_sdk_completion_logging(tmp_path):
    llm = _template_llm().model_copy(update={
        "log_completions": True, "log_completions_folder": str(tmp_path / "logs"),
    })
    agent = _builder(_config(model=PROFILE_MODEL, condenser_model=HAIKU_MODEL)).create(llm)
    for configured_llm in agent.get_all_llms():
        assert configured_llm.log_completions is True
        assert configured_llm.log_completions_folder == str(tmp_path / "logs")


def test_agent_override_becomes_default_condenser_model():
    agent = _builder(_config(model=PROFILE_MODEL)).create(_template_llm())

    assert agent.llm.model == PROFILE_MODEL
    assert agent.condenser.llm.model == PROFILE_MODEL


def test_condenser_override_does_not_change_agent_model():
    agent = _builder(_config(condenser_model=HAIKU_MODEL)).create(_template_llm())

    assert agent.llm.model == TEMPLATE_MODEL
    assert agent.condenser.llm.model == HAIKU_MODEL


@pytest.mark.parametrize(
    ("identity_overlay", "expected_agent", "expected_condenser"),
    [
        ({"model": IDENTITY_MODEL}, IDENTITY_MODEL, HAIKU_MODEL),
        ({"condenser_model": SONNET_MODEL}, PROFILE_MODEL, SONNET_MODEL),
        (
            {"model": IDENTITY_MODEL, "condenser_model": SONNET_MODEL},
            IDENTITY_MODEL,
            SONNET_MODEL,
        ),
    ],
)
def test_identity_overrides_are_resolved_independently(
    identity_overlay: dict[str, str],
    expected_agent: str,
    expected_condenser: str,
):
    builder = _builder(
        _config(model=PROFILE_MODEL, condenser_model=HAIKU_MODEL)
    )
    builder.identity_overlay = identity_overlay

    agent = builder.create(_template_llm())

    assert agent.llm.model == expected_agent
    assert agent.condenser.llm.model == expected_condenser
    assert builder.effective_agent_model(TEMPLATE_MODEL) == expected_agent


def test_effective_agent_model_uses_template_when_no_override_is_configured():
    builder = _builder(_config(condenser_model=HAIKU_MODEL))

    assert builder.effective_agent_model(TEMPLATE_MODEL) == TEMPLATE_MODEL


def test_model_overrides_preserve_template_runtime_fields_without_mutation():
    template = _template_llm()
    agent = _builder(
        _config(model=PROFILE_MODEL, condenser_model=HAIKU_MODEL)
    ).create(template)

    assert template.model == TEMPLATE_MODEL
    assert template.usage_id == "runner-agent"
    for configured_llm in (agent.llm, agent.condenser.llm):
        assert configured_llm.api_key == template.api_key
        assert configured_llm.base_url == template.base_url
        assert configured_llm.drop_params is True
    assert agent.llm.usage_id == "runner-agent"


def test_model_override_recomputes_sdk_model_limits():
    template = _template_llm(model="litellm_proxy/gpt-5.4")

    agent = _builder(_config(model="litellm_proxy/gpt-5-mini")).create(template)

    assert template.max_input_tokens == 1_050_000
    assert agent.llm.max_input_tokens == 272_000


def test_condenser_budget_uses_condenser_model():
    agent = _builder(
        _config(model=SONNET_MODEL, condenser_model=HAIKU_MODEL)
    ).create(_template_llm())

    assert agent.condenser.max_tokens == 184_000


@pytest.mark.parametrize("field", ["model", "condenser_model"])
@pytest.mark.parametrize(
    "bad_value",
    [None, True, 7, ["model"], {"name": "model"}, "", "   ", " model"],
)
def test_invalid_profile_model_values_fail_before_agent_construction(
    field: str, bad_value: object
):
    with pytest.raises(RuntimeError, match=field):
        _builder(_config(**{field: bad_value})).create(_template_llm())


@pytest.mark.parametrize("field", ["model", "condenser_model"])
def test_invalid_identity_model_values_fail_before_agent_construction(field: str):
    builder = _builder(_config())
    builder.identity_class = "broken_identity"
    builder.identity_overlay = {field: None}

    with pytest.raises(RuntimeError, match=f"{field}.*broken_identity"):
        builder.create(_template_llm())


def test_missing_model_fields_preserve_existing_behavior():
    template = _template_llm()
    agent = _builder(_config()).create(template)

    assert agent.llm is template
    assert agent.condenser.llm.model == TEMPLATE_MODEL
    assert agent.condenser.llm.usage_id == "condenser"


@pytest.mark.parametrize("identity", [False, True])
def test_odr_inherits_resolved_agent_and_condenser_settings(identity):
    server = {"command": "python", "args": ["mcp_server.py"], "env": {"TAVILY_API_KEY": "search-key"}}
    config = _config(
        model=PROFILE_MODEL, condenser_model=HAIKU_MODEL,
        mcpServers={"odr": server},
    )
    builder = _builder(config)
    if identity:
        builder.identity_overlay = {"model": IDENTITY_MODEL, "condenser_model": SONNET_MODEL}
    agent = builder.create(_template_llm())
    env = agent.mcp_config["mcpServers"]["odr"]["env"]
    assert env == {
        "TAVILY_API_KEY": "search-key",
        "LLM_MODEL": agent.llm.model,
        "LLM_CONDENSER_MODEL": agent.condenser.llm.model,
        "LLM_API_KEY": "test-secret",
        "LLM_BASE_URL": "https://proxy.invalid",
    }
    assert server["env"] == {"TAVILY_API_KEY": "search-key"}


def test_odr_requires_explicit_proxy_connection():
    builder = _builder(_config(mcpServers={"odr": {"command": "python"}}))
    with pytest.raises(RuntimeError, match="LLM_BASE_URL"):
        builder.create(_template_llm().model_copy(update={"base_url": None}))


def test_profile_max_output_tokens_is_inherited_by_the_condenser():
    """Mirrors `model` -> `condenser_model`: the condenser inherits unless overridden."""
    agent = _builder(
        _config(model=PROFILE_MODEL, max_output_tokens=32_000)
    ).create(_template_llm())

    assert agent.llm.max_output_tokens == 32_000
    assert agent.condenser.llm.max_output_tokens == 32_000


def test_condenser_max_output_tokens_applies_to_the_condenser_only():
    agent = _builder(
        _config(model=PROFILE_MODEL, condenser_max_output_tokens=8_000)
    ).create(_template_llm())

    assert agent.condenser.llm.max_output_tokens == 8_000
    assert agent.llm.max_output_tokens != 8_000


def test_condenser_cap_overrides_the_inherited_agent_cap():
    agent = _builder(
        _config(
            model=PROFILE_MODEL,
            condenser_model=HAIKU_MODEL,
            max_output_tokens=32_000,
            condenser_max_output_tokens=8_000,
        )
    ).create(_template_llm())

    assert agent.llm.max_output_tokens == 32_000
    assert agent.condenser.llm.max_output_tokens == 8_000


def test_max_output_tokens_applies_without_a_model_override():
    """The cap must survive even when there is no model change to trigger a rebuild."""
    agent = _builder(_config(max_output_tokens=32_000)).create(_template_llm())

    assert agent.llm.model == TEMPLATE_MODEL
    assert agent.llm.max_output_tokens == 32_000


def test_max_output_tokens_survives_a_model_override():
    """Regression: the rebuild used to discard the cap as a derived field."""
    template = _template_llm(model="litellm_proxy/gpt-5.4")

    agent = _builder(
        _config(model="litellm_proxy/gpt-5-mini", max_output_tokens=32_000)
    ).create(template)

    assert agent.llm.max_output_tokens == 32_000
    assert agent.llm.max_input_tokens == 272_000


def test_identity_overlay_overrides_profile_output_token_caps():
    builder = _builder(
        _config(max_output_tokens=32_000, condenser_max_output_tokens=8_000)
    )
    builder.identity_overlay = {
        "max_output_tokens": 16_000,
        "condenser_max_output_tokens": 4_000,
    }

    agent = builder.create(_template_llm())

    assert agent.llm.max_output_tokens == 16_000
    assert agent.condenser.llm.max_output_tokens == 4_000


def test_absent_max_output_tokens_leaves_sdk_derivation_untouched():
    template = _template_llm()
    agent = _builder(_config(model=PROFILE_MODEL)).create(template)

    assert agent.llm.max_output_tokens == _template_llm(model=PROFILE_MODEL).max_output_tokens


@pytest.mark.parametrize("field", ["max_output_tokens", "condenser_max_output_tokens"])
@pytest.mark.parametrize("bad_value", [None, True, False, 0, -1, "8000", 1.5, [1], {}])
def test_invalid_profile_output_token_caps_fail_before_agent_construction(
    field: str, bad_value: object
):
    with pytest.raises(RuntimeError, match=field):
        _builder(_config(**{field: bad_value})).create(_template_llm())


@pytest.mark.parametrize("field", ["max_output_tokens", "condenser_max_output_tokens"])
def test_invalid_identity_output_token_caps_fail_before_agent_construction(field: str):
    builder = _builder(_config())
    builder.identity_class = "broken_identity"
    builder.identity_overlay = {field: 0}

    with pytest.raises(RuntimeError, match=f"{field}.*broken_identity"):
        builder.create(_template_llm())


def _subagent_config(entries: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "role": "cosolver",
        "cosolver_subagents": entries,
    }


def _capture_subagent_factories(
    monkeypatch: pytest.MonkeyPatch,
    entries: list[dict[str, Any]],
    *,
    inherited_condenser_model: str | None = None,
    custom_factory=None,
):
    entries = [
        {"mcpServers": {}, **entry}
        for entry in entries
    ]
    registered: dict[str, Any] = {}

    def capture_registration(*, name, factory_func, description):
        registered[name] = factory_func

    monkeypatch.setattr(agents_module, "register_agent", capture_registration)
    monkeypatch.setattr(agents_module, "list_registered_tools", lambda: ["delegate"])

    if custom_factory is None:

        def custom_factory(llm, mcp_config, system_prompt_filename, skills=None):
            return Agent(
                llm=llm,
                tools=[],
                agent_context=AgentContext(system_message_suffix=""),
                condenser=agents_module._build_default_condenser(llm),
            )

    register_subagents(
        project_root="/workspace",
        subagent_factory=custom_factory,
        agent_config=_subagent_config(entries),
        role="cosolver",
        package_root=agents_module.Path("/workspace"),
        inherited_condenser_model=inherited_condenser_model,
    )
    return registered


def test_each_subagent_factory_captures_its_own_models(monkeypatch):
    factories = _capture_subagent_factories(
        monkeypatch,
        [
            {"name": "first", "model": PROFILE_MODEL, "condenser_model": HAIKU_MODEL, "system_prompt": "default_prompt.j2"},
            {"name": "second", "model": IDENTITY_MODEL, "condenser_model": SONNET_MODEL, "system_prompt": "default_prompt.j2"},
            {"name": "third", "model": SUBAGENT_MODEL, "system_prompt": "default_prompt.j2"},
        ],
    )

    built = {
        name: factories[name](_template_llm(stream=False))
        for name in reversed(list(factories))
    }

    assert built["first"].llm.model == PROFILE_MODEL
    assert built["first"].condenser.llm.model == HAIKU_MODEL
    assert built["second"].llm.model == IDENTITY_MODEL
    assert built["second"].condenser.llm.model == SONNET_MODEL
    assert built["third"].llm.model == SUBAGENT_MODEL
    assert built["third"].condenser.llm.model == SUBAGENT_MODEL


def test_subagent_entry_output_token_caps_are_applied(monkeypatch):
    factories = _capture_subagent_factories(
        monkeypatch,
        [
            {
                "name": "worker",
                "model": SUBAGENT_MODEL,
                "max_output_tokens": 12_000,
                "condenser_max_output_tokens": 3_000,
                "system_prompt": "default_prompt.j2",
            }
        ],
    )

    worker = factories["worker"](_template_llm(stream=False))

    assert worker.llm.max_output_tokens == 12_000
    assert worker.condenser.llm.max_output_tokens == 3_000


def test_subagent_inherits_parent_condenser_without_mutating_parent(monkeypatch):
    factories = _capture_subagent_factories(
        monkeypatch,
        [{"name": "worker", "model": SUBAGENT_MODEL, "system_prompt": "default_prompt.j2"}],
        inherited_condenser_model=HAIKU_MODEL,
    )
    parent = _template_llm(stream=False)

    worker = factories["worker"](parent)

    assert worker.llm.model == SUBAGENT_MODEL
    assert worker.llm.stream is False
    assert worker.condenser.llm.model == HAIKU_MODEL
    assert parent.model == TEMPLATE_MODEL


def test_odr_subagent_receives_resolved_models(monkeypatch):
    calls = []

    def custom_factory(llm, mcp_config, system_prompt_filename, skills=None):
        calls.append(mcp_config)
        return Agent(llm=llm, tools=[], mcp_config=mcp_config)

    factories = _capture_subagent_factories(
        monkeypatch,
        [{
            "name": "researcher",
            "model": SUBAGENT_MODEL,
            "system_prompt": "default_prompt.j2",
            "mcpServers": {"odr": {"command": "python"}},
        }],
        inherited_condenser_model=HAIKU_MODEL,
        custom_factory=custom_factory,
    )
    researcher = factories["researcher"](_template_llm())
    assert calls[0] == {"mcpServers": {"odr": {"command": "python"}}}
    assert researcher.mcp_config["mcpServers"]["odr"]["env"] == {
        "LLM_MODEL": SUBAGENT_MODEL,
        "LLM_CONDENSER_MODEL": HAIKU_MODEL,
        "LLM_API_KEY": "test-secret",
        "LLM_BASE_URL": "https://proxy.invalid",
    }


@pytest.mark.parametrize(
    ("custom_condenser_model", "entry_overrides", "inherited_model", "expected_model"),
    [
        (SONNET_MODEL, {}, None, SONNET_MODEL),
        (SONNET_MODEL, {"condenser_max_output_tokens": 3000}, None, SONNET_MODEL),
        (SONNET_MODEL, {}, HAIKU_MODEL, HAIKU_MODEL),
        (SONNET_MODEL, {"condenser_model": PROFILE_MODEL}, HAIKU_MODEL, PROFILE_MODEL),
        (None, {}, None, SUBAGENT_MODEL),
    ],
)
def test_odr_uses_returned_subagent_condenser(
    monkeypatch, custom_condenser_model, entry_overrides, inherited_model, expected_model,
):
    created = []

    def custom_factory(llm, mcp_config, system_prompt_filename, skills=None):
        condenser = (
            agents_module._build_default_condenser(llm, custom_condenser_model)
            if custom_condenser_model is not None
            else None
        )
        agent = Agent(
            llm=llm, tools=[], mcp_config=mcp_config, condenser=condenser,
        )
        created.append(agent)
        return agent

    factories = _capture_subagent_factories(
        monkeypatch,
        [{
            "name": "researcher",
            "model": SUBAGENT_MODEL,
            "system_prompt": "default_prompt.j2",
            "mcpServers": {"odr": {"command": "python", "env": {"CUSTOM": "preserved"}}},
            **entry_overrides,
        }],
        inherited_condenser_model=inherited_model,
        custom_factory=custom_factory,
    )
    researcher = factories["researcher"](_template_llm())
    env = researcher.mcp_config["mcpServers"]["odr"]["env"]
    assert env["LLM_MODEL"] == researcher.llm.model
    assert env["LLM_CONDENSER_MODEL"] == expected_model
    if researcher.condenser is not None:
        assert env["LLM_CONDENSER_MODEL"] == researcher.condenser.llm.model
    assert env["CUSTOM"] == "preserved"
    if "condenser_max_output_tokens" in entry_overrides:
        assert researcher.condenser.llm.max_output_tokens == 3000
    assert created[0].mcp_config["mcpServers"]["odr"]["env"] == {"CUSTOM": "preserved"}


def test_custom_factory_signature_and_condenser_are_preserved_without_override(
    monkeypatch,
):
    calls = []

    def custom_factory(llm, mcp_config, system_prompt_filename, skills=None):
        calls.append((llm, mcp_config, system_prompt_filename))
        return Agent(
            llm=llm,
            tools=[],
            condenser=agents_module._build_default_condenser(llm, SONNET_MODEL),
        )

    factories = _capture_subagent_factories(
        monkeypatch,
        [{"name": "worker", "model": SUBAGENT_MODEL, "system_prompt": "default_prompt.j2"}],
        custom_factory=custom_factory,
    )

    worker = factories["worker"](_template_llm(stream=False))

    assert len(calls) == 1
    assert calls[0][0].model == SUBAGENT_MODEL
    assert calls[0][0].stream is False
    assert worker.condenser.llm.model == SONNET_MODEL


def test_condenser_override_preserves_custom_event_threshold(monkeypatch):
    def custom_factory(llm, mcp_config, system_prompt_filename, skills=None):
        condenser = agents_module._build_default_condenser(llm, SONNET_MODEL)
        condenser = condenser.model_copy(update={"max_size": 99})
        return Agent(llm=llm, tools=[], condenser=condenser)

    factories = _capture_subagent_factories(
        monkeypatch,
        [{"name": "worker", "condenser_model": HAIKU_MODEL, "system_prompt": "default_prompt.j2"}],
        custom_factory=custom_factory,
    )

    worker = factories["worker"](_template_llm(stream=False))

    assert worker.condenser.llm.model == HAIKU_MODEL
    assert worker.condenser.max_size == 99
    assert worker.condenser.max_tokens == 184_000


@pytest.mark.parametrize("field", ["model", "condenser_model"])
def test_invalid_later_subagent_entry_registers_nothing(monkeypatch, field):
    registrations = []
    monkeypatch.setattr(
        agents_module,
        "register_agent",
        lambda **kwargs: registrations.append(kwargs),
    )

    with pytest.raises(RuntimeError, match=f"{field}.*broken"):
        register_subagents(
            project_root="/workspace",
            subagent_factory=lambda **kwargs: None,
            agent_config=_subagent_config(
                [
                    {"name": "valid", "model": PROFILE_MODEL, "mcpServers": {}, "system_prompt": "default_prompt.j2"},
                    {"name": "broken", field: None, "mcpServers": {}, "system_prompt": "default_prompt.j2"},
                ]
            ),
            role="cosolver",
            package_root=agents_module.Path("/workspace"),
        )

    assert registrations == []


def test_duplicate_subagent_names_register_nothing(monkeypatch):
    registrations = []
    monkeypatch.setattr(
        agents_module,
        "register_agent",
        lambda **kwargs: registrations.append(kwargs),
    )

    with pytest.raises(RuntimeError, match="Duplicate subagent name"):
        register_subagents(
            project_root="/workspace",
            subagent_factory=lambda **kwargs: None,
            agent_config=_subagent_config(
                [
                    {"name": "worker", "mcpServers": {}, "system_prompt": "default_prompt.j2"},
                    {"name": "worker", "mcpServers": {}, "system_prompt": "default_prompt.j2"},
                ]
            ),
            role="cosolver",
            package_root=agents_module.Path("/workspace"),
        )

    assert registrations == []


@pytest.mark.parametrize(
    "entry, error",
    [
        ({"name": "missing"}, "Missing system_prompt in subagent 'missing'"),
        ({"name": "invalid", "mcpServers": []}, "Invalid mcpServers"),
        (
            {"name": "legacy", "mcpServers": {}, "mcp_profile": "subagents"},
            "Unsupported mcp_profile",
        ),
    ],
)
def test_invalid_subagent_mcp_config_registers_nothing(monkeypatch, entry, error):
    registrations = []
    monkeypatch.setattr(
        agents_module,
        "register_agent",
        lambda **kwargs: registrations.append(kwargs),
    )

    with pytest.raises(RuntimeError, match=error):
        register_subagents(
            project_root="/workspace",
            subagent_factory=lambda **kwargs: None,
            agent_config=_subagent_config([entry]),
            role="cosolver",
            package_root=agents_module.Path("/workspace"),
        )

    assert registrations == []


def test_subagent_factory_receives_its_direct_mcp_servers(monkeypatch):
    calls = []

    def custom_factory(llm, mcp_config, system_prompt_filename, skills=None):
        calls.append(mcp_config)
        return Agent(llm=llm, tools=[])

    factories = _capture_subagent_factories(
        monkeypatch,
        [
            {
                "name": "worker",
                "mcpServers": {
                    "server": {
                        "command": "{project_root}/server.py",
                        "args": ["{workspace_root}", "{ablate_args}"],
                    }
                },
                "system_prompt": "default_prompt.j2",
            }
        ],
        custom_factory=custom_factory,
    )

    factories["worker"](_template_llm())

    assert calls == [
        {
            "mcpServers": {
                "server": {
                    "command": "/workspace/server.py",
                    "args": ["/", ""],
                }
            }
        }
    ]


def test_register_subagents_is_idempotent(monkeypatch):
    from openhands.sdk.subagent import registry as subagent_registry

    monkeypatch.setattr(subagent_registry, "_agent_factories", {})
    config = _subagent_config([
        {"name": "default", "description": "first", "system_prompt": "default_prompt.j2"}
    ])
    register_subagents(
        project_root="/workspace",
        subagent_factory=lambda **kwargs: Agent(llm=kwargs["llm"], tools=[]),
        agent_config=config,
        role="cosolver",
        package_root=agents_module.Path("/workspace"),
    )
    updated = _subagent_config([
        {"name": "default", "description": "second", "system_prompt": "default_prompt.j2"}
    ])
    register_subagents(
        project_root="/workspace",
        subagent_factory=lambda **kwargs: Agent(llm=kwargs["llm"], tools=[]),
        agent_config=updated,
        role="cosolver",
        package_root=agents_module.Path("/workspace"),
    )

    assert subagent_registry._agent_factories["default"].description == "second"