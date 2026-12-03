"""deployment.footprint: use-cases deploys a use case without the agent platform.

The contract (expected_stacks) is what deploy plans, verify and destroy read;
check-contract.sh proves it matches app.py's synth for the two fixtures below.
"""

import sys
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

from verify import checks_for

from infra_utils.platform_config import (
    PlatformConfig,
    discover_use_cases,
    production_controls_in_scope,
)

FIXTURES = REPO / "tests" / "fixtures" / "contract"
UC = "claude-3p-on-bedrock"


def load(name: str, **patch) -> PlatformConfig:
    raw = yaml.safe_load((FIXTURES / name).read_text())
    for dotted, value in patch.items():
        node = raw
        *path, last = dotted.split(".")
        for part in path:
            node = node.setdefault(part, {})
        if value is None:
            node.pop(last, None)
        else:
            node[last] = value
    return PlatformConfig.model_validate(raw)


@pytest.fixture(autouse=True)
def _placeholders(monkeypatch):
    monkeypatch.setenv("PLATFORM_ALLOW_PLACEHOLDERS", "1")


def test_use_case_alone_is_networking_plus_its_stack():
    cfg = load("claude-3p-on-bedrock-standalone.yaml")
    assert cfg.expected_stacks() == [
        "agentcore-workshop-dev-networking",
        f"agentcore-workshop-dev-uc-{UC}",
    ]


def test_agentcore_tools_adds_the_gateway_and_its_auth_stack_only():
    cfg = load("claude-3p-on-bedrock-standalone-tools.yaml")
    assert cfg.expected_stacks() == [
        "agentcore-workshop-dev-networking",
        "agentcore-workshop-dev-auth",
        "agentcore-workshop-dev-gateway",
        f"agentcore-workshop-dev-uc-{UC}",
    ]


def test_no_agent_stacks_in_a_use_case_footprint():
    for name in (
        "claude-3p-on-bedrock-standalone.yaml",
        "claude-3p-on-bedrock-standalone-tools.yaml",
    ):
        joined = " ".join(load(name).expected_stacks())
        for gone in ("identity", "memory", "runtime", "observability"):
            assert gone not in joined


def test_gateway_has_no_sample_tool_in_a_use_case_footprint():
    # The platform default ships the sample-tool Lambda; with no agents there is
    # nobody to demo it to, so the gateway carries web search only.
    assert load("claude-3p-on-bedrock-standalone-tools.yaml").gateway.tools == []
    assert load("claude-3p-on-bedrock.yaml").gateway.tools == ["sample-tool"]


def test_platform_footprint_is_unchanged():
    cfg = load("claude-3p-on-bedrock.yaml")
    assert cfg.deployment.footprint == "platform"
    assert len(cfg.expected_stacks()) == 8


def test_manifest_requires_when_picks_up_the_gateway_from_the_config_block():
    m = discover_use_cases()[UC]
    assert m.required_stacks({}) == {"networking"}
    assert m.required_stacks({"agentcore_tools": {"client_id": "x"}}) == {
        "networking",
        "gateway",
    }


@pytest.mark.parametrize(
    "patch, expect",
    [
        ({"use_cases": {}}, "enable one under use_cases"),
        ({"security.networking": False}, "security.networking: true"),
        (
            {
                "deployment.strategy": "federated",
                "deployment.workload_accounts": ["222222222222"],
            },
            "one account",
        ),
    ],
)
def test_use_case_footprint_refuses_an_incomplete_file(patch, expect):
    with pytest.raises(ValidationError) as e:
        load("claude-3p-on-bedrock-standalone.yaml", **patch)
    assert expect in str(e.value)


def test_gateway_needs_a_tool():
    with pytest.raises(ValidationError) as e:
        load(
            "claude-3p-on-bedrock-standalone-tools.yaml",
            **{"gateway.web_search": "off"},
        )
    assert "no tools" in str(e.value)


def test_production_controls_in_scope():
    assert production_controls_in_scope("platform", False) is None
    bare = production_controls_in_scope("use-cases", False)
    assert "security.networking" in bare
    assert "agents.model_id" not in bare and "observability.alarms" not in bare
    with_gateway = production_controls_in_scope("use-cases", True)
    assert "security.cedar.enabled" in with_gateway and "identity.idp" in with_gateway


def test_production_gate_only_asks_for_what_is_deployed():
    base = {
        "deployment.mode": "production",
        "security.cloudtrail_alerting": True,
        "security.org_id": "o-abcdefghij",
    }
    # No agents or observability: guardrails, model allow-list and alarms are not required.
    cfg = load("claude-3p-on-bedrock-standalone.yaml", **base)
    assert cfg.deployment.mode == "production"
    assert "agentcore-workshop-dev-security" in cfg.expected_stacks()
    # The same file on the platform footprint is refused for them.
    with pytest.raises(ValidationError) as e:
        load(
            "claude-3p-on-bedrock-standalone.yaml",
            **base,
            **{"deployment.footprint": "platform"},
        )
    assert "agents.allowed_models" in str(e.value)


def test_verify_skips_agent_checks_without_agents():
    cfg = load("claude-3p-on-bedrock-standalone-tools.yaml")
    prefix = "agentcore-workshop-dev-"
    suffixes = {s.removeprefix(prefix) for s in cfg.expected_stacks()}
    got = [
        n
        for n, _ in checks_for(suffixes, "orchestrator", True, True, [UC], agents=False)
    ]
    assert got == ["identity", "gateway", f"use case {UC}"]


STANDALONE_EXAMPLE = (
    REPO / "use-cases" / UC / "docs" / "platform.standalone.example.yaml"
)


def _uncommented(text: str) -> str:
    """The example with its OPTIONAL blocks switched on (what a reader does by hand)."""
    out, optional = [], False
    for line in text.splitlines():
        if line.startswith("# ── OPTIONAL"):
            optional = True
        elif line.startswith("# ── Claude Code"):
            optional = False
        if (
            optional
            and line.startswith("# ")
            and not line.startswith(("# ──", "# Entra"))
        ):
            line = line[2:]
        elif line.startswith(("    # agentcore_tools:", "    #   client_id:")):
            line = "    " + line[6:]
        out.append(line)
    return "\n".join(out) + "\n"


def test_standalone_example_is_the_use_case_alone():
    cfg = PlatformConfig.model_validate(yaml.safe_load(STANDALONE_EXAMPLE.read_text()))
    assert cfg.deployment.footprint == "use-cases"
    assert cfg.expected_stacks() == [
        "agentcore-workshop-dev-networking",
        f"agentcore-workshop-dev-uc-{UC}",
    ]


def test_standalone_example_with_its_optional_blocks_adds_the_gateway():
    raw = yaml.safe_load(_uncommented(STANDALONE_EXAMPLE.read_text()))
    assert raw["use_cases"][UC]["agentcore_tools"]["client_id"]
    cfg = PlatformConfig.model_validate(raw)
    assert [
        s.removeprefix("agentcore-workshop-dev-") for s in cfg.expected_stacks()
    ] == [
        "networking",
        "auth",
        "gateway",
        f"uc-{UC}",
    ]
