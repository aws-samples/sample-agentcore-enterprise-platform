"""security.vpc_cidr: the platform VPC's address range is configurable.

The default keeps today's 10.0.0.0/16. The use case derives the gateway's
trusted proxies from the range, so changing the VPC needs no second edit.
"""

import base64
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from infra_utils.platform_config import (
    PlatformConfig,
    apply_environment_overrides,
    private_subnet_cidrs,
    public_subnet_cidrs,
    to_env,
)

UC = REPO / "use-cases" / "claude-3p-on-bedrock"
FIXTURES = REPO / "tests" / "fixtures" / "contract"


# ── the setting ───────────────────────────────────────────────────────────────
def test_default_is_todays_range_and_subnets():
    cfg = PlatformConfig.model_validate({})
    assert cfg.security.vpc_cidr == "10.0.0.0/16"
    # The addresses the use case's README and fixtures have always named.
    assert private_subnet_cidrs(cfg.security.vpc_cidr) == ["10.0.2.0/24", "10.0.3.0/24"]


@pytest.mark.parametrize(
    "value",
    ["172.20.0.0/16", "10.200.0.0/16", "192.168.0.0/20", "100.64.0.0/16"],
)
def test_private_ranges_from_a_16_to_a_20_are_accepted(value):
    cfg = PlatformConfig.model_validate({"security": {"vpc_cidr": value}})
    assert cfg.security.vpc_cidr == value


@pytest.mark.parametrize(
    "value, message",
    [
        ("8.8.0.0/16", "not a private range"),
        ("10.0.0.0/8", "/16 to /20"),
        ("10.0.0.0/24", "/16 to /20"),
        ("10.0.1.5/16", "host bits set"),
        ("not-a-cidr", "security.vpc_cidr"),
        ("fd00::/48", "IPv4 only"),
    ],
)
def test_bad_ranges_are_refused_with_the_reason(value, message):
    with pytest.raises(ValidationError, match=message):
        PlatformConfig.model_validate({"security": {"vpc_cidr": value}})


def test_exported_to_the_environment_and_overridable():
    cfg = PlatformConfig.model_validate({"security": {"vpc_cidr": "172.20.0.0/16"}})
    assert to_env(cfg)["VPC_CIDR"] == "172.20.0.0/16"
    out = apply_environment_overrides(cfg, {"VPC_CIDR": "10.200.0.0/16"})
    assert out.security.vpc_cidr == "10.200.0.0/16"
    with pytest.raises(ValueError, match="private range"):
        apply_environment_overrides(cfg, {"VPC_CIDR": "8.8.0.0/16"})


def test_design_plan_names_the_range():
    from infra_utils.platform_config import design_plan

    cfg = PlatformConfig.model_validate(
        {"security": {"networking": True, "vpc_cidr": "172.20.0.0/16"}}
    )
    assert "Network: VPC 172.20.0.0/16" in design_plan(cfg)
    assert "Network: VPC" not in "\n".join(design_plan(PlatformConfig()))


# ── the subnet helper matches what CDK really creates ─────────────────────────
def _private_subnets(
    vpc_cidr: str, azs: list[str] | None, kind: str = "Private"
) -> list[str]:
    cdk = pytest.importorskip("aws_cdk")
    from aws_cdk.assertions import Template

    from stacks.networking_stack import NetworkingStack

    app = cdk.App()
    stack = NetworkingStack(
        app,
        "n",
        project_name="p",
        environment="e",
        vpc_cidr=vpc_cidr,
        availability_zones=azs,
        env=cdk.Environment(account="111111111111", region="us-east-1"),
    )
    subnets = Template.from_stack(stack).find_resources("AWS::EC2::Subnet")
    named = sorted(
        (lid, r["Properties"]["CidrBlock"])
        for lid, r in subnets.items()
        if f"{kind}Subnet" in lid
    )
    return [cidr for _, cidr in named]


@pytest.mark.parametrize(
    "vpc_cidr, azs",
    [
        ("10.0.0.0/16", None),
        ("172.20.0.0/16", None),
        ("192.168.16.0/20", None),
        ("10.200.0.0/16", ["us-east-1a", "us-east-1b", "us-east-1c"]),
    ],
)
def test_private_subnet_helper_matches_the_synthesized_network_stack(vpc_cidr, azs):
    n = len(azs) if azs else 2
    assert sorted(private_subnet_cidrs(vpc_cidr, n)) == sorted(
        _private_subnets(vpc_cidr, azs)
    )
    assert sorted(public_subnet_cidrs(vpc_cidr, n)) == sorted(
        _private_subnets(vpc_cidr, azs, "Public")
    )


def test_a_range_too_small_for_the_zones_is_an_error():
    with pytest.raises(ValueError, match="too small"):
        private_subnet_cidrs("10.0.0.0/20", 9)


# ── the use case ──────────────────────────────────────────────────────────────
def _stack_module():
    spec = importlib.util.spec_from_file_location("c3p_stack_vpc", UC / "stack.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _placeholders(monkeypatch):
    monkeypatch.setenv("PLATFORM_ALLOW_PLACEHOLDERS", "1")


def _raw(**patch) -> dict:
    raw = yaml.safe_load((FIXTURES / "claude-3p-on-bedrock.yaml").read_text())
    block = raw["use_cases"]["claude-3p-on-bedrock"]
    block.update(patch)
    return block


def _gateway_yaml(stack) -> dict:
    from aws_cdk.assertions import Template

    t = Template.from_stack(stack)
    task = next(iter(t.find_resources("AWS::ECS::TaskDefinition").values()))
    writer = next(
        c for c in task["Properties"]["ContainerDefinitions"] if c["Name"] == "config"
    )
    b64 = next(
        e["Value"] for e in writer["Environment"] if e["Name"] == "GATEWAY_YAML_B64"
    )
    return yaml.safe_load(base64.b64decode(b64))


def _build(raw: dict, vpc_cidr: str):
    cdk = pytest.importorskip("aws_cdk")
    env = cdk.Environment(account="111111111111", region="us-east-1")
    app = cdk.App()
    cdk.Stack(app, "p-e-gateway", env=env)
    ctx = {
        "project": "p",
        "environment": "e",
        "prefix": "p-e",
        "ssm_prefix": "/p/e",
        "region": "us-east-1",
        "cdk_env": env,
        "vpc_cidr": vpc_cidr,
        "private_subnet_cidrs": private_subnet_cidrs(vpc_cidr),
        "public_subnet_cidrs": public_subnet_cidrs(vpc_cidr),
    }
    _stack_module().build(app, ctx, raw)
    return app.node.find_child("p-e-uc-claude-3p-on-bedrock")


def test_trusted_proxies_follow_the_vpc_range():
    raw = _raw(client_cidrs=["192.168.0.0/22"])
    raw.pop("trusted_proxies")
    doc = _gateway_yaml(_build(raw, "172.20.0.0/16"))
    assert doc["listen"]["trusted_proxies"] == ["172.20.2.0/24", "172.20.3.0/24"]


def test_explicit_trusted_proxies_inside_the_vpc_are_kept():
    raw = _raw(client_cidrs=["192.168.0.0/22"], trusted_proxies=["172.20.2.0/24"])
    doc = _gateway_yaml(_build(raw, "172.20.0.0/16"))
    assert doc["listen"]["trusted_proxies"] == ["172.20.2.0/24"]


def test_stale_trusted_proxies_outside_the_new_range_are_refused():
    pytest.importorskip("aws_cdk")
    raw = _raw(
        client_cidrs=["192.168.0.0/22"]
    )  # the fixture's 10.0.2.0/24, 10.0.3.0/24
    with pytest.raises(ValueError, match=r"trusted_proxies 10\.0\.2\.0/24 is outside"):
        _build(raw, "172.20.0.0/16")


def test_client_networks_overlapping_the_vpc_are_refused_with_the_fix():
    pytest.importorskip("aws_cdk")
    raw = _raw(client_cidrs=["172.16.0.0/12"])  # a corporate range containing the VPC
    raw.pop("trusted_proxies")
    with pytest.raises(ValueError, match=r"overlaps the platform VPC 172\.20\.0\.0/16"):
        _build(raw, "172.20.0.0/16")


def test_a_client_in_a_public_subnet_is_accepted():
    # A test desktop or bastion in the VPC's public subnet reaches the internal ALB
    # directly: no VPN. The ALB security group then admits that subnet.
    pytest.importorskip("aws_cdk")
    from aws_cdk.assertions import Template

    raw = _raw(client_cidrs=["172.20.0.0/24", "192.168.0.0/22"])
    raw.pop("trusted_proxies")
    resources = Template.from_stack(_build(raw, "172.20.0.0/16")).to_json()["Resources"]
    cidrs = {
        rule.get("CidrIp")
        for r in resources.values()
        if r["Type"] == "AWS::EC2::SecurityGroup"
        for rule in r["Properties"].get("SecurityGroupIngress", [])
        if rule.get("FromPort") == 443
    }
    assert {"172.20.0.0/24", "192.168.0.0/22"} <= cidrs


@pytest.mark.parametrize(
    "client, message",
    [
        ("172.20.2.0/24", r"private subnets \['172\.20\.2\.0/24'\]"),
        ("172.20.0.0/16", "private subnets"),
        ("172.20.100.0/24", "routes its whole range locally"),
        ("172.16.0.0/12", "routes its whole range locally"),
    ],
)
def test_clients_that_cannot_work_are_refused(client, message):
    pytest.importorskip("aws_cdk")
    raw = _raw(client_cidrs=[client])
    raw.pop("trusted_proxies")
    with pytest.raises(ValueError, match=message):
        _build(raw, "172.20.0.0/16")


def test_without_a_platform_network_nothing_changes():
    # A deployment with no networking stack passes no vpc_cidr: the use case's own
    # rules apply, as before.
    mod = _stack_module()
    cfg = mod.gc.load(_raw())
    assert mod.platform_network_errors(cfg, {}) == []


# ── the whole app ─────────────────────────────────────────────────────────────
def _synth_app(tmp_path, fixture: str) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "PLATFORM_CONFIG": str(FIXTURES / fixture),
        "PLATFORM_ALLOW_PLACEHOLDERS": "1",
        "AGENTCORE_SKIP_AZ_PINNING": "1",
        "CDK_DEFAULT_ACCOUNT": "111111111111",
        "CDK_DEFAULT_REGION": "us-east-1",
        "CDK_OUTDIR": str(tmp_path),
        "JSII_SILENCE_WARNING_UNTESTED_NODE_VERSION": "1",
    }
    return subprocess.run(
        [sys.executable, "app.py"],
        check=False,
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
    )


def test_app_builds_the_vpc_and_the_use_case_in_the_configured_range(tmp_path):
    pytest.importorskip("aws_cdk")
    done = _synth_app(tmp_path, "claude-3p-on-bedrock-vpc-cidr.yaml")
    assert done.returncode == 0, done.stderr[-800:]
    arts = json.loads((tmp_path / "manifest.json").read_text())["artifacts"]
    net = json.loads(
        (
            tmp_path
            / arts["agentcore-workshop-dev-networking"]["properties"]["templateFile"]
        ).read_text()
    )
    vpc = next(r for r in net["Resources"].values() if r["Type"] == "AWS::EC2::VPC")
    assert vpc["Properties"]["CidrBlock"] == "172.20.0.0/16"


def test_app_refuses_client_networks_inside_the_vpc(tmp_path):
    pytest.importorskip("aws_cdk")
    bad = tmp_path / "bad.yaml"
    cfg = yaml.safe_load((FIXTURES / "claude-3p-on-bedrock-vpc-cidr.yaml").read_text())
    cfg["use_cases"]["claude-3p-on-bedrock"]["client_cidrs"] = [
        "172.20.8.0/22"
    ]  # unused space
    bad.write_text(yaml.safe_dump(cfg))
    env = {
        **os.environ,
        "PLATFORM_CONFIG": str(bad),
        "PLATFORM_ALLOW_PLACEHOLDERS": "1",
        "AGENTCORE_SKIP_AZ_PINNING": "1",
        "CDK_DEFAULT_ACCOUNT": "111111111111",
        "CDK_DEFAULT_REGION": "us-east-1",
        "CDK_OUTDIR": str(tmp_path / "out"),
        "JSII_SILENCE_WARNING_UNTESTED_NODE_VERSION": "1",
    }
    done = subprocess.run(
        [sys.executable, "app.py"],
        check=False,
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
    )
    assert done.returncode != 0
    assert "overlaps the platform VPC 172.20.0.0/16" in done.stderr


# ── security.client_subnets: a subnet behind the NAT for in-VPC clients ───────
def _network_template(vpc_cidr="172.20.0.0/16", client_subnets=False, azs=None):
    cdk = pytest.importorskip("aws_cdk")
    from aws_cdk.assertions import Template

    from stacks.networking_stack import NetworkingStack

    app = cdk.App()
    stack = NetworkingStack(
        app,
        "n",
        project_name="p",
        environment="e",
        vpc_cidr=vpc_cidr,
        enable_vpc_endpoints=True,
        availability_zones=azs,
        client_subnets=client_subnets,
        env=cdk.Environment(account="111111111111", region="us-east-1"),
    )
    return stack, Template.from_stack(stack).to_json()


def test_client_subnets_setting_needs_networking():
    with pytest.raises(ValidationError, match="security.networking: true"):
        PlatformConfig.model_validate({"security": {"client_subnets": True}})
    cfg = PlatformConfig.model_validate(
        {"security": {"networking": True, "client_subnets": True}}
    )
    assert to_env(cfg)["ENABLE_CLIENT_SUBNETS"] == "true"


@pytest.mark.parametrize("azs", [None, ["us-east-1a", "us-east-1b", "us-east-1c"]])
def test_client_subnets_sit_after_public_and_private_behind_the_nat(azs):
    from infra_utils.platform_config import client_subnet_cidrs

    _, off = _network_template(azs=azs)
    _, on = _network_template(client_subnets=True, azs=azs)
    n = len(azs) if azs else 2
    res = on["Resources"]
    subnets = {
        k: r["Properties"] for k, r in res.items() if r["Type"] == "AWS::EC2::Subnet"
    }
    clients = {k: p for k, p in subnets.items() if "ClientsSubnet" in k}
    assert sorted(p["CidrBlock"] for p in clients.values()) == sorted(
        client_subnet_cidrs("172.20.0.0/16", n)
    )
    assert not any(p.get("MapPublicIpOnLaunch") for p in clients.values())
    # The Public and Private subnets keep their ranges and logical ids.
    before = {
        k: r["Properties"]["CidrBlock"]
        for k, r in off["Resources"].items()
        if r["Type"] == "AWS::EC2::Subnet"
    }
    assert {k: subnets[k]["CidrBlock"] for k in before} == before
    # Each Clients subnet's default route goes to a NAT gateway, never the IGW.
    routes = [
        r["Properties"]
        for k, r in res.items()
        if r["Type"] == "AWS::EC2::Route" and "ClientsSubnet" in k
    ]
    assert len(routes) == n
    assert all("NatGatewayId" in r and "GatewayId" not in r for r in routes)


def test_runtimes_endpoints_and_published_ids_stay_on_the_private_subnets():
    # The Clients subnets share the Private subnets' CDK type; every selection must
    # name the group, or the runtimes, the endpoints and the use case's ALB (placed
    # from networking/private-subnet-ids) would land in a Clients subnet.
    _, off = _network_template()
    stack, on = _network_template(client_subnets=True)

    def endpoint_subnets(t):
        return {
            k: r["Properties"].get("SubnetIds")
            for k, r in t["Resources"].items()
            if r["Type"] == "AWS::EC2::VPCEndpoint"
        }

    assert endpoint_subnets(on) == endpoint_subnets(off)
    private_ids = stack.resolve(stack.private_subnet_ids)
    assert all("PrivateSubnet" in json.dumps(i) for i in private_ids)
    params = {
        r["Properties"]["Name"]: json.dumps(r["Properties"]["Value"])
        for r in on["Resources"].values()
        if r["Type"] == "AWS::SSM::Parameter"
    }
    assert "ClientsSubnet" not in params["/p/e/networking/private-subnet-ids"]
    assert "ClientsSubnet" in params["/p/e/networking/client-subnet-ids"]
    assert "/p/e/networking/client-subnet-ids" not in {
        r["Properties"]["Name"]
        for r in off["Resources"].values()
        if r["Type"] == "AWS::SSM::Parameter"
    }


def test_a_client_in_a_client_subnet_is_accepted_by_the_use_case():
    pytest.importorskip("aws_cdk")
    from infra_utils.platform_config import client_subnet_cidrs

    cdk = pytest.importorskip("aws_cdk")
    vpc = "172.20.0.0/16"
    clients = client_subnet_cidrs(vpc)
    raw = _raw(client_cidrs=[clients[0]])
    raw.pop("trusted_proxies")
    env = cdk.Environment(account="111111111111", region="us-east-1")
    app = cdk.App()
    cdk.Stack(app, "p-e-gateway", env=env)
    ctx = {
        "project": "p",
        "environment": "e",
        "prefix": "p-e",
        "ssm_prefix": "/p/e",
        "region": "us-east-1",
        "cdk_env": env,
        "vpc_cidr": vpc,
        "private_subnet_cidrs": private_subnet_cidrs(vpc),
        "public_subnet_cidrs": public_subnet_cidrs(vpc),
        "client_subnet_cidrs": clients,
    }
    _stack_module().build(app, ctx, raw)  # accepted
    # Without the Clients subnets that range is unused VPC space: refused.
    ctx["client_subnet_cidrs"] = []
    with pytest.raises(ValueError, match="routes its whole range locally"):
        _stack_module().build(cdk.App(), ctx, raw)
