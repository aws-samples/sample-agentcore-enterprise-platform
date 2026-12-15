#!/usr/bin/env python3
"""Certificates and laptop profiles for the platform's Client VPN
(security.client_vpn: non-production only).

    client_vpn.py certs   [--client NAME] [--no-import] [--manifest platform.yaml]
    client_vpn.py profile [--client NAME] [--manifest platform.yaml]

`certs` creates a private CA, a server certificate and one client certificate
per --client with openssl, then imports the server certificate (with the CA as
its chain) into ACM in the platform's Region and prints the ARNs to paste into
security.client_vpn. One CA signs both, so the server certificate's ARN is also
the client root chain. Run it again with another --client to issue another
laptop's certificate from the same CA (nothing is re-imported).

`profile` exports the deployed endpoint's OpenVPN configuration, adds that
client's certificate and key, and clamps the tunnel MSS (TLS through the tunnel
stalls without it). Import the .ovpn file into the AWS VPN Client.

Keys never go into the repository: everything is written under
~/.agentcore-client-vpn/<project>-<environment>/ with owner-only permissions.
The .ovpn file contains a private key; treat it like one.

Exit codes: 0 ok, 1 failure, 2 usage.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
STATE_ROOT = Path.home() / ".agentcore-client-vpn"
CLIENT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
# Client files share the state directory with the CA and the VPN server, so
# these names would read or skip their files instead of a client's.
RESERVED_NAMES = frozenset({"ca", "server"})
DAYS = 825  # certificate lifetime; reissue with a new CA before it ends
# Without these, TCP connects but the server's certificate chain is dropped by
# the tunnel MTU and TLS to the ALB times out (anthropic-on-aws gotcha 3).
MSS_LINES = ("tun-mtu 1300", "mssfix 1200")


def fail(msg: str) -> int:
    print(f"error: {msg}", file=sys.stderr)
    return 1


def read_manifest(path: Path) -> dict:
    # Raw YAML on purpose: before the first `certs` run the ARNs are still
    # placeholders, which the validating loader refuses.
    if not path.exists():
        raise SystemExit(f"error: {path} not found")
    raw = yaml.safe_load(path.read_text()) or {}
    return {
        "project": raw.get("project", "agentcore-workshop"),
        "environment": raw.get("environment", "dev"),
        "region": raw.get("region", "us-east-1"),
    }


def state_dir(m: dict) -> Path:
    d = STATE_ROOT / f"{m['project']}-{m['environment']}"
    if REPO in d.resolve().parents or d.resolve() == REPO:
        raise SystemExit("error: refusing to write keys inside the repository")
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(STATE_ROOT, 0o700)
    os.chmod(d, 0o700)
    return d


def openssl(*args: str) -> None:
    subprocess.run(["openssl", *args], check=True, capture_output=True, text=True)


def _private(path: Path) -> None:
    os.chmod(path, 0o600)


def is_client_certificate(crt: Path) -> bool:
    """True when the certificate is for TLS client authentication and is not a CA."""
    out = subprocess.run(
        [
            "openssl",
            "x509",
            "-in",
            str(crt),
            "-noout",
            "-ext",
            "extendedKeyUsage,basicConstraints",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    text = out.stdout
    return (
        out.returncode == 0
        and "TLS Web Client Authentication" in text
        and "CA:TRUE" not in text
    )


def _issue(d: Path, name: str, cn: str, ext: str) -> None:
    key, csr, crt = d / f"{name}.key", d / f"{name}.csr", d / f"{name}.crt"
    openssl(
        "genpkey",
        "-algorithm",
        "RSA",
        "-pkeyopt",
        "rsa_keygen_bits:2048",
        "-out",
        str(key),
    )
    _private(key)
    openssl("req", "-new", "-key", str(key), "-out", str(csr), "-subj", f"/CN={cn}")
    with tempfile.NamedTemporaryFile("w", suffix=".ext", delete=False) as f:
        f.write(ext)
        ext_path = f.name
    try:
        openssl(
            "x509",
            "-req",
            "-in",
            str(csr),
            "-CA",
            str(d / "ca.crt"),
            "-CAkey",
            str(d / "ca.key"),
            "-CAcreateserial",
            "-out",
            str(crt),
            "-days",
            str(DAYS),
            "-sha256",
            "-extfile",
            ext_path,
        )
    finally:
        os.unlink(ext_path)
        csr.unlink(missing_ok=True)


def ensure_ca(d: Path, prefix: str) -> bool:
    if (d / "ca.crt").exists() and (d / "ca.key").exists():
        return False
    openssl(
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-sha256",
        "-keyout",
        str(d / "ca.key"),
        "-out",
        str(d / "ca.crt"),
        "-days",
        str(DAYS),
        "-subj",
        f"/CN={prefix}-client-vpn-ca",
        "-addext",
        "basicConstraints=critical,CA:TRUE",
        "-addext",
        "keyUsage=critical,keyCertSign,cRLSign",
    )
    _private(d / "ca.key")
    return True


def cmd_certs(args) -> int:
    if not shutil.which("openssl"):
        return fail("openssl not found on PATH")
    m = read_manifest(Path(args.manifest))
    prefix = f"{m['project']}-{m['environment']}"
    d = state_dir(m)
    new_ca = ensure_ca(d, prefix)

    server_cn = f"server.{prefix}.client-vpn.internal"
    if new_ca or not (d / "server.crt").exists():
        # keyUsage is required: OpenVPN's remote-cert-tls check rejects a server
        # certificate without it (VERIFY KU ERROR), and CreateClientVpnEndpoint
        # rejects one without a domain-style name.
        _issue(
            d,
            "server",
            server_cn,
            (
                "basicConstraints=CA:FALSE\n"
                "keyUsage=critical,digitalSignature,keyEncipherment\n"
                "extendedKeyUsage=serverAuth\n"
                f"subjectAltName=DNS:{server_cn}\n"
            ),
        )
    if not (d / f"{args.client}.crt").exists():
        _issue(
            d,
            args.client,
            f"{args.client}.{prefix}.client-vpn.internal",
            (
                "basicConstraints=CA:FALSE\n"
                "keyUsage=critical,digitalSignature\n"
                "extendedKeyUsage=clientAuth\n"
            ),
        )
    print(f"Certificates in {d}")

    arn_file = d / "server-certificate-arn"
    if args.no_import:
        print("Skipped the ACM import (--no-import).")
        return 0
    if arn_file.exists() and not new_ca:
        arn = arn_file.read_text().strip()
        print(f"Server certificate already imported: {arn}")
    else:
        import boto3

        acm = boto3.client("acm", region_name=m["region"])
        arn = acm.import_certificate(
            Certificate=(d / "server.crt").read_bytes(),
            PrivateKey=(d / "server.key").read_bytes(),
            CertificateChain=(d / "ca.crt").read_bytes(),
            Tags=[
                {"Key": "Project", "Value": m["project"]},
                {"Key": "Purpose", "Value": "client-vpn"},
            ],
        )["CertificateArn"]
        arn_file.write_text(arn + "\n")
        print(f"Imported into ACM ({m['region']}): {arn}")
    print(
        "\nAdd to platform.yaml (one CA signs both, so no client root ARN is needed):\n"
    )
    print(
        "security:\n  client_subnets: true\n  client_vpn:\n"
        "    client_cidr: 10.200.0.0/22   # outside security.vpc_cidr and your networks\n"
        f"    server_certificate_arn: {arn}"
    )
    return 0


def cmd_profile(args) -> int:
    m = read_manifest(Path(args.manifest))
    d = state_dir(m)
    crt, key = d / f"{args.client}.crt", d / f"{args.client}.key"
    if not (crt.exists() and key.exists()):
        return fail(
            f"no certificate for {args.client!r}: run `client_vpn.py certs --client {args.client}`"
        )
    if not is_client_certificate(crt):
        # A profile is handed to a laptop: never embed the CA's or the server's key.
        return fail(
            f"{crt} is not a client certificate (no TLS client authentication usage); "
            "refusing to put its key in a profile"
        )
    import boto3

    param = f"/{m['project']}/{m['environment']}/networking/client-vpn/endpoint-id"
    ssm = boto3.client("ssm", region_name=m["region"])
    try:
        endpoint = ssm.get_parameter(Name=param)["Parameter"]["Value"]
    except ssm.exceptions.ParameterNotFound:
        return fail(
            f"{param} not found: deploy the networking stack with security.client_vpn first"
        )
    ec2 = boto3.client("ec2", region_name=m["region"])
    config = ec2.export_client_vpn_client_configuration(ClientVpnEndpointId=endpoint)[
        "ClientConfiguration"
    ]
    out = d / f"{args.client}.ovpn"
    body = "\n".join(
        [
            config.rstrip(),
            "<cert>",
            crt.read_text().strip(),
            "</cert>",
            "<key>",
            key.read_text().strip(),
            "</key>",
            *MSS_LINES,
            "",
        ]
    )
    out.write_text(body)
    _private(out)
    print(f"Wrote {out} (contains a private key; owner-only permissions)")
    print(
        "Add it as a profile in the AWS VPN Client (or: sudo openvpn --config <file>)."
    )
    return 0


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, fn in (("certs", cmd_certs), ("profile", cmd_profile)):
        sp = sub.add_parser(name)
        sp.add_argument("--client", default="client1")
        sp.add_argument("--manifest", default=str(REPO / "platform.yaml"))
        if name == "certs":
            sp.add_argument("--no-import", action="store_true")
        sp.set_defaults(fn=fn)
    args = p.parse_args(argv)
    if not CLIENT_RE.fullmatch(args.client):
        print(
            "error: --client must be lowercase letters, digits and hyphens",
            file=sys.stderr,
        )
        return 2
    if args.client in RESERVED_NAMES:
        print(
            f"error: --client {args.client!r} is reserved for the CA and server "
            "credentials; pick another name",
            file=sys.stderr,
        )
        return 2
    try:
        return args.fn(args)
    except subprocess.CalledProcessError as exc:
        return fail(f"openssl failed: {exc.stderr.strip()}")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
