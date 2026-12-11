# AgentCore Security Controls

Reusable, opt-in security building blocks for the AgentCore accelerator. Every control is
defined once in an IaC-agnostic **control-library** and consumed by CDK (account/workload
scope) or Terraform (org scope). How to test everything: [`TESTING.md`](TESTING.md).

**Why one library, and why valid JSON/Cedar:** authoring each control once means a policy
fix lands in both engines at the same time — no duplicated policy bodies drifting across
languages. Keeping artifacts as valid JSON (rather than templated `.tftpl`) means policy
linters (checkov, IAM Access Analyzer, cfn-guard) can scan every file in CI — a real trust
signal for a security accelerator. Parameters use `<<sentinel>>` tokens injected at deploy
time, never template syntax that would break linting.

## The model (scope-split)

- **`control-library/`** — single source of truth. Valid JSON / Cedar with `<<sentinel>>`
  parameters, indexed by `catalog.yaml`. See [`control-library/README.md`](https://github.com/aws-samples/sample-agentcore-enterprise-platform/blob/main/control-library/README.md).
- **Terraform** (`control-library/terraform/org-guardrails/`) — org-scope guardrails (SCPs).
- **CDK (Python)** — account/workload-scope controls, loaded via
  `infra_utils/policy_loader.py` and toggled by feature flags.

Every security control below is off by default. Turn them on with feature flags, or use the
`security-focused` profile which enables the account/workload set together (including
`enable_security`, the KMS CMK + CloudTrail stack that item 7 depends on).

To compare what the workshop, secure and production postures turn on, see the generated
[`POSTURE_TIERS.md`](POSTURE_TIERS.md) table.

Two unrelated flags elsewhere in `app.py` *do* default on — `enable_transaction_search`
(an account- and region-level CloudWatch/X-Ray setting, on because tracing does not work
without it) and `enable_a2a`. On the Terraform side, `enable_scp_memory_enforce_cmk` and
`enable_gateway_scps` default to `false` — they deny operations the accelerator's own default
configuration performs (see the compatibility preflight under Quick start). Flags are matched
against the exact lowercase string `"true"`; `-c enable_cedar=True` silently does nothing.

## Controls

| # | Control | Flag(s) | Where | Default |
|---|---|---|---|---|
| 1 | **SCP: CMK-for-Memory** | `enable_scp_memory_enforce_cmk` + vars | `control-library/terraform/org-guardrails/` ← `control-library/scp/` | off (opt-in, see preflight) |
| 1b | **SCP: Gateway configuration hardening** (CMK, no-auth, policy-engine=ENFORCE, approved IdP, protocol, private-endpoint targets, credential-provider, target-type) | `enable_gateway_scps` + vars | `control-library/terraform/org-guardrails/gateway.tf` ← `control-library/scp/gateway/` | off (opt-in, see preflight) |
| 2 | **VPC endpoint policy** — action-scoped; org restriction covers **SigV4 callers only** (OAuth/JWT callers carry no IAM principal and pass via `Principal: "*"` per AWS docs). Requires `org_id`: without it the endpoint is created with **no policy at all** | `enable_networking`, `org_id` | `stacks/networking_stack.py` ← `control-library/vpce/` | org-scoped (SigV4) when `org_id` set |
| 2b | **Least-privilege runtime IAM** — SSM reads are path-scoped in `infra_utils/agentcore_role.py`; `control-library/iam/runtime-execution-least-privilege.json` is a **reference policy, not deployed** by any stack (the live role still grants ECR/X-Ray/`PutMetricData` on `Resource: "*"`). The runtime role in `stacks/runtime_stack.py` holds **no** `GetWorkloadAccessTokenForUserId`; its remaining workload-token/vault actions are scoped to its own workload identity and the default token vault | — | `infra_utils/agentcore_role.py`, `stacks/runtime_stack.py` | partial |
| 3 | **AgentCore Cedar policies** | `enable_cedar`, `cedar_mode` | `gateway_stack.py` ← `control-library/cedar/` | LOG_ONLY |
| 4 | **Resource-based policy: Memory in-account-only** | `enable_resource_policies`, `org_id` | `memory_stack.py` ← `control-library/resource-policies/` | enforce |
| 5+6 | **Bedrock Guardrails + egress Lambda interceptor** | `enable_egress_filter` | `gateway_stack.py`, `tools/egress_interceptor/` ← `control-library/guardrails/` | **masking**, not blocking (see below) |
| 6b | **Guardrailed-only Bedrock inference** — IAM `Null`-deny on the runtime roles for inference calls carrying no `bedrock:GuardrailIdentifier`, plus a baseline guardrail per runtime (same `control-library` artifact as item 5+6) with a published `CfnGuardrailVersion`, injected into the agents via `GUARDRAIL_ID`/`GUARDRAIL_VERSION` (agents refuse to start without a published version; `DRAFT` needs `GUARDRAIL_ALLOW_DRAFT=true`, workshop only), with `bedrock:ApplyGuardrail` allowed only on that guardrail. Incompatible with the claude-sdk patterns (they cannot attach a guardrail; the config validator refuses the combination). Verify live with `scripts/check_guardrail_enforcement.py`. It also fails if a plain benign prompt is blocked | `require_guardrails` | `stacks/runtime_stack.py` ← `control-library/guardrails/` | off |
| 7 | **Observability: SNS + EventBridge alerting** | `enable_traceability` | `observability_stack.py` | off |
| 8 | **AgentCore Identity: deny unverified-userId workload tokens**, plus a scoped credential-provider IAM reference policy | `enable_scp_identity_deny_token_for_userid` (Terraform var) | `control-library/terraform/org-guardrails/identity.tf` ← `control-library/scp/identity/`, `control-library/iam/` | enforce (denies everyone) |

## Feature flags

Set via CDK context (`-c flag=value`) or environment variable (`FLAG=value`):

| Flag | Env | Purpose |
|---|---|---|
| `enable_resource_policies` | `ENABLE_RESOURCE_POLICIES` | Memory resource-based policy (item 4) |
| `enable_egress_filter` | `ENABLE_EGRESS_FILTER` | Guardrail + interceptor (items 5+6) |
| `require_guardrails` | `REQUIRE_GUARDRAILS` | Guardrailed-only Bedrock inference (item 6b) |
| `enable_cedar` | `ENABLE_CEDAR` | Cedar policy engine (item 3) |
| `cedar_mode` | `CEDAR_MODE` | `LOG_ONLY` (default) or `ENFORCE` |
| `enable_traceability` | `ENABLE_TRACEABILITY` | Alerting on sensitive API calls (item 7) |
| `enable_networking` | `ENABLE_NETWORKING` | VPC + AgentCore endpoint policy (item 2) |
| `enable_security` | `ENABLE_SECURITY` | KMS CMK + CloudTrail; **prerequisite for item 7** (needs management events) |
| `org_id` | `ORG_ID` | Org ID (o-xxxx) required by items 2 and 4 |

Item 6b and the `agents.allowed_models` allow-list apply to the AgentCore runtime roles only.
Use cases run their own roles and are outside both: `claude-3p-on-bedrock`'s task role can invoke
every model in its own `models:` catalog, with a guardrail only when `guardrail:` is set (see its
README, Known limitations). Until the platform passes these settings to use cases, keep that
catalog to the approved models and set `guardrail:` where 6b is required.

Item 4 hard-fails without `org_id`; item 2 silently ships an unpolicied endpoint instead.
`scripts/deploy.sh` fails fast (or prompts) when resource policies are on and `ORG_ID` is empty.

## Quick start

```bash
# Everything account/workload-scope, in safe (log-only / masking) defaults:
export ORG_ID=o-yourorgid
./scripts/deploy.sh deploy --profile security-focused

# Or one control at a time:
ENABLE_CEDAR=true ./scripts/deploy.sh deploy --module 5

# Org guardrails (from the Organizations management account):
terraform -chdir=control-library/terraform/org-guardrails init
terraform -chdir=control-library/terraform/org-guardrails apply \
  -var 'target_ids=["ou-..."]'
```

### Org SCP compatibility preflight

The memory and gateway SCPs deny operations the accelerator's own default configuration
performs, which is why they are opt-in (`default = false`). **Attaching them over a default
deployment locks the platform out of its own control plane** — CreateMemory and gateway
create/update calls start failing org-wide. Before flipping either variable on, the covered
accounts must already run:

| SCP | The accelerator must have enabled first |
|---|---|
| `enable_scp_memory_enforce_cmk` | `enable_security` (the KMS CMK stack) with the CMK on **every** covered account's memory — the default memory stack creates Memory with no CMK |
| `enable_gateway_scps` | A gateway CMK plus Cedar in `ENFORCE` (`enable_cedar` + `cedar_mode=ENFORCE`) — the security-focused preset runs `LOG_ONLY`, which `require-policy-engine` denies |

`enable_scp_identity_deny_token_for_userid` stays on by default: it denies an API path the
accelerator never uses.

## Egress interceptor design (items 5+6)

- **Where it hooks:** on the Gateway target path as an interceptor Lambda
  (`tools/egress_interceptor/`), inspecting requests and responses before egress to
  tools/targets.
- **What it does:** PII masking/filtering and prompt-injection checks via Bedrock
  Guardrails (`ApplyGuardrail`), config sourced from `control-library/guardrails/`. It performs
  **no authorization** — Cedar (item 3) is a separate control behind a separate flag, and
  `enable_egress_filter` alone gives you none of it.
- **Masking, not blocking:** the handler blocks only when an assessment comes back
  `action == "BLOCKED"`; otherwise it substitutes anonymized text and the call proceeds.
- **Event detection:** AgentCore response events carry both `gatewayRequest` and
  `gatewayResponse`, so the handler checks `gatewayResponse` first. Any event that has it is
  a RESPONSE interception, and the guardrail runs with `source=OUTPUT`. Otherwise it is a
  REQUEST interception, scanned with `source=INPUT`.
- **Only content is scanned, never protocol fields:**
  - For `tools/call` requests, only `params.arguments` is scanned. Other request methods are
    not scanned.
  - For responses, only `result.content`, `result.structuredContent` and `error.message` are
    scanned.
  - Tool names, descriptions, input schemas and the JSON-RPC envelope are never sent to
    `ApplyGuardrail` and never rewritten, so masking cannot break tool routing.
- **Output contract:**
  - Request pass or mask: `mcp.transformedGatewayRequest = {body}`.
  - Response pass or mask: `mcp.transformedGatewayResponse = {statusCode, headers, body}`.
  - The body may arrive as a parsed map or as a JSON string. It is parsed for scanning and
    returned in the type it arrived in. An unmasked body is returned exactly as received.
  - `Content-Length` is dropped from passed-through headers, because the gateway
    re-serializes the returned body.
  - Request block: short-circuits with a `transformedGatewayResponse`, so the target is
    never called.
  - Response block: replaces the response with a `transformedGatewayResponse`.
  - Both block cases return status 200. The body depends on the request method:
    - For `tools/call`, a JSON-RPC `result` with `isError: true` and the text "Blocked by
      egress guardrail."
    - For every other method (for example `tools/list` or `prompts/get`), a JSON-RPC error
      `{"code": -32000, "message": "Blocked by egress guardrail."}`. An `isError` result
      would lack the method's required fields and cause a protocol error in the client.
- **Logging:** no log line contains a request or response body. The handler logs only:
  - the interception point;
  - the Lambda request id;
  - the JSON-RPC id, only when it is an int or a string of at most 64 characters (otherwise
    its type and length, since the client chooses it);
  - the body size;
  - the decision (`pass`, `masked` or `blocked`);
  - for blocks, the guardrail filter or PII type;
  - one shape line per interception, which makes empty `tools/list` results diagnosable. It
    contains the JSON-RPC method, the body type (`dict` or `str`), the top-level body keys,
    the `result` key names, the number of tools and the streaming flag. Only known protocol
    key names are logged; other keys are only counted. Tool names, descriptions and content
    are never logged.
- **Invoke permission:** the gateway role holds `lambda:InvokeFunction` on the
  `<prefix>-tool-*` functions and on exactly the interceptor function (sid
  `InvokeEgressInterceptor`). Without it every gateway call fails with AccessDenied.
- **`tools/list` with the filter on:**
  - *Before this fix:* the response event was treated as a request and answered with
    `transformedGatewayRequest`, so the gateway never got a usable response body. Clients
    saw an error or an empty tool list.
  - *Now:* the `tools/list` result is not scanned, because tools are protocol fields, not
    content. It passes through unchanged.
  - *If a `tools/list` response is blocked:* this can only happen through a scanned
    `error.message`. The client then receives the JSON-RPC error above and surfaces it as an
    error. It does not see an empty list.
  - *Empty tool list seen live (H3b), cause confirmed from the shape log lines:* REQUEST
    events arrive with `"gatewayResponse": null`. The handler routed any event with that key
    as a response, so the REQUEST call returned `transformedGatewayResponse` with an empty
    body. The gateway sends that straight back, so the real `tools/list` never ran. Only a
    non-empty `gatewayResponse` is now a RESPONSE interception. The handler also passes a
    JSON-string body through byte-for-byte, scans a `tools/call` string body, and drops a
    stale `Content-Length` header. Streaming responses (`isStreamingResponse`) are logged and
    passed through.
- **Caveats:**
  - There is no try/except around `ApplyGuardrail`, so a Bedrock throttle surfaces as a
    Lambda failure, not a defined fail-open or fail-closed decision.
  - Every string leaf inside the scanned content fields is one `ApplyGuardrail` call.
  - Validate against live Gateway traces before relying on it in production.
- **Toggle:** `enable_egress_filter`, deployed by `gateway_stack.py` like every other flag.

## Cedar authorization (item 3)

Cedar is implicit-deny: anything not explicitly permitted is denied. Note the repo previously
shipped a blanket `forbid` alongside the read permit, which was removed — in Cedar a matching
`forbid` overrides every `permit`, so it made the permit dead code and denied everything.

What that means in practice, before you describe this as a default-deny gateway:

1. `enable_cedar` defaults off, so no policy engine is attached and no Cedar evaluation happens.
2. `cedar_mode` defaults to `LOG_ONLY`, so decisions are logged, not enforced. Nothing is
   actually denied until `cedar_mode=ENFORCE`.
3. The one shipped policy is scoped to this deployment's gateway but unconstrained on
   principal
   (`permit(principal, action in [AgentCore::Action::"<<read_action>>"], resource == AgentCore::Gateway::"<<gateway_arn>>");`),
   so any authenticated caller may invoke the sample tool on this gateway. Narrow the
   principal before enforcing. AgentCore rejects a tool-specific permit with an
   unconstrained `resource`, so `gateway_arn` is a required parameter, injected by
   `gateway_stack.py` from the gateway's ARN.

How `gateway_stack.py` deploys it:

- **Role actions.** The gateway execution role gets `bedrock-agentcore:GetPolicyEngine` on
  the engine, plus `AuthorizeAction` and `PartiallyAuthorizeActions` on the engine and
  `arn:aws:bedrock-agentcore:<region>:<account>:gateway/*`. Without them `CreateGateway` is
  denied.
- **Ordering.** Each `CfnPolicy` explicitly depends on the gateway and on every gateway
  target. A policy created before its target exists fails with "unrecognized action".
- **Naming.** Policy names are `<project>_<environment>_<PolicyId>` with `-` replaced by `_`
  (for example `myproj_dev_PermitReadTools`). Two deployments in one account therefore do
  not collide with a 409 `ConflictException`.

## Adding a control

1. Add the JSON/Cedar file under `control-library/<type>/` and register it in `catalog.yaml`.
2. Load it in a stack via `policy_loader.load_control[_json|_text]` behind a feature flag,
   or reference it from a Terraform module with `replace()`.
3. `make validate-controls && make test-controls` — then add a synth check to `TESTING.md`.

## AgentCore Identity controls (item 8)

Two controls covering the token path into the credential vault.

**SCP: deny `GetWorkloadAccessTokenForUserId`.** That API takes the user identifier as an
unverified string. Any principal holding the action can mint a workload access token for any
user and read that user's stored credentials out of the token vault — no JWT, no proof of
identity anywhere in the call. Agents behind Runtime or Gateway inbound auth never need it:
the caller's verified token arrives with the request, and `GetWorkloadAccessTokenForJWT` is
the path that checks it.

The deployed runtime roles (`stacks/runtime_stack.py`, statement `AgentCoreWorkloadIdentity`)
do not hold `GetWorkloadAccessTokenForUserId` at all. `GetWorkloadAccessToken`,
`GetWorkloadAccessTokenForJWT`, `GetResourceOauth2Token` and `CreateWorkloadIdentity` are
scoped to the runtime's own workload identity (`workload-identity-directory/default/workload-identity/<runtime-name>-*`)
and the default token vault, never `"*"`. `tests/test_runtime_role_scoping.py` synthesizes a
runtime stack and asserts on the generated role policy that both hold.

One exception, A2A runtimes only (statement `AgentCoreSdkLocalIdentity`). The orchestrator
invokes them with SigV4, so the service passes them no workload access token, and the
`bedrock_agentcore` SDK fetches the gateway M2M token through its local path: it creates a
workload identity named `workload-<hex>` and calls `GetWorkloadAccessTokenForUserId` with a
random user id. A2A roles may call `CreateWorkloadIdentity`, `GetWorkloadAccessTokenForUserId`
and `GetResourceOauth2Token` only on `workload-identity/workload-*`. Runtime identities are named
after their runtime, so this cannot mint a token for the orchestrator's identity or any HTTP
runtime's. The org SCP above still denies `GetWorkloadAccessTokenForUserId` where it is
attached; exempt the A2A runtime roles there if you run multi-agent under it.

The exemption parameter defaults to a role ARN that cannot exist, so the control denies
everyone until an operator supplies a real pattern. Narrow it only for a genuine break-glass
or migration path, and prefer removing the need over widening the pattern:

```bash
terraform -chdir=control-library/terraform/org-guardrails apply \
  -var 'target_ids=["ou-example-11111111"]' \
  -var 'identity_approved_principal_arn_pattern=arn:aws:iam::111122223333:role/break-glass'
```

If you need the userId path for a specific service and want something narrower than an ARN
exemption, the action also supports the `bedrock-agentcore:userid` condition key, so the deny
can be scoped by user identifier instead. The blanket form is the safer default.

Quota note: this is a standalone SCP, bringing the module to 3 attachments per target against
4 usable slots (the 5-per-target limit minus `FullAWSAccess`). A fourth standalone SCP is the
last one that fits — beyond that, merge statements the way `gateway.tf` does.

**IAM: `iam.identity-credential-provider-scoped`.** A reference policy for an agent's own
execution role. AgentCore [does not enforce any binding][scope-cp] between a workload identity
and the credential providers it may read, so IAM is the only fence: one workload identity and
one role per trust boundary, each naming exactly one provider. A shared execution role hands
every agent every provider's credentials.

Note each `Allow` lists the parent resources as well as the leaf. `GetResourceOauth2Token` and
the `GetWorkloadAccessToken*` actions declare several **required** resource types — the
directory and the token vault as well as the workload identity and the provider — so a
statement naming only the provider ARN authorises nothing. The resulting `AccessDenied` is
easy to "fix" by widening `Resource` to `"*"`, which defeats the control entirely. `Deny`
statements need only the specific ARN they target.

Like `iam.runtime-execution-least-privilege`, this is a template —
`infra_utils/agentcore_role.py` does not read AgentCore Identity today, so nothing deploys it
automatically.

Retrieving a token is also not the same as retrieving credentials: what a workload gets back
is scoped to the user identity in its workload access token, and for OAuth2 3LO providers the
end user must have completed authorization before any credentials exist to return.

[scope-cp]: https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/scope-credential-provider-access.html

## Gateway configuration hardening (control-plane SCPs)

Enterprise guardrails built on the launched AgentCore **Gateway configuration** condition keys.
They constrain what admins can create/update (control plane), enforced via
`control-library/terraform/org-guardrails/`:

| SCP | Condition key | Effect |
|---|---|---|
| `require-cmk` | `KmsKeyArn` | Gateway must use a (approved) CMK |
| `deny-no-auth` | `GatewayAuthorizerType` | Block `NONE` (no unauthenticated gateways) |
| `require-policy-engine` | `PolicyEngineArn` / `PolicyEngineMode` | Require a Cedar policy engine in `ENFORCE` |
| `enforce-approved-idp` | `DiscoveryUrl` | JWT gateways must use an approved IdP |
| `restrict-protocol` | `ProtocolType` | Restrict explicitly-set protocols to `MCP` (an omitted protocol falls back to the service default, unconstrained) |
| `targets-require-private-endpoint` | `PrivateEndpointType` | Targets must use a private endpoint (private egress) |
| `targets-restrict-credential-provider` | `CredentialProviderType` | Deny `API_KEY` / `JWT_PASSTHROUGH` |
| `targets-restrict-type` | `McpTargetConfigurationType` | Allow-list target types (lambda, mcpServer) |

**They deploy as one policy, not eight.** Organizations allows only 5 SCPs per target (4 usable
after `FullAWSAccess`), so `gateway.tf` flattens all eight documents into a single consolidated
SCP, `${name_prefix}-scp-gateway-guardrails`. Consequences: `enable_gateway_scps` is
all-or-nothing (subsetting means editing the map in `gateway.tf`), and a `lifecycle`
precondition enforces the 5,120-character SCP limit plus Sid uniqueness — a ninth control can
fail at plan time. The `for_each` is on the *attachment*, over `var.target_ids`.

**"Fully-private Gateway" bundle:** `deny-no-auth` + `require-policy-engine` +
`targets-require-private-endpoint`. These are control-plane controls: they constrain how a
gateway may be configured, not who may invoke one.

For invoke-time restrictions, per-gateway resource-based policies attached with the native
`AWS::BedrockAgentCore::ResourcePolicy` (as used for Memory in item 4) are the mechanism this
repo uses today.

## Production hardening (`deployment.mode: production`)

These controls follow from the deployment mode, not from a preset key:

| Control | Where |
|---|---|
| CloudTrail trail encrypts log files with the security CMK (SSE-KMS, `KmsKeyId`) | `stacks/security_stack.py` |
| CloudTrail CMK key policy allows `cloudtrail.amazonaws.com` `kms:GenerateDataKey*` / `kms:DescribeKey`, conditioned on `aws:SourceArn` (this trail) and `kms:EncryptionContext:aws:cloudtrail:arn` | `stacks/security_stack.py` |
| CloudTrail bucket S3 Block Public Access (all four settings; every mode) | `stacks/security_stack.py` |
| Gateway role `kms:CreateGrant` on the gateway CMK with `kms:GrantIsForAWSResource=true` (whenever a gateway CMK is set) | `stacks/gateway_stack.py` |
| Orchestrator runtime role `kms:Decrypt` / `kms:GenerateDataKey` / `kms:DescribeKey` on the memory CMK only, conditioned on `kms:ViaService` = `bedrock-agentcore.<region>.amazonaws.com` (whenever memory uses the security CMK). AgentCore Memory calls KMS with the caller's identity, so without it `CreateEvent` fails with `Unable to perform KMS operations` | `stacks/runtime_stack.py` |
| One NAT gateway per AZ (workshop keeps one) | `stacks/networking_stack.py` |
| VPC flow logs (ALL traffic) to CloudWatch Logs with `log_retention_days` retention | `stacks/networking_stack.py` |
| Observability CMK encrypting the alarm/alert SNS topics and the runtime/gateway/memory log groups | `stacks/observability_stack.py` |

Cost: each extra NAT gateway is about $32/month (us-east-1, $0.045/hour) plus $0.045/GB
processed. With the default two AZs, production runs one more NAT than the workshop. Flow
logs bill as CloudWatch Logs ingestion and storage. The CMKs cost $1/month each plus API
requests.

## Safe rollout

- Cedar ships `LOG_ONLY`; validate decision logs before `cedar_mode=ENFORCE`, and narrow the
  shipped permit's principal first (its resource is already scoped to the gateway).
- SCPs are additive-deny; attach to a sandbox OU first.
- Guardrails are published and pinned. Each runtime and gateway guardrail gets a
  `CfnGuardrailVersion`, and its version number (not `DRAFT`) is what the runtimes and the
  egress interceptor receive. Each description carries a sha256 of the guardrail definition,
  so a definition change publishes a new version. Agents fail at start-up when
  `GUARDRAIL_ID` is set without a published version. A workshop can still use `DRAFT`
  explicitly with `GUARDRAIL_VERSION=DRAFT` and `GUARDRAIL_ALLOW_DRAFT=true`. That opt-in
  is ignored when `ENVIRONMENT` is `prod`. The egress interceptor applies the same rule and
  fails closed at cold start, using one pinned version for every `ApplyGuardrail` call.
- The runtime stack records the pinned guardrail in SSM
  (`/<project>/<env>/runtimes/<component>/guardrail/{id,version}`).
  `scripts/check_guardrail_enforcement.py` verifies that exact version, not the latest one.
- The `PROMPT_ATTACK` filter runs at `MEDIUM` input strength. `HIGH` blocked the benign
  prompt "Health check: reply with one word." live. `scripts/check_guardrail_enforcement.py`
  fails if a plain greeting is blocked.
- Subscribe an endpoint to the item-7 SNS topic to actually receive alerts. In production mode
  the topic is encrypted with the observability CMK; in workshop mode it is not KMS-encrypted.
- Item 7 needs CloudTrail management events, so enable it together with `enable_security`.
