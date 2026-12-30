"""claude-3p-on-bedrock setup wizard: the pure helpers that edit platform.yaml,
derive model ids and labels, and match certificates. No AWS calls."""

import importlib.util
import io
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
UC = REPO / "use-cases" / "claude-3p-on-bedrock"
spec = importlib.util.spec_from_file_location("c3p_setup", UC / "setup.py")
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)

GREENFIELD = (REPO / "presets" / "greenfield.yaml").read_text()
BLOCK = {"claude_version": "2.1.311", "hostname": "claude.corp.example.com"}


def test_model_ids_and_labels():
    cases = {
        "eu.anthropic.claude-haiku-4-5-20251001-v1:0": (
            "claude-haiku-4-5",
            "Claude Haiku 4.5",
        ),
        "eu.anthropic.claude-opus-5": ("claude-opus-5", "Claude Opus 5"),
        "global.anthropic.claude-sonnet-5-5": (
            "claude-sonnet-5-5",
            "Claude Sonnet 5.5",
        ),
        "eu.anthropic.claude-opus-4-6-v1": ("claude-opus-4-6", "Claude Opus 4.6"),
        "global.anthropic.claude-sonnet-4-20250514-v1:0": (
            "claude-sonnet-4",
            "Claude Sonnet 4",
        ),
    }
    for profile, (mid, label) in cases.items():
        assert setup.model_id_from_profile(profile) == mid
        assert setup.model_label(mid) == label


def test_cert_coverage():
    assert setup.cert_covers("claude.corp.example.com", ["claude.corp.example.com"])
    assert setup.cert_covers("claude.corp.example.com", ["*.corp.example.com"])
    assert not setup.cert_covers(
        "claude.corp.example.com", ["*.example.com"]
    )  # one label only
    assert not setup.cert_covers("claude.corp.example.com", ["other.corp.example.com"])


def test_platform_vpc_overlap():
    # Any overlap at all: what picking a VPC range must avoid.
    assert setup.overlaps_platform_vpc(["10.0.5.0/24", "172.16.0.0/22"]) == [
        "10.0.5.0/24"
    ]
    assert setup.overlaps_platform_vpc(["172.16.0.0/22"]) == []


def test_clash_is_an_overlap_outside_the_vpc_subnets():
    # Default VPC 10.0.0.0/16: public 10.0.0.0/24 and 10.0.1.0/24, private .2 and .3.
    assert setup.clashes_with_vpc(["10.0.0.0/8"]) == ["10.0.0.0/8"]  # contains the VPC
    assert setup.clashes_with_vpc(["10.0.100.0/24"]) == [
        "10.0.100.0/24"
    ]  # unused space
    assert (
        setup.clashes_with_vpc(["10.0.0.0/24"]) == []
    )  # a public subnet: in-VPC client
    assert setup.clashes_with_vpc(["10.0.2.0/24"]) == []  # private: refused elsewhere
    assert setup.clashes_with_vpc(["192.168.0.0/22"]) == []
    assert setup.in_public_subnets(["10.0.0.0/24", "10.0.1.128/25", "10.0.2.0/24"]) == [
        "10.0.0.0/24",
        "10.0.1.128/25",
    ]


def test_best_public_zone_ignores_private_and_prefers_longest():
    zones = [
        {"Name": "example.com.", "Config": {"PrivateZone": False}},
        {"Name": "corp.example.com.", "Config": {"PrivateZone": False}},
        {"Name": "claude.corp.example.com.", "Config": {"PrivateZone": True}},
    ]
    assert (
        setup.best_public_zone("claude.corp.example.com", zones)["Name"]
        == "corp.example.com."
    )
    assert setup.best_public_zone("claude.other.org", zones) is None


def test_block_appended_and_comments_kept():
    out = setup.upsert_use_case_block(GREENFIELD, BLOCK)
    doc = yaml.safe_load(out)
    assert (
        doc["use_cases"]["claude-3p-on-bedrock"]["hostname"]
        == "claude.corp.example.com"
    )
    for (
        line
    ) in GREENFIELD.splitlines():  # every original line, comments included, survives
        assert line in out


def test_block_replaced_in_place_and_neighbours_kept():
    text = "project: p\nuse_cases:\n  other: {}\n  claude-3p-on-bedrock:\n    hostname: old.example.com\n    models: []\n\nobservability:\n  alarms: true\n"
    out = setup.upsert_use_case_block(text, BLOCK)
    doc = yaml.safe_load(out)
    assert doc["use_cases"]["other"] == {}
    assert doc["use_cases"]["claude-3p-on-bedrock"] == BLOCK
    assert doc["observability"] == {"alarms": True}
    assert "old.example.com" not in out


def test_inline_empty_use_cases():
    out = setup.upsert_use_case_block("project: p\nuse_cases: {}\n", BLOCK)
    assert yaml.safe_load(out)["use_cases"]["claude-3p-on-bedrock"] == BLOCK


def test_nested_scalar_edits():
    out = setup.set_nested_scalar(GREENFIELD, "security", "networking", "true", "VPC")
    assert yaml.safe_load(out)["security"] == {"networking": True}
    out = setup.set_nested_scalar(
        out, "agents", "model_id", "eu.anthropic.claude-sonnet-4-6"
    )
    agents = yaml.safe_load(out)["agents"]
    assert agents == {
        "pattern": "orchestrator",
        "model_id": "eu.anthropic.claude-sonnet-4-6",
    }
    out = setup.set_nested_scalar(
        out, "agents", "model_id", "eu.anthropic.claude-opus-5"
    )
    assert (
        yaml.safe_load(out)["agents"]["model_id"] == "eu.anthropic.claude-opus-5"
    )  # replaced, not duplicated
    out = setup.set_nested_scalar(
        out, "deployment", "platform_account", '"111111111111"'
    )
    assert yaml.safe_load(out)["deployment"]["platform_account"] == "111111111111"
    assert setup.set_nested_scalar(out, "nosuchkey", "x", "1") is None


def test_top_scalar_edit():
    out = setup.set_top_scalar(GREENFIELD, "region", "eu-west-1")
    assert yaml.safe_load(out)["region"] == "eu-west-1"


def test_check_fails_cleanly_without_the_block(tmp_path):
    m = tmp_path / "platform.yaml"
    m.write_text(GREENFIELD)
    r = subprocess.run(  # nosec B603 - runs this repo's script, fixed argv
        [sys.executable, str(UC / "setup.py"), "check", "--manifest", str(m)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r.returncode == 1
    assert "use_cases.claude-3p-on-bedrock missing" in r.stdout
    assert "Traceback" not in r.stderr


def test_public_certificate_only_for_public_names():
    # Found in the wizard test: a public ACM request for a .internal name stays pending forever.
    assert setup.is_public_name("claude.corp.example.com")
    for internal in (
        "claude.example.internal",
        "claude.local",
        "gw.corp",
        "x.home.arpa",
    ):
        assert not setup.is_public_name(internal)


def test_region_geo_prefix():
    # The suggested platform model should keep inference in the deployment's geography.
    assert setup.region_geo_prefix("eu-west-1") == "eu"
    assert setup.region_geo_prefix("us-east-1") == "us"
    assert setup.region_geo_prefix("ap-southeast-2") == "apac"


def test_role_values_checked_at_entry():
    # Found in the wizard test: pasted text was accepted, then offered back as the default.
    assert setup.valid_role("Claude.Engineering")
    assert not setup.valid_role("=== 6. Teams (Entra App Role -> models) ===")
    assert not setup.valid_role("  ")
    assert setup.roles_ok(["Claude.Engineering"]) is None
    assert "no spaces" in setup.roles_ok(["Claude Engineering"])
    assert setup.roles_ok([]) == "at least one role"


def test_validation_errors_are_readable():
    import pytest

    gc = setup.gc
    with pytest.raises(ValueError) as exc:
        gc.load({"claude_version": "nope"})
    lines = setup.readable_errors(exc.value)
    assert any(line.startswith("claude_version:") for line in lines)
    assert not any("Traceback" in line for line in lines)


def test_answers_file_keeps_no_customer_identifiers(tmp_path, monkeypatch):
    # The answers file must never carry tenant/app ids, domains, hostnames or networks.
    monkeypatch.setattr(setup, "ANSWERS_DIR", tmp_path / "answers")
    w = setup.Wizard.__new__(setup.Wizard)
    w.raw = {"project": "p", "environment": "e"}
    w.answers = {
        "region": "eu-west-1",
        "models": ["eu.anthropic.claude-opus-5"],
        "tenant_id": "00000000-0000-0000-0000-000000000000",
        "client_id": "11111111-1111-1111-1111-111111111111",
        "email_domains": ["corp.example.com"],
        "hostname": "claude.corp.example.com",
        "client_cidrs": ["172.16.0.0/16"],
    }
    (tmp_path / "answers").mkdir()
    w._save_answers()
    f = tmp_path / "answers" / "p-e.answers.yaml"
    saved = yaml.safe_load(f.read_text())
    assert set(saved) == {"region", "models"}
    assert oct(f.stat().st_mode & 0o777) == "0o600"


def test_backups_go_outside_the_repository(tmp_path, monkeypatch):
    monkeypatch.setattr(setup, "ANSWERS_DIR", tmp_path / "a")
    monkeypatch.setattr(setup, "BACKUP_DIR", tmp_path / "a" / "backups")
    b = setup.backup_path(REPO / "platform.yaml")
    assert REPO not in b.parents
    assert b.name.startswith("platform.yaml.")


class _NoSSM:
    def client(self, name):
        class C:
            def get_parameter(self, Name):
                raise RuntimeError("ParameterNotFound")

        return C()


_TENANT = "9a8b7c6d-1111-2222-3333-444455556666"
_GATEWAY_APP = "7a7a7a7a-1111-2222-3333-444455556666"


def _agentcore_wizard(identity: dict, existing: dict | None = None):
    w = setup.Wizard.__new__(setup.Wizard)
    w.raw = {"project": "p", "environment": "e", "identity": identity}
    w.existing = existing or {}
    w.cfg = {
        "teams": [{"name": "engineering"}, {"name": "contractors"}],
        "oidc": {
            "tenant_id": _TENANT,
            "client_id": _GATEWAY_APP,
            "client_secret_name": "claude-3p/entra-oidc",
        },
    }
    w.answers = {}
    w.aws = _NoSSM()
    w.ui = setup.UI(interactive=False, assume_yes=True)
    w.stored = []
    w._store_secret = lambda name, client: w.stored.append((name, client))
    return w


def test_agentcore_reuses_the_gateway_app_without_a_second_one():
    w = _agentcore_wizard({"idp": "cognito"})
    w.ui.confirm = lambda prompt, default=False: "second Entra app" not in prompt
    w.step_agentcore()
    assert w.cfg["agentcore_tools"] == {"client_id": _GATEWAY_APP}
    assert w.platform_identity == {
        "tenant_id": _TENANT,
        "client_id": _GATEWAY_APP,
        "client_secret_name": "claude-3p/entra-oidc",
    }
    assert w.stored == []  # the gateway app's secret is already stored in step 4


def test_agentcore_with_a_second_app_asks_its_ids_and_stores_its_secret():
    second = "2c3d4e5f-1111-2222-3333-444455556666"
    w = _agentcore_wizard({"idp": "cognito"})
    w.answers.update(platform_client_id=second, second_app=True)
    w.step_agentcore()
    assert w.cfg["agentcore_tools"] == {"client_id": second}
    assert w.platform_identity == {
        "tenant_id": _TENANT,  # defaulted from step 3
        "client_id": second,
        "client_secret_name": "agentcore/entra-platform",
    }
    assert w.stored == [("agentcore/entra-platform", second)]


def test_second_app_cannot_be_the_gateway_app():
    w = _agentcore_wizard({"idp": "cognito"})
    w.answers.update(platform_client_id=_GATEWAY_APP, second_app=True)
    with pytest.raises(SystemExit, match="gateway app from step 3"):
        w.step_agentcore()


def test_agentcore_rerun_keeps_the_existing_second_app_and_teams():
    second = "2c3d4e5f-1111-2222-3333-444455556666"
    w = _agentcore_wizard(
        {
            "idp": "entra_id",
            "mode": "direct",
            "tenant_id": _TENANT,
            "client_id": second,
            "client_secret_name": "agentcore/entra-platform",
        },
        {"agentcore_tools": {"client_id": second, "teams": ["engineering"]}},
    )
    w.ui = setup.UI(interactive=False, assume_yes=False)
    w.ui.confirm = lambda prompt, default=False: default  # Enter on every question
    w.step_agentcore()
    assert w.cfg["agentcore_tools"] == {"client_id": second, "teams": ["engineering"]}
    assert w.platform_identity["client_id"] == second


def test_no_tools_means_no_second_app_and_no_identity_change():
    w = _agentcore_wizard({"idp": "cognito"})
    w.ui.confirm = lambda prompt, default=False: False
    w.step_agentcore()
    assert "agentcore_tools" not in w.cfg
    assert not hasattr(w, "platform_identity") and w.stored == []


# ── re-running the wizard must not lose what it doesn't ask about ────────────
def _wizard(existing: dict, answers: dict | None = None, *, yes: bool = True):
    w = setup.Wizard.__new__(setup.Wizard)
    w.raw = {"project": "p", "environment": "e"}
    w.existing = existing
    w.answers = answers or {}
    w.cfg = {
        "hostname": "claude.corp.example.com",
        "models": [{"id": "m1"}, {"id": "m2"}],
    }
    w.ui = setup.UI(interactive=False, assume_yes=yes)
    w._az_inspect = lambda *a: []
    return w


_TENANT = "9a8b7c6d-1111-2222-3333-444455556666"
_APP = "1f2e3d4c-1111-2222-3333-444455556666"


def test_rerun_keeps_sign_in_restrictions_it_does_not_ask_about():
    old_oidc = {
        "tenant_id": _TENANT,
        "client_id": _APP,
        "client_secret_name": "claude-3p/entra-oidc",
        "allowed_email_domains": ["corp.example.com"],
        "allowed_roles": ["Claude.Engineering"],
        "groups_claim": "groups",
        "extra_auth_params": {"domain_hint": "corp.example.com"},
    }
    w = _wizard(
        {"oidc": old_oidc},
        {
            "tenant_id": _TENANT,
            "client_id": _APP,
            "email_domains": ["corp.example.com"],
        },
    )
    w.step_entra()
    oidc = w.cfg["oidc"]
    assert oidc["allowed_roles"] == ["Claude.Engineering"]
    assert oidc["groups_claim"] == "groups"
    assert oidc["extra_auth_params"] == {"domain_hint": "corp.example.com"}


_OLD_TEAM = {
    "name": "engineering",
    "entra_roles": ["Claude.Engineering"],
    "models": ["m1"],
    "start_model": "m1",
    "settings": {"permissions": {"ask": ["Bash"]}},
    "desktop_settings": {"disabledBuiltinTools": ["WebFetch"]},
}


def test_rerun_keeps_team_and_default_policy_fields():
    w = _wizard(
        {
            "teams": [_OLD_TEAM],
            "default": {"models": ["m2"], "settings": {"model": "m2"}},
        }
    )
    w.step_teams()
    (team,) = w.cfg["teams"]
    assert team["start_model"] == "m1"
    assert team["settings"] == {"permissions": {"ask": ["Bash"]}}
    assert team["desktop_settings"] == {"disabledBuiltinTools": ["WebFetch"]}
    assert w.cfg["default"]["settings"] == {"model": "m2"}
    # The answers file keeps only what the wizard asked, no policy fields.
    assert "settings" not in w.answers["teams"][0]


def test_rerun_follows_a_renamed_team_by_its_roles():
    w = _wizard(
        {"teams": [_OLD_TEAM]},
        {"teams": [{**_OLD_TEAM, "name": "platform"}]},
    )
    w.step_teams()
    assert w.cfg["teams"][0]["name"] == "platform"
    assert w.cfg["teams"][0]["settings"] == _OLD_TEAM["settings"]


def test_explicit_empty_default_models_stay_empty():
    # `models: []` is a deny-all policy; accepting the defaults must not grant a model.
    w = _wizard({"teams": [_OLD_TEAM], "default": {"models": [], "deny_tools": []}})
    w.step_teams()
    assert w.cfg["default"]["models"] == []
    assert "deny_tools" not in w.cfg["default"]  # an explicit "none" stays none


def test_missing_default_models_get_the_suggestion():
    w = _wizard({"teams": [_OLD_TEAM]})
    w.step_teams()
    assert w.cfg["default"]["models"] == ["m2"]


def test_models_prompt_accepts_none():
    w = _wizard({"teams": [_OLD_TEAM]}, {"default": {"models": []}})
    w.step_teams()
    assert w.cfg["default"]["models"] == []


def test_removing_an_existing_team_needs_confirmation():
    other = {"name": "ops", "entra_roles": ["Claude.Ops"], "models": ["m2"]}
    answers = {"teams": [_OLD_TEAM]}  # one team, but two exist
    with pytest.raises(SystemExit, match="keep those teams"):
        _wizard({"teams": [_OLD_TEAM, other]}, answers, yes=False).step_teams()
    w = _wizard({"teams": [_OLD_TEAM, other]}, answers, yes=True)
    w.step_teams()
    assert [t["name"] for t in w.cfg["teams"]] == ["engineering"]


def test_replay_with_an_empty_optional_list():
    ui = setup.UI(interactive=False, assume_yes=False)
    assert ui.ask_list("denied tools", []) == []
    with pytest.raises(SystemExit, match="no answer"):
        ui.ask_list("domains", None)


def test_write_keeps_keys_the_wizard_does_not_own(tmp_path, monkeypatch):
    monkeypatch.setenv("PLATFORM_ALLOW_PLACEHOLDERS", "1")
    monkeypatch.setattr(setup, "BACKUP_DIR", tmp_path / "bak")
    monkeypatch.setattr(setup, "ANSWERS_DIR", tmp_path / "answers")
    (tmp_path / "answers").mkdir()
    fixture = (
        Path(__file__).parent / "fixtures" / "contract" / "claude-3p-on-bedrock.yaml"
    )
    manifest = tmp_path / "platform.yaml"
    manifest.write_text(fixture.read_text())
    block = yaml.safe_load(manifest.read_text())["use_cases"]["claude-3p-on-bedrock"]
    block.update(desktop=False, session_ttl_hours=4, spend_admin_roles=["Admins"])
    w = setup.Wizard(manifest, setup.UI(False, True), {})
    w.existing = block
    w.cfg = {
        k: v
        for k, v in block.items()
        if k not in ("desktop", "session_ttl_hours", "spend_admin_roles")
    }
    w._claude_version = lambda: "2.1.311"
    w.step_write()
    written = yaml.safe_load(manifest.read_text())["use_cases"]["claude-3p-on-bedrock"]
    assert written["desktop"] is False
    assert written["session_ttl_hours"] == 4
    assert written["spend_admin_roles"] == ["Admins"]


# ── upsert: flow-style use_cases, and the platform model allow-list ──────────
@pytest.mark.parametrize(
    "text",
    [
        "project: p\nuse_cases: {release-notes: {}}\nregion: eu-west-1\n",
        "project: p\nuse_cases: {release-notes: {x: 1}}  # others\nregion: eu-west-1\n",
        "project: p\nuse_cases: {\n  release-notes: {x: 1},\n  hello-platform: {}\n}\nregion: eu-west-1\n",
        "project: p\nuse_cases: {claude-3p-on-bedrock: {old: 1}, release-notes: {}}\nregion: eu-west-1\n",
    ],
)
def test_flow_style_use_cases_keep_the_other_use_cases(text):
    before = yaml.safe_load(text)["use_cases"]
    out = setup.upsert_use_case_block(text, {"claude_version": "2.1.311"})
    data = yaml.safe_load(out)
    assert out.count("use_cases:") == 1
    assert data["use_cases"]["claude-3p-on-bedrock"] == {"claude_version": "2.1.311"}
    for name, value in before.items():
        if name != "claude-3p-on-bedrock":
            assert data["use_cases"][name] == value
    assert data["region"] == "eu-west-1" and data["project"] == "p"


@pytest.mark.parametrize("empty", ["use_cases: null", "use_cases: ~", "use_cases:"])
def test_empty_use_cases_forms(empty):
    out = setup.upsert_use_case_block(f"project: p\n{empty}\nregion: r\n", {"a": 1})
    assert yaml.safe_load(out)["use_cases"] == {"claude-3p-on-bedrock": {"a": 1}}
    assert out.count("use_cases:") == 1


def test_use_cases_in_an_unsupported_form_is_refused():
    with pytest.raises(SystemExit, match="can't edit"):
        setup.upsert_use_case_block("use_cases: nothing\nregion: r\n", {"a": 1})


def test_replace_in_section_touches_only_that_section():
    text = (
        "agents:\n  model_id: us.m   # x\n  allowed_models:\n    - us.m\n    - us.m2\n"
        "other:\n  note: us.m\n"
    )
    out = setup.replace_in_section(text, "agents", "us.m", "eu.m")
    assert "- eu.m\n" in out and "- us.m2\n" in out  # whole token only
    assert "note: us.m\n" in out  # other sections untouched


def _missing_stack(name):
    from botocore.exceptions import ClientError

    return ClientError(
        {
            "Error": {
                "Code": "ValidationError",
                "Message": f"Stack with id {name} does not exist",
            }
        },
        "DescribeStacks",
    )


class _NoStacks:
    def describe_stacks(self, StackName):
        raise _missing_stack(StackName)


class _FakeAws:
    account = "123456789012"
    identity = "arn:aws:sts::123456789012:assumed-role/x/y"

    def __init__(self, region):
        self.region = region

    def client(self, name, region=None):
        assert name == "cloudformation"
        return _NoStacks()

    def anthropic_profiles(self):
        return ["eu.anthropic.claude-sonnet-4-6"]


_PINNED = """project: p
environment: e
region: eu-west-1
deployment:
  platform_account: "123456789012"
identity:
  idp: entra_id
  mode: direct
  tenant_id: "11111111-1111-1111-1111-111111111111"
  client_id: "22222222-2222-2222-2222-222222222222"
  client_secret_name: agentcore/entra-platform
security:
  networking: true
agents:
  model_id: us.anthropic.claude-sonnet-4-6
  allowed_models:
    - us.anthropic.claude-sonnet-4-6
"""


def _platform_wizard(tmp_path, monkeypatch, *, yes=True):
    monkeypatch.setattr(setup, "Aws", _FakeAws)
    monkeypatch.setattr(setup, "BACKUP_DIR", tmp_path / "bak")
    monkeypatch.setattr(setup, "ANSWERS_DIR", tmp_path / "answers")
    (tmp_path / "answers").mkdir()
    manifest = tmp_path / "platform.yaml"
    manifest.write_text(_PINNED)
    w = setup.Wizard(manifest, setup.UI(False, yes), {"region": "eu-west-1"})
    return w, manifest


def test_regional_model_swap_updates_the_allow_list(tmp_path, monkeypatch):
    w, manifest = _platform_wizard(tmp_path, monkeypatch)
    w.step_platform()
    agents = yaml.safe_load(manifest.read_text())["agents"]
    new = "eu.anthropic.claude-sonnet-4-6"
    assert agents["model_id"] == new
    assert agents["allowed_models"] == [new]  # model_id is always in the allow-list


def test_regional_model_swap_refused_leaves_platform_yaml_unchanged(
    tmp_path, monkeypatch
):
    w, manifest = _platform_wizard(tmp_path, monkeypatch)
    answers = iter([False])  # the account matches the pin: only the swap is asked
    monkeypatch.setattr(w.ui, "confirm", lambda *a, **k: next(answers, False))
    with pytest.raises(SystemExit, match="same available model"):
        w.step_platform()
    assert manifest.read_text() == _PINNED


# ── upsert: the old block is replaced whole, whatever its layout ─────────────
_NEW = {"claude_version": "2.1.320", "teams": [{"name": "new"}]}


def _upserted(text: str) -> tuple[str, dict]:
    out = setup.upsert_use_case_block(text, _NEW)
    return out, yaml.safe_load(out)


def test_old_block_with_a_two_space_comment_leaves_no_stale_fields():
    # YAML ignores a comment's indentation: fields after it still belong to the block.
    text = (
        "use_cases:\n"
        "  claude-3p-on-bedrock:\n"
        "    claude_version: 2.1.0\n"
        "  # a comment at two spaces\n"
        "    teams: [{name: old}]\n"
        "    default: {models: []}\n"
        "region: eu-west-1\n"
    )
    out, data = _upserted(text)
    assert data["use_cases"]["claude-3p-on-bedrock"] == _NEW
    assert (
        out.count("teams:") == 1 and "default" not in out
    )  # no stale or duplicate keys
    assert data["region"] == "eu-west-1"


def test_four_space_indentation_is_kept():
    text = (
        "use_cases:\n"
        "    release-notes: {x: 1}\n"
        "    claude-3p-on-bedrock:\n"
        "        claude_version: 2.1.0\n"
        "region: eu-west-1\n"
    )
    out, data = _upserted(text)
    assert data["use_cases"]["release-notes"] == {"x": 1}
    assert data["use_cases"]["claude-3p-on-bedrock"] == _NEW
    assert (
        "    claude-3p-on-bedrock:\n" in out and "\n  claude-3p-on-bedrock" not in out
    )


def test_new_block_follows_the_existing_indentation():
    text = "use_cases:\n    release-notes: {x: 1}\nregion: eu-west-1\n"
    out, data = _upserted(text)
    assert data["use_cases"]["claude-3p-on-bedrock"] == _NEW
    assert "\n    claude-3p-on-bedrock:\n" in out


def test_comments_after_the_block_and_other_use_cases_survive():
    text = (
        "use_cases:\n"
        "  claude-3p-on-bedrock:\n"
        "    claude_version: 2.1.0\n"
        "    guardrail: |\n"
        "      multi\n"
        "      line\n"
        "  # about the next one\n"
        "  release-notes: {}\n"
        "region: eu-west-1\n"
    )
    out, data = _upserted(text)
    assert "# about the next one" in out
    assert data["use_cases"]["release-notes"] == {}
    assert data["use_cases"]["claude-3p-on-bedrock"] == _NEW
    assert "multi" not in out


def test_empty_block_value_is_replaced():
    for old in ("claude-3p-on-bedrock: {}", "claude-3p-on-bedrock:"):
        _, data = _upserted(f"use_cases:\n  {old}\n  other: {{}}\nregion: r\n")
        assert data["use_cases"]["claude-3p-on-bedrock"] == _NEW
        assert data["use_cases"]["other"] == {}


# ── model catalog step: bad answers stop a replay instead of looping ─────────
class _ProfilesAws:
    region = "eu-west-1"

    def anthropic_profiles(self):
        return [
            "eu.anthropic.claude-sonnet-4-6",
            "global.anthropic.claude-sonnet-4-6",
            "eu.anthropic.claude-haiku-4-5-20251001-v1:0",
        ]


def _models_wizard(answers: dict):
    w = setup.Wizard.__new__(setup.Wizard)
    w.existing, w.answers, w.cfg = {}, answers, {}
    w.aws = _ProfilesAws()
    w.ui = setup.UI(interactive=False, assume_yes=True)
    return w


def test_replayed_catalog_with_the_same_model_twice_stops():
    # eu. and global. of one model collide on the same id: this used to repeat forever.
    w = _models_wizard(
        {
            "models": [
                "eu.anthropic.claude-sonnet-4-6",
                "global.anthropic.claude-sonnet-4-6",
            ]
        }
    )
    with pytest.raises(SystemExit, match="each model once"):
        w.step_models()


def test_replayed_catalog_with_a_missing_profile_stops():
    # No default can be derived, so there is no answer to replay.
    w = _models_wizard({"models": ["eu.anthropic.claude-opus-9"]})
    with pytest.raises(SystemExit, match="no answer"):
        w.step_models()


@pytest.mark.parametrize("answer", ["0", "4", "-1", "x", "1,,x"])
def test_model_numbers_outside_the_list_are_refused(answer):
    w = _models_wizard({})
    w.ui = setup.UI(interactive=False, assume_yes=True)
    original = w.ui.ask

    def ask(prompt, default=None, validate=None):
        return original(prompt, answer, validate)

    w.ui.ask = ask
    with pytest.raises(SystemExit, match="use the numbers shown"):
        w.step_models()


def test_a_valid_catalog_pick_is_kept():
    w = _models_wizard(
        {
            "models": [
                "eu.anthropic.claude-sonnet-4-6",
                "eu.anthropic.claude-haiku-4-5-20251001-v1:0",
            ]
        }
    )
    w.step_models()
    assert [m["bedrock"] for m in w.cfg["models"]] == w.answers["models"]
    assert len({m["id"] for m in w.cfg["models"]}) == 2


# ── the platform VPC range (security.vpc_cidr) ───────────────────────────────
def test_platform_vpc_is_read_from_the_file_or_defaults():
    assert setup.platform_vpc({}) == "10.0.0.0/16"
    assert setup.platform_vpc({"security": {"networking": True}}) == "10.0.0.0/16"
    assert setup.platform_vpc({"security": {"vpc_cidr": "172.20.0.0/16"}}) == (
        "172.20.0.0/16"
    )


def test_overlap_is_checked_against_the_given_range():
    assert setup.clashes_with_vpc(["172.16.0.0/12"], "172.20.0.0/16") == [
        "172.16.0.0/12"
    ]
    assert setup.clashes_with_vpc(["172.16.0.0/12"]) == []  # default 10.0.0.0/16
    assert setup.clashes_with_vpc(["172.20.0.0/24"], "172.20.0.0/16") == []  # public


def test_suggestion_avoids_the_networks_developers_use():
    assert setup.suggest_vpc_cidr(["10.0.5.0/24"]) == "172.20.0.0/16"
    assert setup.suggest_vpc_cidr(["172.16.0.0/12"]) == "10.200.0.0/16"
    assert setup.suggest_vpc_cidr(["10.0.0.0/8", "172.16.0.0/12"]) == "192.168.0.0/16"
    assert (
        setup.suggest_vpc_cidr(["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]) == ""
    )


def _vpc_wizard(tmp_path, monkeypatch, answers=None, existing=None, text=_PINNED):
    w, manifest = _platform_wizard(tmp_path, monkeypatch)
    manifest.write_text(text)
    w.text, w.raw = text, yaml.safe_load(text)
    w.answers = answers or {}
    w.existing = existing or {}
    w.cfg = {}
    return w, manifest


def test_no_clash_keeps_the_range_and_leaves_trusted_proxies_to_the_stack(
    tmp_path, monkeypatch
):
    w, manifest = _vpc_wizard(tmp_path, monkeypatch)
    w._platform_network(["172.16.0.0/22"])
    assert manifest.read_text() == _PINNED
    assert "trusted_proxies" not in w.cfg  # derived from the VPC range at synth


def test_a_clash_asks_for_another_range_and_writes_it(tmp_path, monkeypatch):
    # The corporate 10.0.0.0/8 contains the default VPC 10.0.0.0/16.
    w, manifest = _vpc_wizard(tmp_path, monkeypatch, {"vpc_cidr": "172.20.0.0/16"})
    w._platform_network(["10.0.0.0/8"])
    assert (
        yaml.safe_load(manifest.read_text())["security"]["vpc_cidr"] == "172.20.0.0/16"
    )
    assert yaml.safe_load(manifest.read_text())["security"]["networking"] is True


def test_a_clash_without_an_answer_stops_instead_of_guessing(tmp_path, monkeypatch):
    # Non-interactive: changing the VPC range replaces the VPC, so never silently.
    w, manifest = _vpc_wizard(tmp_path, monkeypatch)
    with pytest.raises(SystemExit, match="Set security.vpc_cidr"):
        w._platform_network(["10.0.100.0/24"])  # unused VPC space: a clash
    assert manifest.read_text() == _PINNED


def test_an_answer_that_still_overlaps_is_refused(tmp_path, monkeypatch):
    w, _ = _vpc_wizard(tmp_path, monkeypatch, {"vpc_cidr": "10.0.0.0/16"})
    with pytest.raises(SystemExit, match="no answer|overlap"):
        w._platform_network(["10.0.0.0/8"])


def test_a_client_in_a_public_subnet_needs_no_new_range(tmp_path, monkeypatch, capsys):
    # A test desktop in the public subnet 10.0.0.0/24 reaches the internal ALB directly.
    w, manifest = _vpc_wizard(tmp_path, monkeypatch)
    w._platform_network(["10.0.0.0/24", "192.168.0.0/22"])
    assert manifest.read_text() == _PINNED
    assert "in the VPC's client or public subnets" in capsys.readouterr().out


def test_explicit_trusted_proxies_are_kept_only_while_inside_the_vpc(
    tmp_path, monkeypatch
):
    inside = {"trusted_proxies": ["10.0.2.0/24", "10.0.3.0/24"]}
    w, _ = _vpc_wizard(tmp_path, monkeypatch, existing=inside)
    w._platform_network(["172.16.0.0/22"])
    assert w.cfg["trusted_proxies"] == ["10.0.2.0/24", "10.0.3.0/24"]
    # The VPC moved: the old ones would be wrong, so they are dropped and derived.
    moved = _PINNED.replace("security:\n", "security:\n  vpc_cidr: 172.20.0.0/16\n")
    (tmp_path / "moved").mkdir()
    w, _ = _vpc_wizard(tmp_path / "moved", monkeypatch, existing=inside, text=moved)
    w._platform_network(["192.168.0.0/22"])
    assert "trusted_proxies" not in w.cfg


def test_client_subnets_hold_in_vpc_clients_only_when_enabled():
    # Default VPC 10.0.0.0/16: the Clients subnets are 10.0.4.0/24 and 10.0.5.0/24.
    assert setup.client_homes("10.0.0.0/16", clients=True)[:2] == [
        "10.0.4.0/24",
        "10.0.5.0/24",
    ]
    assert setup.in_public_subnets(["10.0.4.0/24"], clients=True) == ["10.0.4.0/24"]
    assert setup.in_public_subnets(["10.0.4.0/24"]) == []  # not created: unused space
    assert setup.clashes_with_vpc(["10.0.4.0/24"], clients=True) == []
    assert setup.clashes_with_vpc(["10.0.4.0/24"]) == ["10.0.4.0/24"]


# ── The platform VPC range question (step 0) ──


class _CfnStacks:
    """A fake AWS client whose CloudFormation reports `status` for the networking
    stack, or no such stack when `status` is None."""

    def __init__(self, status=None):
        self.status = status

    def client(self, name, region=None):
        assert name == "cloudformation"
        status = self.status

        class C:
            def describe_stacks(self, StackName):
                assert StackName == "p-e-networking"
                if status is None:
                    raise _missing_stack(StackName)
                return {"Stacks": [{"StackStatus": status}]}

        return C()


def _range_wizard(tmp_path, monkeypatch, *, status=None, answers=None):
    w, _ = _vpc_wizard(tmp_path, monkeypatch, answers=answers)
    w.aws = _CfnStacks(status)
    return w


def test_vpc_range_default_is_kept_and_nothing_is_written(
    tmp_path, monkeypatch, capsys
):
    w = _range_wizard(tmp_path, monkeypatch)
    assert w._ask_vpc_range(w.text) == w.text  # Enter = the default: no vpc_cidr key
    assert "default is 10.0.0.0/16" in capsys.readouterr().out


def test_vpc_range_typed_by_the_customer_is_written(tmp_path, monkeypatch):
    w = _range_wizard(tmp_path, monkeypatch, answers={"vpc_cidr": "10.20.0.0/16"})
    new = w._ask_vpc_range(w.text)
    assert yaml.safe_load(new)["security"]["vpc_cidr"] == "10.20.0.0/16"
    assert yaml.safe_load(new)["security"]["networking"] is True  # rest untouched


def test_vpc_range_must_be_private_and_the_right_size(tmp_path, monkeypatch):
    for i, bad in enumerate(("8.8.0.0/16", "10.0.0.0/8", "10.0.0.0/24")):
        (tmp_path / str(i)).mkdir()
        w = _range_wizard(tmp_path / str(i), monkeypatch, answers={"vpc_cidr": bad})
        with pytest.raises(SystemExit, match="vpc_cidr"):
            w._ask_vpc_range(w.text)


def test_vpc_range_is_not_asked_once_the_networking_stack_exists(
    tmp_path, monkeypatch, capsys
):
    w = _range_wizard(
        tmp_path,
        monkeypatch,
        status="CREATE_COMPLETE",
        answers={"vpc_cidr": "10.20.0.0/16"},
    )
    assert w._ask_vpc_range(w.text) == w.text  # even with an answer: no change
    out = capsys.readouterr().out
    assert "already deployed" in out and "replace the VPC" in out


def test_vpc_range_is_asked_again_while_the_stack_is_being_deleted(
    tmp_path, monkeypatch
):
    w = _range_wizard(
        tmp_path,
        monkeypatch,
        status="DELETE_IN_PROGRESS",
        answers={"vpc_cidr": "10.20.0.0/16"},
    )
    assert "10.20.0.0/16" in w._ask_vpc_range(w.text)


def test_existing_vpc_range_is_the_default_shown(tmp_path, monkeypatch):
    text = _PINNED.replace("security:\n", "security:\n  vpc_cidr: 10.20.0.0/16\n")
    w, _ = _vpc_wizard(tmp_path, monkeypatch, text=text)
    w.aws = _CfnStacks()
    assert w._ask_vpc_range(w.text) == w.text  # Enter keeps 10.20.0.0/16


def test_step_platform_writes_the_vpc_range_the_customer_chose(tmp_path, monkeypatch):
    w, manifest = _platform_wizard(tmp_path, monkeypatch)
    w.answers["vpc_cidr"] = "10.20.0.0/16"
    w.step_platform()
    assert (
        yaml.safe_load(manifest.read_text())["security"]["vpc_cidr"] == "10.20.0.0/16"
    )


def test_step_platform_keeps_the_default_range_without_writing_it(
    tmp_path, monkeypatch
):
    w, manifest = _platform_wizard(tmp_path, monkeypatch)
    w.step_platform()
    assert "vpc_cidr" not in (yaml.safe_load(manifest.read_text())["security"])


# ── Readable output: colors only on a terminal, plain otherwise ──


class _Tty(io.StringIO):
    def isatty(self):
        return True


def test_no_color_when_output_is_not_a_terminal(capsys):
    setup.header("0. Platform settings")
    out = capsys.readouterr().out
    assert "\x1b" not in out and "=== 0. Platform settings" in out
    assert setup.status_tag("FAIL") == "FAIL"


@pytest.mark.parametrize("env", [{"NO_COLOR": "1"}, {"TERM": "dumb"}])
def test_no_color_when_asked_not_to(monkeypatch, env):
    monkeypatch.setattr(setup.sys, "stdout", _Tty())
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    assert setup.use_color()
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert not setup.use_color()
    assert setup.status_tag("PASS") == "PASS"


def test_status_tags_and_warnings_are_colored_on_a_terminal(monkeypatch):
    out = _Tty()
    monkeypatch.setattr(setup.sys, "stdout", out)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr(setup.os, "name", "posix")
    print(f"[{setup.status_tag('PASS')}] [{setup.status_tag('FAIL')}]", file=None)
    setup.print("  ! first line\n    second line of the warning")
    setup.print("  plain line")
    text = out.getvalue()
    assert "\x1b[32mPASS" in text and "\x1b[31mFAIL" in text
    # a warning and its continuation line are yellow, a normal line is not
    assert "\x1b[33m  ! first line" in text
    assert "\x1b[33m    second line of the warning" in text
    assert "\x1b[33m  plain line" not in text and "  plain line" in text


def test_warning_text_is_unchanged_without_color(capsys):
    setup.print("  ! something to read")
    assert capsys.readouterr().out == "  ! something to read\n"


def test_summary_lists_what_the_customer_chose():
    cfg = {
        "hostname": "claude.corp.example.com",
        "dns": {"mode": "route53", "private_zone": {"name": "corp.example.com"}},
        "certificate_arn": "arn:aws:acm:eu-west-1:1:certificate/x",
        "certificate_private_ca": True,
        "client_cidrs": ["172.16.0.0/22"],
        "oidc": {
            "tenant_id": "T",
            "client_id": "C",
            "allowed_email_domains": ["corp.example.com"],
        },
        "models": [{"id": "a"}, {"id": "b"}],
        "teams": [
            {"name": "eng", "entra_roles": ["Claude.Eng"], "models": ["a", "b"]},
            {"name": "ext", "entra_roles": ["Claude.Ext"], "models": ["a"]},
        ],
        "default": {"models": ["a"]},
        "agentcore_tools": {"client_id": "G"},
    }
    text = "\n".join(setup.summary_lines(cfg))
    assert all(line.startswith("- ") for line in setup.summary_lines(cfg))
    assert text.isascii()  # safe on any Windows console code page
    for part in (
        "https://claude.corp.example.com",
        "Route 53 private zone corp.example.com",
        "private CA: laptops must trust it",
        "172.16.0.0/22",
        "tenant T, app C",
        "eng (Claude.Eng): 2 models; ext (Claude.Ext): 1 model",
        "Everyone else:   1 model",  # labels are padded so the values line up
        "yes (app G)",
    ):
        assert part in text, part
    cfg2 = {"hostname": "h", "dns": {"mode": "customer"}, "oidc": {}}
    assert "CNAME in your corporate DNS" in "\n".join(setup.summary_lines(cfg2))


# ── Numbered questions ──


def _typed(monkeypatch, answers):
    """Replace input(): record each prompt, return the next answer."""
    prompts, queue = [], iter(answers)

    def fake_input(prompt=""):
        prompts.append(prompt)
        return next(queue)

    monkeypatch.setattr("builtins.input", fake_input)
    return prompts


def test_questions_are_numbered_in_order(monkeypatch):
    prompts = _typed(monkeypatch, ["x.example.com", "", "a, b", "2"])
    ui = setup.UI(interactive=True, assume_yes=False)
    ui.ask("Hostname")
    assert ui.confirm("Go on?", True) is True  # "" takes the default
    ui.ask_list("Domains", ["z"])
    ui.choose("Pick one", ["first", "second"])
    assert [p.split(")")[0].strip() for p in prompts] == ["Q1", "Q2", "Q3", "Q4"]
    assert "Q1) Hostname: " in prompts[0]
    assert "Go on? [Y/n]" in prompts[1]


def test_a_question_keeps_its_number_when_asked_again(monkeypatch):
    prompts = _typed(monkeypatch, ["bad", "also bad", "good", ""])
    ui = setup.UI(interactive=True, assume_yes=False)
    assert ui.ask("Name", None, lambda v: None if v == "good" else "not good") == "good"
    ui.confirm("Next?")
    assert [p.split(")")[0].strip() for p in prompts] == ["Q1", "Q1", "Q1", "Q2"]


def test_unattended_runs_number_their_answers_too(capsys):
    ui = setup.UI(interactive=False, assume_yes=True)
    assert ui.ask("Hostname", "h") == "h"
    ui.confirm("Write it?", True)
    ui.confirm("Again?", True)
    out = capsys.readouterr().out
    assert "Q2) Write it? [yes: --yes]" in out and "Q3) Again? [yes: --yes]" in out


def test_color_codes_in_prompts_are_marked_for_line_editing(monkeypatch):
    monkeypatch.setattr(setup.os, "name", "posix")
    assert setup.input_safe("\x1b[1mQ1)\x1b[0m") == "\x01\x1b[1m\x02Q1)\x01\x1b[0m\x02"
    monkeypatch.setattr(setup.os, "name", "nt")  # no readline: markers would print
    assert setup.input_safe("\x1b[1mQ1)\x1b[0m") == "\x1b[1mQ1)\x1b[0m"
    assert setup.input_safe("plain") == "plain"


def test_who_am_i_is_short_and_readable():
    sso = "arn:aws:sts::111122223333:assumed-role/AWSReservedSSO_AWSAdministratorAccess_0123456789abcdef/alice"
    assert setup.who_am_i(sso) == "AWSAdministratorAccess (alice)"
    assert setup.who_am_i("arn:aws:sts::1:assumed-role/MyRole/sess") == "MyRole (sess)"
    assert setup.who_am_i("arn:aws:iam::1:user/team/alice") == "IAM user alice"
    # an unexpected shape is shown in full rather than guessed at
    assert setup.who_am_i("arn:aws:iam::1:root") == "arn:aws:iam::1:root"


# ── One account question ──


def _asked(monkeypatch, w, reply=True):
    asked = []

    def confirm(prompt, default=False):
        asked.append(prompt)
        return reply

    monkeypatch.setattr(w.ui, "confirm", confirm)
    return asked


def test_account_matching_the_pin_asks_nothing(tmp_path, monkeypatch, capsys):
    w, _ = _platform_wizard(tmp_path, monkeypatch)  # pinned to the fake account
    asked = _asked(monkeypatch, w)
    w.step_platform()
    assert not [q for q in asked if "account" in q]
    assert "the account platform.yaml is pinned to" in capsys.readouterr().out


def test_account_other_than_the_pin_stops_before_any_question(tmp_path, monkeypatch):
    w, _ = _platform_wizard(tmp_path, monkeypatch)
    w.raw["deployment"]["platform_account"] = "999999999999"
    asked = _asked(monkeypatch, w)
    with pytest.raises(SystemExit, match="pinned to account 999999999999"):
        w.step_platform()
    assert asked == []


def test_no_pin_asks_one_question_and_pins(tmp_path, monkeypatch):
    unpinned = _PINNED.replace('  platform_account: "123456789012"\n', "")
    w, manifest = _platform_wizard(tmp_path, monkeypatch)
    manifest.write_text(unpinned)
    w.text, w.raw = unpinned, yaml.safe_load(unpinned)
    asked = _asked(monkeypatch, w)
    w.step_platform()
    assert len([q for q in asked if "account" in q]) == 1
    assert yaml.safe_load(manifest.read_text())["deployment"]["platform_account"] == (
        "123456789012"
    )


def test_declining_the_account_stops_without_changes(tmp_path, monkeypatch):
    unpinned = _PINNED.replace('  platform_account: "123456789012"\n', "")
    w, manifest = _platform_wizard(tmp_path, monkeypatch)
    manifest.write_text(unpinned)
    w.text, w.raw = unpinned, yaml.safe_load(unpinned)
    _asked(monkeypatch, w, reply=False)
    with pytest.raises(SystemExit, match="sign in to the target account"):
        w.step_platform()
    assert manifest.read_text() == unpinned


def test_summary_includes_the_platform_decisions():
    platform = {"account": "123456789012", "region": "eu-west-1", "vpc": "10.20.0.0/16"}
    cfg = {"claude_version": "2.1.332", "hostname": "h", "oidc": {}}
    text = "\n".join(setup.summary_lines(cfg, platform))
    assert "AWS account:" in text and "123456789012 (eu-west-1)" in text
    assert "Platform VPC:" in text and "10.20.0.0/16" in text
    assert "Claude Code:" in text and "2.1.332" in text
    # without platform facts (no AWS client) the rows are left out, not shown empty
    assert "AWS account" not in "\n".join(setup.summary_lines(cfg))


# ── Networking is required: told, not asked ──


def _networking_off_wizard(tmp_path, monkeypatch, text):
    w, manifest = _platform_wizard(tmp_path, monkeypatch)
    manifest.write_text(text)
    w.text, w.raw = text, yaml.safe_load(text)
    return w, manifest


@pytest.mark.parametrize(
    "security",
    ["security: {}\n", "", "security:\n  require_guardrails: true\n"],
    ids=["empty-flow", "no-block", "other-keys"],
)
def test_networking_is_enabled_without_asking_and_the_customer_is_told(
    tmp_path, monkeypatch, capsys, security
):
    text = _PINNED.replace("security:\n  networking: true\n", security)
    w, manifest = _networking_off_wizard(tmp_path, monkeypatch, text)
    asked = _asked(monkeypatch, w)
    w.step_platform()
    saved = yaml.safe_load(manifest.read_text())
    assert saved["security"]["networking"] is True
    assert not [q for q in asked if "networking" in q]  # no permission question
    out = capsys.readouterr().out
    for part in (
        "VPC",
        "NAT gateway",
        "endpoints",
        "no inbound access",
        "agent runtimes",
    ):
        assert part in " ".join(out.split())  # the text wraps lines
    network_text = out.split("Platform network")[1].split("Platform VPC range")[0]
    assert len(network_text.strip().splitlines()) <= 6  # a short explanation
    assert "10.0.0.0/16" not in out.split("Platform VPC range")[0]  # range comes next


def test_networking_already_on_still_gets_the_explanation(
    tmp_path, monkeypatch, capsys
):
    w, manifest = _platform_wizard(tmp_path, monkeypatch)  # networking is on
    before = manifest.read_text()
    w.step_platform()
    flat = " ".join(capsys.readouterr().out.split())
    assert "Platform network" in flat and "security.networking is already on" in flat
    assert "turns on the networking module" not in flat
    assert (
        yaml.safe_load(manifest.read_text())["security"]
        == yaml.safe_load(before)["security"]
    )  # networking was already on: nothing to change


def test_no_explanation_once_the_networking_stack_is_deployed(
    tmp_path, monkeypatch, capsys
):
    w, _ = _platform_wizard(tmp_path, monkeypatch)

    class DeployedAws(_FakeAws):
        def client(self, name, region=None):
            return _CfnStacks("CREATE_COMPLETE").client(name)

    monkeypatch.setattr(setup, "Aws", DeployedAws)
    w.step_platform()
    out = capsys.readouterr().out
    assert "Platform network" not in out and "already deployed" in out


def test_hostname_and_network_steps_explain_what_goes_wrong(
    tmp_path, monkeypatch, capsys
):
    w, _ = _vpc_wizard(tmp_path, monkeypatch)
    w.aws = _FakeAws("eu-west-1")
    w.answers = {
        "hostname": "claude.corp.example.com",
        "client_cidrs": ["172.16.0.0/22"],
    }
    w.step_hostname()
    flat = " ".join(capsys.readouterr().out.split())
    assert "Hostname and DNS" in flat and "resolve only to private addresses" in flat
    assert "DNS record" in flat and "Route 53 Resolver inbound endpoint" in flat
    assert "you add one CNAME in your corporate DNS" in flat
    assert "Corporate networks" in flat and "VPN client pool" in flat
    assert "Very wide ranges such as 0.0.0.0/0 are refused" in flat
    assert "wider than /" not in flat  # the exact limit is in the error, not here


def test_every_header_ends_with_a_rule_even_for_long_titles(capsys):
    setup.header(
        "1. Hostname, DNS and corporate networks (docs/walkthrough.md: Choose the hostname)"
    )
    setup.header("2. TLS certificate in ACM (docs/walkthrough.md: Get a certificate)")
    setup.header("9. Check")
    lines = [x for x in capsys.readouterr().out.splitlines() if x.startswith("===")]
    assert len(lines) == 3 and all(x.endswith("===") for x in lines)


def test_intro_prints_a_title_and_indented_lines(capsys):
    setup.intro("Certificate", "first line", "  - a bullet")
    out = capsys.readouterr().out
    assert out == "\n  Certificate\n  first line\n    - a bullet\n"


# ── A blank line between one question and the next ──


def _terminal(monkeypatch, answers):
    """input() that echoes its prompt and the answer, like a terminal transcript."""
    queue = iter(answers)

    def fake_input(prompt=""):
        answer = next(queue)
        print(f"{prompt}{answer}")
        return answer

    monkeypatch.setattr("builtins.input", fake_input)


def test_a_blank_line_separates_the_questions(monkeypatch, capsys):
    _terminal(monkeypatch, ["claude.corp.example.com", "y", "2", "a, b"])
    ui = setup.UI(interactive=True, assume_yes=False)
    ui.ask("Hostname")
    ui.confirm("Go on?", True)
    ui.choose("DNS mode", ["customer", "route53"])
    ui.ask_list("Domains")
    lines = capsys.readouterr().out.split("\n")
    questions = [i for i, x in enumerate(lines) if x.strip().startswith("Q")]
    assert len(questions) == 4
    for i in questions:
        # the line above a question is blank, or the options of that menu, which
        # themselves start after a blank line
        j = i - 1
        while lines[j].startswith("    ") and lines[j].strip()[:1].isdigit():
            j -= 1
        assert lines[j] == "", lines[max(0, j - 1) : i + 1]


def test_an_invalid_answer_is_asked_again_without_a_new_blank_line(monkeypatch, capsys):
    _terminal(monkeypatch, ["bad", "good"])
    ui = setup.UI(interactive=True, assume_yes=False)
    ui.ask("Name", None, lambda v: None if v == "good" else "not good")
    lines = capsys.readouterr().out.split("\n")[
        :-1
    ]  # drop the text after the last newline
    assert (
        lines[0] == "" and lines.count("") == 1
    )  # one blank line, before the question
    assert len([x for x in lines if "Q1)" in x]) == 2  # asked twice, same number


def test_unattended_runs_stay_free_of_blank_lines_for_silent_answers(capsys):
    ui = setup.UI(interactive=False, assume_yes=False)
    ui.ask("Hostname", "h")
    assert capsys.readouterr().out == ""


def test_question_texts_start_without_indentation():
    """Questions get a `Q12)` label, so an indented text reads as `Q12)     models`."""
    import ast

    tree = ast.parse((UC / "setup.py").read_text(encoding="utf-8"))
    bad = [
        (node.lineno, node.args[0].value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("ask", "ask_list", "confirm", "choose", "ask_models")
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
        and node.args[0].value != node.args[0].value.lstrip()
    ]
    assert not bad, bad


# ── Step 0: the identity provider menu only ──


def test_step_0_shows_the_provider_menu_and_asks_no_ids(tmp_path, monkeypatch, capsys):
    cognito = _PINNED.replace(
        """identity:
  idp: entra_id
  mode: direct
  tenant_id: "11111111-1111-1111-1111-111111111111"
  client_id: "22222222-2222-2222-2222-222222222222"
  client_secret_name: agentcore/entra-platform
""",
        "identity:\n  idp: cognito\n",
    )
    w, manifest = _networking_off_wizard(tmp_path, monkeypatch, cognito)
    w.step_platform()
    flat = " ".join(capsys.readouterr().out.split())
    assert "Microsoft Entra ID is the only one this use case supports today" in flat
    assert "entra_id: Microsoft Entra ID (the only one supported today)" in flat
    assert "tenant" not in flat.lower().split("platform network")[0]
    assert yaml.safe_load(manifest.read_text())["identity"] == {"idp": "cognito"}


def test_step_0_with_entra_already_set_prints_one_line(tmp_path, monkeypatch, capsys):
    w, _ = _platform_wizard(tmp_path, monkeypatch)
    w.step_platform()
    out = capsys.readouterr().out
    assert "Platform sign-in: Microsoft Entra ID" in out
    assert "Identity provider" not in out


# ── Step 8: the platform identity is written with the use-case block ──


@pytest.mark.parametrize("tools", [True, False], ids=["with-tools", "without-tools"])
def test_identity_is_written_only_with_the_agentcore_tools(
    tmp_path, monkeypatch, tools
):
    manifest = tmp_path / "platform.yaml"
    manifest.write_text("project: p\nenvironment: e\nidentity:\n  idp: cognito\n")
    monkeypatch.setattr(setup, "BACKUP_DIR", tmp_path / "bak")
    monkeypatch.setattr(setup, "ANSWERS_DIR", tmp_path / "answers")
    (tmp_path / "answers").mkdir()
    monkeypatch.setattr(
        setup.gc, "load", lambda cfg: None
    )  # block validation: elsewhere
    w = setup.Wizard.__new__(setup.Wizard)
    w.manifest, w.text = manifest, manifest.read_text()
    w.raw, w.existing, w.answers = yaml.safe_load(w.text), {}, {}
    w.ui = setup.UI(interactive=False, assume_yes=True)
    w._claude_version = lambda: "2.1.332"
    w.cfg = {"hostname": "claude.corp.example.com", "oidc": {}}
    if tools:
        w.cfg["agentcore_tools"] = {"client_id": _GATEWAY_APP}
    w.platform_identity = {
        "tenant_id": _TENANT,
        "client_id": _GATEWAY_APP,
        "client_secret_name": "claude-3p/entra-oidc",
    }
    w.step_write()
    saved = yaml.safe_load(manifest.read_text())
    if tools:
        assert saved["identity"] == {
            "idp": "entra_id",
            "mode": "direct",
            "tenant_id": _TENANT,
            "client_id": _GATEWAY_APP,
            "client_secret_name": "claude-3p/entra-oidc",
        }
    else:
        assert saved["identity"] == {"idp": "cognito"}
    assert "claude-3p-on-bedrock" in saved["use_cases"]


def test_header_dark_blue_titles_light_blue_numbers_lilac(monkeypatch):
    out = _Tty()
    monkeypatch.setattr(setup.sys, "stdout", out)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr(setup.os, "name", "posix")
    prompts = []
    monkeypatch.setattr("builtins.input", lambda p="": prompts.append(p) or "x")
    setup.header("1. Hostname")
    setup.intro("Hostname and DNS", "text")
    setup.UI(interactive=True, assume_yes=False).ask("Gateway hostname")
    text = out.getvalue()
    assert "\x1b[34m=== 1. Hostname" in text  # step header: dark blue
    assert "\x1b[96mHostname and DNS" in text  # section title: light blue
    assert "\x1b[1m" not in text  # colors, no bold
    plain = prompts[0].replace("\x01", "").replace("\x02", "")  # line-editing markers
    assert "\x1b[38;5;141mQ1)\x1b[0m Gateway hostname" in plain  # lilac, not bold
    assert prompts[0].endswith("Gateway hostname: ")
    assert "\x1b[1m" not in plain and "\x1b[38;5;141m" not in plain.split("Q1)")[1]


# ── Review: fail closed when the networking stack can't be inspected ──


class _CfnError:
    def __init__(self, exc):
        self.exc = exc

    def client(self, name, region=None):
        exc = self.exc

        class C:
            def describe_stacks(self, StackName):
                raise exc

        return C()


def _client_error(code):
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code, "Message": "nope"}}, "DescribeStacks")


@pytest.mark.parametrize(
    "exc",
    [
        _client_error("AccessDenied"),
        _client_error("ExpiredToken"),
        _client_error("Throttling"),
        ConnectionError("no route to host"),
    ],
    ids=["access-denied", "expired", "throttled", "no-connection"],
)
def test_vpc_range_is_kept_when_the_stack_cannot_be_inspected(
    tmp_path, monkeypatch, capsys, exc
):
    w = _range_wizard(tmp_path, monkeypatch, answers={"vpc_cidr": "10.20.0.0/16"})
    w.aws = _CfnError(exc)
    assert w._ask_vpc_range(w.text) == w.text  # even with an answer: no change
    flat = " ".join(capsys.readouterr().out.split())
    assert "Couldn't check whether the networking stack is deployed" in flat
    assert "stays 10.0.0.0/16" in flat


def test_only_does_not_exist_counts_as_absent(tmp_path, monkeypatch):
    w = _range_wizard(tmp_path, monkeypatch)
    w.aws = _CfnError(_missing_stack("p-e-networking"))
    assert w._networking_stack_state() == "absent"
    other = _client_error("ValidationError")  # a ValidationError about something else
    w.aws = _CfnError(other)
    assert w._networking_stack_state() == "unknown"


@pytest.mark.parametrize(
    "status,state",
    [
        ("CREATE_COMPLETE", "deployed"),
        ("UPDATE_ROLLBACK_COMPLETE", "deployed"),
        ("DELETE_FAILED", "deployed"),  # the VPC is still there
        ("DELETE_IN_PROGRESS", "absent"),
    ],
)
def test_stack_status_maps_to_a_state(tmp_path, monkeypatch, status, state):
    w = _range_wizard(tmp_path, monkeypatch, status=status)
    assert w._networking_stack_state() == state


# ── Review: the second app's secret name is never the gateway app's ──


@pytest.mark.parametrize(
    "current,gateway,expected",
    [
        (None, "claude-3p/entra-oidc", "agentcore/entra-platform"),
        (
            "agentcore/entra-platform",
            "claude-3p/entra-oidc",
            "agentcore/entra-platform",
        ),
        # the gateway app already uses the usual name: pick another one
        (None, "agentcore/entra-platform", "agentcore/entra-agentcore-gateway"),
        (
            "agentcore/entra-platform",
            "agentcore/entra-platform",
            "agentcore/entra-agentcore-gateway",
        ),
        # a single-app run before: identity shares the gateway's secret
        ("claude-3p/entra-oidc", "claude-3p/entra-oidc", "agentcore/entra-platform"),
        ("custom/name", "claude-3p/entra-oidc", "custom/name"),
    ],
)
def test_second_app_secret_name_differs_from_the_gateway_app(
    current, gateway, expected
):
    name = setup.second_app_secret_name(current, gateway)
    assert name == expected and name != gateway


def test_second_app_never_overwrites_the_gateway_secret():
    second = "2c3d4e5f-1111-2222-3333-444455556666"
    w = _agentcore_wizard({"idp": "cognito"})
    w.cfg["oidc"]["client_secret_name"] = "agentcore/entra-platform"
    w.answers.update(platform_client_id=second, second_app=True)
    w.step_agentcore()
    assert w.stored == [("agentcore/entra-agentcore-gateway", second)]
    assert (
        w.platform_identity["client_secret_name"] == "agentcore/entra-agentcore-gateway"
    )


def test_reusing_the_gateway_app_lists_the_extra_entra_settings(capsys):
    w = _agentcore_wizard({"idp": "cognito"})
    w.ui.confirm = lambda prompt, default=False: "second Entra app" not in prompt
    w.step_agentcore()
    flat = " ".join(capsys.readouterr().out.split())
    for part in (
        '"requestedAccessTokenVersion": 2',
        f"api://{_GATEWAY_APP}, scope gateway.invoke",
        "http://127.0.0.1:53280/callback",
        "http://localhost:53280/callback",
        "identifierUris",
        "One app",
    ):
        assert part in flat, part


def test_walkthrough_documents_the_one_app_path():
    text = (UC / "docs" / "walkthrough.md").read_text(encoding="utf-8")
    section = text.split("## Register the AgentCore Gateway in Entra")[1].split(
        "\n## "
    )[0]
    assert "**One app instead of two.**" in section
    for part in (
        "v2 tokens",
        "`gateway.invoke`",
        "loopback redirect URIs",
        "`identifierUris`",
    ):
        assert part in section, part


# ── Review: --yes keeps a single-app configuration ──


def test_yes_rerun_of_a_single_app_configuration_keeps_one_app(capsys):
    w = _agentcore_wizard(
        {
            "idp": "entra_id",
            "mode": "direct",
            "tenant_id": _TENANT,
            "client_id": _GATEWAY_APP,  # the step-3 app: one app for both
            "client_secret_name": "claude-3p/entra-oidc",
        },
        {"agentcore_tools": {"client_id": _GATEWAY_APP}},
    )  # assume_yes=True, as with --yes
    w.step_agentcore()
    assert w.cfg["agentcore_tools"] == {"client_id": _GATEWAY_APP}
    assert w.platform_identity["client_id"] == _GATEWAY_APP and w.stored == []
    assert "[no: default]" in capsys.readouterr().out


def test_decide_takes_the_answers_file_then_the_default():
    for yes in (True, False):
        ui = setup.UI(interactive=False, assume_yes=yes)
        assert ui.decide("Second app?", False) is False
        assert ui.decide("Second app?", True) is True
        assert ui.decide("Second app?", False, True) is True
        assert ui.decide("Second app?", True, False) is False


# ── Review: the identity change is shown before it is written ──


def test_identity_changes_lists_each_changed_field():
    new = {"tenant_id": "T", "client_id": "C", "client_secret_name": "s"}
    assert setup.identity_changes({"idp": "cognito"}, new) == [
        "idp: cognito -> entra_id",
        "mode: (not set) -> direct",
        "tenant_id: (not set) -> T",
        "client_id: (not set) -> C",
        "client_secret_name: (not set) -> s",
    ]
    same = {
        "idp": "entra_id",
        "tenant_id": "T",
        "client_id": "C",
        "client_secret_name": "s",
    }
    assert setup.identity_changes(same, new) == []  # mode defaults to direct for Entra
    assert setup.identity_changes({**same, "client_id": "OLD"}, new) == [
        "client_id: OLD -> C"
    ]


def _write_wizard(tmp_path, monkeypatch, identity_yaml, answer=True):
    manifest = tmp_path / "platform.yaml"
    manifest.write_text(f"project: p\nenvironment: e\n{identity_yaml}")
    monkeypatch.setattr(setup, "BACKUP_DIR", tmp_path / "bak")
    monkeypatch.setattr(setup, "ANSWERS_DIR", tmp_path / "answers")
    (tmp_path / "answers").mkdir()
    monkeypatch.setattr(setup.gc, "load", lambda cfg: None)
    w = setup.Wizard.__new__(setup.Wizard)
    w.manifest, w.text = manifest, manifest.read_text()
    w.raw, w.existing, w.answers = yaml.safe_load(w.text), {}, {}
    w.ui = setup.UI(interactive=False, assume_yes=True)
    asked = []
    w.ui.confirm = lambda prompt, default=False: asked.append(prompt) or answer
    w._claude_version = lambda: "2.1.332"
    w.cfg = {
        "hostname": "claude.corp.example.com",
        "oidc": {},
        "agentcore_tools": {"client_id": _GATEWAY_APP},
    }
    w.platform_identity = {
        "tenant_id": _TENANT,
        "client_id": _GATEWAY_APP,
        "client_secret_name": "claude-3p/entra-oidc",
    }
    return w, manifest, asked


def test_identity_change_is_previewed_and_named_in_the_confirmation(
    tmp_path, monkeypatch, capsys
):
    w, _, asked = _write_wizard(tmp_path, monkeypatch, "identity:\n  idp: cognito\n")
    w.step_write()
    flat = " ".join(capsys.readouterr().out.split())
    assert "The platform's sign-in (identity in platform.yaml) changes too" in flat
    assert "whole platform" in flat and "idp: cognito -> entra_id" in flat
    assert any("this block and the identity change" in q for q in asked)


def test_declining_leaves_identity_and_the_file_unchanged(tmp_path, monkeypatch):
    w, manifest, _ = _write_wizard(
        tmp_path, monkeypatch, "identity:\n  idp: cognito\n", answer=False
    )
    before = manifest.read_text()
    with pytest.raises(SystemExit, match="unchanged"):
        w.step_write()
    assert manifest.read_text() == before


def test_no_identity_preview_when_nothing_changes(tmp_path, monkeypatch, capsys):
    same = (
        "identity:\n  idp: entra_id\n  mode: direct\n"
        f'  tenant_id: "{_TENANT}"\n  client_id: "{_GATEWAY_APP}"\n'
        "  client_secret_name: claude-3p/entra-oidc\n"
    )
    w, _, asked = _write_wizard(tmp_path, monkeypatch, same)
    w.step_write()
    assert "changes too" not in capsys.readouterr().out
    assert not any("identity change" in q for q in asked)


# ── Test CA and certificate: pure Python, the same on Windows, macOS and Linux ──


def test_generated_test_certificate_is_valid_for_the_host(tmp_path, monkeypatch):
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.x509.oid import ExtendedKeyUsageOID

    def no_external_program(*a, **k):
        raise AssertionError("the test CA must not start an external program")

    monkeypatch.setattr(setup.subprocess, "run", no_external_program)
    files = setup.generate_test_pki("claude.corp.example.com", tmp_path)

    ca = x509.load_pem_x509_certificate(files["ca"].read_bytes())
    cert = x509.load_pem_x509_certificate(files["cert"].read_bytes())
    key = serialization.load_pem_private_key(files["key"].read_bytes(), None)

    cert.verify_directly_issued_by(ca)  # signed by the test CA
    assert ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    assert not cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.DNSName) == ["claude.corp.example.com"]
    eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert list(eku) == [ExtendedKeyUsageOID.SERVER_AUTH]
    assert (cert.not_valid_after_utc - cert.not_valid_before_utc).days in (90, 91)
    assert cert.public_key().public_numbers() == key.public_key().public_numbers()
    # ACM wants an unencrypted PEM private key
    assert files["key"].read_bytes().startswith(b"-----BEGIN RSA PRIVATE KEY-----")


def test_test_certificate_reuses_the_existing_ca(tmp_path):
    first = setup.generate_test_pki("a.corp.example.com", tmp_path)
    ca_before = first["ca"].read_bytes()
    second = setup.generate_test_pki("b.corp.example.com", tmp_path)
    assert second["ca"].read_bytes() == ca_before  # laptops keep trusting one CA
    from cryptography import x509

    ca = x509.load_pem_x509_certificate(ca_before)
    x509.load_pem_x509_certificate(
        second["cert"].read_bytes()
    ).verify_directly_issued_by(ca)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_test_ca_private_keys_are_owner_only(tmp_path):
    setup.generate_test_pki("claude.corp.example.com", tmp_path)
    for name in ("ca.key", "server.key"):
        assert (tmp_path / name).stat().st_mode & 0o077 == 0


def test_setup_reads_and_writes_text_as_utf8():
    """Windows opens text files in the ANSI code page unless told otherwise, and
    platform.yaml and its examples contain non-ASCII comment characters."""
    import ast

    tree = ast.parse((UC / "setup.py").read_text(encoding="utf-8"))
    bad = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("read_text", "write_text")
        and not any(k.arg == "encoding" for k in node.keywords)
    ]
    assert not bad, f"read_text/write_text without encoding= at lines {bad}"


def test_azure_cli_is_started_by_its_full_path(monkeypatch):
    """On Windows `az` is az.cmd, which subprocess can't start by the bare name."""
    started = []

    def fake_run(argv, **k):
        started.append(argv[0])
        return subprocess.CompletedProcess(argv, 1, "", "")

    monkeypatch.setattr(setup.shutil, "which", lambda n: r"C:\az\az.cmd")
    monkeypatch.setattr(setup.subprocess, "run", fake_run)
    w = setup.Wizard.__new__(setup.Wizard)
    assert w._az_inspect("t", "c", "r") == []
    assert started and set(started) == {r"C:\az\az.cmd"}


# ── Private key handling for an imported certificate ──


def _encrypted_key(password: bytes):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    enc = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(password),
    )
    return key, enc


def test_encrypted_private_key_is_decrypted_in_memory():
    from cryptography.hazmat.primitives import serialization

    key, enc = _encrypted_key(b"s3cret")
    assert b"ENCRYPTED" in enc
    answers = iter(["wrong", "s3cret"])
    plain = setup.unlock_private_key(enc, lambda: next(answers))
    assert b"ENCRYPTED" not in plain
    loaded = serialization.load_pem_private_key(plain, None)  # no password needed now
    assert loaded.public_key().public_numbers() == key.public_key().public_numbers()


def test_wrong_password_three_times_stops():
    _, enc = _encrypted_key(b"s3cret")
    with pytest.raises(SystemExit, match="could not decrypt"):
        setup.unlock_private_key(enc, lambda: "nope")


def test_unencrypted_private_key_is_sent_unchanged(tmp_path):
    files = setup.generate_test_pki("claude.corp.example.com", tmp_path)
    data = files["key"].read_bytes()

    def no_prompt():
        raise AssertionError("no password should be asked for a plain key")

    assert setup.unlock_private_key(data, no_prompt) == data
    # not a key we can parse: left for ACM to report
    assert setup.unlock_private_key(b"garbage", no_prompt) == b"garbage"


def test_pasted_paths_lose_their_quotes():
    assert setup.clean_path('"C:\\Users\\me\\key.pem"').name.endswith("key.pem")
    assert str(setup.clean_path("  '/tmp/key.pem'  ")) == "/tmp/key.pem"
    assert setup.clean_path('"~/key.pem"').is_absolute()


_WITH_VPN = _PINNED.replace(
    "security:\n",
    "security:\n  client_subnets: true\n  client_vpn: {client_cidr: 10.200.0.0/22}\n",
    1,
)


_CIDRS = {"hostname": "claude.corp.example.com", "client_cidrs": ["172.16.0.0/16"]}


@pytest.mark.parametrize(
    "text,answers,want_vpn",
    [
        # A platform Client VPN, no answer: stays off, even with --yes.
        (_WITH_VPN, _CIDRS, False),
        # Only an explicit true turns it on.
        (_WITH_VPN, {**_CIDRS, "client_vpn_access": True}, True),
        (_WITH_VPN, {**_CIDRS, "client_vpn_access": False}, False),
        # No platform VPN: never written, whatever the answers say.
        (_PINNED, {**_CIDRS, "client_vpn_access": True}, False),
    ],
)
def test_wizard_client_vpn_access_is_off_unless_set_to_true(
    tmp_path, monkeypatch, text, answers, want_vpn
):
    w, _ = _vpc_wizard(tmp_path, monkeypatch, answers=dict(answers), text=text)
    w.ui.assume_yes = True
    w.step_hostname()
    assert ("client_vpn_access" in w.cfg) is want_vpn
    assert w.cfg.get("client_vpn_access", False) is want_vpn
    # client_cidrs is asked and kept the same way either way.
    assert w.cfg["client_cidrs"] == ["172.16.0.0/16"]
