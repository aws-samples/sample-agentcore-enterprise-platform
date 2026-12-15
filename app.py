#!/usr/bin/env python3
"""AgentCore Workshop CDK App — modular, progressive deployment.

Stack dependency graph:
    NetworkingStack (optional)
    SecurityStack (optional)
    AuthStack
    IdentityStack ← AuthStack
    MemoryStack ← AuthStack, SecurityStack(optional)
    GatewayStack ← AuthStack
    RuntimeStack (orchestrator) ← AuthStack, GatewayStack, MemoryStack
    RuntimeStack (code-agent, A2A) ← AuthStack
    RuntimeStack (research-agent, A2A) ← AuthStack
    ObservabilityStack ← all resource stacks

Deploy or update an environment through ``scripts/deploy.sh``. The orchestrator
owns consumer-first interface migrations, credential-rotation checkpoints,
and the deployment lock. Use CDK directly only for synth/diff or disposable
test stacks.
"""

import json
import os
import sys

import aws_cdk as cdk

from infra_utils.platform_config import (
    VPC_CIDR_DEFAULT,
    PlatformConfig,
    apply_environment_overrides,
    cedar_findings,
    client_subnet_cidrs,
    gateway_tool_configs,
    gateway_tool_errors,
    load_platform_config,
    migration_production_error,
    parse_vpc_cidr,
    private_subnet_cidrs,
    public_subnet_cidrs,
    resolve_deployment_mode,
    resolve_synth_region,
    to_env,
)
from stacks.auth_stack import AuthStack
from stacks.gateway_stack import DEFAULT_TOOL_CONFIGS, GatewayStack
from stacks.identity_stack import IdentityStack
from stacks.memory_stack import MemoryStack
from stacks.networking_stack import DEFAULT_MAX_AZS, NetworkingStack
from stacks.observability_stack import ObservabilityStack
from stacks.runtime_stack import RuntimeStack
from stacks.security_stack import SecurityStack

app = cdk.App()

# ── platform.yaml (optional declarative config) ──
# Precedence: cdk context > env var > platform.yaml > legacy defaults.
# Loading FAILS the synth on an invalid file (with every error listed) —
# deploying defaults the user didn't write would be worse than stopping.
# Without the file, behavior is identical to before it existed: _yaml_env is
# empty and every lookup falls through to its legacy default (which is why
# resolution goes through to_env() rather than PlatformConfig attributes —
# schema defaults and legacy defaults deliberately differ, e.g. ENABLE_A2A).
_config_path = app.node.try_get_context("platform_config") or os.environ.get(
    "PLATFORM_CONFIG", "platform.yaml"
)
platform_config: PlatformConfig | None = None
_yaml_env: dict[str, str] = {}
# deployment.mode in platform.yaml is the source of truth: a differing
# context/env value is refused unless -c allow_mode_override=true. The override
# is context-only so a stray environment variable can never set it.
_mode_context = str(app.node.try_get_context("deployment_mode") or "")
_mode_env = os.environ.get("DEPLOYMENT_MODE", "")
_allow_mode_override = (
    str(app.node.try_get_context("allow_mode_override")).lower() == "true"
)
_manifest_mode: str | None = None
if os.path.exists(_config_path):
    _loaded_config = load_platform_config(_config_path)
    # Read before apply_environment_overrides, which may rewrite the mode.
    _manifest_mode = _loaded_config.deployment.mode
    deployment_mode = resolve_deployment_mode(
        _manifest_mode, _mode_context, _mode_env, _allow_mode_override
    )
    # Validate the overrides under the RESOLVED mode, not the raw
    # DEPLOYMENT_MODE variable, so the config and the stacks share one mode.
    platform_config = apply_environment_overrides(
        _loaded_config, {**dict(os.environ), "DEPLOYMENT_MODE": deployment_mode}
    )
    _yaml_env = to_env(platform_config)
else:
    deployment_mode = resolve_deployment_mode(None, _mode_context, _mode_env)


def cfg(context_key: str, env_key: str, default: str) -> str:
    """context > env > platform.yaml > legacy default."""
    return (
        app.node.try_get_context(context_key)
        or os.environ.get(env_key, "")
        or _yaml_env.get(env_key, "")
        or default
    )


# ── Configuration (context, environment, or platform.yaml) ──
project = cfg("project", "PROJECT_NAME", "agentcore-workshop")
env_name = cfg("environment", "ENVIRONMENT", "dev")
# Region: context > platform.yaml > CDK_DEFAULT_REGION (fills a missing value
# only; the CDK CLI sets it from the profile) > us-east-1.
region = resolve_synth_region(
    context_region=app.node.try_get_context("region") or "",
    env_region=os.environ.get("CDK_DEFAULT_REGION", ""),
    manifest_region=_yaml_env.get("AWS_REGION", ""),
)
account = os.environ.get("CDK_DEFAULT_ACCOUNT", "")

cdk_env = cdk.Environment(account=account, region=region)
prefix = f"{project}-{env_name}"
production_mode = deployment_mode == "production"
if production_mode and _manifest_mode != "production":
    raise ValueError(
        "Production mode must be declared in a validated platform.yaml; direct "
        "context/env flags cannot bypass the production control gate."
    )

# Feature flags
enable_networking = cfg("enable_networking", "ENABLE_NETWORKING", "false") == "true"
# The VPC range (platform.yaml security.vpc_cidr). Validated here too, because a
# -c vpc_cidr or $VPC_CIDR bypasses the manifest's own check.
vpc_cidr = str(parse_vpc_cidr(cfg("vpc_cidr", "VPC_CIDR", VPC_CIDR_DEFAULT)))
enable_client_subnets = (
    cfg("client_subnets", "ENABLE_CLIENT_SUBNETS", "false") == "true"
)
enable_security = cfg("enable_security", "ENABLE_SECURITY", "false") == "true"
enable_a2a = cfg("enable_a2a", "ENABLE_A2A", "true") == "true"

# Web Search built-in gateway connector: on by default where the connector
# exists, off elsewhere (creating the target in an unsupported region fails the
# deploy). Override either way with enable_web_search=true|false; in
# platform.yaml this is gateway.web_search (auto|on|off, auto = region gate).
WEB_SEARCH_REGIONS = {"us-east-1", "eu-west-1", "ap-northeast-1"}
enable_web_search = (
    cfg(
        "enable_web_search",
        "ENABLE_WEB_SEARCH",
        "true" if region in WEB_SEARCH_REGIONS else "false",
    )
    == "true"
)
idp_type = cfg("idp_type", "IDP_TYPE", "cognito")
# brokered: Cognito issues tokens (the IdP federates through it). direct: the
# IdP issues them and no user pool exists — see IdentityConfig.
idp_mode = cfg("idp_mode", "IDP_MODE", "brokered")
# Internal one-deploy compatibility switch. deploy.sh uses it to keep the old
# secret-bearing CDK export alive while an existing identity stack moves to
# the Secrets Manager reference. It is never set for a normal synthesis.
retain_legacy_m2m_export = (
    app.node.try_get_context("retain_legacy_m2m_export") == "true"
)
retain_legacy_m2m_client = (
    app.node.try_get_context("retain_legacy_m2m_client") == "true"
)
transition_m2m_consumers = (
    app.node.try_get_context("transition_m2m_consumers") == "true"
)
retired_m2m_client_id = app.node.try_get_context("retired_m2m_client_id") or ""


# Security control feature flags (control-library / scope-split model).
# Guardrailed-only Bedrock: every runtime stack gets a baseline guardrail plus an
# IAM deny on inference calls that carry none. The claude-sdk incompatibility is
# validated on the platform.yaml path only (raw -c users are on their own — same
# stance as the rest of app.py).
require_guardrails = cfg("require_guardrails", "REQUIRE_GUARDRAILS", "false") == "true"
enable_resource_policies = (
    cfg("enable_resource_policies", "ENABLE_RESOURCE_POLICIES", "false") == "true"
)
# Egress Lambda interceptor + Bedrock Guardrail on the Gateway (PII masking, prompt injection).
enable_egress_filter = (
    cfg("enable_egress_filter", "ENABLE_EGRESS_FILTER", "false") == "true"
)
# AgentCore Cedar policy engine on the Gateway (explicit read permits; Cedar's implicit
# default-deny covers everything else). cedar_mode is
# LOG_ONLY (evaluate + log) or ENFORCE (block); ships LOG_ONLY for safe rollout.
enable_cedar = cfg("enable_cedar", "ENABLE_CEDAR", "false") == "true"
cedar_mode = cfg("cedar_mode", "CEDAR_MODE", "LOG_ONLY")
# Detective controls: SNS + EventBridge alerting on sensitive AgentCore API calls (item 7).
enable_traceability = (
    cfg("enable_traceability", "ENABLE_TRACEABILITY", "false") == "true"
)
# CloudWatch Transaction Search. Defaults ON because tracing does not work without
# it (X-Ray rejects every span batch with HTTP 400), but it is an account- and
# region-level setting: turn it off where a platform team owns tracing centrally.
enable_transaction_search = (
    cfg("enable_transaction_search", "ENABLE_TRANSACTION_SEARCH", "true") == "true"
)
# CloudWatch alarms + SNS ops topic + the platform dashboard, all in the
# observability stack. alarm_email subscribes an inbox to the topic (SNS sends
# a confirmation link); empty means the topic deploys without a subscription.
enable_alarms = cfg("enable_alarms", "ENABLE_ALARMS", "false") == "true"
alarm_email = cfg("alarm_email", "ALARM_EMAIL", "")
log_retention_days = int(cfg("log_retention_days", "LOG_RETENTION_DAYS", "30"))
# AWS Organizations ID (o-xxxx). Required when enable_resource_policies is on, so the
# in-account-only resource policies can render their aws:PrincipalOrgID deny guard.
org_id = cfg("org_id", "ORG_ID", "")

# Agent pattern selection (from FAST reference patterns)
# Options: strands-agent, langgraph-agent, claude-sdk-agent, claude-sdk-multi-agent,
#          agui-strands-agent, agui-langgraph-agent
agent_pattern = cfg("agent_pattern", "AGENT_PATTERN", "orchestrator")
orchestrator_runtime_generation = int(
    cfg(
        "orchestrator_runtime_generation",
        "ORCHESTRATOR_RUNTIME_GENERATION",
        "1",
    )
)

# ── Migration mode (platform.yaml `migration:` block / MIGRATION_* env) ──
# An existing customer container replaces the agent pattern on the
# runtime-orchestrator stack: the migration adapter (migration/adapter/) is
# built ON TOP of the customer's image and serves the AgentCore contract in
# front of it. A2A stacks are untouched. Env names match platform_config's
# to_env(); the stack args mirror them 1:1.
migration_enabled = cfg("migration_enabled", "MIGRATION_ENABLED", "false") == "true"
migration_kwargs: dict = {}
migration_private_dependencies: list[str] = []
migration_ca_bundle_secret_name = ""
if migration_enabled:
    _migration_target_runtime = cfg(
        "migration_target_runtime", "MIGRATION_TARGET_RUNTIME", "agentcore"
    )
    if _migration_target_runtime != "agentcore":
        raise ValueError(
            "Only migration_target_runtime='agentcore' is implemented. "
            "The ECS-on-EC2 target is not available yet."
        )
    _migration_target_mode = cfg(
        "migration_target_mode", "MIGRATION_TARGET_MODE", "adapter"
    )
    if _migration_target_mode != "adapter":
        raise ValueError(
            "Only migration_target_mode='adapter' is implemented. "
            "Native container deployment is not available yet."
        )
    _migration_env_json = cfg("migration_env_json", "MIGRATION_ENV_JSON", "")
    if _migration_env_json:
        try:
            _migration_env = json.loads(_migration_env_json)
        except json.JSONDecodeError as exc:
            raise ValueError(
                "MIGRATION_ENV_JSON must be a JSON object of string values"
            ) from exc
        if not isinstance(_migration_env, dict) or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in _migration_env.items()
        ):
            raise ValueError(
                "MIGRATION_ENV_JSON must be a JSON object of string values"
            )
    else:
        # Legacy direct-environment compatibility. New platform.yaml manifests
        # emit MIGRATION_ENV_JSON so commas and equals signs round-trip safely.
        _migration_env_pairs = cfg("migration_env", "MIGRATION_ENV", "")
        _migration_env = dict(
            pair.split("=", 1)
            for pair in _migration_env_pairs.split(",")
            if "=" in pair
        )
    migration_kwargs = {
        "source_image": cfg("migration_source_image", "MIGRATION_SOURCE_IMAGE", ""),
        "build_context": cfg("migration_build_context", "MIGRATION_BUILD_CONTEXT", ""),
        "build_dockerfile": cfg(
            "migration_build_dockerfile", "MIGRATION_BUILD_DOCKERFILE", "Dockerfile"
        ),
        "registry_secret_name": cfg(
            "migration_registry_secret_name", "MIGRATION_REGISTRY_SECRET_NAME", ""
        ),
        "adapter_dir": "migration/adapter",
        "migration_env": _migration_env,
        "migration_secret_names": [
            s.strip()
            for s in cfg("migration_secrets", "MIGRATION_SECRETS", "").split(",")
            if s.strip()
        ],
        "migration_port": cfg("migration_port", "MIGRATION_PORT", "8000"),
        "migration_invoke_path": cfg(
            "migration_invoke_path", "MIGRATION_INVOKE_PATH", "/invocations"
        ),
        "migration_health_path": cfg(
            "migration_health_path", "MIGRATION_HEALTH_PATH", ""
        ),
    }
    migration_private_dependencies = [
        host.strip()
        for host in cfg(
            "migration_private_dependencies",
            "MIGRATION_PRIVATE_DEPENDENCIES",
            "",
        ).split(",")
        if host.strip()
    ]
    migration_ca_bundle_secret_name = cfg(
        "migration_ca_bundle_secret_name",
        "MIGRATION_CA_BUNDLE_SECRET_NAME",
        "",
    )
    if not (migration_kwargs["source_image"] or migration_kwargs["build_context"]):
        raise ValueError(
            "migration is enabled but neither migration_source_image nor "
            "migration_build_context is set — the platform needs to know where "
            "the customer's container comes from (migration.source in platform.yaml)."
        )

# Migration x production is refused: the migrated container's Bedrock calls
# carry no guardrail, so DenyUngovernedInference would block all of them.
_migration_production_error = migration_production_error(
    deployment_mode, migration_enabled
)
if _migration_production_error:
    raise ValueError(_migration_production_error)

# Optional Bedrock model ID override (cross-region inference profile, e.g.
# us.anthropic.claude-sonnet-5). When unset, MODEL_ID is NOT injected into the
# runtimes and each agent pattern falls back to its in-code DEFAULT_MODEL_ID —
# agent code stays the single source of truth for the default.
model_id = cfg("model_id", "MODEL_ID", "")
model_env = {"MODEL_ID": model_id} if model_id else {}

# IAM allow-list for the runtime roles: scopes the Bedrock statement to these
# models. Validation of the model_id/allowed_models combination lives in
# infra_utils/platform_config.py.
allowed_models = [
    m.strip()
    for m in cfg("allowed_models", "ALLOWED_MODELS", "").split(",")
    if m.strip()
]
if production_mode:
    resolved_production_gaps = [
        field
        for field, ready in (
            ("identity.idp", idp_type != "cognito"),
            ("security.networking", enable_networking),
            ("security.cloudtrail_alerting", enable_security),
            ("security.resource_policies", enable_resource_policies),
            ("security.egress_filter", enable_egress_filter),
            ("security.require_guardrails", require_guardrails),
            ("security.cedar.enabled", enable_cedar),
            ("security.cedar.mode", cedar_mode == "ENFORCE"),
            ("security.traceability", enable_traceability),
            ("security.org_id", bool(org_id)),
            ("agents.model_id", bool(model_id)),
            ("agents.allowed_models", bool(allowed_models)),
            (
                "agents.model_id in agents.allowed_models",
                bool(model_id) and model_id in allowed_models,
            ),
            (
                "identity.mode",
                idp_mode != "direct" or idp_type in ("entra_id", "okta"),
            ),
            ("observability.transaction_search", enable_transaction_search),
            ("observability.alarms", enable_alarms),
            ("observability.alarm_email", bool(alarm_email)),
        )
        if not ready
    ]
    if resolved_production_gaps:
        raise ValueError(
            "Resolved CDK context would disable production controls: "
            + ", ".join(resolved_production_gaps)
        )

# Long-term memory configuration
use_long_term_memory = (
    cfg("use_long_term_memory", "USE_LONG_TERM_MEMORY", "false") == "true"
)
# Retrieval tuning read by shared/jwt_claims.py (memory_retrieval_plan) in the
# strands patterns; an invalid value falls back to the default there.
ltm_top_k = cfg("ltm_top_k", "LTM_TOP_K", "10")
ltm_relevance_score = cfg("ltm_relevance_score", "LTM_RELEVANCE_SCORE", "0.3")
memory_event_expiry_days = int(
    cfg("memory_event_expiry_days", "MEMORY_EVENT_EXPIRY_DAYS", "30")
)

# IdP config from context or env.
# The IdP client secret is NEVER accepted as plaintext context — only the name of a
# Secrets Manager secret. AuthStack resolves it at deploy time via a
# {{resolve:secretsmanager:...}} dynamic reference so the value never appears in
# process listings or the synthesized template.
idp_config = {
    "tenant_id": cfg("idp_tenant_id", "IDP_TENANT_ID", ""),
    "client_id": cfg("idp_client_id", "IDP_CLIENT_ID", ""),
    "client_secret_name": cfg("idp_client_secret_name", "IDP_CLIENT_SECRET_NAME", ""),
    "issuer_url": cfg("idp_issuer_url", "IDP_ISSUER_URL", ""),
    # Okta direct mode: authorization-server audience and the custom M2M scope.
    "audience": cfg("idp_audience", "IDP_AUDIENCE", ""),
    "m2m_scope": cfg("idp_m2m_scope", "IDP_M2M_SCOPE", ""),
}

# OAuth provider credentials (3LO). Secrets travel as Secrets Manager secret
# NAMES only — a plaintext *_client_secret context key or env var is rejected,
# because context values land in `ps` output, cdk.context.json, and (previously)
# verbatim in the synthesized template. deploy.sh upserts the secret and passes
# the name; see the identity stack for the dynamic-reference rendering.
for _vendor in ("google", "github", "notion"):
    if app.node.try_get_context(f"{_vendor}_client_secret") or os.environ.get(
        f"{_vendor.upper()}_CLIENT_SECRET", ""
    ):
        raise ValueError(
            f"Plaintext '{_vendor}_client_secret' / {_vendor.upper()}_CLIENT_SECRET is "
            f"no longer supported — store it in Secrets Manager and pass "
            f"'{_vendor}_client_secret_name' instead (scripts/deploy.sh does this "
            "automatically when the secret is in the environment)."
        )

google_client_id = cfg("google_client_id", "GOOGLE_CLIENT_ID", "")
google_client_secret_name = cfg(
    "google_client_secret_name", "GOOGLE_CLIENT_SECRET_NAME", ""
)
github_client_id = cfg("github_client_id", "GITHUB_CLIENT_ID", "")
github_client_secret_name = cfg(
    "github_client_secret_name", "GITHUB_CLIENT_SECRET_NAME", ""
)
notion_client_id = cfg("notion_client_id", "NOTION_CLIENT_ID", "")
notion_client_secret_name = cfg(
    "notion_client_secret_name", "NOTION_CLIENT_SECRET_NAME", ""
)

# ── Global Tags ──
cdk.Tags.of(app).add("Project", project)
cdk.Tags.of(app).add("Environment", env_name)
cdk.Tags.of(app).add("ManagedBy", "CDK")
cdk.Tags.of(app).add("DeploymentMode", deployment_mode)

# ═══════════════════════════════════════════════════════════════
# MULTI-ACCOUNT ROLE (federated strategy)
# ═══════════════════════════════════════════════════════════════
# The same platform.yaml deploys both sides: the account decides the role.
#   platform account → shared services (auth, identity, gateway, security,
#                      observability), no agent runtimes and so no VPC.
#   workload account → agent runtimes + own memory + own credential provider
#                      that exchanges the platform Cognito M2M credentials.
# Trust is pure OAuth — verified live cross-account, docs/MULTI_ACCOUNT.md.
federated_role = platform_config.federated_role(account) if platform_config else None
is_fed_platform = federated_role == "platform"
is_fed_workload = federated_role == "workload"
fed = platform_config.deployment.federation if platform_config else None
if is_fed_workload and not (fed and fed.is_complete):
    raise ValueError(
        "This account is a federated WORKLOAD account, but deployment.federation "
        "is incomplete. The platform team provides gateway_url, issuer_url, "
        "m2m_client_id, and m2m_client_secret_name (run `deploy.sh export` in the "
        "platform account); the secret itself goes into THIS account's Secrets "
        "Manager under that name."
    )

# ═══════════════════════════════════════════════════════════════
# FOUNDATION LAYER
# ═══════════════════════════════════════════════════════════════

# ── Optional: Networking (VPC, subnets, endpoints) ──
networking_stack = None
# The VPC only hosts agent runtimes, so a federated platform account (shared
# services, no runtimes) gets none: no idle VPC or NAT gateways there.
if enable_networking and not is_fed_platform:
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError

    from infra_utils.runtime_network import resolve_vpc_zones

    # AZ names map to different AZ ids per account, and AgentCore VPC mode
    # supports only some ids. Pin the VPC to supported ids at synth time only
    # when the default pick is unsupported. Lookup failures, an account
    # mismatch, or too few supported zones fail the synth on purpose
    # (AGENTCORE_SKIP_AZ_PINNING=1 skips the lookup entirely so an offline
    # synth such as scripts/check-contract.sh keeps max_azs=2).
    # An existing VPC in unsupported AZs gets a destroy-and-redeploy warning.
    networking_azs, _az_map = resolve_vpc_zones(
        region,
        account,
        lambda service: boto3.client(service, region_name=region),
        # BotoCoreError covers missing credentials, unreachable endpoints,
        # timeouts and missing profiles: all become one clear synth error.
        (BotoCoreError, ClientError),
        vpc_name=f"{prefix}-vpc",
    )
    if networking_azs:
        print(
            "Networking AZs: "
            + ", ".join(f"{n} ({_az_map[n]})" for n in networking_azs),
            file=sys.stderr,
        )
        if account:
            # Seed CDK's AZ lookup so it validates the pinned names
            # against the real list instead of its dummy placeholders.
            app.node.set_context(
                f"availability-zones:account={account}:region={region}",
                sorted(_az_map),
            )
    networking_stack = NetworkingStack(
        app,
        f"{prefix}-networking",
        project_name=project,
        environment=env_name,
        vpc_cidr=vpc_cidr,
        client_subnets=enable_client_subnets,
        client_vpn=platform_config.security.client_vpn if platform_config else None,
        enable_vpc_endpoints=True,
        org_id=org_id,
        migration_private_dependencies=migration_private_dependencies,
        migration_ca_bundle_secret_name=migration_ca_bundle_secret_name,
        log_retention_days=log_retention_days,
        retain_data=production_mode,
        availability_zones=networking_azs,
        env=cdk_env,
    )

# ── Optional: Security (KMS CMK, CloudTrail) ──
security_stack = None
if enable_security:
    security_stack = SecurityStack(
        app,
        f"{prefix}-security",
        project_name=project,
        environment=env_name,
        enable_kms=True,
        enable_cloudtrail=True,
        retain_data=production_mode,
        env=cdk_env,
    )

# ═══════════════════════════════════════════════════════════════
# IDENTITY LAYER
# ═══════════════════════════════════════════════════════════════

# ── Auth (Cognito + federated IdP) — platform side only ──
auth_stack = None
if not is_fed_workload:
    auth_stack = AuthStack(
        app,
        f"{prefix}-auth",
        project_name=project,
        environment=env_name,
        idp_type=idp_type,
        idp_mode=idp_mode,
        idp_config=idp_config,
        retain_legacy_m2m_client=(
            retain_legacy_m2m_export
            or retain_legacy_m2m_client
            or transition_m2m_consumers
        ),
        publish_legacy_m2m_interface=(
            retain_legacy_m2m_export or retain_legacy_m2m_client
        ),
        retain_data=production_mode,
        env=cdk_env,
    )

# Where runtimes/gateway find the issuer and M2M client: the local auth stack,
# or the platform account's (via the federation block) in a workload account.
# Cognito tokens are pinned by `client_id`; an IdP issuing directly (Entra)
# emits `aud`/`azp` and no client_id, so direct mode pins the audience instead
# (infra_utils/jwt_authorizer.py). The M2M token then needs an explicit scope
# — the app's own `.default` — which agents read from GATEWAY_TOKEN_SCOPES.
allowed_audience: list[str] = []
gateway_token_scopes = ""
if is_fed_workload:
    issuer_url = fed.issuer_url
    discovery_url = fed.discovery_url
    m2m_client_id = fed.m2m_client_id
    m2m_client_secret_name = fed.m2m_client_secret_name
    legacy_m2m_client_secret = None
    allowed_clients = [fed.m2m_client_id]
    if idp_mode == "direct":
        allowed_clients = []
        if idp_type == "okta":
            # Okta: aud = the authorization server's audience, a custom scope.
            if not (idp_config["audience"] and idp_config["m2m_scope"]):
                raise ValueError(
                    "Okta direct mode in a federated workload account requires "
                    "identity.audience and identity.m2m_scope (the same values "
                    "the platform account deployed with)"
                )
            allowed_audience = [idp_config["audience"]]
            gateway_token_scopes = idp_config["m2m_scope"]
        else:
            allowed_audience = [fed.m2m_client_id]
            gateway_token_scopes = f"{fed.m2m_client_id}/.default"
    elif retired_m2m_client_id:
        allowed_clients.append(retired_m2m_client_id)
else:
    issuer_url = auth_stack.issuer_url
    discovery_url = auth_stack.discovery_url
    use_legacy_m2m_client = (
        retain_legacy_m2m_export or retain_legacy_m2m_client
    ) and not auth_stack.is_direct
    m2m_client_id = (
        auth_stack.legacy_m2m_client_id
        if use_legacy_m2m_client
        else auth_stack.m2m_client_id
    )
    m2m_client_secret_name = (
        auth_stack.legacy_m2m_client_secret_name
        if use_legacy_m2m_client
        else auth_stack.m2m_client_secret_name
    )
    legacy_m2m_client_secret = (
        auth_stack.legacy_m2m_client_secret
        if retain_legacy_m2m_export and not auth_stack.is_direct
        else None
    )
    if auth_stack.is_direct:
        # Entra: aud = the app's client id, scope <client_id>/.default.
        # Okta: aud = the authorization server's audience, a custom scope.
        allowed_clients, allowed_audience = [], [auth_stack.direct_audience]
        gateway_token_scopes = auth_stack.direct_m2m_scope
    else:
        allowed_clients = [auth_stack.app_client_id, auth_stack.m2m_client_id]
        if retired_m2m_client_id:
            allowed_clients.append(retired_m2m_client_id)
        elif transition_m2m_consumers:
            allowed_clients.append(auth_stack.legacy_m2m_client_id)
# Omitted when empty: an empty environment value is an L1 deploy-time reject.
gateway_scope_env = (
    {"GATEWAY_TOKEN_SCOPES": gateway_token_scopes} if gateway_token_scopes else {}
)

# ── Identity (gateway M2M provider + 3LO OAuth providers) ──
# Deployed on BOTH sides of a federation: token vaults are account-local, so a
# workload account needs its own provider (holding the platform M2M
# credentials) even though the issuer lives in the platform account.
identity_stack = IdentityStack(
    app,
    f"{prefix}-identity",
    project_name=project,
    environment=env_name,
    gateway_m2m_client_id=m2m_client_id,
    gateway_m2m_client_secret_name=m2m_client_secret_name,
    gateway_m2m_client_secret=legacy_m2m_client_secret,
    cognito_discovery_url=discovery_url,
    google_client_id=google_client_id,
    google_client_secret_name=google_client_secret_name,
    github_client_id=github_client_id,
    github_client_secret_name=github_client_secret_name,
    notion_client_id=notion_client_id,
    notion_client_secret_name=notion_client_secret_name,
    env=cdk_env,
)
if auth_stack:
    identity_stack.add_dependency(auth_stack)

# ═══════════════════════════════════════════════════════════════
# SERVICE LAYER
# ═══════════════════════════════════════════════════════════════

# ── Memory ──
# Memory is deliberately per-workload in a federation: conversation history is
# the tenant boundary (actor_id), and account isolation is the strongest wall
# available. The platform account runs no agents, so it needs no memory.
memory_stack = None
if not is_fed_platform:
    memory_stack = MemoryStack(
        app,
        f"{prefix}-memory",
        project_name=project,
        environment=env_name,
        kms_key_arn=security_stack.kms_key.key_arn
        if (security_stack and security_stack.kms_key)
        else "",
        event_expiry_days=memory_event_expiry_days,
        use_long_term_memory=use_long_term_memory,
        enable_resource_policies=enable_resource_policies,
        org_id=org_id,
        retain_data=production_mode,
        env=cdk_env,
    )
    if auth_stack:
        memory_stack.add_dependency(auth_stack)
    if security_stack:
        memory_stack.add_dependency(security_stack)

# ── Gateway (MCP gateway with Lambda tool targets) — platform side only ──
# gateway.tools in platform.yaml decides the targets; without the file the
# sample-tool default deploys exactly as before.
if platform_config:
    _tool_errors = gateway_tool_errors(platform_config.gateway.tools)
    if _tool_errors:
        raise ValueError("\n".join(_tool_errors))
tool_configs = (
    gateway_tool_configs(platform_config.gateway.tools, DEFAULT_TOOL_CONFIGS)
    if platform_config
    else DEFAULT_TOOL_CONFIGS
)
if not is_fed_workload:
    # Cedar ENFORCE denies every tool without a permit; refuse in production,
    # warn in workshop, and refuse ENFORCE with the engine disabled.
    _cedar_errors, _cedar_warnings = cedar_findings(
        enabled=enable_cedar,
        mode=cedar_mode,
        tool_names=[*tool_configs, *(["web-search"] if enable_web_search else [])],
        production=production_mode,
    )
    for _warning in _cedar_warnings:
        print(f"[WARN] {_warning}", file=sys.stderr)
    if _cedar_errors:
        raise ValueError("\n".join(_cedar_errors))
gateway_stack = None
if not is_fed_workload:
    gateway_stack = GatewayStack(
        app,
        f"{prefix}-gateway",
        project_name=project,
        environment=env_name,
        cognito_issuer_url=issuer_url,
        cognito_allowed_clients=allowed_clients,
        allowed_audience=allowed_audience,
        enable_web_search=enable_web_search,
        tool_configs=tool_configs,
        enable_egress_filter=enable_egress_filter,
        enable_cedar=enable_cedar,
        cedar_mode=cedar_mode,
        debug_exceptions=not production_mode,
        kms_key_arn=security_stack.kms_key.key_arn
        if (security_stack and security_stack.kms_key)
        else "",
        env=cdk_env,
    )
    gateway_stack.add_dependency(auth_stack)

# Runtimes reach the gateway at the local stack's URL, or the platform
# account's (from the federation block) in a workload account.
gateway_url_for_runtimes = (
    fed.gateway_url
    if is_fed_workload
    else (gateway_stack.gateway_url if gateway_stack else "")
)

# ═══════════════════════════════════════════════════════════════
# RUNTIME LAYER
# ═══════════════════════════════════════════════════════════════

# ── Runtime network placement ──
# With enable_networking the runtimes belong IN the VPC. Passing nothing here is
# what used to make "enterprise network isolation" false: the VPC and its
# endpoints were built and every agent still ran with networkMode PUBLIC.
runtime_network = (
    {
        "network_mode": "VPC",
        "subnet_ids": networking_stack.private_subnet_ids,
        "security_group_ids": [
            networking_stack.runtime_security_group.security_group_id
        ],
    }
    if networking_stack
    else {}
)

# ── Orchestrator Runtime (HTTP protocol) — not in a federated platform account ──
# Agent pattern selects source directory:
# AGENT_PATTERN=langgraph-agent ./scripts/deploy.sh deploy --module 6
runtime_orchestrator = None
if not is_fed_platform:
    runtime_orchestrator = RuntimeStack(
        app,
        f"{prefix}-runtime-orchestrator",
        project_name=project,
        environment=env_name,
        component_name="orchestrator",
        log_retention_days=log_retention_days,
        source_dir="agent-code",
        dockerfile_pattern=agent_pattern,
        runtime_type="orchestrator",
        runtime_generation=orchestrator_runtime_generation,
        allowed_models=allowed_models,
        cognito_issuer_url=issuer_url,
        cognito_allowed_clients=allowed_clients,
        allowed_audience=allowed_audience,
        require_guardrails=require_guardrails,
        retain_data=production_mode,
        memory_kms_key_arn=security_stack.kms_key.key_arn
        if (security_stack and security_stack.kms_key)
        else "",
        extra_env_vars={
            "GATEWAY_URL": gateway_url_for_runtimes,
            "GATEWAY_CREDENTIAL_PROVIDER_NAME": identity_stack.gateway_credential_provider_name,
            **gateway_scope_env,
            "MEMORY_ID": memory_stack.memory_id,
            # shared/auth.py verifies the caller's JWT against this issuer's JWKS
            # instead of trusting that the runtime authorizer ran. Without these the
            # agent refuses the request rather than decoding it unverified.
            "COGNITO_ISSUER_URL": issuer_url,
            "COGNITO_ALLOWED_CLIENTS": ",".join(allowed_clients or allowed_audience),
            # shared/jwt_claims.py memory_retrieval_plan: facts namespace + tuning.
            "USE_LONG_TERM_MEMORY": "true" if use_long_term_memory else "false",
            "LTM_TOP_K": ltm_top_k,
            "LTM_RELEVANCE_SCORE": ltm_relevance_score,
            # Only vars an agent reads belong here; tests/test_agent_env_contract.py
            # fails on dead or missing ones.
            **model_env,
        },
        **migration_kwargs,
        **runtime_network,
        env=cdk_env,
    )
    if gateway_stack:
        runtime_orchestrator.add_dependency(gateway_stack)
    runtime_orchestrator.add_dependency(memory_stack)
    if networking_stack:
        runtime_orchestrator.add_dependency(networking_stack)
    # The orchestrator fetches Gateway tokens through the identity stack's M2M
    # credential provider, so the provider must exist before the runtime starts.
    # code-agent has no gateway tools; research-agent does (web search), so it
    # gets the same gateway env vars and dependencies below.
    runtime_orchestrator.add_dependency(identity_stack)

# ── A2A Agent Runtimes (optional) ──
runtime_code_agent = None
runtime_research_agent = None

if enable_a2a and not is_fed_platform:
    # Code Agent (A2A protocol)
    runtime_code_agent = RuntimeStack(
        app,
        f"{prefix}-runtime-code-agent",
        project_name=project,
        environment=env_name,
        component_name="code-agent",
        log_retention_days=log_retention_days,
        # Build context is agent-code/ (not the pattern dir): the A2A serving
        # helper lives in shared/, so the Dockerfile has to copy it.
        source_dir="agent-code",
        dockerfile_pattern="code-agent",
        runtime_type="a2a_agent",
        allowed_models=allowed_models,
        cognito_issuer_url=issuer_url,
        cognito_allowed_clients=allowed_clients,
        allowed_audience=allowed_audience,
        require_guardrails=require_guardrails,
        retain_data=production_mode,
        extra_env_vars=model_env,
        **runtime_network,
        env=cdk_env,
    )
    if auth_stack:
        runtime_code_agent.add_dependency(auth_stack)
    if networking_stack:
        runtime_code_agent.add_dependency(networking_stack)

    # Research Agent (A2A protocol). Unlike code-agent it has gateway tools
    # (web search), so its build context is agent-code/ (its Dockerfile copies
    # shared/) and it gets the gateway env vars + identity/gateway dependencies.
    runtime_research_agent = RuntimeStack(
        app,
        f"{prefix}-runtime-research-agent",
        project_name=project,
        environment=env_name,
        component_name="research-agent",
        log_retention_days=log_retention_days,
        source_dir="agent-code",
        dockerfile_pattern="research-agent",
        runtime_type="a2a_agent",
        allowed_models=allowed_models,
        cognito_issuer_url=issuer_url,
        cognito_allowed_clients=allowed_clients,
        allowed_audience=allowed_audience,
        require_guardrails=require_guardrails,
        retain_data=production_mode,
        extra_env_vars={
            "GATEWAY_URL": gateway_url_for_runtimes,
            "GATEWAY_CREDENTIAL_PROVIDER_NAME": identity_stack.gateway_credential_provider_name,
            **gateway_scope_env,
            **model_env,
        },
        **runtime_network,
        env=cdk_env,
    )
    if auth_stack:
        runtime_research_agent.add_dependency(auth_stack)
    if gateway_stack:
        runtime_research_agent.add_dependency(gateway_stack)
    runtime_research_agent.add_dependency(identity_stack)
    if networking_stack:
        runtime_research_agent.add_dependency(networking_stack)

# ═══════════════════════════════════════════════════════════════
# OBSERVABILITY LAYER
# ═══════════════════════════════════════════════════════════════

# Observability is per-account: each side of a federation monitors what it runs.
monitored_resources = {}
if gateway_stack:
    monitored_resources["gateway"] = gateway_stack.gateway_arn
if memory_stack:
    monitored_resources["memory"] = memory_stack.memory_arn
if runtime_orchestrator:
    # Recovery-only context: pin the currently exported ARN as a literal
    # before a create-only Runtime name change. The resolved value is
    # identical, but removing Observability's cross-stack import lets
    # CloudFormation update the RuntimeArn export during replacement. Omit
    # this context on the immediate follow-up Observability deploy so it binds
    # to the replacement. This is intentionally not an environment or
    # platform.yaml setting: steady state must always consume the live export.
    monitored_resources["runtime-orchestrator"] = (
        app.node.try_get_context("runtime_observability_arn_override")
        or runtime_orchestrator.runtime_arn
    )
if runtime_code_agent:
    monitored_resources["runtime-code-agent"] = runtime_code_agent.runtime_arn
if runtime_research_agent:
    monitored_resources["runtime-research-agent"] = runtime_research_agent.runtime_arn

obs_stack = ObservabilityStack(
    app,
    f"{prefix}-observability",
    project_name=project,
    environment=env_name,
    monitored_resources=monitored_resources,
    orchestrator_runtime_generation=orchestrator_runtime_generation,
    enable_traceability=enable_traceability,
    enable_transaction_search=enable_transaction_search,
    enable_alarms=enable_alarms,
    alarm_email=alarm_email,
    log_retention_days=log_retention_days,
    retain_data=production_mode,
    env=cdk_env,
)
for _dep in (
    runtime_orchestrator,
    gateway_stack,
    memory_stack,
    runtime_code_agent,
    runtime_research_agent,
):
    if _dep:
        obs_stack.add_dependency(_dep)

# ═══════════════════════════════════════════════════════════════
# USE CASES (opt-in product integrations)
# ═══════════════════════════════════════════════════════════════
# Each is a folder under use-cases/ (manifest + stack + verify + walkthrough)
# enabled by naming it in platform.yaml's `use_cases:` block. Its build()
# receives a small context and consumes the platform through the published
# interface (SSM parameters + Cognito tokens — docs/PLATFORM_INTERFACE.md),
# never core stack objects: that is the contract that lets contributions and
# the core evolve independently.
if platform_config and platform_config.use_cases:
    import importlib.util

    from infra_utils.platform_config import USE_CASES_DIR, discover_use_cases

    _manifests = discover_use_cases()
    _uc_ctx = {
        "project": project,
        "environment": env_name,
        "prefix": prefix,
        "ssm_prefix": f"/{project}/{env_name}",
        "region": region,
        "cdk_env": cdk_env,
        # The platform VPC, for use cases that open a network path to it or
        # trust its subnets. Empty when the deployment has no networking stack.
        "vpc_cidr": vpc_cidr if networking_stack else "",
        "private_subnet_cidrs": (
            private_subnet_cidrs(
                vpc_cidr, len(networking_azs) if networking_azs else DEFAULT_MAX_AZS
            )
            if networking_stack
            else []
        ),
        # Where a client inside the VPC may sit (a test desktop or bastion): the
        # Clients subnets (security.client_subnets), and the public subnets.
        "client_subnet_cidrs": (
            client_subnet_cidrs(
                vpc_cidr, len(networking_azs) if networking_azs else DEFAULT_MAX_AZS
            )
            if networking_stack and enable_client_subnets
            else []
        ),
        # security.client_vpn is deployed: its security group id is published at
        # {ssm_prefix}/networking/client-vpn/security-group-id for use cases to allow.
        "client_vpn": bool(
            networking_stack and networking_stack.client_vpn_endpoint is not None
        ),
        # Addresses the Client VPN hands to laptops; use cases check their own
        # client networks against it. Empty without security.client_vpn.
        "client_vpn_cidr": (
            platform_config.security.client_vpn.client_cidr
            if networking_stack
            and networking_stack.client_vpn_endpoint is not None
            and platform_config
            and platform_config.security.client_vpn
            else ""
        ),
        "public_subnet_cidrs": (
            public_subnet_cidrs(
                vpc_cidr, len(networking_azs) if networking_azs else DEFAULT_MAX_AZS
            )
            if networking_stack
            else []
        ),
    }
    for _uc_name in sorted(platform_config.use_cases):
        _manifest = _manifests[_uc_name]
        _entry = USE_CASES_DIR / _uc_name / _manifest.entry
        _spec = importlib.util.spec_from_file_location(
            f"use_case_{_uc_name.replace('-', '_')}", _entry
        )
        _mod = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        _mod.build(app, _uc_ctx, platform_config.use_cases[_uc_name] or {})
        # Deploy order only. The use case reads the platform through SSM at
        # deploy time, so a full `deploy.sh build` must finish the core stacks
        # its manifest `requires` first, or the parameter lookups fail on a
        # fresh account. add_dependency adds no cross-stack references, so the
        # SSM-only contract above still holds. A missing required stack is the
        # contract's error to report (expected_stacks), not this loop's.
        for _suffix in _manifest.stacks:
            _uc_stack = app.node.try_find_child(f"{prefix}-{_suffix}")
            if not isinstance(_uc_stack, cdk.Stack):
                continue
            for _req in _manifest.requires:
                _core = app.node.try_find_child(f"{prefix}-{_req}")
                if isinstance(_core, cdk.Stack):
                    _uc_stack.add_dependency(_core)

# ── Cost-allocation tags ──
# Component = the stack's suffix in the deployment contract (expected_stacks),
# so Cost Explorer can split spend per component instead of per project only.
# Runs after the use-case loop so contributed stacks are tagged too. The tag
# only reaches billing once activated (README "Cost attribution"); Bedrock
# inference itself is untagged — that needs Application Inference Profiles,
# tracked as its own task.
for _stack in app.node.children:
    if isinstance(_stack, cdk.Stack):
        cdk.Tags.of(_stack).add("Component", _stack.node.id.removeprefix(f"{prefix}-"))

app.synth()
