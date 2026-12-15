# The platform interface

What a use case (or any external consumer) may rely on. Everything here is
discoverable at runtime with only `ssm:GetParameter` and standard OAuth — no
imports of this repo's stacks, no CloudFormation exports, no IAM coupling on
the data plane. If it is not on this page, it is an internal and may change
without notice.

Interface version: **1**. Additions are non-breaking; renaming or removing a
parameter listed here is a breaking change and gets a version bump plus a
deprecation window.

## Discovery — the SSM namespace

All parameters live under `/{project}/{environment}/` (default:
`/agentcore-workshop/dev/`). Verified against a live deployment:

| Parameter | Meaning |
|---|---|
| `auth/mode` | `brokered` (Cognito issues tokens — the default) or `direct` (the IdP does; no user pool). Absent on platforms deployed before it existed: read absent as `brokered` |
| `auth/issuer-url` | Token issuer (Cognito, or Entra's `.../v2.0` in direct mode); append `/.well-known/openid-configuration` for OIDC discovery |
| `auth/user-pool-id` | The user pool everything authenticates against (brokered only) |
| `auth/app-client-id` | Authorization-code + PKCE client (humans; has a secret, readable via `cognito-idp describe-user-pool-client`) |
| `auth/web-client-id` | Authorization-code + PKCE client (browser SPAs; no secret; brokered only) |
| `auth/m2m-client-id` | client_credentials client (machines). Direct mode: the same app registration as `app-client-id` |
| `auth/m2m-scope` | Scope to request for a machine token: `agentcore/invoke` (brokered) or `<client_id>/.default` (direct) |
| `auth/m2m-client-secret-name` | Secrets Manager name of the M2M client secret (generated Cognito secret in brokered mode; IdP app secret in direct mode) |
| `gateway/url` | MCP gateway endpoint — `tools/list` / `tools/call` with a Bearer JWT |
| `identity/gateway-credential-provider-name` | Token-vault provider agents use via `@requires_access_token` |
| `memory/memory-id`, `memory/memory-arn` | AgentCore Memory for this deployment |
| `runtimes/<component>/arn`, `runtimes/<component>/id` | Agent runtimes (`orchestrator`, plus `code-agent` / `research-agent` when A2A is on) |
| `identity/<vendor>-provider-arn` | 3LO credential providers, only when configured |
| `use-cases/<name>/...` | Each use case publishes its own outputs here |
| `networking/vpc-id`, `networking/private-subnet-ids`, `networking/runtime-security-group-id` | The platform VPC, its private subnets and the runtime security group (with `security.networking`) |
| `networking/client-subnet-ids` | The Clients subnets (with `security.client_subnets`) |
| `networking/client-vpn/security-group-id` | The Client VPN's security group (with `security.client_vpn`). To admit VPN users to a target, allow this group on 443 **and** add a matching egress rule from it to your target; the group allows nothing else. `endpoint-id` and `client-cidr` sit next to it |

In CDK, resolve at deploy time so your stack synthesizes without the platform
deployed:

```python
gateway_url = ssm.StringParameter.value_for_string_parameter(
    self, f"{ctx['ssm_prefix']}/gateway/url"
)
```

## Authentication — one issuer, two shapes

Read `auth/mode` first. Brokered (the default) is described below; in direct
mode the issuer is the customer's IdP and the same two shapes apply with
`auth/m2m-scope` and Entra's token endpoint (from OIDC discovery) — see
[Direct mode](ENTERPRISE_IDP.md#direct-mode-entra-id-issues-the-tokens).

- **Humans**: authorization-code + PKCE against the hosted UI using
  `auth/app-client-id`. With an enterprise IdP federated in (`IDP_TYPE=...`),
  the login happens at the IdP but the token is still MINTED BY COGNITO —
  your use case verifies one issuer regardless of the customer's IdP
  (docs/ENTERPRISE_IDP.md).
- **Machines**: client_credentials with `auth/m2m-client-id` against the
  Cognito domain's `/oauth2/token` (scripts/utils.py `get_m2m_token` is the
  reference).

Both produce a Bearer JWT accepted by the gateway (CUSTOM_JWT authorizer) and
the HTTP runtimes' `/invocations` endpoint. Two caveats that cost real
debugging time: the runtime authorizer validates signature, issuer, and
client id — **not scopes** (enforce scopes in your handler if you need them);
and A2A runtimes are the exception to everything above — SigV4 only, no
Bearer.

## Federation

The interface is identical in a federated deployment; only WHERE things live
changes. A workload account has its own memory/runtimes/identity parameters
but no local `auth/*` or `gateway/*` — those values come from the platform
account via the `deployment.federation` block in `platform.yaml`. This is why
a use case declares `requires:` in its manifest: the contract refuses to
enable it on a side of the federation that lacks its prerequisites.

## What is deliberately NOT interface

Core stack class names, construct trees, CloudFormation outputs/exports,
resource names not published to SSM, and the internals of `deploy.sh`. Use
cases that reach past SSM into core stacks will break without warning, and
review will reject them anyway (CONTRIBUTING_USE_CASES.md).
