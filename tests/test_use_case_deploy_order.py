"""An enabled use case deploys after the core stacks its manifest requires.

Use cases read the platform through SSM at deploy time, so `cdk deploy --all`
on a fresh account must finish e.g. the gateway before the use case resolves
`/<project>/<env>/gateway/url`. The order comes from a stack dependency that
app.py declares from the manifest's `requires`; no cross-stack references.

Synthesizes the real app.py, so it needs aws_cdk and is skipped in the CI
pytest job (which has none).
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("aws_cdk")

REPO = Path(__file__).resolve().parents[1]
FIXTURE = REPO / "tests" / "fixtures" / "contract" / "usecase.yaml"
PREFIX = "agentcore-workshop-dev"


def _synth(tmp_path: Path) -> dict:
    env = {
        **os.environ,
        "PLATFORM_CONFIG": str(FIXTURE),
        "PLATFORM_ALLOW_PLACEHOLDERS": "1",
        "AGENTCORE_SKIP_AZ_PINNING": "1",
        "CDK_DEFAULT_ACCOUNT": "111111111111",
        "CDK_DEFAULT_REGION": "us-east-1",
        "CDK_OUTDIR": str(tmp_path),
        "JSII_SILENCE_WARNING_UNTESTED_NODE_VERSION": "1",
    }
    subprocess.run(
        [sys.executable, "app.py"], cwd=REPO, env=env, check=True, capture_output=True
    )
    return json.loads((tmp_path / "manifest.json").read_text())["artifacts"]


def test_use_case_depends_on_required_core_stacks(tmp_path):
    artifacts = _synth(tmp_path)
    deps = artifacts[f"{PREFIX}-uc-hello-platform"].get("dependencies", [])
    # hello-platform's manifest: requires: [gateway]
    assert f"{PREFIX}-gateway" in deps


def test_dependency_adds_no_cross_stack_references(tmp_path):
    artifacts = _synth(tmp_path)
    template = json.loads(
        (
            tmp_path
            / artifacts[f"{PREFIX}-uc-hello-platform"]["properties"]["templateFile"]
        ).read_text()
    )
    # The SSM-only platform interface: ordering, never Fn::ImportValue.
    assert "Fn::ImportValue" not in json.dumps(template)
