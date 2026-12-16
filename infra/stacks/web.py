"""AppStack: Django on a single EC2 instance, reached only through CloudFront.

The web server is one `t4g.micro` in a public subnet running the backend image
with Docker. NetworkStack owns its Elastic IP and security group (see
network.py for why), CloudFront in DataStack uses the address as its origin.

The ECS cluster and task definition stay: they run the daily sheet import and
one-off management commands (`migrate`, `createsuperuser`) as short Fargate
tasks, which costs cents and keeps scripts/ and the README recipes working.
No ECS service runs unless the staged-cutover flag `legacyAlb` is set.

See jobs.py for why the lambda:InvokeFunction grant on publish_geojson is
attached here.
"""
import os

from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_ecs as ecs
from aws_cdk import aws_elasticloadbalancingv2 as elbv2
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_logs as logs
from aws_cdk import aws_secretsmanager as secretsmanager
from constructs import Construct

from .data import DATA_KEY, DataStack
from .jobs import JobsStack
from .network import APP_PORT, NetworkStack

INFRA_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND_DIR = os.path.normpath(os.path.join(INFRA_DIR, "..", "backend"))

CONTAINER_NAME = "web"

# Name of the Docker container on the web instance (`docker exec` target).
WEB_CONTAINER = "retina-web"
# Non-secret settings for that container; root-only on the instance.
WEB_ENV_FILE = "/etc/retina/web.env"
# How long the instance may take to pass /healthz/ before CloudFormation
# rolls the deployment back: package install, image pull and migrations.
WEB_BOOT_TIMEOUT = Duration.minutes(15)


class AppStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        network: NetworkStack,
        data: DataStack,
        jobs: JobsStack,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        vpc = network.vpc

        # ------------------------------------------------------------------
        # Cluster + image
        # ------------------------------------------------------------------
        self.cluster = ecs.Cluster(
            self, "Cluster", vpc=vpc, container_insights_v2=ecs.ContainerInsights.DISABLED
        )

        # Built from ../backend/Dockerfile at deploy time (needs docker with
        # buildx/arm64 support locally; on an Apple Silicon Mac this is native).
        image_asset = ecr_assets.DockerImageAsset(
            self,
            "WebImage",
            directory=BACKEND_DIR,
            platform=ecr_assets.Platform.LINUX_ARM64,
            exclude=[
                "media", "staticfiles", "*.sqlite3*", "__pycache__", ".venv", "venv"
            ],
        )

        # ------------------------------------------------------------------
        # Secrets
        # ------------------------------------------------------------------
        self.django_secret = secretsmanager.Secret(
            self,
            "DjangoSecretKey",
            description="retina: Django SECRET_KEY",
            generate_secret_string=secretsmanager.SecretStringGenerator(
                password_length=64,
                exclude_characters="\"'\\/@`$",
            ),
            removal_policy=RemovalPolicy.DESTROY,
        )
        db_secret = data.db_secret

        # ------------------------------------------------------------------
        # Task definition for one-off management commands (migrate,
        # createsuperuser, import_sheet) via `aws ecs run-task --overrides`
        # -- see the README and outputs. The web server itself runs on the
        # instance below.
        # ------------------------------------------------------------------
        self.log_group = logs.LogGroup(
            self,
            "WebLogs",
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        )

        self.task_definition = ecs.FargateTaskDefinition(
            self,
            "WebTask",
            cpu=256,
            memory_limit_mib=512,
            runtime_platform=ecs.RuntimePlatform(
                cpu_architecture=ecs.CpuArchitecture.ARM64,
                operating_system_family=ecs.OperatingSystemFamily.LINUX,
            ),
        )
        task_role = self.task_definition.task_role

        public_domain = data.public_domain
        cf_domain = data.distribution.distribution_domain_name
        allowed_hosts = [cf_domain]
        csrf_origins = [f"https://{cf_domain}"]
        if data.domain_name:
            allowed_hosts[0:0] = data.domain_names
            csrf_origins[0:0] = [f"https://{d}" for d in data.domain_names]

        environment = {
            "DJANGO_SETTINGS_MODULE": "retina.settings.production",
            "DATABASE_SECRET_ARN": db_secret.secret_arn,
            "AWS_STORAGE_BUCKET_NAME": data.media_bucket.bucket_name,
            # Uploads must be stored under the "media/" key prefix
            # (django-storages AWS_LOCATION = "media") -- see data.py.
            "MEDIA_URL": f"https://{public_domain}/media/",
            "DATA_BUCKET": data.site_bucket.bucket_name,
            "DATA_KEY": DATA_KEY,
            "CLOUDFRONT_DISTRIBUTION_ID": data.distribution.distribution_id,
            "ALLOWED_HOSTS": ",".join(allowed_hosts),
            "CSRF_TRUSTED_ORIGINS": ",".join(csrf_origins),
            "PUBLISH_FUNCTION_NAME": jobs.publish_fn.function_name,
            "PORT": str(APP_PORT),
        }
        task_environment = dict(environment)
        if network.legacy_alb:
            assert network.alb is not None
            task_environment["ALLOWED_HOSTS"] = ",".join(
                [*allowed_hosts, network.alb.load_balancer_dns_name]
            )
        secrets = {
            "DJANGO_SECRET_KEY": ecs.Secret.from_secrets_manager(self.django_secret),
            "DB_USER": ecs.Secret.from_secrets_manager(db_secret, "username"),
            "DB_PASSWORD": ecs.Secret.from_secrets_manager(db_secret, "password"),
            "DB_HOST": ecs.Secret.from_secrets_manager(db_secret, "host"),
            "DB_PORT": ecs.Secret.from_secrets_manager(db_secret, "port"),
            "DB_NAME": ecs.Secret.from_secrets_manager(db_secret, "dbname"),
        }

        self.container = self.task_definition.add_container(
            CONTAINER_NAME,
            image=ecs.ContainerImage.from_docker_image_asset(image_asset),
            environment=task_environment,
            secrets=secrets,
            port_mappings=[ecs.PortMapping(container_port=APP_PORT)],
            logging=ecs.LogDrivers.aws_logs(
                stream_prefix="web", log_group=self.log_group
            ),
        )

        # ------------------------------------------------------------------
        # Web instance. Django gets the same permissions there as in the
        # one-off tasks.
        # ------------------------------------------------------------------
        instance_role = self._add_instance_role(image_asset)
        for app_role in (task_role, instance_role):
            self._grant_app_permissions(app_role, data, jobs)
        self.instance = self._add_web_instance(
            network,
            instance_role,
            image_uri=image_asset.image_uri,
            environment={
                **environment,
                # ECS injects the region into every task; plain Docker does
                # not, and boto3 refuses to build a client without one.
                "AWS_REGION": self.region,
                "AWS_DEFAULT_REGION": self.region,
                # CloudFront is the only proxy in front of gunicorn, so the
                # client is the last X-Forwarded-For entry (the ALB path had
                # two hops).
                "NUM_PROXIES": "1",
            },
        )

        # ------------------------------------------------------------------
        # Legacy Fargate service behind the ALB, kept only while `legacyAlb`
        # is set (staged cutover; see network.py and infra/README.md).
        # ------------------------------------------------------------------
        self.service: ecs.FargateService | None = None
        if network.legacy_alb:
            self.service = self._add_legacy_service(network)

        # ------------------------------------------------------------------
        # Scheduled sheet import: the Project NOLA Google Sheet is re-imported
        # daily as a one-off task on the task definition above (05:30 UTC,
        # before the RTCC sync at 06:30 and well before anyone in New Orleans
        # is awake). -c sheetCsvUrl=... sets the CSV export URL.
        # ------------------------------------------------------------------
        sheet_csv_url = self.node.try_get_context("sheetCsvUrl")
        if sheet_csv_url:
            events.Rule(
                self,
                "ImportSheetDaily",
                description="Re-import the Project NOLA spreadsheet and republish",
                schedule=events.Schedule.cron(minute="30", hour="5"),
                targets=[
                    targets.EcsTask(
                        cluster=self.cluster,
                        task_definition=self.task_definition,
                        task_count=1,
                        subnet_selection=ec2.SubnetSelection(
                            subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS
                        ),
                        security_groups=[network.app_sg],
                        container_overrides=[
                            targets.ContainerOverride(
                                container_name=CONTAINER_NAME,
                                command=[
                                    "python", "manage.py", "import_sheet",
                                    "--url", sheet_csv_url, "--publish",
                                ],
                                environment=[
                                    targets.TaskEnvironmentVariable(
                                        name="SKIP_MIGRATE", value="1"
                                    )
                                ],
                            )
                        ],
                    )
                ],
            )

        # ------------------------------------------------------------------
        # Outputs for `aws ecs run-task` (migrate / createsuperuser) and for
        # Session Manager access to the web instance.
        # ------------------------------------------------------------------
        CfnOutput(self, "ClusterName", value=self.cluster.cluster_name)
        if self.service is not None:
            CfnOutput(self, "ServiceName", value=self.service.service_name)
        CfnOutput(
            self, "TaskDefinitionArn", value=self.task_definition.task_definition_arn
        )
        CfnOutput(self, "ContainerName", value=CONTAINER_NAME)
        CfnOutput(
            self,
            "TaskSubnetIds",
            value=",".join(s.subnet_id for s in vpc.private_subnets),
        )
        CfnOutput(self, "TaskSecurityGroupId", value=network.app_sg.security_group_id)
        CfnOutput(self, "DjangoSecretKeyArn", value=self.django_secret.secret_arn)
        CfnOutput(self, "LogGroupName", value=self.log_group.log_group_name)
        CfnOutput(self, "WebInstanceId", value=self.instance.instance_id)
        CfnOutput(self, "WebContainerName", value=WEB_CONTAINER)

    # ----------------------------------------------------------------------
    def _add_instance_role(self, image_asset: ecr_assets.DockerImageAsset) -> iam.Role:
        """Create the web instance's role.

        One role covers what ECS splits into an execution role (pull the
        image, read the Django secret key, write logs) and a task role (what
        Django itself may call, granted by the caller), plus Session Manager
        for shell access and the boot signal to CloudFormation. There is no
        SSH key and no inbound port for it.

        Args:
            image_asset: The backend image the instance pulls.

        Returns:
            The role, without the application permissions.
        """
        role = iam.Role(
            self,
            "WebInstanceRole",
            assumed_by=iam.ServicePrincipal("ec2.amazonaws.com"),
            description="retina web instance",
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "AmazonSSMManagedInstanceCore"
                )
            ],
        )
        image_asset.repository.grant_pull(role)
        self.django_secret.grant_read(role)
        self.log_group.grant_write(role)
        # Lets cfn-signal report the boot result with the instance's own
        # credentials; CDK grants the same for CloudFormationInit.
        role.add_to_principal_policy(
            iam.PolicyStatement(
                actions=["cloudformation:SignalResource"],
                resources=[self.stack_id],
            )
        )
        return role

    def _grant_app_permissions(
        self, role: iam.IRole, data: DataStack, jobs: JobsStack
    ) -> None:
        """Grant what Django needs at runtime.

        Args:
            role: The ECS task role or the web instance role.
            data: Source of the buckets, the DB secret and the distribution.
            jobs: Source of the publish_geojson function.
        """
        data.media_bucket.grant_read_write(role)
        data.site_bucket.grant_put(role, "data/*")
        data.site_bucket.grant_read(role, "data/*")
        data.db_secret.grant_read(role)
        role.add_to_principal_policy(
            iam.PolicyStatement(
                actions=["cloudfront:CreateInvalidation"],
                resources=[
                    self.format_arn(
                        service="cloudfront",
                        region="",
                        resource="distribution",
                        resource_name=data.distribution.distribution_id,
                    )
                ],
            )
        )
        # Admin "approve" triggers a republish. Granted here (not in
        # JobsStack) to keep the dependency graph acyclic -- see jobs.py.
        role.add_to_principal_policy(
            iam.PolicyStatement(
                actions=["lambda:InvokeFunction"],
                resources=[
                    jobs.publish_fn.function_arn,
                    f"{jobs.publish_fn.function_arn}:*",
                ],
            )
        )

    def _add_web_instance(
        self,
        network: NetworkStack,
        role: iam.IRole,
        *,
        image_uri: str,
        environment: dict[str, str],
    ) -> ec2.Instance:
        """Launch the web instance and attach the Elastic IP to it.

        Args:
            network: Source of the VPC, the app security group and the address.
            role: The instance role.
            image_uri: Full ECR URI of the backend image, including the tag.
            environment: Non-secret settings for the container.

        Returns:
            The instance.
        """
        user_data = self._web_user_data(image_uri=image_uri, environment=environment)
        instance = ec2.Instance(
            self,
            "WebInstance",
            vpc=network.vpc,
            vpc_subnets=ec2.SubnetSelection(subnets=[network.vpc.public_subnets[0]]),
            instance_type=ec2.InstanceType("t4g.micro"),
            # Same AMI parameter as the NAT instance (network.py). Resolved
            # from SSM at deploy time: a newer AL2023 AMI replaces the
            # instance on the next deploy, which is how the OS is patched.
            machine_image=ec2.MachineImage.from_ssm_parameter(
                "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64",
                os=ec2.OperatingSystemType.LINUX,
            ),
            security_group=network.app_sg,
            role=role,
            user_data=user_data,
            # The script runs once per instance, so a new image or setting
            # must produce a new instance. CloudFormation starts it and waits
            # for the health signal before moving the Elastic IP and
            # terminating the old one; a failed boot rolls back instead.
            user_data_causes_replacement=True,
            resource_signal_timeout=WEB_BOOT_TIMEOUT,
            require_imdsv2=True,
            # Needed for outbound access (ECR, Secrets Manager) during boot,
            # before the Elastic IP is attached.
            associate_public_ip_address=True,
            # Standard credits so a burst can't incur surplus-credit charges.
            credit_specification=ec2.CpuCredits.STANDARD,
            block_devices=[
                ec2.BlockDevice(
                    device_name="/dev/xvda",
                    volume=ec2.BlockDeviceVolume.ebs(
                        10,
                        volume_type=ec2.EbsDeviceVolumeType.GP3,
                        encrypted=True,
                        delete_on_termination=True,
                    ),
                )
            ],
        )
        user_data.add_signal_on_exit_command(instance)
        ec2.CfnEIPAssociation(
            self,
            "WebEipAssociation",
            allocation_id=network.web_eip.attr_allocation_id,
            instance_id=instance.instance_id,
        )
        return instance

    def _web_user_data(
        self, *, image_uri: str, environment: dict[str, str]
    ) -> ec2.UserData:
        """Build the first-boot script that runs Django on the web instance.

        The script installs Docker, pulls the backend image from ECR, starts
        it on the host network with a restart policy, and exits non-zero
        unless `/healthz/` answers. Its exit status is what the instance
        reports to CloudFormation.

        User data is readable by any process on the instance, so it carries
        only names and ARNs. The Django secret key is fetched from Secrets
        Manager at boot and handed to Docker through the environment; the
        database credentials are read by Django itself (DATABASE_SECRET_ARN).

        Args:
            image_uri: Full ECR URI of the backend image, including the tag.
            environment: Non-secret settings for the container.

        Returns:
            Linux user data without the CloudFormation signal, which the
            caller adds once the instance construct exists.
        """
        registry = f"{self.account}.dkr.ecr.{self.region}.{self.url_suffix}"
        env_lines = [f"{key}={value}" for key, value in sorted(environment.items())]
        user_data = ec2.UserData.for_linux()
        user_data.add_commands(
            "set -euo pipefail",
            # cloud-init may run this without HOME; docker login stores the
            # registry token under it.
            "export HOME=/root",
            "dnf install -y docker aws-cfn-bootstrap",
            "systemctl enable --now docker",
            f"install -d -m 0700 {os.path.dirname(WEB_ENV_FILE)}",
            f"cat > {WEB_ENV_FILE} <<'RETINA_ENV'",
            *env_lines,
            "RETINA_ENV",
            f"chmod 0600 {WEB_ENV_FILE}",
            f"aws ecr get-login-password --region {self.region}"
            f" | docker login --username AWS --password-stdin {registry}",
            f"docker pull {image_uri}",
            "DJANGO_SECRET_KEY=\"$(aws secretsmanager get-secret-value"
            f" --region {self.region}"
            f" --secret-id {self.django_secret.secret_arn}"
            " --query SecretString --output text)\"",
            "export DJANGO_SECRET_KEY",
            # Host networking: gunicorn binds the instance's port directly and
            # the container reaches IMDSv2 without a raised hop limit.
            f"docker run --detach --name {WEB_CONTAINER}"
            " --restart unless-stopped --network host"
            f" --env-file {WEB_ENV_FILE} --env DJANGO_SECRET_KEY"
            " --log-driver awslogs"
            f" --log-opt awslogs-region={self.region}"
            f" --log-opt awslogs-group={self.log_group.log_group_name}"
            " --log-opt 'tag=web/instance/{{.ID}}'"
            f" {image_uri}",
            "unset DJANGO_SECRET_KEY",
            # The container migrates the database before gunicorn starts.
            "for attempt in $(seq 1 100); do",
            "  if curl --silent --fail --max-time 5 --output /dev/null"
            f" http://127.0.0.1:{APP_PORT}/healthz/; then",
            f"    echo \"{WEB_CONTAINER} healthy after $attempt checks\"",
            "    exit 0",
            "  fi",
            "  sleep 5",
            "done",
            f"echo \"{WEB_CONTAINER} did not become healthy\" >&2",
            f"docker ps --all --filter name={WEB_CONTAINER} >&2 || true",
            "exit 1",
        )
        return user_data

    def _add_legacy_service(self, network: NetworkStack) -> ecs.FargateService:
        """Create the pre-migration Fargate service and its ALB wiring.

        Construct ids and properties match the original stack so that an
        existing deployment sees no change to these resources.

        Args:
            network: The network stack, which must have the legacy ALB.

        Returns:
            The Fargate service.
        """
        assert network.http_listener is not None
        service = ecs.FargateService(
            self,
            "Web",
            cluster=self.cluster,
            task_definition=self.task_definition,
            desired_count=1,
            assign_public_ip=False,
            vpc_subnets=ec2.SubnetSelection(
                subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS
            ),
            security_groups=[network.app_sg],
            # 1 task: allow it to go to 0 during deploys rather than paying
            # for a second task's worth of headroom. Brief blip per deploy.
            min_healthy_percent=0,
            max_healthy_percent=200,
            circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True),
            health_check_grace_period=Duration.seconds(90),
            enable_execute_command=True,  # `aws ecs execute-command` shell access
        )

        # Target group + listener rule, created in THIS stack so the reference
        # direction is AppStack -> NetworkStack only.
        target_group = elbv2.ApplicationTargetGroup(
            self,
            "WebTg",
            vpc=network.vpc,
            port=APP_PORT,
            protocol=elbv2.ApplicationProtocol.HTTP,
            target_type=elbv2.TargetType.IP,
            targets=[service],
            deregistration_delay=Duration.seconds(10),
            health_check=elbv2.HealthCheck(
                path="/healthz/",
                healthy_http_codes="200",
                interval=Duration.seconds(30),
                timeout=Duration.seconds(5),
                healthy_threshold_count=2,
                unhealthy_threshold_count=3,
            ),
        )
        elbv2.ApplicationListenerRule(
            self,
            "WebRule",
            listener=network.http_listener,
            priority=10,
            conditions=[elbv2.ListenerCondition.path_patterns(["/*"])],
            action=elbv2.ListenerAction.forward([target_group]),
        )
        return service
