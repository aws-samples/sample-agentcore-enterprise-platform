# Changelog

All notable changes to the accelerator are recorded here.

## [Unreleased]

### Added

- The `claude-3p-on-bedrock` setup wizard asks for the platform VPC range
  (`security.vpc_cidr`) when it enables networking, with `10.0.0.0/16` as the
  default, instead of only when your corporate ranges overlap it. It doesn't ask
  once the networking stack is deployed, since a new range would replace the VPC.
  The README no longer lists the fixed range as a limitation, and
  `platform.example.yaml` sets `vpc_cidr` explicitly.
- The wizard asks for the identity provider in its first step (Microsoft Entra
  ID, the only one the use case supports today). When you turn on the AgentCore
  tools, it asks whether you have a second Entra app for the AgentCore Gateway
  (recommended): if so, it takes that app's IDs and stores its secret; if not,
  it uses the gateway app from step 3. It then writes the platform's `identity`
  block in Entra direct mode with the use-case block. Before, a Cognito
  `platform.yaml` needed that block written by hand. Without the tools, `identity`
  is left unchanged. The presets are unchanged.
- The wizard's output is easier to scan: numbered questions (Q1, Q2, ...), bold step titles, green, yellow and red
  `[PASS]`, `[WARN]` and `[FAIL]` tags, yellow warnings, and a short "What you
  chose" list before it writes `platform.yaml`. Colors appear only on a terminal
  (not in logs or pipes, and not when `NO_COLOR` is set).
- `security.client_subnets: true` adds one `/24` "Clients" subnet per AZ to the
  platform VPC for machines people work on inside it (a test desktop, a bastion):
  internet through the NAT gateway and no public IPs, which accounts with VPC Block
  Public Access in ingress mode allow. Runtimes, endpoints and
  `networking/private-subnet-ids` stay on the Private subnets; with the setting off
  the networking stack is unchanged.
- `claude-3p-on-bedrock` accepts clients inside the platform VPC when they sit in
  its Clients subnets or a public subnet, for example a test desktop reached with
  Systems Manager, so the use case can be tried without a VPN. Ranges in the private
  subnets (the gateway's trusted proxies), ranges that contain or straddle the
  VPC, and ranges in its unused space stay refused, each with its own message.
  Use cases also get `public_subnet_cidrs` and `client_subnet_cidrs` in their build
  context.
- `security.vpc_cidr` sets the platform VPC's address range (a private `/16` to
  `/20`; default `10.0.0.0/16`, so nothing changes unless you set it). The
  `networking` stack and `VPC_CIDR` follow it. Choose it before the first deploy:
  changing it later replaces the VPC and everything in it.
- Use cases get `vpc_cidr` and `private_subnet_cidrs` in their build context. The
  `claude-3p-on-bedrock` use case now derives the gateway's `trusted_proxies` from
  the VPC range when the key is left out (an explicit value must lie inside the
  VPC), and refuses `client_cidrs` that overlap the VPC at synth with the fix named.
  Its setup wizard offers another VPC range when your networks overlap. Leaving
  `trusted_proxies` out used to mean no trusted proxies; it now means the
  platform's private subnets.

### Fixed

- The `claude-3p-on-bedrock` setup wizard runs on Windows. Its TEST ONLY
  certificate no longer needs the `openssl` binary (the CA and certificate come from
  the `cryptography` package, now in `requirements.txt`); text files are read and
  written as UTF-8, because the Windows default code page can't read the non-ASCII
  characters in `platform.yaml`; the Azure CLI is started by its full path
  (`az.cmd`); and paths pasted with quotes (Explorer's "Copy as path") are
  accepted. The import option also decrypts a password-protected private key in
  memory (ACM only takes an unencrypted one) and asks for the password hidden.
  The walkthrough's "Get a certificate" now has the steps for a public ACM
  certificate, a company-PKI certificate and the test certificate, including
  renewal and how to trust the test CA on macOS, Windows and Linux.
- `deploy.sh` and `deploy.sh doctor` now require bash 4.4. Bash 4.2 (Amazon
  Linux 2, RHEL 7) passed doctor, then `deploy` stopped with
  `M2M_ROTATION_CONTEXT_ARGS[@]: unbound variable`. Bash before 4.4 treats an
  empty array as unset under `set -u`. `deploy.sh` now refuses such a bash up
  front and names the fix, and doctor fails it with `version 4.4+ is required`.
- A fresh deploy of `claude-3p-on-bedrock` no longer hangs for an hour on the
  gateway image build. PR #165 renamed the build Lambda's entry points to
  `on_event` / `is_complete` and the use case kept the old `handler`, so the
  trigger failed with `Runtime.HandlerNotFound` and CloudFormation waited for its
  custom-resource timeout. The use case now uses the same Provider-based build
  waiter as the runtime stacks.
- `claude-3p-on-bedrock` no longer leaves the Container Insights log group
  `/aws/ecs/containerinsights/<cluster>/performance` behind after destroy. ECS
  creates it itself with no retention. The stack now creates it, or adopts it if
  it already exists, before the service starts. It gets `log_retention_days` and
  is deleted on destroy unless `retain` is true.
- `build` on a fresh account with a use case enabled no longer fails with
  `Unable to fetch parameters [/<project>/<env>/gateway/url]`. Each use-case
  stack now depends on the core stacks its manifest `requires`, so
  `cdk deploy --all` deploys them first. The dependency sets deploy order only
  and adds no cross-stack references.
- Memory writes no longer fail with `AccessDeniedException ... Unable to
  perform KMS operations` when memory is encrypted with the security stack's
  CMK (for example the `platform-team` preset). The orchestrator runtime role
  now gets `kms:Decrypt`, `kms:GenerateDataKey` and `kms:DescribeKey` on that
  key only, through AgentCore only.

### Changed

- `identity.mode` now defaults per IdP when omitted: `direct` for `entra_id`,
  `brokered` for `cognito`, `okta` and `ping`. Okta direct is supported
  (live evidence pending) but stays opt-in; Ping has no direct mode. An
  explicit `mode` is always honoured.
- The synth region now follows `-c region`, then `platform.yaml` `region`;
  `CDK_DEFAULT_REGION` only fills a missing value.
- Synthesis refuses `security.cedar.mode: ENFORCE` with
  `security.cedar.enabled: false`, an empty `gateway.tools` list, and unknown
  bare tool names. ENFORCE with gateway tools the deployed Cedar permit
  (`cedar.gateway-default.permit-read`) does not cover (for example web
  search) warns in workshop mode and is refused in production. Coverage is
  read from `CEDAR_POLICY_CONTROLS` in `infra_utils/platform_config.py`, the
  same registry the gateway stack deploys: add the tool's actions to the
  permit, or add a control and register it there.
- Gateway and runtime IAM ARNs use the stack partition instead of a
  hard-coded `aws`.
- `docs/POSTURE_TIERS.md` documents the `dev`, `hardened` and `production`
  posture layers, generated from `POSTURES`.
- `presets/production.yaml` and `presets/federated.yaml` pin
  `identity.mode: direct` explicitly.

### Upgrade note

- Existing `entra_id` deployments whose `platform.yaml` omits `identity.mode`
  were brokered and will switch to direct on the next build. To keep them
  brokered, pin it:

  ```yaml
  identity:
    idp: entra_id
    mode: brokered
  ```

  The same applies to `okta` once Okta direct becomes its default.

## [0.1.0] - 2026-09-21

Initial numbered release.

### Added

- Declarative `platform.yaml` design with centralized, distributed, and
  federated deployment strategies.
- Guided workshop and fail-closed production lifecycle modes.
- AgentCore Runtime, Gateway, Identity, Memory, observability, networking, and
  security stack modules.
- Seven agent framework patterns, use-case scaffolding, configuration-aware
  verification, and the local deployment dashboard.
- Entra ID, Okta, and Ping federation through Cognito, plus direct Entra ID
  issuer mode.
- Evidence-gated migration of compatible arm64 containers to AgentCore Runtime
  through the supplied adapter.
- Read-only `deploy.sh doctor` customer preflight for tools, AWS target,
  Secrets Manager references, Bedrock model metadata, and migration images.

### Security and reliability

- Pinned deployment accounts, fail-closed configuration validation, secret
  references instead of manifest values, and resumable M2M credential rotation.
- Optional model allow-listing, Bedrock Guardrails, Cedar policy enforcement,
  VPC isolation, resource policies, CloudTrail, traceability alerts, and
  customer-managed encryption.
- Retained stateful resources in production mode and bounded Memory/log
  retention configuration.

### Documentation

- EBA participant and migration runbooks, module references, production
  readiness templates, a support matrix, known limitations, and release notes.

[0.1.0]: https://github.com/aws-samples/sample-agentcore-enterprise-platform/releases/tag/v0.1.0
