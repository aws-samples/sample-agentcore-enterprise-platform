"""Networking Stack — Optional VPC with private subnets and VPC endpoints."""

import ipaddress
import json

import aws_cdk as cdk
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_ssm as ssm
from constructs import Construct

from infra_utils.policy_loader import load_control

# AZs used when the caller does not pin them; production runs one NAT per AZ.
DEFAULT_MAX_AZS = 2

_RETENTION_BY_DAYS = {
    30: logs.RetentionDays.ONE_MONTH,
    90: logs.RetentionDays.THREE_MONTHS,
    180: logs.RetentionDays.SIX_MONTHS,
    365: logs.RetentionDays.ONE_YEAR,
}


def _retention(days: int) -> logs.RetentionDays:
    if days not in _RETENTION_BY_DAYS:
        raise ValueError("log_retention_days must be one of 30, 90, 180, or 365")
    return _RETENTION_BY_DAYS[days]


_SESSION_TIMEOUT = {
    8: ec2.ClientVpnSessionTimeout.EIGHT_HOURS,
    10: ec2.ClientVpnSessionTimeout.TEN_HOURS,
    12: ec2.ClientVpnSessionTimeout.TWELVE_HOURS,
    24: ec2.ClientVpnSessionTimeout.TWENTY_FOUR_HOURS,
}


def _vpc_resolver(vpc_cidr: str) -> str:
    """The Amazon-provided DNS resolver: the VPC base address plus two."""
    return str(ipaddress.ip_network(vpc_cidr)[2])


class NetworkingStack(cdk.Stack):
    def __init__(
        self,
        scope: Construct,
        id: str,
        *,
        project_name: str,
        environment: str,
        vpc_cidr: str = "10.0.0.0/16",
        enable_vpc_endpoints: bool = False,
        org_id: str = "",
        migration_private_dependencies: list[str] | None = None,
        migration_ca_bundle_secret_name: str = "",
        log_retention_days: int = 30,
        retain_data: bool = False,
        availability_zones: list[str] | None = None,
        client_subnets: bool = False,
        client_vpn=None,
        **kwargs,
    ):
        super().__init__(scope, id, **kwargs)

        prefix = f"{project_name}-{environment}"
        migration_private_dependencies = migration_private_dependencies or []
        # Pinned AZ names (chosen from AgentCore's supported zone ids) replace
        # max_azs: CDK treats the two as mutually exclusive.
        az_kwargs = (
            {"availability_zones": availability_zones}
            if availability_zones
            else {"max_azs": DEFAULT_MAX_AZS}
        )
        # Production (retain_data) gets one NAT per AZ so a single-AZ failure
        # does not cut egress; the workshop keeps one NAT to save cost.
        az_count = len(availability_zones) if availability_zones else DEFAULT_MAX_AZS
        nat_gateways = az_count if retain_data else 1

        self.vpc = ec2.Vpc(
            self,
            "VPC",
            vpc_name=f"{prefix}-vpc",
            ip_addresses=ec2.IpAddresses.cidr(vpc_cidr),
            nat_gateways=nat_gateways,
            **az_kwargs,
            subnet_configuration=[
                ec2.SubnetConfiguration(
                    name="Public", subnet_type=ec2.SubnetType.PUBLIC, cidr_mask=24
                ),
                ec2.SubnetConfiguration(
                    name="Private",
                    subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS,
                    cidr_mask=24,
                ),
                # Machines people work on inside the VPC (a test desktop, a bastion):
                # internet through the NAT gateway, no public IPs, which is what
                # accounts with VPC Block Public Access (ingress mode) allow. Listed
                # last, so the Public and Private subnets keep their address ranges.
                *(
                    [
                        ec2.SubnetConfiguration(
                            name="Clients",
                            subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS,
                            cidr_mask=24,
                        )
                    ]
                    if client_subnets
                    else []
                ),
            ],
        )
        # The Clients subnets share the Private subnets' type, so every selection
        # below names the group: runtimes, endpoints and the published ids stay
        # on the Private subnets.
        private = ec2.SubnetSelection(subnet_group_name="Private")

        # Production: VPC flow logs to CloudWatch with bounded retention.
        if retain_data:
            flow_log_group = logs.LogGroup(
                self,
                "VpcFlowLogs",
                log_group_name=f"/aws/vpc/{prefix}-flow-logs",
                retention=_retention(log_retention_days),
                removal_policy=cdk.RemovalPolicy.RETAIN,
            )
            self.vpc.add_flow_log(
                "FlowLog",
                destination=ec2.FlowLogDestination.to_cloud_watch_logs(flow_log_group),
                traffic_type=ec2.FlowLogTrafficType.ALL,
            )

        # Security group for the AgentCore runtime ENIs. AgentCore creates the
        # interfaces in the private subnets; this group is what decides where the
        # agent can talk to. Egress is limited to 443 because every dependency
        # (Bedrock, AgentCore, Secrets Manager, ECR, CloudWatch Logs) is HTTPS.
        # No inbound rules: the runtime only makes outbound connections, and
        # callers reach it through the AgentCore data plane, not the VPC.
        self.runtime_security_group = ec2.SecurityGroup(
            self,
            "RuntimeSecurityGroup",
            vpc=self.vpc,
            security_group_name=f"{prefix}-runtime-sg",
            # ASCII only: EC2 rejects a GroupDescription containing anything
            # else, so the em dashes used freely in comments cannot appear here.
            description="AgentCore runtime ENIs - HTTPS egress only",
            allow_all_outbound=False,
        )
        self.runtime_security_group.add_egress_rule(
            peer=ec2.Peer.any_ipv4(),
            connection=ec2.Port.tcp(443),
            description="HTTPS to AWS service endpoints and NAT egress",
        )

        if enable_vpc_endpoints:
            self.vpc.add_interface_endpoint(
                "BedrockEndpoint",
                service=ec2.InterfaceVpcEndpointAwsService.BEDROCK_RUNTIME,
                subnets=private,
            )
            # Required for VPC-mode container runtimes: AgentCore pulls and
            # periodically refreshes the image from ECR, whose layers live in S3.
            # Without these the traffic either fails (no NAT) or bills as NAT
            # data processing (with NAT) — the S3 gateway endpoint is free.
            self.vpc.add_interface_endpoint(
                "EcrApiEndpoint",
                service=ec2.InterfaceVpcEndpointAwsService.ECR,
                subnets=private,
            )
            self.vpc.add_interface_endpoint(
                "EcrDockerEndpoint",
                service=ec2.InterfaceVpcEndpointAwsService.ECR_DOCKER,
                subnets=private,
            )
            self.vpc.add_interface_endpoint(
                "LogsEndpoint",
                service=ec2.InterfaceVpcEndpointAwsService.CLOUDWATCH_LOGS,
                subnets=private,
            )
            if migration_ca_bundle_secret_name:
                self.vpc.add_interface_endpoint(
                    "SecretsManagerEndpoint",
                    service=ec2.InterfaceVpcEndpointAwsService.SECRETS_MANAGER,
                    subnets=private,
                )
            self.vpc.add_gateway_endpoint(
                "S3Endpoint",
                service=ec2.GatewayVpcEndpointAwsService.S3,
            )

            # AgentCore Gateway interface endpoint with a fine-grained, org-scoped endpoint
            # policy (item 2). Only principals in the org can invoke AgentCore through it.
            agentcore_endpoint = self.vpc.add_interface_endpoint(
                "AgentCoreGatewayEndpoint",
                service=ec2.InterfaceVpcEndpointService(
                    f"com.amazonaws.{self.region}.bedrock-agentcore.gateway", 443
                ),
                private_dns_enabled=True,
                subnets=private,
            )
            if org_id:
                endpoint_policy = load_control(
                    "vpce.agentcore-in-org", {"org_id": org_id}
                )
                agentcore_endpoint.node.default_child.add_property_override(
                    "PolicyDocument", endpoint_policy
                )

        # Private subnets are the only valid placement for AgentCore ENIs: a
        # public subnet gives them no internet route (AWS docs), so the runtimes
        # would lose Bedrock access.
        self.private_subnet_ids = self.vpc.select_subnets(
            subnet_group_name="Private"
        ).subnet_ids

        ssm.StringParameter(
            self,
            "SSMVpcId",
            parameter_name=f"/{project_name}/{environment}/networking/vpc-id",
            string_value=self.vpc.vpc_id,
        )
        # Published so scripts and the module C verify can check placement
        # without parsing CloudFormation outputs.
        ssm.StringParameter(
            self,
            "SSMPrivateSubnetIds",
            parameter_name=f"/{project_name}/{environment}/networking/private-subnet-ids",
            string_value=",".join(self.private_subnet_ids),
        )
        self.client_subnet_ids = (
            self.vpc.select_subnets(subnet_group_name="Clients").subnet_ids
            if client_subnets
            else []
        )
        if client_subnets:
            ssm.StringParameter(
                self,
                "SSMClientSubnetIds",
                parameter_name=f"/{project_name}/{environment}/networking/client-subnet-ids",
                string_value=",".join(self.client_subnet_ids),
            )
            cdk.CfnOutput(
                self, "ClientSubnetIds", value=",".join(self.client_subnet_ids)
            )
        ssm.StringParameter(
            self,
            "SSMRuntimeSecurityGroupId",
            parameter_name=f"/{project_name}/{environment}/networking/runtime-security-group-id",
            string_value=self.runtime_security_group.security_group_id,
        )

        self.migration_dependency_probe = None
        if migration_private_dependencies:
            probe_log_group = logs.LogGroup(
                self,
                "MigrationDependencyProbeLogs",
                log_group_name=f"/aws/lambda/{prefix}-migration-network-probe",
                retention=_retention(log_retention_days),
                removal_policy=(
                    cdk.RemovalPolicy.RETAIN
                    if retain_data
                    else cdk.RemovalPolicy.DESTROY
                ),
            )
            self.migration_dependency_probe = lambda_.Function(
                self,
                "MigrationDependencyProbe",
                function_name=f"{prefix}-migration-network-probe",
                description="TLS probe for declared migration dependencies",
                runtime=lambda_.Runtime.PYTHON_3_13,
                architecture=lambda_.Architecture.ARM_64,
                handler="handler.handler",
                code=lambda_.Code.from_asset("migration/network-probe"),
                timeout=cdk.Duration.seconds(60),
                memory_size=256,
                vpc=self.vpc,
                vpc_subnets=private,
                security_groups=[self.runtime_security_group],
                log_group=probe_log_group,
                environment={
                    "MIGRATION_DEPENDENCY_HOSTS_JSON": json.dumps(
                        migration_private_dependencies,
                        separators=(",", ":"),
                    ),
                    "MIGRATION_CA_BUNDLE_SECRET_NAME": migration_ca_bundle_secret_name,
                },
            )
            if migration_ca_bundle_secret_name:
                self.migration_dependency_probe.add_to_role_policy(
                    iam.PolicyStatement(
                        sid="ReadMigrationCaBundle",
                        actions=["secretsmanager:GetSecretValue"],
                        resources=[
                            self.format_arn(
                                service="secretsmanager",
                                resource="secret",
                                resource_name=f"{migration_ca_bundle_secret_name}-*",
                                arn_format=cdk.ArnFormat.COLON_RESOURCE_NAME,
                            )
                        ],
                    )
                )
            ssm.StringParameter(
                self,
                "SSMMigrationDependencyProbeName",
                parameter_name=(
                    f"/{project_name}/{environment}/networking/"
                    "migration-dependency-probe-name"
                ),
                string_value=self.migration_dependency_probe.function_name,
            )

        self.client_vpn_endpoint = None
        self.client_vpn_security_group = None
        if client_vpn is not None:
            if not client_subnets:
                raise ValueError("client_vpn needs client_subnets=True")
            self._add_client_vpn(
                client_vpn,
                prefix=prefix,
                ssm_prefix=f"/{project_name}/{environment}/networking",
                vpc_cidr=vpc_cidr,
                private=private,
                log_retention_days=log_retention_days,
                retain_data=retain_data,
            )

        cdk.CfnOutput(self, "VpcId", value=self.vpc.vpc_id)
        cdk.CfnOutput(self, "PrivateSubnetIds", value=",".join(self.private_subnet_ids))
        cdk.CfnOutput(
            self,
            "RuntimeSecurityGroupId",
            value=self.runtime_security_group.security_group_id,
        )

    def _add_client_vpn(
        self,
        vpn,
        *,
        prefix: str,
        ssm_prefix: str,
        vpc_cidr: str,
        private: ec2.SubnetSelection,
        log_retention_days: int,
        retain_data: bool,
    ) -> None:
        """AWS Client VPN for people's laptops (non-production; ClientVpnConfig).

        Associated with the Clients subnets: Client VPN source-NATs traffic to
        its interfaces there, so a VPN user never appears to come from the
        Private subnets, which internal ALBs trust as proxies.

        Reach is per target, by security group, never by subnet range:
        - the VPC resolver (DNS), so private zones resolve on laptops;
        - the interface endpoints. The resolver answers their private DNS names
          for laptops too, so blocking them would only make laptops' calls to
          those AWS APIs time out while connected; IAM still decides access;
        - a use case's target, when it opts in: it allows the published group
          (networking/client-vpn/security-group-id) and adds the matching
          egress rule to it (claude-3p: client_vpn_access).
        Authorization rules stay at the Private subnets plus the resolver.
        """
        resolver = ipaddress.ip_address(_vpc_resolver(vpc_cidr))
        private_cidrs = [
            s.ipv4_cidr_block
            for s in self.vpc.select_subnets(subnet_group_name="Private").subnets
        ]

        sg = ec2.SecurityGroup(
            self,
            "ClientVpnSg",
            vpc=self.vpc,
            security_group_name=f"{prefix}-client-vpn-sg",
            description="Client VPN interfaces - DNS, interface endpoints, opted-in targets",
            allow_all_outbound=False,
        )
        endpoints = [
            c for c in self.vpc.node.children if isinstance(c, ec2.InterfaceVpcEndpoint)
        ]
        for ep in endpoints:
            for ep_sg in ep.connections.security_groups:
                sg.add_egress_rule(
                    ep_sg, ec2.Port.tcp(443), f"HTTPS to the {ep.node.id} endpoint"
                )
        sg.add_egress_rule(
            ec2.Peer.ipv4(f"{resolver}/32"), ec2.Port.udp(53), "DNS to the VPC resolver"
        )
        sg.add_egress_rule(
            ec2.Peer.ipv4(f"{resolver}/32"), ec2.Port.tcp(53), "DNS to the VPC resolver"
        )

        log_group = logs.LogGroup(
            self,
            "ClientVpnLogs",
            log_group_name=f"/aws/vpn/{prefix}-client-vpn",
            retention=_retention(log_retention_days),
            removal_policy=cdk.RemovalPolicy.RETAIN
            if retain_data
            else cdk.RemovalPolicy.DESTROY,
        )
        endpoint = ec2.ClientVpnEndpoint(
            self,
            "ClientVpn",
            vpc=self.vpc,
            cidr=vpn.client_cidr,
            server_certificate_arn=vpn.server_certificate_arn,
            client_certificate_arn=vpn.client_root_arn,
            vpc_subnets=ec2.SubnetSelection(subnet_group_name="Clients"),
            security_groups=[sg],
            # The VPC resolver answers the platform's private zones and the
            # private DNS names of its interface endpoints.
            dns_servers=[str(resolver)],
            split_tunnel=vpn.split_tunnel,
            session_timeout=_SESSION_TIMEOUT[vpn.session_timeout_hours],
            disconnect_on_session_timeout=True,
            transport_protocol=ec2.TransportProtocol[vpn.transport.upper()],
            port=ec2.VpnPort.HTTPS if vpn.port == 443 else ec2.VpnPort.OPENVPN,
            # Default true grants every user the whole VPC; rules are added below.
            authorize_all_users_to_vpc_cidr=False,
            logging=True,
            log_group=log_group,
            description=f"{prefix} Client VPN (non-production)",
            client_login_banner=(
                f"{prefix}: non-production access. Connections are logged."
            ),
        )
        for i, cidr in enumerate(private_cidrs):
            endpoint.add_authorization_rule(
                f"AuthorizePrivate{i}", cidr=cidr, description=f"Private subnet {i}"
            )
        endpoint.add_authorization_rule(
            "AuthorizeResolver", cidr=f"{resolver}/32", description="VPC DNS resolver"
        )
        self.client_vpn_endpoint = endpoint
        self.client_vpn_security_group = sg

        for name, key, value in (
            ("SSMClientVpnEndpointId", "endpoint-id", endpoint.endpoint_id),
            ("SSMClientVpnSecurityGroupId", "security-group-id", sg.security_group_id),
            ("SSMClientVpnClientCidr", "client-cidr", vpn.client_cidr),
        ):
            ssm.StringParameter(
                self,
                name,
                parameter_name=f"{ssm_prefix}/client-vpn/{key}",
                string_value=value,
            )
        cdk.CfnOutput(self, "ClientVpnEndpointId", value=endpoint.endpoint_id)
        cdk.CfnOutput(
            self,
            "ClientVpnSecurityGroupId",
            value=sg.security_group_id,
            description="Allow this group on a target to admit Client VPN users",
        )
