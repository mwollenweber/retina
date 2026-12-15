"""NetworkStack: VPC, NAT instance, shared security groups, and the web origin address.

Why the web Elastic IP lives here and not in AppStack
-----------------------------------------------------
CloudFront (DataStack) needs a DNS name for the Django origin, while the web
instance (AppStack) needs the CloudFront domain, the buckets and the DB secret
from DataStack. Creating the address in AppStack would make DataStack and
AppStack depend on each other (a CloudFormation cycle). So the Elastic IP and
the security groups that other stacks reference are created here in the base
stack. AppStack launches the instance and associates the address with it.

Likewise the app SG and the Lambda SG are created here so that DataStack can
open 5432 to them without depending on AppStack/JobsStack.

Legacy ALB (`-c legacyAlb=true`)
--------------------------------
Until this change Django ran on Fargate behind an ALB created in this stack.
CloudFormation refuses to delete an export that another stack still imports,
so the ALB cannot disappear in the same deploy that moves its consumers off
it. The `legacyAlb` context flag keeps the ALB, its listener and its security
group exactly as they were, for the staged cutover described in
infra/README.md. Remove the flag and the code behind it once that is done.
"""
from aws_cdk import CfnOutput, Duration, Fn, Stack, Token
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_elasticloadbalancingv2 as elbv2
from constructs import Construct

# Port the Django container listens on (gunicorn). Shared with web.py.
APP_PORT = 8000

# CloudFront "origin-facing" managed prefix list
# (com.amazonaws.global.cloudfront.origin-facing). The id differs per region;
# in us-east-1 it is pl-3b927c52. Find yours with:
#   aws ec2 describe-managed-prefix-lists \
#     --filters Name=prefix-list-name,Values=com.amazonaws.global.cloudfront.origin-facing
# and override with `cdk ... -c cloudfrontPrefixListId=pl-xxxxxxxx` (or edit
# cdk.json). We use a context value instead of `PrefixList.from_lookup` so that
# `cdk synth` works without AWS credentials.
DEFAULT_CLOUDFRONT_PREFIX_LIST_ID = "pl-3b927c52"


def is_legacy_alb(scope: Construct) -> bool:
    """Return whether the staged-cutover flag `legacyAlb` is set.

    Args:
        scope: Any construct in the app; the flag is read from its context.

    Returns:
        True when `-c legacyAlb=true` (or a JSON true) was supplied.
    """
    return str(scope.node.try_get_context("legacyAlb") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def ec2_public_dns_name(public_ip: str, region: str) -> str:
    """Build the public DNS name EC2 assigns to a public IPv4 address.

    CloudFront custom origins must be DNS names, not IP addresses. EC2
    publishes `ec2-a-b-c-d.<suffix>` for every public address, where the
    suffix is `compute-1.amazonaws.com` in us-east-1 and
    `<region>.compute.amazonaws.com` elsewhere.

    Args:
        public_ip: The address, usually an unresolved Elastic IP attribute.
        region: A concrete region name such as "us-east-1".

    Returns:
        The DNS name, as a token-bearing string when `public_ip` is a token.

    Raises:
        ValueError: If `region` is an unresolved token.
    """
    if Token.is_unresolved(region):
        raise ValueError("the web origin DNS name needs a concrete region")
    suffix = (
        "compute-1.amazonaws.com"
        if region == "us-east-1"
        else f"{region}.compute.amazonaws.com"
    )
    dashed = Fn.join("-", Fn.split(".", public_ip, 4))
    return Fn.join("", ["ec2-", dashed, ".", suffix])


class NetworkStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # ------------------------------------------------------------------
        # VPC: 2 AZs, public / private-with-egress / isolated (DB) subnets.
        # A single t4g.micro NAT *instance* (fck-nat style) instead of a NAT
        # Gateway: ~$3/mo vs ~$33/mo. Trade-off: single point of failure for
        # outbound traffic from private subnets and ~100 Mbps-ish throughput,
        # which is plenty for Django + a few cron Lambdas.
        # ------------------------------------------------------------------
        nat_provider = ec2.NatProvider.instance_v2(
            instance_type=ec2.InstanceType("t4g.micro"),
            # AL2023 with the *current default* kernel (CDK's helper pins 6.1).
            # Also: a changed ImageId replaces the instance, which is the only
            # way its first-boot NAT setup (iptables) re-runs after a resize.
            machine_image=ec2.MachineImage.from_ssm_parameter(
                "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64",
                os=ec2.OperatingSystemType.LINUX,
            ),
            # Standard credits so a burst can't incur surplus-credit charges.
            credit_specification=ec2.CpuCredits.STANDARD,
            default_allowed_traffic=ec2.NatTrafficDirection.OUTBOUND_ONLY,
        )

        # Explicit AZ names instead of `max_azs=2` so the AZ choice is
        # deterministic (t4g/db.t4g are not offered in every us-east-1 AZ).
        # Override with -c availabilityZones=us-east-1a,us-east-1b
        #
        # Credential-free synth: the Vpc construct validates explicit AZs
        # against `stack.availability_zones`, which is an AWS lookup only when
        # the stack has a *concrete account*. Leave CDK_DEFAULT_ACCOUNT unset
        # (region-only env) and `cdk synth` needs no credentials; `cdk deploy`
        # fills in the account from your credentials and the lookup just works.
        azs = self.node.try_get_context("availabilityZones")
        if isinstance(azs, str):
            azs = [a.strip() for a in azs.split(",") if a.strip()]
        if not azs and not Token.is_unresolved(self.region):
            azs = [f"{self.region}a", f"{self.region}b"]

        self.vpc = ec2.Vpc(
            self,
            "Vpc",
            ip_addresses=ec2.IpAddresses.cidr("10.42.0.0/16"),
            availability_zones=azs,
            max_azs=None if azs else 2,
            nat_gateways=1,
            nat_gateway_provider=nat_provider,
            subnet_configuration=[
                ec2.SubnetConfiguration(
                    name="public", subnet_type=ec2.SubnetType.PUBLIC, cidr_mask=24
                ),
                ec2.SubnetConfiguration(
                    name="private",
                    subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS,
                    cidr_mask=24,
                ),
                ec2.SubnetConfiguration(
                    name="db", subnet_type=ec2.SubnetType.PRIVATE_ISOLATED, cidr_mask=28
                ),
            ],
        )
        # The NAT instance SG must accept traffic from the private subnets.
        for subnet in self.vpc.private_subnets:
            nat_provider.security_group.add_ingress_rule(
                ec2.Peer.ipv4(subnet.ipv4_cidr_block),
                ec2.Port.all_traffic(),
                f"private subnet {subnet.node.id} to NAT",
            )

        # ------------------------------------------------------------------
        # Security groups shared across stacks.
        # ------------------------------------------------------------------
        cf_prefix_list_id = (
            self.node.try_get_context("cloudfrontPrefixListId")
            or DEFAULT_CLOUDFRONT_PREFIX_LIST_ID
        )

        # Used by the web instance and by the one-off ECS tasks (migrate,
        # import_sheet). The description is immutable in EC2: changing it
        # would replace the group and the RDS ingress rule that points at it,
        # so it keeps its Fargate-era wording.
        self.app_sg = ec2.SecurityGroup(
            self,
            "AppSg",
            vpc=self.vpc,
            description="retina Django Fargate tasks",
            allow_all_outbound=True,
        )
        # Only CloudFront can reach gunicorn. This is what keeps the plain
        # HTTP origin acceptable: the public internet cannot hit the port
        # directly. The managed prefix list counts as 55 rules against the
        # default quota of 60 per security group.
        # PRODUCTION TODO: terminate TLS on the instance (or move to a
        # CloudFront VPC origin) so the CloudFront-to-origin hop is encrypted
        # as well (see data.py, `django_origin`).
        self.app_sg.add_ingress_rule(
            ec2.Peer.prefix_list(cf_prefix_list_id),
            ec2.Port.tcp(APP_PORT),
            "CloudFront origin-facing to Django",
        )

        self.lambda_sg = ec2.SecurityGroup(
            self,
            "LambdaSg",
            vpc=self.vpc,
            description="retina scheduled Lambdas",
            allow_all_outbound=True,
        )

        # ------------------------------------------------------------------
        # Stable public address for the web instance. CloudFront reaches the
        # instance through this address's EC2 public DNS name, so replacing
        # the instance (new image, new AMI) never changes the origin.
        # ------------------------------------------------------------------
        self.web_eip = ec2.CfnEIP(self, "WebEip", domain="vpc")
        self.web_origin_domain = ec2_public_dns_name(
            self.web_eip.attr_public_ip, self.region
        )
        # Exported even while `legacyAlb` keeps CloudFront on the ALB, so the
        # cutover can deploy DataStack on its own afterwards (it imports this).
        self.export_value(self.web_eip.attr_public_ip)

        # ------------------------------------------------------------------
        # Legacy internet-facing ALB, kept only while `legacyAlb` is set.
        # ------------------------------------------------------------------
        self.alb: elbv2.ApplicationLoadBalancer | None = None
        self.http_listener: elbv2.ApplicationListener | None = None
        if is_legacy_alb(self):
            self._add_legacy_alb(cf_prefix_list_id)

        CfnOutput(self, "VpcId", value=self.vpc.vpc_id)
        CfnOutput(self, "WebOriginDomain", value=self.web_origin_domain)
        CfnOutput(self, "WebPublicIp", value=self.web_eip.attr_public_ip)
        if self.alb is not None:
            CfnOutput(self, "AlbDnsName", value=self.alb.load_balancer_dns_name)
        CfnOutput(
            self,
            "PrivateSubnetIds",
            value=",".join(s.subnet_id for s in self.vpc.private_subnets),
        )

    @property
    def legacy_alb(self) -> bool:
        """Whether this stack still carries the pre-migration ALB."""
        return self.alb is not None

    def _add_legacy_alb(self, cf_prefix_list_id: str) -> None:
        """Create the pre-migration ALB, listener and security group.

        Construct ids and properties match the original stack so that an
        existing deployment sees no change to these resources.

        Args:
            cf_prefix_list_id: CloudFront origin-facing managed prefix list.
        """
        alb_sg = ec2.SecurityGroup(
            self,
            "AlbSg",
            vpc=self.vpc,
            description="retina ALB (ingress only from CloudFront origin-facing IPs)",
            allow_all_outbound=True,
        )
        alb_sg.add_ingress_rule(
            ec2.Peer.prefix_list(cf_prefix_list_id),
            ec2.Port.tcp(80),
            "CloudFront origin-facing to ALB HTTP",
        )
        self.app_sg.add_ingress_rule(alb_sg, ec2.Port.tcp(APP_PORT), "ALB to Django")

        # Single HTTP listener; its default action is a 503 until AppStack
        # attaches the Django target group via a rule.
        self.alb = elbv2.ApplicationLoadBalancer(
            self,
            "Alb",
            vpc=self.vpc,
            internet_facing=True,
            security_group=alb_sg,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC),
            idle_timeout=Duration.seconds(60),
            drop_invalid_header_fields=True,
        )
        self.http_listener = self.alb.add_listener(
            "Http",
            port=80,
            protocol=elbv2.ApplicationProtocol.HTTP,
            open=False,  # SG rule above is the only ingress
            default_action=elbv2.ListenerAction.fixed_response(
                503, content_type="text/plain", message_body="retina: no target"
            ),
        )
