from pathlib import Path

import pytest
import yaml

WORKFLOW = (
    Path(__file__).parents[2]
    / "sciencehands"
    / "team"
    / "scaffold"
    / "workflows"
    / "render_team.yaml"
)


@pytest.mark.parametrize("asset", [
    WORKFLOW,
    WORKFLOW.parents[1] / "install.sh",
    *sorted((WORKFLOW.parents[1] / "scripts").glob("*.py")),
])
def test_shipped_scaffold_has_clean_whitespace(asset: Path) -> None:
    text = asset.read_text(encoding="utf-8")
    assert text.endswith("\n"), str(asset)
    assert not text.endswith("\n\n"), str(asset)
    assert all(line == line.rstrip(" \t") for line in text.splitlines()), str(asset)


def test_render_workflow_uses_default_branch_for_checkout_and_push() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")

    assert (
        "if: ${{ (github.event_name != 'push' || github.ref == format('refs/heads/{0}', "
        "github.event.repository.default_branch)) && github.ref != 'refs/heads/sciencehands/team-setup' }}"
    ) in workflow
    assert "branches: [main]" not in workflow
    assert "  issues:\n    types: [assigned, unassigned, closed, reopened, deleted, transferred]" in workflow
    assert "  create:\n" in workflow
    assert "  delete:\n" in workflow
    assert "  workflow_dispatch:\n" in workflow
    assert "ref: ${{ github.event.repository.default_branch }}" in workflow
    assert (
        workflow.count(
            'git push "$PUSH_URL" "HEAD:${{ github.event.repository.default_branch }}"'
        )
        == 2
    )
    assert (
        workflow.count(
            'git fetch "$PUSH_URL" "${{ github.event.repository.default_branch }}" || true'
        )
        == 2
    )
    assert "github.ref_name" not in workflow

def test_render_workflow_pushes_and_syncs_only_as_the_renderer_app() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    jobs = yaml.safe_load(workflow)["jobs"]["render-team"]
    steps = {s.get("name"): s for s in jobs["steps"]}

    for name in ("Commit generated files", "Commit discussion state if changed"):
        assert steps[name]["env"]["GH_PUSH_TOKEN"] == "${{ steps.render-token.outputs.token }}"
    assert steps["Sync pinned team discussion"]["env"]["GITHUB_TOKEN"] == "${{ steps.render-token.outputs.token }}"
    assert "if" not in steps["Mint renderer token (GitHub App)"]
    require = steps["Require the Team Renderer App"]
    assert require["if"] == "${{ env.HAS_RENDER_APP != 'true' }}" and "exit 1" in require["run"]
    for gone in ("DISCUSSION_TOKEN", "TEAM_RENDER_PUSH_TOKEN"):
        assert gone not in workflow
    assert yaml.safe_load(workflow)["permissions"] == {"contents": "read", "issues": "read"}
