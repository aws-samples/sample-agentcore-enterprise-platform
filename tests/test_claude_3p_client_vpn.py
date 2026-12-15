"""claude-3p-on-bedrock: client_vpn_access admits the platform's Client VPN users."""

import importlib.util
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
UC = REPO / "use-cases" / "claude-3p-on-bedrock"
FIXTURE = REPO / "tests" / "fixtures" / "contract" / "claude-3p-on-bedrock.yaml"
CLIENTS = ["10.0.4.0/24", "10.0.5.0/24"]


def _load(name: str, path: Path):
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


@pytest.fixture(autouse=True)
def _placeholders(monkeypatch):
    # The contract fixture uses example values, like CI.
    monkeypatch.setenv("PLATFORM_ALLOW_PLACEHOLDERS", "1")


def _raw(**extra) -> dict:
    raw = yaml.safe_load(FIXTURE.read_text())["use_cases"]["claude-3p-on-bedrock"]
    raw.update(extra)
    return raw


def _gc():
    return _load("use_case_claude_3p_on_bedrock_config", UC / "gateway" / "config.py")


# ── config ────────────────────────────────────────────────────────────────
def test_client_vpn_access_is_off_by_default_and_independent_of_client_cidrs():
    gc = _gc()
    assert gc.load(_raw()).client_vpn_access is False
    # client_cidrs stays required whether or not Client VPN users are admitted.
    with pytest.raises(ValueError, match="client_cidrs"):
        gc.load(_raw(client_cidrs=[], client_vpn_access=True))
    cfg = gc.load(_raw(client_cidrs=["172.16.0.0/16"], client_vpn_access=True))
    assert cfg.client_vpn_access and cfg.client_cidrs == ["172.16.0.0/16"]


def test_gateway_allow_list_adds_the_clients_subnets_vpn_users_arrive_from():
    gc = _gc()
    cfg = gc.load(
        _raw(
            client_cidrs=["172.16.0.0/16"],
            client_vpn_access=True,
            gateway_ip_allowlist=True,
            trusted_proxies=["10.0.2.0/24", "10.0.3.0/24"],
        )
    )
    doc = yaml.safe_load(gc.render_gateway_yaml(cfg, "us-east-1", tuple(CLIENTS)))
    assert doc["access_control"]["allow_cidrs"] == ["172.16.0.0/16", *CLIENTS]
    plain = yaml.safe_load(gc.render_gateway_yaml(cfg, "us-east-1"))
    assert plain["access_control"]["allow_cidrs"] == ["172.16.0.0/16"]


# ── stack ─────────────────────────────────────────────────────────────────
def _build(raw: dict, *, client_vpn: bool, vpn_cidr: str = ""):
    cdk = pytest.importorskip("aws_cdk")
    from aws_cdk.assertions import Template

    sys.path.insert(0, str(REPO))
    mod = _load("c3p_stack_client_vpn", UC / "stack.py")
    app = cdk.App()
    env = cdk.Environment(account="111111111111", region="us-east-1")
    cdk.Stack(app, "p-e-gateway", env=env)
    ctx = {
        "project": "p",
        "environment": "e",
        "prefix": "p-e",
        "ssm_prefix": "/p/e",
        "region": "us-east-1",
        "cdk_env": env,
        "vpc_cidr": "10.0.0.0/16",
        "private_subnet_cidrs": ["10.0.2.0/24", "10.0.3.0/24"],
        "public_subnet_cidrs": ["10.0.0.0/24", "10.0.1.0/24"],
        "client_subnet_cidrs": CLIENTS,
        "client_vpn": client_vpn,
        "client_vpn_cidr": vpn_cidr,
    }
    mod.build(app, ctx, raw)
    stack = app.node.find_child("p-e-uc-claude-3p-on-bedrock")
    return Template.from_stack(stack).to_json()


def _alb_ingress(t: dict) -> list[dict]:
    rules = []
    for r in t["Resources"].values():
        p = r["Properties"]
        if r["Type"] == "AWS::EC2::SecurityGroup" and "ALB" in p.get(
            "GroupDescription", ""
        ):
            rules += p.get("SecurityGroupIngress", [])
        if r["Type"] == "AWS::EC2::SecurityGroupIngress" and p.get("FromPort") == 443:
            rules.append(p)
    return rules


def test_alb_admits_the_vpn_security_group_from_ssm_not_the_clients_subnets():
    t = _build(_raw(client_vpn_access=True), client_vpn=True)
    rules = _alb_ingress(t)
    vpn = [r for r in rules if r.get("Description") == "Client VPN users"]
    assert len(vpn) == 1 and "SourceSecurityGroupId" in vpn[0]
    params = [
        p["Default"]
        for p in t.get("Parameters", {}).values()
        if p.get("Type", "").startswith("AWS::SSM::Parameter::Value")
    ]
    assert "/p/e/networking/client-vpn/security-group-id" in params
    assert not [r for r in rules if r.get("CidrIp") in CLIENTS]
    # And the matching egress on the VPN's group, so its users can get there.
    (egress,) = [
        r["Properties"]
        for r in t["Resources"].values()
        if r["Type"] == "AWS::EC2::SecurityGroupEgress"
        and "Client VPN users" in r["Properties"].get("Description", "")
    ]
    assert egress["FromPort"] == egress["ToPort"] == 443
    assert "Ref" in egress["GroupId"]  # the SSM-resolved VPN group id
    assert "Fn::GetAtt" in egress["DestinationSecurityGroupId"]  # this ALB's group
    # The client_cidrs rules are unchanged next to it.
    listed = _raw()["client_cidrs"]
    assert sorted(r["CidrIp"] for r in rules if "CidrIp" in r) == sorted(listed)


def test_without_client_vpn_access_nothing_vpn_related_is_added():
    t = _build(_raw(), client_vpn=True)
    assert not [
        r for r in _alb_ingress(t) if r.get("Description") == "Client VPN users"
    ]


def test_client_vpn_access_without_a_platform_vpn_fails_at_synth():
    with pytest.raises(ValueError, match="add security.client_vpn"):
        _build(_raw(client_vpn_access=True), client_vpn=False)


@pytest.mark.parametrize("access", [True, False])
def test_client_cidrs_must_not_overlap_the_vpn_pool(access):
    # Checked whenever the platform has a VPN: a laptop on that corporate network
    # would get a VPN address it already routes locally.
    with pytest.raises(ValueError, match="overlaps security.client_vpn.client_cidr"):
        _build(
            _raw(client_cidrs=["10.200.0.0/16"], client_vpn_access=access),
            client_vpn=True,
            vpn_cidr="10.200.0.0/22",
        )
    _build(_raw(client_vpn_access=access), client_vpn=True, vpn_cidr="10.200.0.0/22")
