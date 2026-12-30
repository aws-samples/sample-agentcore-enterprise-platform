#!/usr/bin/env python3
"""Setup wizard for claude-3p-on-bedrock: every step before `deploy.sh deploy`.

    python use-cases/claude-3p-on-bedrock/setup.py            # interactive wizard
    python use-cases/claude-3p-on-bedrock/setup.py check      # read-only re-check
    python use-cases/claude-3p-on-bedrock/setup.py --answers ~/.claude-3p-on-bedrock/<p>-<e>.answers.yaml

It covers the AWS-side tasks of docs/walkthrough.md and the platform settings the use
case depends on:

  0. platform    Region, account pin, the identity provider (Entra ID, the only one supported
                 today), security.networking and the VPC range, a platform model in the Region
  1. hostname    hostname, DNS mode (customer CNAME or Route 53 private zone), client CIDRs,
                 and another platform VPC range if those overlap the chosen one
  2. certificate existing ACM cert | NEW ACM public cert (DNS validation) | import | test-only CA
  3. Entra ID    tenant, app, email domains; prints the portal checklist; optional read-only
                 check of the app registration with the Azure CLI (az)
  4. secret      the Entra client secret into Secrets Manager (hidden input, never printed)
  5. models      pick from the Anthropic inference profiles ACTIVE in the Region
  6. teams       Entra App Role -> models, plus the default policy
  7. AgentCore   optional tools; a second Entra app (its IDs and secret) or the app of step 3
  8. write       shows the use-case block, backs up platform.yaml, writes on confirmation
                 (with the tools, also the platform's identity block)
  9. check       same as `setup.py check`: PASS/WARN/FAIL for everything the deploy needs

Rules: nothing in AWS is created or changed without an explicit "y"; every step
can be re-run; no secret value is printed or written to disk outside the
private temp handling of the test-only CA. Answers (no secrets) are saved for a
re-run or a second environment.
"""

from __future__ import annotations

import argparse
import builtins
import getpass
import importlib.util
import ipaddress
import json
import os
import re
import shutil
import subprocess  # nosec B404 - fixed argv lists only (az)
import sys
import time
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO))
from infra_utils.platform_config import (
    VPC_CIDR_DEFAULT,
    client_subnet_cidrs,
    parse_vpc_cidr,
    private_subnet_cidrs,
    public_subnet_cidrs,
)

USE_CASE = "claude-3p-on-bedrock"
# Candidates offered when the corporate networks clash with the platform VPC.
VPC_CIDR_SUGGESTIONS = ["172.20.0.0/16", "10.200.0.0/16", "192.168.0.0/16"]
STABLE_URL = "https://downloads.claude.ai/claude-code-releases/stable"
ANSWERS_DIR = Path.home() / ".claude-3p-on-bedrock"
# Backups of platform.yaml live here, not next to it: a .bak in the repository
# is not gitignored and would carry the customer's values into a commit.
BACKUP_DIR = ANSWERS_DIR / "backups"
# What the wizard asks for in a team or the default policy. Every other key of
# an existing block (settings, desktop_settings, start_model, ...) is kept.
_WIZARD_POLICY_KEYS = ("models", "deny_tools")
_WIZARD_TEAM_KEYS = ("name", "entra_roles", *_WIZARD_POLICY_KEYS)

# Keys of the use-case block the wizard sets (or deliberately removes) itself.
_WIZARD_OWNED_KEYS = (
    "claude_version",
    "hostname",
    "dns",
    "certificate_arn",
    "certificate_private_ca",
    "client_cidrs",
    "client_vpn_access",
    "trusted_proxies",
    "oidc",
    "models",
    "teams",
    "default",
    "agentcore_tools",
)

GENERIC_ANSWER_KEYS = (
    "region",
    "platform_model_id",
    "models",
    "teams",
    "default",
    "secret_name",
)


def backup_path(manifest: Path) -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ANSWERS_DIR.chmod(0o700)
    BACKUP_DIR.chmod(0o700)
    return BACKUP_DIR / f"{manifest.name}.{time.strftime('%Y%m%d-%H%M%S')}.bak"


def _load_gc():
    name = "use_case_claude_3p_on_bedrock_config"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            name, HERE / "gateway" / "config.py"
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


gc = _load_gc()


# ── pure helpers (unit tested) ───────────────────────────────────────────────


def model_id_from_profile(profile_id: str) -> str:
    """eu.anthropic.claude-haiku-4-5-20251001-v1:0 -> claude-haiku-4-5."""
    fm = gc.foundation_model_id(profile_id) or profile_id
    name = fm.split(".", 1)[1] if fm.startswith("anthropic.") else fm
    name = re.sub(r"-v\d+(:\d+)?$", "", name)
    return re.sub(r"-\d{8}$", "", name)


def model_label(model_id: str) -> str:
    """claude-haiku-4-5 -> Claude Haiku 4.5; claude-opus-5 -> Claude Opus 5."""
    parts = model_id.removeprefix("claude-").split("-")
    words = [p.capitalize() for p in parts if not p.isdigit()]
    nums = [p for p in parts if p.isdigit()]
    return " ".join(["Claude", *words] + ([".".join(nums)] if nums else []))


def cert_covers(hostname: str, names: list[str]) -> bool:
    """True when a certificate name (exact or single-label wildcard) covers hostname."""
    host = hostname.lower()
    for n in (x.lower() for x in names):
        if n == host:
            return True
        if (
            n.startswith("*.")
            and host.count(".") >= 2
            and host.split(".", 1)[1] == n[2:]
        ):
            return True
    return False


# Suffixes that never resolve in public DNS, so public ACM validation can't work.
_INTERNAL_SUFFIXES = (
    ".internal",
    ".local",
    ".localhost",
    ".lan",
    ".home.arpa",
    ".corp",
    ".intranet",
    ".private",
    ".test",
    ".example",
    ".invalid",
)


def valid_role(value: str) -> bool:
    """Entra App Role values are non-empty and contain no whitespace."""
    return bool(value.strip()) and not re.search(r"\s", value)


def roles_ok(values: list[str]) -> str | None:
    if not values:
        return "at least one role"
    bad = [v for v in values if not valid_role(v)]
    return f"not an Entra App Role value (no spaces allowed): {bad}" if bad else None


def readable_errors(err: Exception) -> list[str]:
    """pydantic ValidationError -> 'field.path: message' lines, no traceback."""
    errors = getattr(err, "errors", None)
    if not callable(errors):
        return [str(err)]
    out = []
    for e in errors():
        loc = ".".join(str(x) for x in e.get("loc", ()))
        msg = str(e.get("msg", "")).removeprefix("Value error, ")
        out.append(f"{loc}: {msg}" if loc else msg)
    return out


def region_geo_prefix(region: str) -> str:
    """eu-west-1 -> eu; us-east-1 -> us; ap-southeast-2 -> apac (inference-profile geos)."""
    head = region.split("-", 1)[0]
    return {"ap": "apac"}.get(head, head)


def is_public_name(hostname: str) -> bool:
    return not hostname.lower().rstrip(".").endswith(_INTERNAL_SUFFIXES)


def platform_vpc(raw: dict | None) -> str:
    """The platform VPC range in platform.yaml (security.vpc_cidr), or the default."""
    return str(((raw or {}).get("security") or {}).get("vpc_cidr") or VPC_CIDR_DEFAULT)


def overlaps_platform_vpc(cidrs: list[str], vpc: str = VPC_CIDR_DEFAULT) -> list[str]:
    """Ranges that overlap the VPC range at all (used to pick a VPC range)."""
    net = ipaddress.ip_network(vpc)
    return [c for c in cidrs if ipaddress.ip_network(c, strict=False).overlaps(net)]


def client_homes(vpc: str, clients: bool = False) -> list[str]:
    """Where an in-VPC client may sit: the Clients subnets (security.client_subnets)
    and the public subnets."""
    return [*(client_subnet_cidrs(vpc) if clients else []), *public_subnet_cidrs(vpc)]


def in_public_subnets(
    cidrs: list[str], vpc: str = VPC_CIDR_DEFAULT, clients: bool = False
) -> list[str]:
    """Client ranges inside the VPC's client or public subnets: in-VPC clients."""
    public = [ipaddress.ip_network(p) for p in client_homes(vpc, clients)]
    return [
        c
        for c in cidrs
        if any(ipaddress.ip_network(c, strict=False).subnet_of(p) for p in public)
    ]


def client_problems(
    cidrs: list[str], vpc: str = VPC_CIDR_DEFAULT, clients: bool = False
) -> list[str]:
    return gc.client_network_problems(
        cidrs,
        vpc,
        private_subnet_cidrs(vpc),
        public_subnet_cidrs(vpc),
        client_subnet_cidrs(vpc) if clients else [],
    )


def has_client_subnets(raw: dict | None) -> bool:
    return bool(((raw or {}).get("security") or {}).get("client_subnets"))


def has_client_vpn(raw: dict | None) -> bool:
    return bool(((raw or {}).get("security") or {}).get("client_vpn"))


def clashes_with_vpc(
    cidrs: list[str], vpc: str = VPC_CIDR_DEFAULT, clients: bool = False
) -> list[str]:
    """Ranges a different VPC range fixes: they overlap the VPC outside its subnets."""
    net = ipaddress.ip_network(vpc)
    private = [ipaddress.ip_network(p) for p in private_subnet_cidrs(vpc)]

    def in_private(c: str) -> bool:  # a VPC subnet: moving the VPC doesn't fix it
        n = ipaddress.ip_network(c, strict=False)
        return n.subnet_of(net) and any(n.overlaps(p) for p in private)

    return [
        c
        for c in overlaps_platform_vpc(cidrs, vpc)
        if c not in in_public_subnets([c], vpc, clients) and not in_private(c)
    ]


def suggest_vpc_cidr(client_cidrs: list[str]) -> str:
    """The first candidate range that doesn't overlap the networks developers use."""
    for cand in VPC_CIDR_SUGGESTIONS:
        if not overlaps_platform_vpc(client_cidrs, cand):
            return cand
    return ""


def best_public_zone(hostname: str, zones: list[dict]) -> dict | None:
    """Longest public hosted zone whose name is a suffix of hostname."""
    host = hostname.rstrip(".").lower() + "."
    matches = [
        z
        for z in zones
        if not z.get("Config", {}).get("PrivateZone")
        and (host == z["Name"] or host.endswith("." + z["Name"]))
    ]
    return max(matches, key=lambda z: len(z["Name"]), default=None)


def clean_path(value: str) -> Path:
    """A path typed or pasted by the user. Windows Explorer's "Copy as path" wraps it
    in double quotes, and shells add single quotes."""
    return Path(value.strip().strip("\"'")).expanduser()


def unlock_private_key(data: bytes, ask_password, attempts: int = 3) -> bytes:
    """ACM only accepts an unencrypted PEM private key. A password-protected one
    (common from company PKI) is decrypted here, in memory, with `ask_password()`;
    the plain key is never written to disk. Anything else is returned untouched so
    ACM reports what is wrong with it."""
    from cryptography.hazmat.primitives import serialization

    try:
        serialization.load_pem_private_key(data, None)
        return data
    except TypeError:  # "Password was not given but private key is encrypted"
        pass
    except ValueError:
        if b"ENCRYPTED" not in data:
            return data
    for _ in range(attempts):
        password = ask_password()
        try:
            key = serialization.load_pem_private_key(data, password.encode())
        except (ValueError, TypeError):
            print("  Wrong password.")
            continue
        return key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    raise SystemExit("stopped: could not decrypt the private key")


def _write_private(path: Path, data: bytes) -> None:
    """Write a file only its owner can read (the mode is not enforced on Windows)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def generate_test_pki(host: str, ca_dir: Path) -> dict[str, Path]:
    """TEST ONLY: a local CA (reused if ca.key and ca.pem exist) and a 90-day server
    certificate for `host`. Pure Python (cryptography): the same on Windows, macOS
    and Linux, with no openssl binary. Returns the paths of ca.pem, server.pem and
    server.key."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    pem = serialization.Encoding.PEM
    no_enc = serialization.NoEncryption()
    raw_key = (
        serialization.PrivateFormat.TraditionalOpenSSL
    )  # "BEGIN RSA PRIVATE KEY": what ACM imports
    now = datetime.now(UTC) - timedelta(minutes=5)  # clock skew
    ca_dir.mkdir(parents=True, exist_ok=True)
    ca_key_f, ca_pem_f = ca_dir / "ca.key", ca_dir / "ca.pem"

    if ca_key_f.exists() and ca_pem_f.exists():
        ca_key = serialization.load_pem_private_key(ca_key_f.read_bytes(), None)
        ca_cert = x509.load_pem_x509_certificate(ca_pem_f.read_bytes())
    else:
        ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        ca_name = x509.Name(
            [x509.NameAttribute(NameOID.COMMON_NAME, f"{USE_CASE} test CA")]
        )
        ca_cert = (
            x509.CertificateBuilder()
            .subject_name(ca_name)
            .issuer_name(ca_name)
            .public_key(ca_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now)
            .not_valid_after(now + timedelta(days=365))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=False,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                True,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), False
            )
            .sign(ca_key, hashes.SHA256())
        )
        _write_private(ca_key_f, ca_key.private_bytes(pem, raw_key, no_enc))
        ca_pem_f.write_bytes(ca_cert.public_bytes(pem))

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)]))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + timedelta(days=90))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    _write_private(ca_dir / "server.key", key.private_bytes(pem, raw_key, no_enc))
    (ca_dir / "server.pem").write_bytes(cert.public_bytes(pem))
    return {
        "ca": ca_pem_f,
        "cert": ca_dir / "server.pem",
        "key": ca_dir / "server.key",
    }


def render_block(cfg: dict, indent: int = 2) -> str:
    body = yaml.safe_dump(cfg, sort_keys=False, default_flow_style=False, width=100)
    pad = " " * (indent + 2)
    indented = "".join(
        f"{pad}{line}" if line.strip() else line
        for line in body.splitlines(keepends=True)
    )
    return f"{' ' * indent}{USE_CASE}:\n" + indented


def _last_line(node: yaml.Node) -> int:
    """Last source line (0-based) holding content of `node`. A block collection's
    own end mark is the start of whatever follows it, so use its children."""
    if isinstance(node, yaml.ScalarNode):
        end = node.end_mark
        return (
            end.line - 1
            if end.column == 0 and end.line > node.start_mark.line
            else end.line
        )
    if isinstance(node, yaml.CollectionNode) and not node.flow_style:
        children = (
            [x for pair in node.value for x in pair]
            if isinstance(node, yaml.MappingNode)
            else node.value
        )
        return max((_last_line(c) for c in children), default=node.start_mark.line)
    return node.end_mark.line


def _flow_use_cases_to_block(text: str, key: yaml.Node, value: yaml.Node) -> str:
    """`use_cases: {a: {}, b: {x: 1}}` (one or several lines) -> block style, keeping
    every other use case. Comments inside the flow mapping are not kept."""
    others = {
        k: v for k, v in yaml.safe_load(text)["use_cases"].items() if k != USE_CASE
    }
    section = ["use_cases:\n"]
    if others:
        body = yaml.safe_dump(
            others, sort_keys=False, default_flow_style=False, width=100
        )
        section += [
            f"  {line}" if line.strip() else line
            for line in body.splitlines(keepends=True)
        ]
    lines = text.splitlines(keepends=True)
    lines[key.start_mark.line : value.end_mark.line + 1] = section
    return "".join(lines)


def upsert_use_case_block(text: str, cfg: dict) -> str:
    """Replace (or add) `use_cases: claude-3p-on-bedrock:` and keep every other line
    and comment of platform.yaml. The extent of the old block comes from the YAML
    parser's source positions, not from counting spaces, so comments inside it and
    any indentation style are handled, and no old field can survive."""
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    text = "".join(lines)
    root = yaml.compose(text) if text.strip() else None
    pair = next(
        (
            (k, v)
            for k, v in (root.value if isinstance(root, yaml.MappingNode) else [])
            if k.value == "use_cases"
        ),
        None,
    )
    if pair is None:
        return (
            text
            + ("\n" if lines and lines[-1].strip() else "")
            + "use_cases:\n"
            + render_block(cfg)
        )
    key, value = pair
    top = key.start_mark.line
    if value.tag.endswith(":null"):  # `use_cases:`, `use_cases: null`, `use_cases: ~`
        if value.value:
            lines[top] = "use_cases:\n"
        return "".join(lines[: top + 1] + [render_block(cfg)] + lines[top + 1 :])
    if not isinstance(value, yaml.MappingNode):
        raise SystemExit(
            "stopped: platform.yaml unchanged. use_cases is written in a form the "
            "wizard can't edit; make it a block mapping (use_cases:, then names "
            "indented below it) and run again."
        )
    if value.flow_style:
        if not value.value:  # `use_cases: {}`
            lines[top] = "use_cases:\n"
            return "".join(lines[: top + 1] + [render_block(cfg)] + lines[top + 1 :])
        # Flow style with content: convert, or a second `use_cases:` key would
        # silently replace the first.
        return upsert_use_case_block(_flow_use_cases_to_block(text, key, value), cfg)
    indent = value.value[0][0].start_mark.column
    block = render_block(cfg, indent).splitlines(keepends=True)
    old = next((kv for kv in value.value if kv[0].value == USE_CASE), None)
    if old:
        lines[old[0].start_mark.line : max(map(_last_line, old)) + 1] = block
    else:
        last = max(_last_line(x) for pair in value.value for x in pair)
        lines[last + 1 : last + 1] = block
    return "".join(lines)


def replace_in_section(text: str, section: str, old: str, new: str) -> str:
    """Replace the whole-token `old` by `new` inside the top-level `section:` only."""
    lines = text.splitlines(keepends=True)
    start = next(
        (i for i, l in enumerate(lines) if re.match(rf"^{re.escape(section)}:", l)),
        None,
    )
    if start is None:
        return text
    end = start + 1
    while end < len(lines) and (
        not lines[end].strip() or lines[end].startswith((" ", "\t", "#"))
    ):
        end += 1
    token = re.compile(rf"(?<![\w.:-]){re.escape(old)}(?![\w.:-])")
    lines[start:end] = [token.sub(new, l) for l in lines[start:end]]
    return "".join(lines)


def set_top_scalar(text: str, key: str, value: str) -> str | None:
    pat = re.compile(rf"^{re.escape(key)}:[^\n]*$", re.MULTILINE)
    return pat.sub(f"{key}: {value}", text, count=1) if pat.search(text) else None


def set_nested_scalar(
    text: str, parent: str, key: str, value: str, comment: str = ""
) -> str | None:
    """Set `parent: key: value` (2-space block style, or an inline `parent: {}`)."""
    tail = f"   # {comment}" if comment else ""
    inline = re.compile(rf"^{re.escape(parent)}:\s*\{{\s*\}}[^\n]*$", re.MULTILINE)
    if inline.search(text):
        return inline.sub(f"{parent}:\n  {key}: {value}{tail}", text, count=1)
    block = re.compile(
        rf"^{re.escape(parent)}:[ \t]*(#[^\n]*)?\n((?:[ \t]+[^\n]*\n|\n)*)",
        re.MULTILINE,
    )
    m = block.search(text)
    if not m:
        return None
    body = m.group(2)
    child = re.compile(rf"^  {re.escape(key)}:[^\n]*$", re.MULTILINE)
    new_body = (
        child.sub(f"  {key}: {value}{tail}", body, count=1)
        if child.search(body)
        else f"  {key}: {value}{tail}\n" + body
    )
    return text[: m.start(2)] + new_body + text[m.end(2) :]


def put_nested_scalar(
    text: str, parent: str, key: str, value: str, comment: str = ""
) -> str:
    """set_nested_scalar, appending a new `parent:` block when the file has none."""
    out = set_nested_scalar(text, parent, key, value, comment)
    if out is not None:
        return out
    tail = f"   # {comment}" if comment else ""
    return text.rstrip("\n") + f"\n\n{parent}:\n  {key}: {value}{tail}\n"


# ── terminal interaction ─────────────────────────────────────────────────────


class UI:
    def __init__(self, interactive: bool, assume_yes: bool):
        self.interactive = interactive
        self.assume_yes = assume_yes
        self.count = 0

    def _next(self) -> str:
        """The label of the next question: Q1), Q2), ... A question keeps its number
        when it is asked again after an invalid answer."""
        self.count += 1
        return f"Q{self.count})"

    def ask(self, prompt: str, default: str | None = None, validate=None) -> str:
        return self._ask(self._next(), prompt, default, validate)

    def _ask(self, label: str, prompt: str, default, validate, gap: bool = True) -> str:
        if gap and self.interactive:
            print()  # a blank line between one question and the next
        while True:
            if not self.interactive:
                if default is None:
                    raise SystemExit(
                        f"FAIL: no answer for {prompt!r} (non-interactive; add it to --answers)"
                    )
                value = default
            else:
                shown = f" [{default}]" if default not in (None, "") else ""
                value = input(
                    f"  {input_safe(paint(label, _LILAC))} {prompt}{shown}: "
                ).strip() or (default or "")
            if validate is None:
                return value
            err = validate(value)
            if not err:
                return value
            if not self.interactive:
                raise SystemExit(f"FAIL: {prompt}: {err}")
            print(f"    ! {err}")

    def ask_list(
        self, prompt: str, default: list[str] | None = None, validate=None
    ) -> list[str]:
        return self._ask_list(self._next(), prompt, default, validate)

    def _ask_list(
        self, label: str, prompt: str, default, validate, gap: bool = True
    ) -> list[str]:
        # An explicit empty default ("" ) is a complete answer; only a missing
        # default (None) makes a non-interactive run stop.
        raw = self._ask(
            label,
            prompt,
            None if default is None else ", ".join(default),
            None,
            gap,
        )
        items = [x.strip() for x in raw.split(",") if x.strip()]
        if validate:
            err = validate(items)
            if err:
                if not self.interactive:
                    raise SystemExit(f"FAIL: {prompt}: {err}")
                print(f"    ! {err}")
                return self._ask_list(label, prompt, default, validate, gap=False)
        return items

    def confirm(self, prompt: str, default: bool = False) -> bool:
        label = self._next()
        print()
        if self.assume_yes:
            print(f"  {label} {prompt} [yes: --yes]")
            return True
        if not self.interactive:
            print(f"  {label} {prompt} [no: non-interactive without --yes]")
            return False
        ans = (
            input(
                f"  {input_safe(paint(label, _LILAC))} {prompt} [{'Y/n' if default else 'y/N'}]: "
            )
            .strip()
            .lower()
        )
        return default if not ans else ans in ("y", "yes")

    def decide(self, prompt: str, default: bool, answer: bool | None = None) -> bool:
        """A yes/no CHOICE (not a confirmation): --yes and --non-interactive take the
        answers file's value, else the default, instead of answering yes."""
        if self.interactive and not self.assume_yes and answer is None:
            return self.confirm(prompt, default)
        value = default if answer is None else bool(answer)
        label = self._next()
        print(
            f"\n  {label} {prompt} [{'yes' if value else 'no'}: {'answers file' if answer is not None else 'default'}]"
        )
        return value

    def choose(self, prompt: str, options: list[str], default: int = 1) -> int:
        print()
        for i, o in enumerate(options, 1):
            print(f"    {i}. {o}")
        v = self._ask(
            self._next(),
            prompt,
            str(default),
            lambda x: (
                None
                if x.isdigit() and 1 <= int(x) <= len(options)
                else f"pick 1-{len(options)}"
            ),
            gap=False,
        )
        return int(v)


_RESET = "\x1b[0m"
_RED, _GREEN, _YELLOW = "\x1b[31m", "\x1b[32m", "\x1b[33m"
# Step headers dark blue, section titles light blue, question numbers lilac: all
# apart from the green/yellow/red of the PASS, WARN and FAIL tags.
_DARK_BLUE, _LIGHT_BLUE = "\x1b[34m", "\x1b[96m"
_LILAC = "\x1b[38;5;141m"  # 256-color palette: macOS, Linux and Windows 10+ terminals


def use_color(stream=None) -> bool:
    """Colors only on a terminal, never when output is piped or logged, when NO_COLOR
    is set, or when TERM is dumb. On Windows they need colorama to switch the console on."""
    stream = stream or sys.stdout
    if (
        not getattr(stream, "isatty", lambda: False)()
        or os.environ.get("NO_COLOR")
        or os.environ.get("TERM") == "dumb"
    ):
        return False
    if os.name == "nt":
        try:
            import colorama

            colorama.just_fix_windows_console()
        except ImportError:
            return False
    return True


def paint(text: str, *codes: str) -> str:
    return "".join(codes) + text + _RESET if use_color() else text


def input_safe(text: str) -> str:
    """Color codes inside an input() prompt must be marked as non-printing, or line
    editing (backspace, history) redraws the line wrongly on Linux and macOS. Windows
    has no such library, and would print the markers."""
    if os.name == "nt":
        return text
    return re.sub(r"(\x1b\[[0-9;]*m)", "\x01\\1\x02", text)


def status_tag(level: str) -> str:
    """[PASS] green, [WARN] yellow, [FAIL] red. The words carry the meaning, not the color."""
    color = {"PASS": _GREEN, "WARN": _YELLOW, "FAIL": _RED}.get(level)
    return paint(level, color) if color else level


def print(*args, **kwargs) -> None:
    """The built-in print. A line that starts with '!' is a warning: on a color terminal
    it, and the lines after it in the same message, are shown in yellow."""
    if (
        len(args) == 1
        and isinstance(args[0], str)
        and use_color(kwargs.get("file"))
        and "! " in args[0]
    ):
        lines, warning = [], False
        for line in args[0].split("\n"):
            warning = warning or line.lstrip().startswith("! ")
            lines.append(f"{_YELLOW}{line}{_RESET}" if warning else line)
        args = ("\n".join(lines),)
    builtins.print(*args, **kwargs)


def header(title: str) -> None:
    rule = "=" * max(3, 66 - len(title))
    print("\n" + paint(f"=== {title} {rule}", _DARK_BLUE))


def intro(title: str, *lines: str) -> None:
    """A short bold title and a few plain lines that say why the next questions are asked."""
    print(f"\n  {paint(title, _LIGHT_BLUE)}")
    for line in lines:
        print(f"  {line}")


def identity_changes(current: dict, new: dict) -> list[str]:
    """`key: old -> new` for each identity field the wizard would change; empty when
    platform.yaml already has exactly this Entra direct-mode identity."""
    wanted = {
        "idp": "entra_id",
        "mode": "direct",
        "tenant_id": new["tenant_id"],
        "client_id": new["client_id"],
        "client_secret_name": new["client_secret_name"],
    }
    have = dict(current)
    if have.get("idp") == "entra_id":
        have.setdefault("mode", "direct")  # direct is Entra's default mode
    return [
        f"{k}: {have.get(k) or '(not set)'} -> {v}"
        for k, v in wanted.items()
        if str(have.get(k) or "") != v
    ]


def second_app_secret_name(current: str | None, gateway_secret: str) -> str:
    """The Secrets Manager name for the second Entra app's secret. Never the gateway
    app's name: storing the second app's value there would break the gateway sign-in."""
    for name in (
        current,
        "agentcore/entra-platform",
        "agentcore/entra-agentcore-gateway",
    ):
        if name and name != gateway_secret:
            return name
    raise AssertionError("unreachable: two distinct fallbacks")


def who_am_i(arn: str) -> str:
    """A short name for the caller: `AWSAdministratorAccess (alice)` for a role session,
    including the IAM Identity Center ones, which have a long generated name. Anything
    else is shown as the full ARN."""
    m = re.fullmatch(r"arn:[^:]+:sts::\d+:assumed-role/([^/]+)/(.+)", arn)
    if m:
        role = re.sub(r"^AWSReservedSSO_(.+)_[0-9a-f]{16}$", r"\1", m.group(1))
        return f"{role} ({m.group(2)})"
    m = re.fullmatch(r"arn:[^:]+:iam::\d+:user/(.+)", arn)
    if m:
        return f"IAM user {m.group(1).rsplit('/', 1)[-1]}"
    return arn


def summary_lines(cfg: dict, platform: dict | None = None) -> list[str]:
    """What the customer chose, as a short list to read before the block is written.
    `platform` is what the wizard settled in step 0: account, region and VPC range."""
    dns = cfg.get("dns") or {}
    zone = (dns.get("private_zone") or {}).get("name")
    oidc = cfg.get("oidc") or {}
    teams = cfg.get("teams") or []
    models = [m["id"] for m in cfg.get("models") or []]

    def n(xs: list) -> str:
        return f"{len(xs)} model{'' if len(xs) == 1 else 's'}"

    platform = platform or {}
    rows = [
        *(
            [("AWS account", f"{platform['account']} ({platform['region']})")]
            if platform.get("account")
            else []
        ),
        *([("Platform VPC", platform["vpc"])] if platform.get("vpc") else []),
        ("Claude Code", cfg.get("claude_version", "not set")),
        ("Gateway", f"https://{cfg.get('hostname')}"),
        (
            "DNS",
            f"Route 53 private zone {zone}"
            if dns.get("mode") == "route53"
            else "a CNAME in your corporate DNS (after deploying)",
        ),
        (
            "Certificate",
            "{} ({})".format(
                cfg.get("certificate_arn", "not set"),
                "private CA: laptops must trust it"
                if cfg.get("certificate_private_ca")
                else "public CA",
            ),
        ),
        ("Client ranges", ", ".join(cfg.get("client_cidrs") or []) or "none"),
        (
            "Sign-in",
            "Microsoft Entra, tenant {}, app {}; allowed email domains: {}".format(
                oidc.get("tenant_id"),
                oidc.get("client_id"),
                ", ".join(oidc.get("allowed_email_domains") or []),
            ),
        ),
        ("Models", f"{len(models)}: {', '.join(models)}"),
        (
            "Teams",
            "; ".join(
                f"{t['name']} ({', '.join(t.get('entra_roles') or [])}): {n(t.get('models') or [])}"
                for t in teams
            )
            or "none",
        ),
        ("Everyone else", n((cfg.get("default") or {}).get("models") or [])),
        (
            "AgentCore tools",
            f"yes (app {cfg['agentcore_tools'].get('client_id')})"
            if cfg.get("agentcore_tools")
            else "no",
        ),
    ]
    width = max(len(k) for k, _ in rows)
    return [f"- {k + ':':<{width + 1}} {v}" for k, v in rows]


# ── AWS context ──────────────────────────────────────────────────────────────


class Aws:
    def __init__(self, region: str):
        import boto3
        from botocore.exceptions import BotoCoreError, ClientError

        self.region = region
        self.s = boto3.session.Session(region_name=region)
        try:
            ident = self.s.client("sts").get_caller_identity()
        except (BotoCoreError, ClientError) as e:
            profile = os.environ.get("AWS_PROFILE") or "<your-profile>"
            raise SystemExit(
                f"FAIL: no valid AWS credentials in this terminal ({e.__class__.__name__}).\n"
                f"  Sign in first, then run the wizard again:\n"
                f"    aws sso login --profile {profile}\n"
                f"    export AWS_PROFILE={profile}\n"
                f"  (or however your organization provides AWS credentials)"
            ) from None
        self.account = ident["Account"]
        self.identity = ident["Arn"]

    def client(self, name: str, region: str | None = None):
        return self.s.client(name, region_name=region or self.region)

    def anthropic_profiles(self) -> list[str]:
        out: list[str] = []
        for page in (
            self.client("bedrock").get_paginator("list_inference_profiles").paginate()
        ):
            for p in page["inferenceProfileSummaries"]:
                if (
                    "anthropic" in p["inferenceProfileId"]
                    and p.get("status") == "ACTIVE"
                ):
                    out.append(p["inferenceProfileId"])
        return sorted(out)

    def certificates(self) -> list[dict]:
        acm = self.client("acm")
        certs = []
        for page in acm.get_paginator("list_certificates").paginate(
            CertificateStatuses=["ISSUED", "PENDING_VALIDATION"]
        ):
            for s in page["CertificateSummaryList"]:
                names = [s.get("DomainName", "")] + list(
                    s.get("SubjectAlternativeNameSummaries", [])
                )
                certs.append({**s, "names": sorted({n for n in names if n})})
        return certs


# ── wizard ───────────────────────────────────────────────────────────────────


class Wizard:
    def __init__(self, manifest: Path, ui: UI, answers: dict):
        self.manifest = manifest
        self.ui = ui
        self.answers = answers
        self.text = manifest.read_text(encoding="utf-8")
        self.raw = yaml.safe_load(self.text) or {}
        self.existing = ((self.raw.get("use_cases") or {}).get(USE_CASE)) or {}
        self.aws: Aws | None = None
        self.cfg: dict[str, Any] = {}

    # defaults: answers file > existing block > built-in
    def default_for(self, key: str, fallback=None):
        if key in self.answers:
            return self.answers[key]
        return self.existing.get(key, fallback)

    # 0 ─────────────────────────────────────────────────────────────────────
    def step_platform(self) -> None:
        header("0. Platform settings this use case depends on")
        region = self.ui.ask(
            "AWS Region to deploy to",
            self.answers.get("region") or self.raw.get("region") or "eu-west-1",
            lambda v: (
                None
                if re.match(r"^[a-z]{2}(-gov)?-[a-z]+-\d$", v)
                else "not a Region name"
            ),
        )
        self.aws = Aws(region)
        new = self.text
        if self.raw.get("region") != region:
            new = set_top_scalar(new, "region", region) or new + f"\nregion: {region}\n"
        pinned = str((self.raw.get("deployment") or {}).get("platform_account", ""))
        if pinned and pinned != self.aws.account:
            raise SystemExit(
                f"FAIL: platform.yaml is pinned to account {pinned}, credentials are for {self.aws.account}"
            )
        print(
            f"  Signed in to AWS account {self.aws.account} as {who_am_i(self.aws.identity)}"
            + (" (the account platform.yaml is pinned to)" if pinned else "")
        )
        if not pinned:
            if not self.ui.confirm(
                f"Deploy to account {self.aws.account} and pin platform.yaml to it (deploys refuse any other)?",
                True,
            ):
                raise SystemExit(
                    "stopped: sign in to the target account (aws sso login --profile ...) and run again"
                )
            new = put_nested_scalar(
                new, "deployment", "platform_account", f'"{self.aws.account}"'
            )
        new = self._ask_identity(new)
        networking_on = bool((self.raw.get("security") or {}).get("networking"))
        state = self._networking_stack_state()
        if state != "deployed":
            lead = (
                "needs the networking module (security.networking is already on)."
                if networking_on
                else "so the wizard turns on the networking module (security.networking: true)."
            )
            intro(
                "Platform network",
                f"The gateway runs in the platform's private network, {lead}",
                "It creates a VPC with a NAT gateway, endpoints for the AWS services the platform",
                "uses and no inbound access (a few USD per day), and the platform's agent",
                "runtimes move into it. Nothing is created until you deploy.",
            )
        if not networking_on:
            new = put_nested_scalar(
                new, "security", "networking", "true", "VPC the use case runs in"
            )
        new = self._ask_vpc_range(new, state)
        profiles = self.aws.anthropic_profiles()
        model = (self.raw.get("agents") or {}).get(
            "model_id"
        ) or "us.anthropic.claude-sonnet-4-6"
        if model not in profiles:
            print(
                f"  The platform's own sample agent (the EBA orchestrator runtime) uses\n"
                f"  {model!r} by default, which isn't offered in {region} (doctor would FAIL).\n"
                f"  Pick ONE model for it. This is not the Claude Code / Cowork catalog:\n"
                f"  you choose those models, several of them, in step 5."
            )
            geo = region_geo_prefix(region)
            sonnet = [p for p in profiles if "sonnet" in p]
            local = [p for p in sonnet if p.startswith(geo + ".")]
            pick = self.ui.ask(
                "Model for the platform's sample agent (one profile ID)",
                self.answers.get("platform_model_id")
                or (local or sonnet or profiles)[-1],
                lambda v: (
                    None
                    if v in profiles
                    else "enter exactly ONE ACTIVE profile ID, e.g. "
                    + ((local or sonnet or profiles)[-1])
                ),
            )
            new = (
                set_nested_scalar(
                    new, "agents", "model_id", pick, "available in this Region"
                )
                or new
            )
            allowed = (self.raw.get("agents") or {}).get("allowed_models") or []
            if model in allowed:
                # agents.model_id must be in the allow-list, and the allow-list is
                # a deliberate IAM boundary: swap only the entry that this Region
                # can't serve, and say so.
                print(
                    f"  agents.allowed_models pins {model!r}. The platform requires\n"
                    f"  agents.model_id to be in it, so {pick!r} must take its place."
                )
                if not self.ui.confirm(
                    f"Replace {model} with {pick} in agents.allowed_models?", True
                ):
                    raise SystemExit(
                        "stopped: platform.yaml unchanged. Set agents.model_id and "
                        "agents.allowed_models to the same available model, then run again."
                    )
                new = replace_in_section(new, "agents", model, pick)
            self.answers["platform_model_id"] = pick
        self.answers["region"] = region
        self._write_if_changed(new, "platform settings")

    def _ask_identity(self, new: str) -> str:
        """The identity provider people sign in with. Only Entra ID is supported today.
        The app IDs are asked later: the gateway sign-in in step 3, and the AgentCore
        Gateway app in step 7 (only if the tools are wanted)."""
        ident = self.raw.get("identity") or {}
        if ident.get("idp") == "entra_id" and ident.get("mode", "direct") == "direct":
            print("  Platform sign-in: Microsoft Entra ID")
            return new
        intro(
            "Identity provider",
            "People sign in to the platform through an identity provider, and the AgentCore",
            "Gateway checks the same tokens. Microsoft Entra ID is the only one this use case",
            "supports today. Use the app registered as 'AgentCore Gateway' in the walkthrough.",
        )
        self.ui.choose(
            "Identity provider",
            ["entra_id: Microsoft Entra ID (the only one supported today)"],
            1,
        )
        return new

    def _networking_stack_state(self) -> str:
        """ "absent", "deployed" or "unknown" for <project>-<env>-networking.

        Only CloudFormation's own "does not exist" answer (or a stack being deleted)
        means absent. Any other error, such as AccessDenied, expired credentials,
        throttling or no connection, is "unknown": the caller must then keep the
        current VPC range, since a new one would replace a deployed VPC."""
        name = (
            f"{self.raw.get('project', 'agentcore-workshop')}-"
            f"{self.raw.get('environment', 'dev')}-networking"
        )
        try:
            stacks = self.aws.client("cloudformation").describe_stacks(StackName=name)
            status = stacks["Stacks"][0]["StackStatus"]
        except Exception as e:  # noqa: BLE001 - classified below, never treated as absent by default
            err = (getattr(e, "response", None) or {}).get("Error") or {}
            if err.get("Code") == "ValidationError" and "does not exist" in str(
                err.get("Message", "")
            ):
                return "absent"
            self._stack_check_error = err.get("Code") or e.__class__.__name__
            return "unknown"
        # DELETE_FAILED keeps the stack and its VPC: still deployed.
        return (
            "absent"
            if status in ("DELETE_IN_PROGRESS", "DELETE_COMPLETE")
            else "deployed"
        )

    def _ask_vpc_range(self, new: str, state: str | None = None) -> str:
        """Ask for the platform VPC range (security.vpc_cidr), the default in brackets.
        Asked only when the networking stack is known to be absent: a new range would
        replace a deployed VPC and everything in it."""
        current = platform_vpc(self.raw)
        if state is None:
            state = self._networking_stack_state()
        if state == "deployed":
            print(
                f"\n  The networking stack is already deployed, so its VPC range stays {current}.\n"
                "  Changing security.vpc_cidr now would replace the VPC and everything in it."
            )
            return new
        if state == "unknown":
            print(
                f"\n  ! Couldn't check whether the networking stack is deployed "
                f"({getattr(self, '_stack_check_error', 'error')}),\n"
                f"    so the VPC range stays {current}. If this is the first deploy, set\n"
                "    security.vpc_cidr in platform.yaml by hand, or fix the access and run again."
            )
            return new
        intro(
            "Platform VPC range",
            "The platform VPC needs an address range that none of your corporate networks use.",
            f"The default is {VPC_CIDR_DEFAULT}; keep it if you have no preference.",
        )

        def ok(v: str) -> str | None:
            try:
                parse_vpc_cidr(v)
            except ValueError as e:
                return str(e)
            return None

        vpc = str(
            parse_vpc_cidr(
                self.ui.ask(
                    "Platform VPC range (a private /16 to /20)",
                    self.answers.get("vpc_cidr") or current,
                    ok,
                )
            )
        )
        if vpc == current:
            return new
        return put_nested_scalar(
            new,
            "security",
            "vpc_cidr",
            vpc,
            "the platform VPC range; must not overlap client_cidrs",
        )

    # 1 ─────────────────────────────────────────────────────────────────────
    def step_hostname(self) -> None:
        header(
            "1. Hostname, DNS and corporate networks (docs/walkthrough.md: Choose the hostname)"
        )
        host_re = re.compile(gc._HOST)
        conf = self.cfg
        intro(
            "Hostname and DNS",
            "Pick a name in a domain your corporate DNS serves, such as claude.corp.example.com.",
            "It must resolve only to private addresses: Claude Code refuses a gateway on a public one.",
        )
        conf["hostname"] = self.ui.ask(
            "Gateway hostname developers use (e.g. claude.corp.example.com)",
            self.answers.get("hostname"),
            lambda v: None if host_re.match(v) else "not a valid DNS name",
        )
        dns = self.default_for("dns", {}) or {}
        intro(
            "DNS record",
            "The hostname must point at the gateway's internal load balancer. Choose who creates",
            "that record:",
        )
        mode = ["customer", "route53"][
            self.ui.choose(
                "DNS mode",
                [
                    (
                        "customer: you add one CNAME in your corporate DNS after deploying (recommended;\n"
                        "       most corporate DNS can resolve AWS names)"
                    ),
                    (
                        "route53: the stack writes the record in a Route 53 private zone. Use it if your\n"
                        "       DNS can't resolve AWS names; it also needs a Route 53 Resolver inbound\n"
                        "       endpoint and a conditional forward of the zone from your DNS"
                    ),
                ],
                2 if dns.get("mode") == "route53" else 1,
            )
            - 1
        ]
        conf["dns"] = {"mode": mode}
        if mode == "route53":
            zone = (dns.get("private_zone") or {}).get("name") or conf[
                "hostname"
            ].split(".", 1)[1]
            conf["dns"]["private_zone"] = {
                "name": self.ui.ask("Private zone name", zone)
            }

        def cidrs_ok(items):
            try:
                bad = [
                    x
                    for x in items
                    if ipaddress.ip_network(x, strict=True).version != 4
                ]
            except ValueError as e:
                return str(e)
            if not items:
                return "at least one CIDR"
            if bad:
                return f"IPv4 only: {bad}"
            broad = [c for c in items if gc.too_broad(c)]
            if broad:
                return (
                    f"{broad} are too broad (wider than /{gc.MIN_CLIENT_PREFIX}): "
                    "list the networks developers connect from"
                )
            # Clients inside the VPC must stay out of its private subnets (the
            # gateway's trusted proxies). A clash with the VPC is handled next, by
            # offering another VPC range.
            # A range in the VPC's private subnets can't be fixed by moving the VPC
            # here (it is a VPC subnet): refuse it. A clash is handled next, by
            # offering another VPC range.
            vpc = platform_vpc(self.raw)
            private = [ipaddress.ip_network(p) for p in private_subnet_cidrs(vpc)]
            bad = [
                c
                for c in items
                if any(ipaddress.ip_network(c).overlaps(p) for p in private)
                and ipaddress.ip_network(c).subnet_of(ipaddress.ip_network(vpc))
            ]
            return (
                client_problems(bad, vpc, has_client_subnets(self.raw))[0]
                if bad
                else None
            )

        intro(
            "Corporate networks",
            "Give the networks developers connect from, such as the VPN client pool, not every",
            "range routed to the VPC. Very wide ranges such as 0.0.0.0/0 are refused.",
        )
        conf["client_cidrs"] = self.ui.ask_list(
            "Networks developers connect from, comma-separated CIDRs (e.g. 172.16.0.0/16)",
            self.answers.get("client_cidrs"),
            cidrs_ok,
        )
        # Off unless chosen. Independent of client_cidrs. --yes and
        # non-interactive runs never turn it on: only an explicit
        # client_vpn_access: true in the answers file or an interactive "y" does.
        vpn = False
        if has_client_vpn(self.raw):
            given = self.answers.get("client_vpn_access")
            if given is not None:
                vpn = given is True
            elif self.ui.interactive and not self.ui.assume_yes:
                vpn = self.ui.confirm(
                    "The platform has a Client VPN (security.client_vpn, non-production). "
                    "Also let its users reach the gateway?",
                    False,
                )
        if vpn:
            conf["client_vpn_access"] = True
        else:
            conf.pop("client_vpn_access", None)
        self._platform_network(conf["client_cidrs"])

    def _platform_network(self, client_cidrs: list[str]) -> None:
        """The platform VPC must not overlap the networks developers connect from.

        If it does, ask for another VPC range and write it to platform.yaml
        (security.vpc_cidr). trusted_proxies is not asked: the stack derives it from
        the VPC range, and a stale explicit one is dropped."""
        vpc = platform_vpc(self.raw)
        clash = clashes_with_vpc(client_cidrs, vpc, has_client_subnets(self.raw))
        if clash:
            print(
                f"\n  ! {clash} overlap the platform VPC {vpc}: traffic to them would stay\n"
                "    inside the VPC. Pick a different range for the VPC. Do this before the first\n"
                "    deploy: changing it later replaces the VPC and everything in it."
            )
            given = self.answers.get("vpc_cidr")
            if not (self.ui.interactive or given):
                raise SystemExit(
                    "stopped: client_cidrs overlap the platform VPC. Set security.vpc_cidr in "
                    "platform.yaml, or put vpc_cidr in the --answers file, then run again."
                )

            def vpc_ok(v: str) -> str | None:
                try:
                    parse_vpc_cidr(v)
                except ValueError as e:
                    return str(e)
                bad = overlaps_platform_vpc(client_cidrs, v)
                return f"{bad} overlap {v}" if bad else None

            vpc = parse_vpc_cidr(
                self.ui.ask(
                    "Platform VPC range (a private /16 to /20)",
                    given or suggest_vpc_cidr(client_cidrs) or None,
                    vpc_ok,
                )
            )
            vpc = str(vpc)
            self._write_if_changed(
                put_nested_scalar(
                    self.text,
                    "security",
                    "vpc_cidr",
                    vpc,
                    "the platform VPC; must not overlap client_cidrs",
                ),
                "platform VPC range",
            )
        else:
            inside = in_public_subnets(client_cidrs, vpc, has_client_subnets(self.raw))
            print(
                f"  platform VPC {vpc}: no clash with the networks above"
                + (
                    f"; {inside} are in the VPC's client or public subnets (in-VPC clients, e.g. a test desktop)"
                    if inside
                    else ""
                )
            )
        explicit = self.existing.get("trusted_proxies") or []
        net = ipaddress.ip_network(vpc)
        if explicit and all(ipaddress.ip_network(p).subnet_of(net) for p in explicit):
            self.cfg["trusted_proxies"] = explicit
        else:
            self.cfg.pop("trusted_proxies", None)

    # 2 ─────────────────────────────────────────────────────────────────────
    def step_certificate(self) -> None:
        header("2. TLS certificate in ACM (docs/walkthrough.md: Get a certificate)")
        host = self.cfg["hostname"]
        intro(
            "Certificate",
            f"The load balancer needs a TLS certificate for {host}, in ACM in this Region.",
            "Which source fits depends on the name; each option says when.",
        )
        certs = [x for x in self.aws.certificates() if cert_covers(host, x["names"])]
        opts, actions = [], []
        for x in certs:
            opts.append(
                f"use existing {x['Status']} {x.get('Type', '')} {', '.join(x['names'])}  ({x['CertificateArn'][-12:]})"
            )
            actions.append(("existing", x))
        public = is_public_name(host)
        if public:
            opts.append(
                "request a NEW ACM public certificate: for a name in a public domain you own\n"
                "       (DNS validation; free, renews itself)"
            )
            actions.append(("request", None))
        else:
            print(
                f"  {host} is under an internal-only domain: a public ACM certificate can't be\n"
                "  validated for it, so that option is not offered. Use your PKI or the test CA."
            )
        opts += [
            (
                "import a certificate from your company PKI (PEM files): for an internal-only name\n"
                "       such as .internal or .corp"
            ),
            (
                "TEST ONLY: create a local test CA and import a certificate signed by it\n"
                "       (laptops must trust that CA)"
            ),
        ]
        actions += [("import", None), ("testca", None)]
        current = self.default_for("certificate_arn")
        # Default: the certificate already in platform.yaml, else any existing
        # match, else a new public certificate (public names) or import.
        default = next(
            (
                i
                for i, (k, x) in enumerate(actions, 1)
                if k == "existing" and x["CertificateArn"] == current
            ),
            1,
        )
        kind, cert = actions[self.ui.choose("Certificate", opts, default) - 1]
        self.cfg["certificate_private_ca"] = False
        if kind == "existing":
            self.cfg["certificate_arn"] = cert["CertificateArn"]
            self.cfg["certificate_private_ca"] = cert.get(
                "Type"
            ) == "IMPORTED" and bool(self.default_for("certificate_private_ca", False))
            if cert.get("Type") == "IMPORTED":
                self.cfg["certificate_private_ca"] = self.ui.confirm(
                    "Is this imported certificate signed by a private CA?",
                    bool(self.default_for("certificate_private_ca", False)),
                )
            if cert["Status"] == "PENDING_VALIDATION":
                self._acm_validation(cert["CertificateArn"])
        elif kind == "request":
            self._acm_request(host)
        elif kind == "import":
            self._acm_import()
        else:
            self._test_ca(host)

    def _acm_request(self, host: str) -> None:
        if not self.ui.confirm(
            f"Request a public ACM certificate for {host} in {self.aws.region}?"
        ):
            raise SystemExit("stopped: no certificate")
        arn = self.aws.client("acm").request_certificate(
            DomainName=host,
            ValidationMethod="DNS",
            Tags=[{"Key": "purpose", "Value": USE_CASE}],
        )["CertificateArn"]
        print(f"  requested {arn}")
        self.cfg["certificate_arn"] = arn
        self._acm_validation(arn)

    def _acm_validation(self, arn: str) -> None:
        acm = self.aws.client("acm")
        rec = None
        for _ in range(
            20
        ):  # the validation record appears a few seconds after the request
            opts = acm.describe_certificate(CertificateArn=arn)["Certificate"].get(
                "DomainValidationOptions", []
            )
            rec = opts[0].get("ResourceRecord") if opts else None
            if rec:
                break
            time.sleep(3)
        if not rec:
            print(
                "  ! ACM hasn't published the validation record yet; re-run the wizard in a minute."
            )
            return
        print(
            "  Add this record in the PUBLIC DNS zone of the domain (validation only; the ALB stays internal):"
        )
        print(f"    {rec['Name']}  {rec['Type']}  {rec['Value']}")
        r53 = self.aws.client("route53")
        zones = [
            z
            for p in r53.get_paginator("list_hosted_zones").paginate()
            for z in p["HostedZones"]
        ]
        zone = best_public_zone(
            rec["Name"].rstrip(".").split(".", 1)[1]
            if rec["Name"].startswith("_")
            else rec["Name"],
            zones,
        )
        if zone and self.ui.confirm(
            f"Public zone {zone['Name']} is in this account. Create the record there?",
            True,
        ):
            r53.change_resource_record_sets(
                HostedZoneId=zone["Id"],
                ChangeBatch={
                    "Changes": [
                        {
                            "Action": "UPSERT",
                            "ResourceRecordSet": {
                                "Name": rec["Name"],
                                "Type": rec["Type"],
                                "TTL": 300,
                                "ResourceRecords": [{"Value": rec["Value"]}],
                            },
                        }
                    ]
                },
            )
            print("  record created")
        elif not zone:
            print(
                "  No public hosted zone for this domain in the account: hand the record to the DNS team."
            )
        if self.ui.confirm(
            "Wait up to 10 minutes for ACM to issue the certificate?", True
        ):
            try:
                acm.get_waiter("certificate_validated").wait(
                    CertificateArn=arn, WaiterConfig={"Delay": 15, "MaxAttempts": 40}
                )
                print("  ISSUED")
            except Exception:  # noqa: BLE001 - timeout or failed validation: report, continue
                print(
                    "  ! not issued yet. `setup.py check` reports the status; deploy only once it is ISSUED."
                )

    def _acm_import(self) -> None:
        def readable(p):
            return None if clean_path(p).is_file() else "file not found"

        cert = clean_path(self.ui.ask("Certificate PEM file", validate=readable))
        key = clean_path(
            self.ui.ask(
                "Private key PEM file (read locally, sent only to ACM)",
                validate=readable,
            )
        )
        chain = self.ui.ask("Chain PEM file (empty if none)", "")
        if not self.ui.confirm(f"Import {cert.name} into ACM in {self.aws.region}?"):
            raise SystemExit("stopped: no certificate")
        try:
            private_key = unlock_private_key(
                key.read_bytes(),
                lambda: getpass.getpass("  Private key password (hidden): "),
            )
        except ImportError:
            raise SystemExit(
                "FAIL: the 'cryptography' package is missing. Run: pip install -r requirements.txt"
            ) from None
        args = {
            "Certificate": cert.read_bytes(),
            "PrivateKey": private_key,
            "Tags": [{"Key": "purpose", "Value": USE_CASE}],
        }
        if chain:
            args["CertificateChain"] = clean_path(chain).read_bytes()
        self.cfg["certificate_arn"] = self.aws.client("acm").import_certificate(**args)[
            "CertificateArn"
        ]
        self.cfg["certificate_private_ca"] = self.ui.confirm(
            "Signed by a private CA (laptops must trust it)?", False
        )
        print(f"  imported {self.cfg['certificate_arn']}")
        print("  Imported certificates do NOT auto-renew: re-import before expiry.")

    def _test_ca(self, host: str) -> None:
        print(
            "  TEST ONLY. Laptops must trust this CA, and it never renews. Not for customers."
        )
        ca_dir = Path(
            self.ui.ask(
                "Directory for the test CA and keys",
                str(Path.home() / ".claude-3p-test-pki" / host),
            )
        ).expanduser()
        if not self.ui.confirm(
            f"Create a test CA in {ca_dir} and import a certificate for {host} into ACM?"
        ):
            raise SystemExit("stopped: no certificate")
        try:
            files = generate_test_pki(host, ca_dir)
        except ImportError:
            raise SystemExit(
                "FAIL: the 'cryptography' package is missing. Run: pip install -r requirements.txt"
            ) from None
        try:
            ca_dir.chmod(0o700)
        except OSError:
            pass
        if os.name == "nt":
            print(
                f"  (Windows can't restrict file permissions from here: keep {ca_dir} private)"
            )
        self.cfg["certificate_arn"] = self.aws.client("acm").import_certificate(
            Certificate=files["cert"].read_bytes(),
            PrivateKey=files["key"].read_bytes(),
            CertificateChain=files["ca"].read_bytes(),
            Tags=[{"Key": "purpose", "Value": f"{USE_CASE}-test"}],
        )["CertificateArn"]
        self.cfg["certificate_private_ca"] = True
        print(
            f"  imported {self.cfg['certificate_arn']}; CA certificate for laptops: {files['ca']}"
        )

    # 3 ─────────────────────────────────────────────────────────────────────
    def step_entra(self) -> None:
        header(
            "3. Microsoft Entra ID (docs/walkthrough.md: Register the Entra application)"
        )
        intro(
            "Sign-in",
            "Employees sign in with Microsoft Entra ID. These values come from the app you",
            "registered for the gateway. The email domains limit who can sign in.",
        )
        guid = re.compile(gc._GUID)
        old = self.default_for("oidc", {}) or {}
        platform = self.raw.get("identity") or {}
        tenant = self.ui.ask(
            "Directory (tenant) ID (Entra admin center > Overview)",
            self.answers.get("tenant_id") or platform.get("tenant_id") or None,
            lambda v: None if guid.match(v) else "not a GUID",
        )
        client = self.ui.ask(
            "Application (client) ID of the gateway app (App registrations > Overview)",
            self.answers.get("client_id"),
            lambda v: None if guid.match(v) else "not a GUID",
        )
        domains = self.ui.ask_list(
            "Email domains allowed to sign in (e.g. corp.example.com)",
            self.answers.get("email_domains"),
            lambda xs: None if xs else "at least one domain",
        )
        oidc: dict[str, Any] = {
            "tenant_id": tenant,
            "client_id": client,
            "client_secret_name": self.answers.get("secret_name")
            or old.get("client_secret_name")
            or "claude-3p/entra-oidc",
            "allowed_email_domains": domains,
        }
        if self.ui.confirm(
            "Fall back to preferred_username when users have no mail attribute (common in test tenants)?",
            bool(old.get("email_claim")),
        ):
            oidc["email_claim"] = ["email", "preferred_username"]
        # Sign-in restrictions the wizard doesn't ask about (allowed_roles,
        # groups_claim, extra_auth_params, ...) must survive a re-run.
        for key, value in (self.existing.get("oidc") or {}).items():
            if key != "email_claim":  # answered above
                oidc.setdefault(key, value)
        self.cfg["oidc"] = oidc
        redirect = f"https://{self.cfg['hostname']}/oauth/callback"
        print(
            "  On the app registration, check (docs/walkthrough.md, Register the Entra application):"
        )
        for line in (
            f"Authentication > Web redirect URI: {redirect}",
            "Certificates & secrets: a client secret whose value you have",
            "API permissions: Graph delegated openid, profile, email, offline_access + Grant admin consent",
            "Token configuration: optional claim email on the ID token",
            "App roles: one per team (Users/Groups); Enterprise app: Assignment required = Yes",
        ):
            print(f"    - {line}")
        self.app_roles = self._az_inspect(tenant, client, redirect)

    def _az_inspect(self, tenant: str, client: str, redirect: str) -> list[str]:
        az_exe = shutil.which("az")  # full path: on Windows it is az.cmd
        if not az_exe:
            print("  (Azure CLI not installed: the checks above are manual)")
            return []

        def az(*args):
            r = subprocess.run(  # nosec B603 - fixed argv, read-only az queries
                [az_exe, *args, "-o", "json"],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,  # a non-zero exit is handled: the check is skipped
            )
            return (
                json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else None
            )

        acct = az("account", "show")
        if not acct or acct.get("tenantId") != tenant:
            print(
                f"  (az is not signed in to tenant {tenant}: `az login --tenant {tenant} --allow-no-subscriptions` to auto-check)"
            )
            return []
        app = az("ad", "app", "show", "--id", client)
        if not app:
            print(
                "  ! az could not read the app registration (wrong client ID or no directory read rights)"
            )
            return []
        sp = az("ad", "sp", "show", "--id", client) or {}
        roles = [
            r["value"]
            for r in app.get("appRoles", [])
            if r.get("isEnabled") and r.get("value")
        ]
        claims = [
            c["name"] for c in (app.get("optionalClaims") or {}).get("idToken") or []
        ]
        checks = [
            (
                "Web redirect URI",
                redirect in (app.get("web") or {}).get("redirectUris", []),
            ),
            ("optional ID-token claim email", "email" in claims),
            (f"App roles defined ({', '.join(roles) or 'none'})", bool(roles)),
            ("Assignment required", bool(sp.get("appRoleAssignmentRequired"))),
        ]
        print("  Read from Entra with az (read-only):")
        for name, ok in checks:
            print(f"    [{'PASS' if ok else 'FAIL'}] {name}")
        return roles

    # 4 ─────────────────────────────────────────────────────────────────────
    def step_secret(self) -> None:
        header("4. Entra client secret in Secrets Manager")
        intro(
            "Client secret",
            "The gateway signs in to Entra with the app's client secret, kept in Secrets Manager.",
            "Employees never see it. Type it hidden: the wizard sends it only to Secrets Manager.",
            "Find it in Entra: App registrations > your app > Certificates & secrets > Client secrets.",
            "Copy the Value column (not the Secret ID). Entra shows it once: click New client secret",
            "if you no longer have it.",
        )
        oidc = self.cfg["oidc"]
        self._store_secret(oidc["client_secret_name"], oidc["client_id"])

    def _store_secret(self, name: str, client_id: str | None) -> None:
        sm = self.aws.client("secretsmanager")
        try:
            meta = sm.describe_secret(SecretId=name)
            if meta.get("DeletedDate"):
                raise SystemExit(
                    f"FAIL: secret {name} is scheduled for deletion; restore it or pick another name"
                )
            print(f"  {name} exists (value not read)")
            if not self.ui.confirm(
                f"Replace the value of {name} (for example after rotating the secret in Entra)?",
                False,
            ):
                return
            value = getpass.getpass("  New client secret value (hidden): ")
            if value and self.ui.confirm(f"Store the new value in {name}?", True):
                sm.put_secret_value(SecretId=name, SecretString=value)
                print(
                    "  stored (running gateway tasks pick it up on their next restart)"
                )
            return
        except sm.exceptions.ResourceNotFoundException:
            pass
        value = getpass.getpass(
            f"  Client secret VALUE of app {client_id} for {name} (hidden): "
        )
        if not value:
            raise SystemExit("stopped: no secret value entered")
        if not self.ui.confirm(f"Create secret {name} in {self.aws.region}?", True):
            raise SystemExit("stopped: secret not stored")
        sm.create_secret(
            Name=name,
            SecretString=value,
            Description=f"Entra client secret for {USE_CASE}",
            Tags=[{"Key": "purpose", "Value": USE_CASE}],
        )
        print(f"  created {name}")

    # 5 ─────────────────────────────────────────────────────────────────────
    def step_models(self) -> None:
        header(f"5. Model catalog (Anthropic profiles ACTIVE in {self.aws.region})")
        intro(
            "Models",
            "Pick the Bedrock models people can use. The next step gives each team a subset.",
            "eu./us./apac. keep inference in that geography; global. routes worldwide.",
        )
        profiles = self.aws.anthropic_profiles()
        prev = self.answers.get("models") or [
            m["bedrock"] for m in self.existing.get("models", [])
        ]
        for i, p in enumerate(profiles, 1):
            print(f"    {i:2}. {p}{'   *' if p in prev else ''}")
        default = (
            ",".join(str(profiles.index(p) + 1) for p in prev if p in profiles) or None
        )

        def pick(raw: str) -> tuple[list[str], str | None]:
            """The chosen profiles, or the reason the answer can't be used."""
            try:
                nums = [int(x) for x in raw.replace(" ", "").split(",") if x]
            except ValueError:
                return [], "use the numbers shown"
            if any(not 1 <= n <= len(profiles) for n in nums):
                return [], f"use the numbers shown (1 to {len(profiles)})"
            chosen = [profiles[n - 1] for n in nums]
            ids = [model_id_from_profile(p) for p in chosen]
            if not chosen or len(ids) != len(set(ids)):
                return [], (
                    "pick at least one model, and each model once "
                    "(not both eu. and global. of the same one)"
                )
            return chosen, None

        # The prompt's own validation retries on a keyboard and stops a replayed
        # answers file (--non-interactive), which would otherwise repeat forever.
        raw = self.ui.ask(
            "Numbers of the models to offer (comma-separated)",
            default,
            lambda v: pick(v)[1],
        )
        picked, _ = pick(raw)
        ids = [model_id_from_profile(p) for p in picked]
        self.cfg["models"] = [
            {"id": i, "label": model_label(i), "bedrock": p}
            for i, p in zip(ids, picked)
        ]
        for m in self.cfg["models"]:
            print(f"    {m['id']:22} {m['label']:20} {m['bedrock']}")
        self.answers["models"] = picked

    # 6 ─────────────────────────────────────────────────────────────────────
    def step_teams(self) -> None:
        header("6. Teams (Entra App Role -> models) and the default policy")
        intro(
            "Teams",
            "A team is an Entra App Role. A person gets the models and tool rules of the first",
            "team whose role they have; everyone else gets the default policy at the end.",
        )
        ids = [m["id"] for m in self.cfg["models"]]
        print(f"  catalog: {', '.join(ids)}")
        if getattr(self, "app_roles", None):
            print(f"  App Roles found in Entra: {', '.join(self.app_roles)}")

        def models_ok(xs):
            bad = [x for x in xs if x not in ids]
            return f"not in the catalog: {bad}" if bad else None

        def parse_models(v: str) -> list[str]:
            v = v.strip()
            return (
                []
                if v.lower() in ("none", "[]")
                else [x.strip() for x in v.split(",") if x.strip()]
            )

        def ask_models(prompt: str, default: list[str]) -> list[str]:
            raw = self.ui.ask(
                f'{prompt} ("none" for no models)',
                ", ".join(default) or "none",
                lambda v: models_ok(parse_models(v)),
            )
            return parse_models(raw)

        prev = self.answers.get("teams") or self.existing.get("teams") or []
        n = int(
            self.ui.ask(
                "How many teams",
                str(len(prev) or 1),
                lambda v: None if v.isdigit() else "a number",
            )
        )
        teams = []
        for i in range(n):
            p = prev[i] if i < len(prev) else {}
            print(f"  team {i + 1}:")
            t = {
                "name": self.ui.ask(
                    "Team label for platform.yaml (lowercase, e.g. engineering; the Entra role comes next)",
                    p.get("name"),
                    lambda v: (
                        None
                        if re.match(r"^[a-z0-9][a-z0-9-]{0,62}$", v)
                        else "lowercase letters, digits, -"
                    ),
                ),
                "entra_roles": self.ui.ask_list(
                    "Entra App Role value(s), exact spelling as in Entra (e.g. Claude.Engineering)",
                    [r for r in p.get("entra_roles") or [] if valid_role(r)] or None,
                    roles_ok,
                ),
                "models": ask_models("Models this team can use", p.get("models", ids)),
            }
            deny = self.ui.ask_list(
                "Claude Code tools this team can't use (empty for none, e.g. WebFetch, WebSearch)",
                p.get("deny_tools") or [],
            )
            if deny:
                t["deny_tools"] = deny
            teams.append(t)

        # Merge in what the wizard doesn't ask about (settings, desktop_settings,
        # start_model, ...) from the existing team with the same name, or the same
        # Entra roles when it was renamed. Never drop a policy silently.
        old_teams = self.existing.get("teams") or []

        def old_for(t: dict) -> dict:
            for o in old_teams:
                if o.get("name") == t["name"]:
                    return o
            for o in old_teams:
                if set(o.get("entra_roles") or []) == set(t["entra_roles"]):
                    return o
            return {}

        merged = [
            {**{k: v for k, v in old_for(t).items() if k not in _WIZARD_TEAM_KEYS}, **t}
            for t in teams
        ]
        kept = {id(o) for t in teams for o in [old_for(t)] if o}
        dropped = [o.get("name", "?") for o in old_teams if id(o) not in kept]
        if dropped:
            print(
                f"  ! These existing teams are not in your answers: {', '.join(dropped)}"
            )
            if not self.ui.confirm(
                "Remove them, with their roles, models and tool rules from platform.yaml?"
            ):
                raise SystemExit(
                    "stopped: platform.yaml unchanged. Re-run and keep those teams."
                )
        self.cfg["teams"] = merged
        pd = self.answers.get("default") or self.existing.get("default") or {}
        intro(
            "Default policy",
            "People who sign in but have none of the team roles above get these models.",
            "The tools denied here also apply to every team.",
        )
        # An explicit `models: []` is a deny-all policy; only a missing key gets
        # the suggested model.
        default = {
            "models": ask_models(
                "Models for people in no team", pd.get("models", ids[-1:])
            )
        }
        deny = self.ui.ask_list(
            "Claude Code tools denied for everyone (empty for none)",
            pd.get("deny_tools", ["Read(./.env)"]),
        )
        if deny:
            default["deny_tools"] = deny
        self.cfg["default"] = {
            **{
                k: v
                for k, v in (self.existing.get("default") or {}).items()
                if k not in _WIZARD_POLICY_KEYS
            },
            **default,
        }
        self.answers["teams"], self.answers["default"] = teams, default

    # 7 ─────────────────────────────────────────────────────────────────────
    def step_agentcore(self) -> None:
        header("7. AgentCore Gateway tools in Claude Code and Cowork (optional)")
        intro(
            "AgentCore tools",
            "Adds the platform's AgentCore Gateway (web search and other targets) as an MCP",
            "server. People sign in to it with Entra ID; no proxy, no Cognito. It needs the",
            "platform's auth and gateway stacks; without the tools, only networking is deployed.",
        )
        prev = self.existing.get("agentcore_tools") or {}
        if not self.ui.confirm(
            "Give Claude Code and Cowork the AgentCore tools?", bool(prev)
        ):
            self.cfg.pop("agentcore_tools", None)
            return
        oidc = self.cfg["oidc"]
        ident = self.raw.get("identity") or {}
        current = ident.get("client_id") if ident.get("idp") == "entra_id" else None
        intro(
            "AgentCore Gateway app",
            "The AgentCore Gateway checks Entra tokens of one app. The walkthrough recommends a",
            "second app for it ('Register the AgentCore Gateway in Entra'), so its settings",
            "can't affect the gateway sign-in. Without one, the app from step 3 is used.",
        )
        second = self.ui.decide(
            "Do you have (or will you create) a second Entra app for the AgentCore Gateway?",
            bool(current) and current != oidc["client_id"],
            self.answers.get("second_app"),
        )
        if second:
            guid = re.compile(gc._GUID)

            def second_app_ok(v: str) -> str | None:
                if not guid.match(v):
                    return "not a GUID"
                if v == oidc["client_id"]:
                    return (
                        "that is the gateway app from step 3; answer no above to use it"
                    )
                return None

            tenant = self.ui.ask(
                "Directory (tenant) ID of that app",
                ident.get("tenant_id") or oidc["tenant_id"],
                lambda v: None if guid.match(v) else "not a GUID",
            )
            client = self.ui.ask(
                "Application (client) ID of the 'AgentCore Gateway' app",
                self.answers.get("platform_client_id")
                or (current if current != oidc["client_id"] else None)
                or prev.get("client_id"),
                second_app_ok,
            )
            secret = second_app_secret_name(
                ident.get("client_secret_name"), oidc["client_secret_name"]
            )
            self._store_secret(secret, client)
        else:
            tenant, client = oidc["tenant_id"], oidc["client_id"]
            secret = oidc["client_secret_name"]
            print(f"  Using the gateway app {client} and its secret {secret}.")
            print(
                f"  ! That app now also needs the AgentCore Gateway settings, or sign-in to the\n"
                "    tools fails (walkthrough: Register the AgentCore Gateway in Entra, One app):\n"
                '    - Manifest: "requestedAccessTokenVersion": 2\n'
                f"    - Expose an API: Application ID URI api://{client}, scope gateway.invoke\n"
                "    - Authentication > Mobile and desktop applications:\n"
                "      http://127.0.0.1:53280/callback and http://localhost:53280/callback\n"
                "    - after deploying: the AgentCore Gateway URL in identifierUris (manifest)"
            )
        self.platform_identity = {
            "tenant_id": tenant,
            "client_id": client,
            "client_secret_name": secret,
        }
        block: dict[str, Any] = {"client_id": client}
        names = [t["name"] for t in self.cfg.get("teams", [])]

        def teams_ok(v: str) -> str | None:
            bad = sorted({x.strip() for x in v.split(",") if x.strip()} - set(names))
            return f"not a team: {bad}" if bad else None

        # ask, not ask_list: an empty answer ("everyone") is a valid default.
        teams = [
            x.strip()
            for x in self.ui.ask(
                f"Teams that get the tools (empty for everyone; teams: {', '.join(names) or 'none'})",
                ", ".join(prev.get("teams") or []),
                teams_ok,
            ).split(",")
            if x.strip()
        ]
        if teams:
            block["teams"] = teams
        url = f"/{self.raw.get('project', 'agentcore-workshop')}/{self.raw.get('environment', 'dev')}/gateway/url"
        try:
            found = self.aws.client("ssm").get_parameter(Name=url)["Parameter"]["Value"]
            print(f"  AgentCore Gateway found: {found}")
            print(
                "  In Entra, this URL must be an Application ID URI of that app (manifest)."
            )
        except Exception:  # noqa: BLE001 - not deployed yet is a normal first run
            print(
                f"  AgentCore Gateway not deployed yet ({url} missing). Deploy the platform's\n"
                "  gateway stack too; then add its URL in Entra as described in the walkthrough."
            )
        self.cfg["agentcore_tools"] = block

    # 8 ─────────────────────────────────────────────────────────────────────
    def step_write(self) -> None:
        header("8. Write platform.yaml")
        cfg = {"claude_version": self._claude_version(), **self.cfg}
        # Keep every key the wizard doesn't ask about (spend_admin_roles, guardrail,
        # desktop, policy_mode, ...), including ones added by hand or in later versions.
        for k, v in self.existing.items():
            if k not in _WIZARD_OWNED_KEYS and k not in cfg:
                cfg[k] = v
        while True:  # the same validation as `deploy.sh design`
            try:
                gc.load(cfg)
                break
            except ValueError as e:
                print("  ! The configuration is not valid yet:")
                for line in readable_errors(e):
                    print(f"      - {line}")
                if not self.ui.interactive or not self.ui.confirm(
                    "Go back to the teams and default policy (step 6) to fix it?", True
                ):
                    raise SystemExit(
                        "stopped: platform.yaml unchanged. Re-run the wizard to fix the values above."
                    ) from None
                self.step_teams()
                cfg.update(teams=self.cfg["teams"], default=self.cfg["default"])
        print(paint("  What you chose", _LIGHT_BLUE))
        aws = getattr(self, "aws", None)
        platform = {
            "account": aws.account if aws else None,
            "region": aws.region if aws else None,
            "vpc": platform_vpc(self.raw),
        }
        for line in summary_lines(cfg, platform):
            print(f"    {line}")
        print(f"\n  The block that will be written to {self.manifest}:\n")
        print(render_block(cfg))
        text = self.text
        ident = getattr(self, "platform_identity", None)
        changes = (
            identity_changes(self.raw.get("identity") or {}, ident)
            if ident and cfg.get("agentcore_tools")
            else []
        )
        if changes:
            print(
                "\n  ! The platform's sign-in (identity in platform.yaml) changes too. It applies\n"
                "    to the whole platform, not only this use case: after the next deploy, the\n"
                "    platform's clients must sign in with this Entra app.\n"
                + "\n".join(f"      {line}" for line in changes)
            )
            for key, value in (
                ("idp", "entra_id"),
                ("mode", "direct"),
                ("tenant_id", f'"{ident["tenant_id"]}"'),
                ("client_id", f'"{ident["client_id"]}"'),
                ("client_secret_name", ident["client_secret_name"]),
            ):
                text = put_nested_scalar(text, "identity", key, value)
        what = "this block and the identity change" if changes else "this block"
        if not self.ui.confirm(
            f"Write {what} into {self.manifest} (a backup goes to {BACKUP_DIR})?",
            True,
        ):
            raise SystemExit("stopped: platform.yaml unchanged")
        self._write_if_changed(upsert_use_case_block(text, cfg), "use-case block")
        self._save_answers()

    def _claude_version(self) -> str:
        current = self.default_for("claude_version")
        try:
            with urllib.request.urlopen(STABLE_URL, timeout=5) as r:  # nosec B310 - fixed https URL
                stable = r.read().decode().strip()
        except Exception:  # noqa: BLE001 - offline: keep the current pin
            stable = None
        return self.ui.ask(
            f"Claude Code version for the gateway (stable today: {stable or 'unknown'})",
            current or stable,
            lambda v: None if re.match(r"^\d+\.\d+\.\d+$", v) else "x.y.z",
        )

    def _write_if_changed(self, new: str, what: str) -> None:
        if new == self.text:
            return
        backup = backup_path(self.manifest)
        shutil.copyfile(self.manifest, backup)
        backup.chmod(0o600)
        self.manifest.write_text(new, encoding="utf-8")
        self.text, self.raw = new, yaml.safe_load(new) or {}
        print(f"  platform.yaml updated ({what})")

    def _save_answers(self) -> None:
        ANSWERS_DIR.mkdir(exist_ok=True)
        path = (
            ANSWERS_DIR
            / f"{self.raw.get('project', 'agentcore-workshop')}-{self.raw.get('environment', 'dev')}.answers.yaml"
        )
        # Generic choices only (Region, models, teams). Customer identifiers
        # (tenant, app, domains, hostname, networks, certificate) are never saved
        # and never offered as defaults; add them by hand to replay a run.
        keep = {k: v for k, v in self.answers.items() if k in GENERIC_ANSWER_KEYS}
        ANSWERS_DIR.chmod(0o700)
        path.write_text(yaml.safe_dump(keep, sort_keys=False), encoding="utf-8")
        path.chmod(0o600)
        print(f"  generic answers saved (no identifiers, no secrets): {path}")

    def run(self) -> int:
        self.step_platform()
        self.step_hostname()
        self.step_certificate()
        self.step_entra()
        self.step_secret()
        self.step_models()
        self.step_teams()
        self.step_agentcore()
        self.step_write()
        return check(self.manifest)


# ── check (read-only) ────────────────────────────────────────────────────────


def check(manifest: Path) -> int:
    header("9. Check (read-only)")
    results: list[tuple[str, str]] = []

    def record_result(level, msg):
        results.append((level, msg))
        print(f"  [{status_tag(level)}] {msg}")

    raw = yaml.safe_load(manifest.read_text(encoding="utf-8")) or {}
    block = (raw.get("use_cases") or {}).get(USE_CASE)
    if block is None:
        record_result("FAIL", f"use_cases.{USE_CASE} missing in {manifest}")
        return 1
    vpc = platform_vpc(raw)
    block = dict(block)
    if "trusted_proxies" not in block:
        # stack.py derives them from the VPC range; validate the block as it will be built.
        try:
            block["trusted_proxies"] = private_subnet_cidrs(vpc)
        except ValueError:
            pass  # reported below as an invalid VPC range
    try:
        cfg = gc.load(block)
        record_result("PASS", "use-case block valid")
    except ValueError as e:
        record_result("FAIL", f"use-case block invalid: {e}")
        return 1
    try:
        from infra_utils.platform_config import load_platform_config

        os.environ.setdefault("PLATFORM_ALLOW_PLACEHOLDERS", "0")
        load_platform_config(manifest)
        record_result("PASS", "platform.yaml valid (deploy.sh design rules)")
    except Exception as e:  # noqa: BLE001 - any validation error is a FAIL line, not a crash
        record_result("FAIL", f"platform.yaml: {e}")
    region = raw.get("region") or "us-east-1"
    try:
        aws = Aws(region)
    except Exception as e:  # noqa: BLE001 - no or expired credentials: report and stop
        record_result("FAIL", f"AWS credentials: {e}")
        return 1
    pinned = str((raw.get("deployment") or {}).get("platform_account", ""))
    record_result(
        "PASS" if pinned == aws.account else ("WARN" if not pinned else "FAIL"),
        f"account {aws.account}" + (f", pinned {pinned}" if pinned else ", not pinned"),
    )
    record_result(
        "PASS" if (raw.get("security") or {}).get("networking") else "FAIL",
        "security.networking on",
    )
    try:
        parse_vpc_cidr(vpc)
        problems = client_problems(cfg.client_cidrs, vpc, has_client_subnets(raw))
        record_result(
            "FAIL" if problems else "PASS",
            f"client_cidrs vs platform VPC {vpc}"
            + (f": {'; '.join(problems)}" if problems else ""),
        )
        outside = [
            p
            for p in cfg.trusted_proxies
            if not ipaddress.ip_network(p).subnet_of(ipaddress.ip_network(vpc))
        ]
        if outside:
            record_result(
                "FAIL",
                f"trusted_proxies {outside} are outside the platform VPC {vpc}: remove them",
            )
    except ValueError as e:
        record_result("FAIL", str(e))
    try:
        cert = aws.client("acm").describe_certificate(
            CertificateArn=cfg.certificate_arn
        )["Certificate"]
        names = [cert.get("DomainName", "")] + cert.get("SubjectAlternativeNames", [])
        record_result(
            "PASS" if cert["Status"] == "ISSUED" else "FAIL",
            f"certificate {cert['Status']} ({cert.get('Type')})",
        )
        record_result(
            "PASS" if cert_covers(cfg.hostname, names) else "FAIL",
            f"certificate covers {cfg.hostname}",
        )
        if cert.get("NotAfter"):
            days = (cert["NotAfter"].timestamp() - time.time()) / 86400
            record_result(
                "PASS" if days > 30 else "WARN",
                f"certificate valid {int(days)} more days"
                + (
                    ""
                    if cert.get("Type") == "AMAZON_ISSUED"
                    else " (imported: no auto-renewal)"
                ),
            )
    except Exception as e:  # noqa: BLE001 - not found or no access: a FAIL line for this check
        record_result("FAIL", f"certificate {cfg.certificate_arn}: {e}")
    try:
        secret_meta = aws.client("secretsmanager").describe_secret(
            SecretId=cfg.oidc.client_secret_name
        )
        current = any(
            "AWSCURRENT" in s
            for s in (secret_meta.get("VersionIdsToStages") or {}).values()
        )
        record_result(
            "PASS" if current and not secret_meta.get("DeletedDate") else "FAIL",
            f"secret {cfg.oidc.client_secret_name} present (value not read)",
        )
    except Exception as e:  # noqa: BLE001 - not found or no access: a FAIL line for this check
        record_result(
            "FAIL", f"secret {cfg.oidc.client_secret_name}: {e.__class__.__name__}"
        )
    try:
        profiles = set(aws.anthropic_profiles())
        missing = [
            m.bedrock
            for m in cfg.models
            if not m.bedrock.startswith("arn:") and m.bedrock not in profiles
        ]
        record_result(
            "FAIL" if missing else "PASS",
            "catalog models ACTIVE in "
            + region
            + (f"; missing {missing}" if missing else ""),
        )
        pm = (raw.get("agents") or {}).get(
            "model_id"
        ) or "us.anthropic.claude-sonnet-4-6"
        record_result(
            "PASS" if pm in profiles else "WARN",
            f"platform agent model {pm}"
            + ("" if pm in profiles else " not in this Region (doctor FAIL)"),
        )
    except Exception as e:  # noqa: BLE001 - listing is advisory: WARN, keep checking
        record_result("WARN", f"Bedrock profiles not listed: {e.__class__.__name__}")
    try:
        aws.client("ec2").describe_vpc_endpoint_services(
            ServiceNames=[f"com.amazonaws.{region}.bedrock-agentcore.gateway"]
        )
        record_result(
            "PASS", "AgentCore Gateway VPC endpoint service offered (networking stack)"
        )
    except Exception:  # noqa: BLE001 - not offered or no access: a FAIL line for this check
        record_result(
            "FAIL", f"AgentCore Gateway VPC endpoint service not offered in {region}"
        )
    if cfg.agentcore_tools:
        ident = raw.get("identity") or {}
        direct = ident.get("idp") == "entra_id" and ident.get("mode") == "direct"
        record_result(
            "PASS" if direct else "FAIL",
            "platform identity is Entra direct mode (AgentCore Gateway accepts Entra tokens)",
        )
        record_result(
            "PASS"
            if ident.get("client_id") == cfg.agentcore_tools.client_id
            else "FAIL",
            "agentcore_tools.client_id equals identity.client_id",
        )
        name = f"/{raw.get('project', 'agentcore-workshop')}/{raw.get('environment', 'dev')}/gateway/url"
        try:
            aws.client("ssm").get_parameter(Name=name)
            record_result("PASS", f"AgentCore Gateway deployed ({name})")
        except Exception:  # noqa: BLE001 - missing parameter is the normal first run: WARN
            record_result(
                "WARN", f"AgentCore Gateway not deployed yet ({name}); deploy it first"
            )
    fails = sum(1 for lvl, _ in results if lvl == "FAIL")
    print(f"\n  {len(results) - fails} ok/warn, {fails} failed.")
    if not fails:
        project, env = (
            raw.get("project", "agentcore-workshop"),
            raw.get("environment", "dev"),
        )
        default_manifest = (REPO / "platform.yaml").resolve()
        env_prefix = (
            ""
            if manifest.resolve() == default_manifest
            else f"PLATFORM_CONFIG={manifest} "
        )
        core = ["networking"] + (["auth", "gateway"] if cfg.agentcore_tools else [])
        stacks = " ".join(
            [f"{project}-{env}-{s}" for s in core] + [f"{project}-{env}-uc-{USE_CASE}"]
        )
        print("  Next (from the repository root):")
        print(f"    {env_prefix}./scripts/deploy.sh design")
        print(f"    {env_prefix}./scripts/deploy.sh doctor")
        print(
            f'    {env_prefix}NON_INTERACTIVE=1 ./scripts/deploy.sh deploy --stack "{stacks}"'
        )
        print(f"    {env_prefix}.venv/bin/python use-cases/{USE_CASE}/verify.py")
    return 1 if fails else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("command", nargs="?", choices=["run", "check"], default="run")
    ap.add_argument(
        "--manifest",
        default=os.environ.get("PLATFORM_CONFIG", str(REPO / "platform.yaml")),
    )
    ap.add_argument("--answers", help="answers file from a previous run (no secrets)")
    ap.add_argument(
        "--non-interactive",
        action="store_true",
        help="take every answer from --answers/defaults",
    )
    ap.add_argument(
        "--yes", action="store_true", help="confirm every change (use with care)"
    )
    ap.add_argument(
        "--debug", action="store_true", help="show full tracebacks on unexpected errors"
    )
    args = ap.parse_args(argv)
    manifest = Path(args.manifest).expanduser()
    if not manifest.exists():
        print(
            f"FAIL: {manifest} not found. Create it first: ./scripts/deploy.sh design --profile greenfield"
        )
        return 1
    if args.command == "check":
        return check(manifest)
    answers = (
        yaml.safe_load(Path(args.answers).expanduser().read_text(encoding="utf-8"))
        if args.answers
        else {}
    )
    ui = UI(
        interactive=not args.non_interactive and sys.stdin.isatty(), assume_yes=args.yes
    )
    print(
        f"claude-3p-on-bedrock setup wizard\n  manifest: {manifest}\n  Nothing changes in AWS without your 'y'."
    )
    try:
        return Wizard(manifest, ui, answers or {}).run()
    except KeyboardInterrupt:
        print(
            "\n  stopped (Ctrl-C). Re-run any time: completed steps are skipped or offered as defaults."
        )
        return 130
    except Exception as e:  # a customer gets a message, not a traceback
        if args.debug:
            raise
        print(f"\nFAIL: {e.__class__.__name__}: {e}")
        print(
            "  Nothing more was changed. Re-run the wizard: completed steps are offered as defaults."
        )
        print("  Add --debug to see the full error.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
