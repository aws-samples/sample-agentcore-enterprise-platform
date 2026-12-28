"""security.client_vpn: AWS Client VPN into the platform VPC (non-production)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from infra_utils.platform_config import PlatformConfig

REPO = Path(__file__).resolve().parents[1]
ARN = "arn:aws:acm:us-east-1:111111111111:certificate/11111111-2222-3333-4444-555555555555"


def _cfg(vpn: dict | None = None, **security):
    vpn = {"client_cidr": "10.200.0.0/22", "server_certificate_arn": ARN, **(vpn or {})}
    return PlatformConfig.model_validate(
        {
            "region": "us-east-1",
            "security": {
                "networking": True,
                "client_subnets": True,
                "client_vpn": vpn,
                **security,
            },
        }
    )


# ── configuration ──────────────────────────────────────────────────────────
def test_valid_block_defaults_to_split_tunnel_and_the_server_chain():
    vpn = _cfg().security.client_vpn
    assert vpn.split_tunnel is True
    assert vpn.session_timeout_hours == 12
    assert vpn.client_root_arn == ARN


def test_absent_block_means_no_vpn():
    assert PlatformConfig.model_validate({}).security.client_vpn is None


@pytest.mark.parametrize(
    "security,match",
    [
        ({"client_subnets": False}, "security.client_subnets: true"),
        ({"networking": False, "client_subnets": False}, "security.networking: true"),
    ],
)
def test_needs_the_vpc_and_its_clients_subnets(security, match):
    with pytest.raises(ValidationError, match=match):
        _cfg(**security)


@pytest.mark.parametrize(
    "cidr", ["10.200.0.0/23", "10.0.0.0/11", "fd00::/22", "10.200.0.1/22"]
)
def test_client_cidr_must_be_an_ipv4_22_to_12(cidr):
    with pytest.raises(ValidationError, match="client_cidr"):
        _cfg({"client_cidr": cidr})


def test_client_cidr_must_sit_outside_the_vpc():
    with pytest.raises(ValidationError, match="overlaps security.vpc_cidr"):
        _cfg({"client_cidr": "10.0.0.0/22"})


def test_session_timeout_is_one_client_vpn_accepts():
    with pytest.raises(ValidationError, match="session_timeout_hours"):
        _cfg({"session_timeout_hours": 6})


def test_unknown_keys_are_errors():
    with pytest.raises(ValidationError):
        _cfg({"auth": {"mode": "saml"}})


def test_certificates_must_be_in_the_platform_region():
    other = ARN.replace("us-east-1", "eu-west-1")
    with pytest.raises(ValidationError, match="ACM certificates are regional"):
        _cfg({"server_certificate_arn": other})


def test_placeholder_arns_are_refused_unless_allowed(monkeypatch):
    zero = "arn:aws:acm:us-east-1:000000000000:certificate/00000000-0000-0000-0000-000000000000"
    monkeypatch.delenv("PLATFORM_ALLOW_PLACEHOLDERS", raising=False)
    with pytest.raises(ValidationError, match="placeholder"):
        _cfg({"server_certificate_arn": zero})
    monkeypatch.setenv("PLATFORM_ALLOW_PLACEHOLDERS", "1")
    assert _cfg({"server_certificate_arn": zero}).security.client_vpn


def test_production_is_refused_and_points_to_site_to_site_vpn():
    with pytest.raises(ValidationError, match="Site-to-Site VPN"):
        PlatformConfig.model_validate(
            {
                "deployment": {"mode": "production"},
                "security": {
                    "networking": True,
                    "client_subnets": True,
                    "client_vpn": {
                        "client_cidr": "10.200.0.0/22",
                        "server_certificate_arn": ARN,
                    },
                },
            }
        )


# ── networking stack ───────────────────────────────────────────────────────
def _template(vpn=True):
    cdk = pytest.importorskip("aws_cdk")
    from aws_cdk.assertions import Template

    from stacks.networking_stack import NetworkingStack

    stack = NetworkingStack(
        cdk.App(),
        "n",
        project_name="p",
        environment="e",
        vpc_cidr="10.0.0.0/16",
        client_subnets=True,
        client_vpn=_cfg().security.client_vpn if vpn else None,
        enable_vpc_endpoints=True,
        env=cdk.Environment(account="111111111111", region="us-east-1"),
    )
    return Template.from_stack(stack).to_json()["Resources"]


def _of(res, kind):
    return {k: r["Properties"] for k, r in res.items() if r["Type"] == kind}


def test_no_vpn_resources_without_the_block():
    res = _template(vpn=False)
    assert not _of(res, "AWS::EC2::ClientVpnEndpoint")
    assert not [
        p for p in _of(res, "AWS::SSM::Parameter").values() if "client-vpn" in p["Name"]
    ]


def test_endpoint_uses_certificates_split_tunnel_vpc_dns_and_logs():
    (ep,) = _of(_template(), "AWS::EC2::ClientVpnEndpoint").values()
    assert ep["AuthenticationOptions"] == [
        {
            "Type": "certificate-authentication",
            "MutualAuthentication": {"ClientRootCertificateChainArn": ARN},
        }
    ]
    assert ep["ClientCidrBlock"] == "10.200.0.0/22"
    assert ep["SplitTunnel"] is True
    assert ep["DnsServers"] == ["10.0.0.2"]
    assert ep["ConnectionLogOptions"]["Enabled"] is True
    assert ep["SessionTimeoutHours"] == 12


def test_associated_with_the_clients_subnets_only():
    res = _template()
    assoc = _of(res, "AWS::EC2::ClientVpnTargetNetworkAssociation").values()
    subnets = [a["SubnetId"]["Ref"] for a in assoc]
    assert len(subnets) == 2
    assert all("ClientsSubnet" in s for s in subnets)


def test_authorization_never_covers_the_whole_vpc():
    rules = _of(_template(), "AWS::EC2::ClientVpnAuthorizationRule").values()
    targets = sorted(r["TargetNetworkCidr"] for r in rules)
    assert targets == ["10.0.0.2/32", "10.0.2.0/24", "10.0.3.0/24"]


def test_security_group_reaches_only_dns_and_the_interface_endpoints():
    res = _template()
    (sg_key,) = [
        k
        for k, r in res.items()
        if r["Type"] == "AWS::EC2::SecurityGroup"
        and "Client VPN" in r["Properties"]["GroupDescription"]
    ]
    sg = res[sg_key]["Properties"]
    # Inline rules: DNS to the resolver only; no subnet-wide HTTPS.
    inline = sorted(
        (e["CidrIp"], e["IpProtocol"], e["FromPort"]) for e in sg["SecurityGroupEgress"]
    )
    assert inline == [("10.0.0.2/32", "tcp", 53), ("10.0.0.2/32", "udp", 53)]
    assert not sg.get("SecurityGroupIngress")
    # HTTPS goes to each interface endpoint's security group, nothing else.
    https = [
        r["Properties"]
        for r in res.values()
        if r["Type"] == "AWS::EC2::SecurityGroupEgress"
        and r["Properties"]["GroupId"] == {"Fn::GetAtt": [sg_key, "GroupId"]}
    ]
    assert all(e["FromPort"] == 443 and e["ToPort"] == 443 for e in https)
    targets = {e["DestinationSecurityGroupId"]["Fn::GetAtt"][0] for e in https}
    endpoint_sgs = {
        r["Properties"]["SecurityGroupIds"][0]["Fn::GetAtt"][0]
        for r in res.values()
        if r["Type"] == "AWS::EC2::VPCEndpoint"
        and r["Properties"].get("VpcEndpointType") == "Interface"
    }
    assert targets == endpoint_sgs and len(targets) == 5


def test_endpoint_names_resolve_privately_so_vpn_laptops_use_them():
    # The VPN pushes the VPC resolver; with private DNS on, it answers the
    # endpoints' private IPs, which is why the VPN group must reach them.
    res = _template()
    (ep,) = _of(res, "AWS::EC2::ClientVpnEndpoint").values()
    assert ep["DnsServers"] == ["10.0.0.2"]
    interface = [
        p
        for p in _of(res, "AWS::EC2::VPCEndpoint").values()
        if p.get("VpcEndpointType") == "Interface"
    ]
    assert interface and all(p["PrivateDnsEnabled"] for p in interface)


def test_ids_are_published_for_use_cases():
    names = {p["Name"] for p in _of(_template(), "AWS::SSM::Parameter").values()}
    assert {
        "/p/e/networking/client-vpn/endpoint-id",
        "/p/e/networking/client-vpn/security-group-id",
        "/p/e/networking/client-vpn/client-cidr",
    } <= names


# ── scripts/client_vpn.py ──────────────────────────────────────────────────
@pytest.mark.skipif(not shutil.which("openssl"), reason="openssl not installed")
def test_certs_issue_a_server_cert_openvpn_accepts_outside_the_repo(tmp_path):
    manifest = tmp_path / "platform.yaml"
    manifest.write_text("project: cvpn\nenvironment: dev\nregion: us-east-1\n")
    env = {**os.environ, "HOME": str(tmp_path)}
    run = subprocess.run(
        [
            sys.executable,
            str(REPO / "scripts" / "client_vpn.py"),
            "certs",
            "--no-import",
            "--manifest",
            str(manifest),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    d = tmp_path / ".agentcore-client-vpn" / "cvpn-dev"
    assert str(d) in run.stdout
    for key in ("ca.key", "server.key", "client1.key"):
        assert (d / key).stat().st_mode & 0o077 == 0
    ext = subprocess.run(
        [
            "openssl",
            "x509",
            "-in",
            str(d / "server.crt"),
            "-noout",
            "-ext",
            "keyUsage,extendedKeyUsage",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "Digital Signature" in ext and "Key Encipherment" in ext
    assert "TLS Web Server Authentication" in ext


def _run_script(tmp_path, *args):
    manifest = tmp_path / "platform.yaml"
    manifest.write_text("project: cvpn\nenvironment: dev\nregion: us-east-1\n")
    return subprocess.run(
        [
            sys.executable,
            str(REPO / "scripts" / "client_vpn.py"),
            *args,
            "--manifest",
            str(manifest),
        ],
        check=False,
        env={**os.environ, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("command", ["certs", "profile"])
@pytest.mark.parametrize("name", ["ca", "server"])
def test_reserved_client_names_are_refused(tmp_path, command, name):
    # A profile for "ca" would embed the signing key; "server" the server's key.
    done = _run_script(tmp_path, command, "--client", name)
    assert done.returncode == 2
    assert "reserved" in done.stderr


@pytest.mark.skipif(not shutil.which("openssl"), reason="openssl not installed")
def test_profile_refuses_a_certificate_that_is_not_for_clients(tmp_path):
    # Defence in depth: even a renamed CA or server pair never reaches a profile.
    assert _run_script(tmp_path, "certs", "--no-import").returncode == 0
    d = tmp_path / ".agentcore-client-vpn" / "cvpn-dev"
    for ext in ("crt", "key"):
        (d / f"laptop.{ext}").write_bytes((d / f"server.{ext}").read_bytes())
    done = _run_script(tmp_path, "profile", "--client", "laptop")
    assert done.returncode == 1
    assert "not a client certificate" in done.stderr
    assert not (d / "laptop.ovpn").exists()
