
# OpenHands agent-server base, mirrored to the org registry so anyone with repo
# write access can rebuild it. Override with --build-arg BASE_IMAGE=... if needed.
ARG BASE_IMAGE=ghcr.io/nlr-theseus/agent-server-source:bde31c4-1.11.5-multiplatform-source
FROM ${BASE_IMAGE}

# Links the published package to the repo, so the package can inherit the
# repo's access settings on ghcr.io.
LABEL org.opencontainers.image.source=https://github.com/NLR-Theseus/sciencehands

USER root

# --- Go + gh-sub-issue extension ---
RUN set -eux; \
    apt-get update; \
    apt-get install -y golang-go; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*

ENV GOPROXY=direct \
    GOSUMDB=off \
    GO111MODULE=on \
    GOINSECURE="golang.org,gopkg.in,github.com"

RUN git config --global http.sslVerify false && \
    mkdir -p /usr/local/share/gh-extensions-source && \
    cd /usr/local/share/gh-extensions-source && \
    rm -rf gh-sub-issue && \
    git clone https://github.com/yahsan2/gh-sub-issue.git && \
    cd gh-sub-issue && \
    go build -o gh-sub-issue && \
    chmod +x gh-sub-issue && \
    chmod -R 755 /usr/local/share/gh-extensions-source && \
    git config --global --unset http.sslVerify

# --- Install sciencehands into the agent-server venv ---
# docker/requirements.txt is the whole resolved set for ScienceHands, ODR and
# the HPC MCP server (regenerate it with docker/lock-requirements.sh), so
# every package is installed at its locked version with --no-deps and nothing
# is re-resolved here. pip check then fails the build if anything left over
# from the base image conflicts, and the import smoke test catches FastMCP/MCP
# combinations that install cleanly but break at import time.
RUN rm -rf /tmp/sciencehands
COPY . /tmp/sciencehands
RUN /agent-server/.venv/bin/pip install --no-cache-dir --no-deps -r /tmp/sciencehands/docker/requirements.txt && \
    /agent-server/.venv/bin/pip install --no-cache-dir --no-deps /tmp/sciencehands/thes_mcp/third_party/odr && \
    /agent-server/.venv/bin/pip install --no-cache-dir --no-deps -e /tmp/sciencehands && \
    /agent-server/.venv/bin/pip check && \
    /agent-server/.venv/bin/python -c "import fastmcp, openhands.sdk, sciencehands, open_deep_research, sfapi_client, paramiko; from mcp.server.lowlevel.server import request_ctx; print('import smoke test ok: fastmcp', fastmcp.__version__)"

# Patch openhands MCP tool timeout to be configurable via MCP_TOOL_TIMEOUT_SECONDS
# (default in upstream is 300s, which is too short for long-running tools like ODR).
RUN OH_TOOL_PY="$(/agent-server/.venv/bin/python -c 'import openhands.sdk.mcp.tool as m, inspect; print(inspect.getfile(m))')" && \
    sed -i 's|^MCP_TOOL_TIMEOUT_SECONDS = 300$|import os as _os_mcp_timeout\nMCP_TOOL_TIMEOUT_SECONDS = int(_os_mcp_timeout.environ.get("MCP_TOOL_TIMEOUT_SECONDS", "3600"))|' "$OH_TOOL_PY" && \
    /agent-server/.venv/bin/python -c "import openhands.sdk.mcp.tool as m; assert m.MCP_TOOL_TIMEOUT_SECONDS >= 300, m.MCP_TOOL_TIMEOUT_SECONDS; print('MCP_TOOL_TIMEOUT_SECONDS patched, default =', m.MCP_TOOL_TIMEOUT_SECONDS)"

# Extend the delegated sub-agent working budget + DISABLE stuck-detection (user-authorized "extend
# sub-agent working longer"). Turning
# it OFF lets the worker use its full 1500-iteration budget to finish the setup/repair and emit its
# report.
# max_children: the cosolver's delegate manager caps distinct spawned sub-agents at 5 by default. Our workflow
# is architect+worker+analyst+judge (4/5), leaving no room for a genuine fresh-instance re-spawn on repair (the
# #25 "agent limit (5/5)" stall). Raise to 32 (user-requested headroom: the 8-cap blocked re-verification +
# ml_scientist spawn on #92). The EFFECTIVE default is definition.py's parameter
# (passed into DelegateExecutor), so patch BOTH definition.py and impl.py.
RUN DELEGATE_PY="$(/agent-server/.venv/bin/python -c 'import openhands.tools.delegate.impl as m, inspect; print(inspect.getfile(m))')" && \
    DEFN_PY="$(/agent-server/.venv/bin/python -c 'import openhands.tools.delegate.definition as m, inspect; print(inspect.getfile(m))')" && \
    sed -i '/visualizer=sub_visualizer,/a\                    max_iteration_per_run=1500,' "$DELEGATE_PY" && \
    sed -i '/visualizer=sub_visualizer,/a\                    stuck_detection=False,' "$DELEGATE_PY" && \
    sed -i 's/max_children: int = 5/max_children: int = 32/' "$DELEGATE_PY" && \
    sed -i 's/max_children: int = 5/max_children: int = 32/' "$DEFN_PY" && \
    grep -q 'max_iteration_per_run=1500' "$DELEGATE_PY" && \
    grep -q 'stuck_detection=False' "$DELEGATE_PY" && \
    grep -q 'max_children: int = 32' "$DELEGATE_PY" && \
    grep -q 'max_children: int = 32' "$DEFN_PY" && \
    /agent-server/.venv/bin/python -c "import openhands.tools.delegate.impl, openhands.tools.delegate.definition" && \
    echo "delegate sub-agent patched: max_iteration_per_run=1500, stuck_detection=False, max_children=32"

# Prompt caching for the Claude 5 family.
# Enables OpenHands to recognize Bedrock/Litellm cache support and send the right markers automatically.
RUN FEATURES_PY="$(/agent-server/.venv/bin/python -c 'import openhands.sdk.llm.utils.model_features as m, inspect; print(inspect.getfile(m))')" && \
    sed -i '/^PROMPT_CACHE_MODELS: list\[str\] = \[/a\    "claude-sonnet-5",\n    "claude-opus-5",\n    "claude-haiku-5",' "$FEATURES_PY" && \
    grep -q '"claude-sonnet-5",' "$FEATURES_PY" && \
    grep -q '"claude-opus-5",' "$FEATURES_PY" && \
    grep -q '"claude-haiku-5",' "$FEATURES_PY" && \
    /agent-server/.venv/bin/python -c "from openhands.sdk.llm.utils.model_features import get_features; \
assert get_features('litellm_proxy/us.anthropic.claude-sonnet-5').supports_prompt_cache, 'sonnet-5 still uncached'; \
assert get_features('litellm_proxy/us.anthropic.claude-opus-5').supports_prompt_cache, 'opus-5 still uncached'; \
assert get_features('litellm_proxy/us.anthropic.claude-haiku-5').supports_prompt_cache, 'haiku-5 still uncached'; \
assert get_features('claude-sonnet-4-5').supports_prompt_cache, 'regression: 4-5 broke'" && \
    echo "prompt caching patched: Claude 5 models added to PROMPT_CACHE_MODELS"


USER openhands
ENTRYPOINT ["/agent-server/.venv/bin/python", "-m", "sciencehands.agent_server_entry"]
