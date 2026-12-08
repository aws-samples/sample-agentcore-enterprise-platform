"""claude-3p-on-bedrock: synthesized-template checks for regressions found live.

Needs aws_cdk, so it is skipped in the CI pytest job (which has none); it runs
wherever the CDK app itself runs.
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest
import yaml

cdk = pytest.importorskip("aws_cdk")
from aws_cdk.assertions import Template

REPO = Path(__file__).resolve().parents[1]
UC = REPO / "use-cases" / "claude-3p-on-bedrock"
FIXTURE = REPO / "tests" / "fixtures" / "contract" / "claude-3p-on-bedrock.yaml"


def _build(extra: dict | None = None, *, gateway: bool = True):
    """Build the use-case stack; `gateway` adds a stand-in for the platform's."""
    import os

    # The fixture uses example values on purpose, like CI. Restored afterwards
    # so other test modules still see the platform's placeholder refusal.
    previous = os.environ.get("PLATFORM_ALLOW_PLACEHOLDERS")
    os.environ["PLATFORM_ALLOW_PLACEHOLDERS"] = "1"
    try:
        sys.path.insert(0, str(REPO))
        spec = importlib.util.spec_from_file_location("c3p_stack", UC / "stack.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        raw = yaml.safe_load(FIXTURE.read_text())["use_cases"]["claude-3p-on-bedrock"]
        raw.update(extra or {})
        app = cdk.App()
        env = cdk.Environment(account="111111111111", region="us-east-1")
        if gateway:
            cdk.Stack(app, "p-e-gateway", env=env)
        ctx = {
            "project": "p",
            "environment": "e",
            "prefix": "p-e",
            "ssm_prefix": "/p/e",
            "region": "us-east-1",
            "cdk_env": env,
        }
        mod.build(app, ctx, raw)
        return app, app.node.find_child("p-e-uc-claude-3p-on-bedrock")
    finally:
        if previous is None:
            os.environ.pop("PLATFORM_ALLOW_PLACEHOLDERS", None)
        else:
            os.environ["PLATFORM_ALLOW_PLACEHOLDERS"] = previous


def _synth(extra: dict | None = None):
    return Template.from_stack(_build(extra)[1])


_AGENTCORE = {"agentcore_tools": {"client_id": "22222222-2222-2222-2222-222222222222"}}


@pytest.fixture(scope="module")
def template():
    return _synth()


@pytest.fixture(scope="module")
def agentcore_template():
    return _synth(_AGENTCORE)


def _gateway_env(t) -> dict:
    task = next(iter(t.find_resources("AWS::ECS::TaskDefinition").values()))
    gw = next(
        c for c in task["Properties"]["ContainerDefinitions"] if c["Name"] == "web"
    )
    return {e["Name"]: e["Value"] for e in gw.get("Environment", [])}


def test_agentcore_url_comes_from_ssm_at_deploy_time(agentcore_template, template):
    # Option (a): a CloudFormation SSM parameter, resolved at deploy, never a
    # synth-time lookup (which would break a first `deploy.sh build`).
    value = _gateway_env(agentcore_template)["AGENTCORE_GATEWAY_URL"]
    assert "Ref" in value
    params = agentcore_template.to_json()["Parameters"]
    assert params[value["Ref"]]["Default"] == "/p/e/gateway/url"
    assert "AGENTCORE_GATEWAY_URL" not in _gateway_env(template)


def test_agentcore_issuer_published_for_verify(agentcore_template, template):
    def names(t):
        return {
            r["Properties"]["Name"]
            for r in t.find_resources("AWS::SSM::Parameter").values()
        }

    key = "/p/e/use-cases/claude-3p-on-bedrock/agentcore-tools-issuer"
    assert key in names(agentcore_template)
    assert key not in names(template)


def test_build_role_can_check_existing_image_tags(template):
    # Without it the "image already exists" check reads AccessDenied as "not
    # found" and a rebuild pushes onto an immutable tag. CDK may emit Action as
    # a string or merge it into a list, so scan the statements directly.
    actions = []
    for policy in template.find_resources("AWS::IAM::Policy").values():
        for st in policy["Properties"]["PolicyDocument"]["Statement"]:
            a = st["Action"]
            actions += a if isinstance(a, list) else [a]
    assert "ecr:DescribeImages" in actions


def test_service_waits_for_execution_role_policy(template):
    # Found live: the service was created while the execution role's policy was
    # still being created, and the first tasks failed with AccessDenied.
    policies = template.find_resources("AWS::IAM::Policy")
    exec_policy = next(k for k in policies if "ExecutionRole" in k)
    service = next(iter(template.find_resources("AWS::ECS::Service").values()))
    assert exec_policy in service.get("DependsOn", [])


def test_agentcore_tools_deploy_after_the_platform_gateway():
    # The task resolves <ssm_prefix>/gateway/url at deploy time, so the gateway
    # stack must come first whatever order the operator lists the stacks in.
    _, stack = _build(_AGENTCORE)
    assert [d.node.id for d in stack.dependencies] == ["p-e-gateway"]
    _, plain = _build()
    assert plain.dependencies == []


def test_agentcore_tools_without_a_gateway_stack_fail_at_synth():
    with pytest.raises(ValueError, match="needs the platform's gateway stack"):
        _build(_AGENTCORE, gateway=False)


def test_every_build_trigger_handler_exists(template):
    # PR #165 renamed build_trigger_lambda.handler to on_event/is_complete and the
    # use case kept the old name: every fresh deploy then hung on the image build
    # for an hour (Runtime.HandlerNotFound). Check the handlers against the module.
    import importlib

    sys.path.insert(0, str(REPO / "infra_utils"))
    mod = importlib.import_module("build_trigger_lambda")
    handlers = [
        r["Properties"]["Handler"]
        for r in template.find_resources("AWS::Lambda::Function").values()
        if r["Properties"].get("Handler", "").startswith("build_trigger_lambda.")
    ]
    assert sorted(handlers) == [
        "build_trigger_lambda.is_complete",
        "build_trigger_lambda.on_event",
    ]
    for h in handlers:
        assert callable(getattr(mod, h.split(".", 1)[1], None)), h


_INSIGHTS_ACTIONS = {
    "logs:CreateLogGroup",
    "logs:PutRetentionPolicy",
    "logs:DeleteLogGroup",
}


def _flat(value) -> str:
    """Render a CloudFormation string value, with Refs as ${Ref:<id>}."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and "Fn::Join" in value:
        sep, parts = value["Fn::Join"]
        return sep.join(_flat(p) for p in parts)
    if isinstance(value, dict) and "Ref" in value:
        return f"${{Ref:{value['Ref']}}}"
    raise AssertionError(f"unexpected value {value!r}")


def _insights_name(t) -> str:
    cluster = next(iter(t.find_resources("AWS::ECS::Cluster")))
    return f"/aws/ecs/containerinsights/${{Ref:{cluster}}}/performance"


def _sdk_calls(t) -> dict:
    """{logical id: {event: parsed call}} for every AwsCustomResource."""
    return {
        k: {
            ev: json.loads(_flat(r["Properties"][ev]))
            for ev in ("Create", "Update", "Delete")
            if ev in r["Properties"]
        }
        for k, r in t.find_resources("Custom::AWS").items()
    }


@pytest.fixture(scope="module")
def insights_template():
    return _synth({"log_retention_days": 90})


def test_container_insights_log_group_is_managed(insights_template):
    # Found live: ECS created the group itself, so destroy left it behind with
    # no retention.
    t = insights_template
    name = _insights_name(t)
    calls = _sdk_calls(t)
    actions = []
    for events in calls.values():
        for call in events.values():
            assert call["parameters"]["logGroupName"] == name
            actions.append(call["action"])
    assert set(actions) == {"createLogGroup", "putRetentionPolicy", "deleteLogGroup"}
    create = next(
        e for e in calls.values() if e["Create"]["action"] == "createLogGroup"
    )
    assert create["Update"]["action"] == "createLogGroup"
    assert "ResourceAlreadyExists" in create["Create"]["ignoreErrorCodesMatching"]
    assert create["Delete"]["action"] == "deleteLogGroup"
    assert "ResourceNotFound" in create["Delete"]["ignoreErrorCodesMatching"]
    ret = next(
        e for e in calls.values() if e["Create"]["action"] == "putRetentionPolicy"
    )
    assert int(ret["Create"]["parameters"]["retentionInDays"]) == 90
    assert int(ret["Update"]["parameters"]["retentionInDays"]) == 90
    cluster = next(iter(t.find_resources("AWS::ECS::Cluster").values()))
    assert {"Name": "containerInsights", "Value": "enabled"} in cluster["Properties"][
        "ClusterSettings"
    ]


def test_container_insights_log_group_kept_when_retained():
    t = _synth({"retain": True})
    calls = _sdk_calls(t)
    assert calls and all("Delete" not in e for e in calls.values())
    for policy in t.find_resources("AWS::IAM::Policy").values():
        for st in policy["Properties"]["PolicyDocument"]["Statement"]:
            a = st["Action"]
            assert "logs:DeleteLogGroup" not in (a if isinstance(a, list) else [a])


def test_container_insights_policy_is_scoped(insights_template):
    t = insights_template
    arn = (
        "arn:${Ref:AWS::Partition}:logs:us-east-1:111111111111:log-group:"
        + _insights_name(t)
    )
    found = 0
    # Only the custom resources' own policies: the CodeBuild role also grants
    # logs:CreateLogGroup, on its build log group.
    policies = {
        k: p
        for k, p in t.find_resources("AWS::IAM::Policy").items()
        if k.startswith("ContainerInsights")
    }
    assert policies
    for policy in policies.values():
        for st in policy["Properties"]["PolicyDocument"]["Statement"]:
            a = st["Action"]
            a = a if isinstance(a, list) else [a]
            if not _INSIGHTS_ACTIONS & set(a):
                continue
            found += 1
            assert set(a) <= _INSIGHTS_ACTIONS
            res = st["Resource"]
            res = res if isinstance(res, list) else [res]
            for r in res:
                assert _flat(r) in (arn, f"{arn}:*")
    assert found


def test_service_waits_for_container_insights_log_group(insights_template):
    t = insights_template
    service = next(iter(t.find_resources("AWS::ECS::Service").values()))
    ids = list(t.find_resources("Custom::AWS"))
    assert len(ids) == 2
    for k in ids:
        assert k in service.get("DependsOn", [])


def test_image_build_is_a_provider_resource(template):
    # The waiter must outlast CodeBuild's own timeout, like the runtime stacks'.
    spec = importlib.util.spec_from_file_location("c3p_stack_consts", UC / "stack.py")
    consts = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(consts)
    assert consts.BUILD_WAIT_TIMEOUT_MINUTES > consts.BUILD_TIMEOUT_MINUTES
    builds = [
        k
        for k in template.find_resources("AWS::CloudFormation::CustomResource")
        if k.startswith("ImageBuild")
    ]
    assert len(builds) == 1 and builds[0].startswith("ImageBuildProvider")
