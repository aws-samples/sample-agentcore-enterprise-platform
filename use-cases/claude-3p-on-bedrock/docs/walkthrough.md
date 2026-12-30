# Set up the network, Entra ID and devices

The tasks your teams do around the deployment of
[Claude Code and Cowork on Amazon Bedrock](../README.md). Each task names
who does it and how to check it's done.

| Task | Who | When |
|---|---|---|
| [Connect the corporate network](#connect-the-corporate-network) | Network team | Before deploying |
| [Choose the hostname](#choose-the-hostname) | DNS team | Before deploying |
| [Get a certificate](#get-a-certificate) | PKI or cloud team | Before deploying |
| [Register the Entra application](#register-the-entra-application) | Entra administrator | Before deploying |
| [Register the AgentCore Gateway in Entra](#register-the-agentcore-gateway-in-entra) (only for AgentCore tools) | Entra administrator | Before and after deploying |
| [Prepare the AWS account](#prepare-the-aws-account) | Cloud team | Before deploying |
| [Add the DNS record](#add-the-dns-record) | DNS team | After deploying |
| [Connect laptops](#connect-laptops) | Endpoint management (MDM) | After deploying |
| [Test with pilot users](#test-with-pilot-users) | One user per team | Before go-live |

The setup wizard asks for the values these tasks produce:

| Value | Example | From |
|---|---|---|
| Corporate ranges developers connect from | `172.16.0.0/16` | Network team |
| Gateway hostname | `claude.corp.example.com` | DNS team |
| Certificate in ACM | (picked from a list, or created by the wizard) | PKI or cloud team |
| Entra tenant ID and application ID | two GUIDs | Entra administrator |
| Entra client secret | (typed hidden) | Entra administrator |
| Allowed email domains | `corp.example.com` | Entra administrator |
| One App Role per team | `Claude.Engineering` | Entra administrator |
| AgentCore Gateway application ID (only for AgentCore tools) | a GUID | Entra administrator |

## Connect the corporate network

**Who: network team.** Laptops reach the gateway only over your private
network, never over the internet.

1. **Check the address plan.** The platform network is `10.0.0.0/16` by default
   (private subnets `10.0.2.0/24` and `10.0.3.0/24`). Set `security.vpc_cidr` in
   `platform.yaml` to another private `/16` to `/20` if your corporate network
   already uses it (the setup wizard offers one when your ranges overlap). Decide
   before the first deploy: changing it later replaces the VPC. Below,
   `10.0.0.0/16` stands for whatever range you chose.
2. **Connect the networks** with AWS Site-to-Site VPN, a Transit Gateway or
   Direct Connect, attached to the platform VPC. Its ID is in SSM at
   `/<project>/<env>/networking/vpc-id` once the network is deployed.
3. **Route both ways and open the port:**

| Where | What |
|---|---|
| Corporate routers or VPN appliance | `10.0.0.0/16` → the tunnel |
| Platform VPC private route tables | your corporate ranges → the VPN gateway or Transit Gateway attachment |
| Corporate firewalls | TCP **443** from your corporate ranges to `10.0.0.0/16` |

The platform doesn't create the VPN or these routes for you.

**No VPN yet?** A machine inside the platform VPC reaches the gateway without one,
for a demo or a pilot. Set `security.client_subnets: true`: the VPC gets one
"Clients" subnet per Availability Zone (`10.0.4.0/24` and `10.0.5.0/24` with the
default network) that reaches the internet through the NAT gateway and has no
public IPs. Put a desktop there, open it with Systems Manager Fleet Manager (no
inbound ports), and list the Clients subnets in `client_cidrs`. Prefer them to the
public subnets: accounts with VPC Block Public Access in ingress mode drop internet
replies to machines in public subnets. The private subnets can't hold clients: the
gateway trusts them as proxies.

**Laptops for a workshop or pilot, without a corporate VPN?** Turn on the
platform's AWS Client VPN (`security.client_vpn`, non-production only;
see [Connect people to the platform](../../../docs/how-it-works.md#connect-people-to-the-platform))
and set `client_vpn_access: true` here (off unless you set it). The ALB then
also admits the VPN's security group on 443; `client_cidrs` is unchanged and
still required. Whenever the platform has a Client VPN, synth also refuses a
`client_cidrs` range that overlaps `security.client_vpn.client_cidr`. With `gateway_ip_allowlist`, the
gateway also allows the Clients subnets, because Client VPN source-NATs to its
interfaces there. Laptops get DNS from the VPC resolver, so `dns.mode: route53`
resolves for them; with `dns.mode: customer` the record must also resolve from
the VPC. In production, keep the Site-to-Site VPN, Transit Gateway or Direct
Connect path above.

Give the wizard the networks developers connect from, such as the VPN client
pool, not every range that is routed to the VPC. It accepts IPv4 ranges from
`/8` up to `/32`, and refuses wider ones like `0.0.0.0/0`.

**Done when** a laptop on the corporate network reaches a test machine in a
platform private subnet on port 443.

## Choose the hostname

**Who: DNS team.** Pick a name in a domain your corporate DNS serves, for
example `claude.corp.example.com`. It must only ever resolve to private
addresses: Claude Code refuses to sign in to a gateway on a public address.

Choose how the name resolves:

| Option | When | What to do |
|---|---|---|
| **Corporate DNS** (recommended) | Your DNS can resolve public AWS names (most can) | After deploying, add one CNAME record ([Add the DNS record](#add-the-dns-record)) |
| **Route 53** | Your DNS can't resolve AWS names | The stack creates the record in a Route 53 private zone. You also need a [Route 53 Resolver inbound endpoint](https://docs.aws.amazon.com/Route53/latest/DeveloperGuide/resolver-forwarding-inbound-queries.html) and a conditional forward of the zone from your DNS. |

To check the first option, look up any existing internal AWS load balancer
name from a corporate laptop. It should return private addresses:

```bash
nslookup internal-example-123456789.eu-west-1.elb.amazonaws.com
```

## Get a certificate

**Who: PKI or cloud team.** The certificate must be in AWS Certificate Manager
(ACM), **in the Region you deploy to**, and cover the hostname. A wildcard
covers one label: `*.corp.example.com` covers `claude.corp.example.com`, not
`a.b.corp.example.com`.

Pick the row that matches your hostname:

| Your hostname | Certificate | Renewal | Steps |
|---|---|---|---|
| In a public domain you own (`corp.example.com`), even if only your internal DNS serves it | **A. Public ACM certificate** | Automatic | [A](#a-public-acm-certificate) |
| In an internal-only domain (`.internal`, `.corp`) | **B. Certificate from your company PKI**, imported | Manual: re-import before it expires | [B](#b-certificate-from-your-company-pki) |
| A test, not for customers | **C. Test certificate** | None: 90 days | [C](#c-test-certificate) |

The wizard does A, B and C at its **Certificate** step. The commands below do
the same by hand. Then put the ARN in `platform.yaml` as `certificate_arn`.

### A. Public ACM certificate

1. Request it: the wizard's **Request a public ACM certificate**, or
   ```bash
   aws acm request-certificate --region <region> --domain-name claude.corp.example.com --validation-method DNS
   ```
2. In the ACM console, open the certificate and copy its **CNAME name and value**.
3. Add that CNAME to the domain's **public** DNS. The load balancer itself stays internal.
4. Wait for **Issued** (usually a few minutes).

A name only your company can resolve, such as `.internal`, never validates and
stays **Pending validation**. Use B.

### B. Certificate from your company PKI

1. **Ask the PKI team for three PEM files:** the certificate, its private key,
   and the chain (the intermediate CAs, each one issuing the one before it;
   without the certificate itself). The key may be password-protected: the
   wizard asks for the password and sends ACM a decrypted copy. Nothing is
   written to disk.
2. **Import them:** the wizard's **Import** option, or
   ```bash
   aws acm import-certificate --region <region> --certificate fileb://cert.pem --private-key fileb://key.pem --certificate-chain fileb://chain.pem
   ```
3. **Set `certificate_private_ca: true`** in `platform.yaml` (the wizard asks).
4. **Trust the company CA on laptops** with your MDM. Most already do.

**Renew before it expires.** ACM doesn't renew imported certificates. Import the
new files over the same ARN, so `platform.yaml` and the deployment stay
unchanged:

```bash
aws acm import-certificate --region <region> --certificate-arn <arn> --certificate fileb://cert.pem --private-key fileb://key.pem --certificate-chain fileb://chain.pem
```

### C. Test certificate

Only for a test. The wizard's **TEST ONLY** option creates a CA (valid 1 year)
and a certificate (valid 90 days) for the hostname, and imports it. It needs no
other software, on Windows, macOS or Linux. The files are in
`~/.claude-3p-test-pki/<hostname>` (Windows: `%USERPROFILE%\.claude-3p-test-pki\<hostname>`).

**Trust `ca.pem` on every test laptop**, or sign-in fails with a certificate error:

| OS | Command (run as administrator) |
|---|---|
| macOS | `sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain ca.pem` |
| Windows (PowerShell) | `certutil -addstore -f Root ca.pem` |
| Linux (Debian, Ubuntu) | `sudo cp ca.pem /usr/local/share/ca-certificates/claude-3p-test-ca.crt && sudo update-ca-certificates` |

### Done when

The certificate is **Issued** and covers the hostname:

```bash
aws acm describe-certificate --region <region> --certificate-arn <arn> --query 'Certificate.[Status,DomainName]' --output text
```

## Register the Entra application

**Who: Entra administrator.** One application for the gateway. Claude
Desktop/Cowork signs in through the gateway, so it needs nothing extra.

1. **Register it.** Entra admin center → **App registrations → New registration**:
   - Supported account types: **Accounts in this organizational directory only**
   - Redirect URI: platform **Web**, `https://<hostname>/oauth/callback`

   Note the **Directory (tenant) ID** and the **Application (client) ID** from the Overview page.
2. **Create a client secret.** **Certificates & secrets → New client secret.**
   Copy the **Value** right away (it's shown only once) and pass it to the
   person running the wizard over a secure channel, never by email or chat.
   Put the expiry date in your calendar ([Rotate the client secret](changes.md#rotate-the-entra-client-secret)).
3. **Grant permissions.** **API permissions → Add → Microsoft Graph → Delegated:**
   `openid`, `profile`, `email`, `offline_access`, then **Grant admin consent**.
4. **Include the email address.** **Token configuration → Add optional claim → ID → `email`.**
   The gateway only admits allowed email domains. For users without a mailbox,
   the wizard can fall back to their sign-in name.
5. **Create one App Role per team.** **App roles → Create app role**, for
   example display name `Claude Engineering`, member types **Users/Groups**,
   value **`Claude.Engineering`**. The value is what the wizard asks for:
   copy it exactly, it's case-sensitive.
6. **Assign people.** **Enterprise applications** → the app:
   - **Properties → Assignment required → Yes**, so nobody else can sign in.
   - **Users and groups → Add user/group** → pick people and their App Role.
     Assigning *groups* needs Entra ID P1 or P2; on the free tier, assign users.

A person assigned without a team role gets the default policy. A person not
assigned at all can't sign in.

## Register the AgentCore Gateway in Entra

**Who: Entra administrator. Only if you give Claude Code and Cowork the
AgentCore Gateway's tools** (`agentcore_tools`), such as web search. People
sign in to the AgentCore Gateway with Entra directly: no Cognito and no OAuth
proxy. Use a second application, so these settings can't affect the Claude
apps gateway sign-in above.

**One app instead of two.** If you answer **no** to the wizard's second-app
question, the platform and the AgentCore Gateway use the app from
[Register the Entra application](#register-the-entra-application). Skip
steps 1, 5 and 6 below, and do steps 2, 3, 4 and 7 on that app: v2 tokens, the
`gateway.invoke` scope, the two loopback redirect URIs, and the gateway URL in
`identifierUris`. Without them the wizard finishes, but signing in to the
**agentcore** tools fails.

Before deploying:

1. **Register it.** **App registrations → New registration**, name for
   example `AgentCore Gateway`, single tenant, no redirect URI yet. Note the
   **Application (client) ID**: it goes into `identity.client_id` and
   `agentcore_tools.client_id` in `platform.yaml`.
2. **Use v2 tokens.** **Manifest**: in the `api` section, set
   `"requestedAccessTokenVersion": 2` and **Save**. Do this before step 7:
   Entra refuses the gateway URL while the app issues v1 tokens.
3. **Expose a scope.** **Expose an API**: set the Application ID URI to the
   default `api://<application-id>`, then **Add a scope** named
   `gateway.invoke` (admins and users).
4. **Allow the desktop sign-in.** **Authentication → Add a platform → Mobile
   and desktop applications**: add `http://127.0.0.1:53280/callback` (Claude
   Desktop) and `http://localhost:53280/callback` (Claude Code).
5. **Create a client secret.** **Certificates & secrets → New client secret.**
   The platform's own agents use it for machine tokens. Pass the value on
   securely, as for the first application.
6. **Switch the platform to Entra.** The setup wizard does this when you turn
   on the AgentCore tools: it asks whether you have this second app, takes its
   IDs and stores the secret from step 5. Without a second app, it uses the
   gateway app from [Register the Entra application](#register-the-entra-application).
   By hand, the platform signs in with this app in `platform.yaml`
   (identity [direct mode](../../../docs/ENTERPRISE_IDP.md#direct-mode-entra-id-issues-the-tokens)):
   ```yaml
   identity:
     idp: entra_id
     mode: direct
     tenant_id: "<directory (tenant) id>"
     client_id: "<this app's application id>"
     client_secret_name: agentcore/entra-platform
   ```

After the platform's gateway stack is deployed:

7. **Register the gateway URL.** Claude Code sends the AgentCore Gateway URL
   to Entra at sign-in, and Entra only accepts it if the app lists it. Get it:
   ```bash
   aws ssm get-parameter --name /agentcore-workshop/dev/gateway/url --query Parameter.Value --output text
   ```
   In **Manifest**, add it to `identifierUris` next to the existing entry, then
   **Save**. The **Expose an API** page can edit only the first URI.
   ```json
   "identifierUris": [
       "api://<application-id>",
       "https://<gateway-id>.gateway.bedrock-agentcore.<region>.amazonaws.com/mcp"
   ],
   ```
   Paste the URL exactly: starting with `https://`, ending in `/mcp`, no slash after.

**Done when** `verify.py` prints `AgentCore Gateway sign-in points to Entra`,
and a pilot user can connect **agentcore** in Claude Desktop (see the tests below).

## Prepare the AWS account

**Who: cloud team.**

1. **Store the client secret.** The wizard does this: it asks for the value
   hidden and stores it in Secrets Manager. To do it by hand instead:
   ```bash
   umask 077; read -rs S; printf '%s' "$S" > /tmp/s.txt; unset S
   aws secretsmanager create-secret --name claude-3p/entra-oidc --secret-string file:///tmp/s.txt; rm -f /tmp/s.txt
   ```
   Don't give the secret a name ending in a hyphen and six characters (like
   `-secret`): AWS reads that as part of its ID and the gateway can't read it.
   The wizard checks this.

   With AgentCore tools, store the AgentCore Gateway app's secret the same way
   under `agentcore/entra-platform`, in the deployment Region.
2. **Enable Claude on Bedrock.** In the Bedrock console, open an Anthropic
   model and complete Anthropic's one-time use-case form, if nobody in the
   account has.
3. **Check your Region restrictions.** `eu.`, `us.` and `global.` models send
   each request to whichever Region in that area has capacity. If a service
   control policy (SCP) blocks some Regions, Bedrock must be allowed in **all**
   of them, or requests fail at random. To list a model's Regions:
   ```bash
   aws bedrock get-inference-profile --inference-profile-identifier eu.anthropic.claude-haiku-4-5-20251001-v1:0 --query 'models[].modelArn' --output text | tr '\t' '\n'
   ```

## Add the DNS record

**Who: DNS team, after deploying.** Only with the corporate DNS option; with
Route 53 the stack has already created it.

Add a **CNAME** (not an A record: the load balancer's addresses change) from
the hostname to the stack output `AlbDnsName`:

```
claude.corp.example.com.   300   IN   CNAME   internal-<name>.<region>.elb.amazonaws.com.
```

**Done when**, from a corporate laptop:

```bash
nslookup claude.corp.example.com                  # private addresses only
curl -s -o /dev/null -w '%{http_code}\n' https://claude.corp.example.com/healthz   # 200
```

## Connect laptops

**Who: endpoint management.** Laptops need Claude Code 2.1.285 or later (`claude update`).

**Claude Code** (terminal and IDEs): deploy this `managed-settings.json`
with your MDM, or as the same keys in a configuration profile (macOS domain
`com.anthropic.claudecode`):

```json
{
  "forceLoginMethod": "gateway",
  "forceLoginGatewayUrl": "https://claude.corp.example.com",
  "parentSettingsBehavior": "merge",
  "allowedProviders": ["gateway"]
}
```

| OS | Path |
|---|---|
| macOS | `/Library/Application Support/ClaudeCode/managed-settings.json` |
| Linux | `/etc/claude-code/managed-settings.json` |
| Windows | `C:\Program Files\ClaudeCode\managed-settings.json` |

**Claude Desktop and Cowork:** set `bootstrapUrl` to the stack output
`DesktopBootstrapUrl` (`https://claude.corp.example.com/user/bootstrap`). The
easiest way is to build the profile in Claude Desktop and export it for your
MDM ([Deploy with MDM](https://claude.com/docs/third-party/claude-desktop/mdm)).

**Certificate fingerprint:** on first sign-in, Claude Code asks developers to
trust the gateway's certificate. Publish the expected fingerprint on your
intranet so they can compare. Developers see its first 16 characters:

```bash
openssl s_client -connect claude.corp.example.com:443 -servername claude.corp.example.com </dev/null 2>/dev/null | openssl x509 -noout -fingerprint -sha256 | cut -d= -f2 | tr -d : | tr 'A-F' 'a-f'
```

On Windows (PowerShell):

```powershell
$h='claude.corp.example.com'; $t=New-Object Net.Sockets.TcpClient($h,443); $s=New-Object Net.Security.SslStream($t.GetStream(),$false,{$true}); $s.AuthenticateAsClient($h); ([BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash($s.RemoteCertificate.GetRawCertData())) -replace '-','').ToLower()
```

## Test with pilot users

One pilot user per team, plus one with no team role:

| Test | Expected |
|---|---|
| Claude Code: `claude`, then `/login` | Browser sign-in with Entra, then signed in |
| Claude Desktop: launch | Gateway sign-in, then Cowork works |
| The model picker | Exactly the team's models |
| A prompt | An answer |
| A user not assigned to the app | Entra refuses the sign-in |
| A laptop off the VPN | Gateway unreachable |
| With AgentCore tools: Claude Desktop → **Connectors** → **agentcore** → **Connect** | Entra sign-in, then connected; asking for a web search uses `web-search___WebSearch` |
| With AgentCore tools: Claude Code `/mcp` → **agentcore** → **Authenticate** | Entra sign-in, then the same tools |

Some models appear twice in Claude Desktop (standard and 1M context). That's
expected; see [Show each model once](changes.md#show-each-model-only-once-in-claude-desktop).

## Troubleshooting

| Symptom | Fix |
|---|---|
| `/login` says the gateway is on a public address | Serve the hostname only from corporate DNS, pointing at the load balancer |
| `nslookup` finds nothing | Add the CNAME, or use the Route 53 option |
| Connection times out | Check routes both ways and the firewall, and that the laptop's range is in the corporate ranges you gave the wizard |
| Entra `AADSTS50011` | The redirect URI must be exactly `https://<hostname>/oauth/callback`, platform **Web** |
| Entra `AADSTS50105` | Assign the person to the app |
| Claude Desktop or `/login`: `access_denied`, with no Entra error shown | The real reason is in the gateway's log, `/<project>/<env>/use-cases/claude-3p-on-bedrock` in CloudWatch: search for `session.mint` |
| Gateway log: `AADSTS7000215: Invalid client secret` | Secrets Manager holds something other than the secret's **Value** (often the Secret ID, or a whole copied table row). Store only the Value, then restart the ECS service (`aws ecs update-service --force-new-deployment`): tasks read the secret only when they start |
| Gateway log: `id_token missing email claim` | Add the `email` optional claim to the app (Token configuration → ID). If the user's **Email** property is empty, set it, or add `email_claim: [email, preferred_username]` under `oidc` to fall back to the sign-in name |
| Signed in, but the team's models are missing | The App Role value doesn't match exactly (it's case-sensitive) |
| "The provider rejected a test request" / `403 AccessDenied` | Complete the Bedrock use-case form, or allow Bedrock in every Region your SCP blocks |
| Sign-in suddenly fails for everyone | The Entra client secret expired: [rotate it](changes.md#rotate-the-entra-client-secret) |
| **agentcore** isn't under Connectors | Restart Claude Desktop after the deploy. Desktop takes the server only from the gateway; a server added to the local configuration file is ignored while `bootstrapUrl` is set |
| AgentCore sign-in: `AADSTS9010010` | Add the gateway URL to `identifierUris` (step 7 above), exactly, with `/mcp` |
| Adding the URL: "must contain a tenant verified domain" | Set `requestedAccessTokenVersion` to `2` first, and paste the `https://` URL without an `api://` prefix |
| AgentCore sign-in: `AADSTS50011` | Add both loopback redirect URIs (step 4 above) under **Mobile and desktop applications** |
| `verify.py`: AgentCore Gateway signs in with Cognito | Set the platform's `identity` to Entra direct mode and deploy the `auth` and `gateway` stacks |
