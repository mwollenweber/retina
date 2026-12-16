"""Template tests for the Retina CDK app.

They cover the web-instance topology and the staged cutover from the ALB:
which resources exist in each mode, that Django is reachable only from
CloudFront, and that every deploy step leaves CloudFormation exports that
the stacks deployed at that moment still import.

Run from infra/ with `python -m pytest -q`. No AWS credentials are needed.
"""
import json
from pathlib import Path
from typing import Any

import pytest
from aws_cdk import App, Stack

from app import build_app
from stacks.network import APP_PORT, ec2_public_dns_name

STACKS = ("RetinaNetwork", "RetinaData", "RetinaJobs", "RetinaApp")

# The CLI feeds cdk.json's feature flags into every synth; without them the
# templates here would differ from the ones `cdk deploy` produces.
CDK_JSON_CONTEXT = json.loads((Path(__file__).parents[1] / "cdk.json").read_text())["context"]

CONTEXT = {
    **CDK_JSON_CONTEXT,
    "domainNames": "map.example.org,map.example.com",
    "certificateArn": (
        "arn:aws:acm:us-east-1:123456789012:certificate/"
        "00000000-0000-0000-0000-000000000000"
    ),
    "sheetCsvUrl": "https://example.invalid/sheet.csv",
}

# Cross-stack exports of the deployment that predates the web instance
# (ALB + Fargate service). The first cutover step must keep all of them:
# CloudFormation rejects an update that removes an export still in use.
PRE_MIGRATION_EXPORTS = {
    "RetinaNetwork:ExportsOutputFnGetAttAlb16C2F182DNSNameB67BDABC",
    "RetinaNetwork:ExportsOutputFnGetAttAppSg898BCA4EGroupId325D937C",
    "RetinaNetwork:ExportsOutputFnGetAttLambdaSg30A6108CGroupId30BB2F0D",
    "RetinaNetwork:ExportsOutputRefAlbHttp7966E42EA6057246",
    "RetinaNetwork:ExportsOutputRefVpc8378EB38272D6E3A",
    "RetinaNetwork:ExportsOutputRefVpcdbSubnet1Subnet1B82B149149FF20C",
    "RetinaNetwork:ExportsOutputRefVpcdbSubnet2Subnet01192A3B663EE20F",
    "RetinaNetwork:ExportsOutputRefVpcprivateSubnet1SubnetCEAD37168693D373",
    "RetinaNetwork:ExportsOutputRefVpcprivateSubnet2Subnet2DE7549CDF5ACE3D",
    "RetinaData:ExportsOutputFnGetAttCdn9963B1ADDomainNameFFCF3634",
    "RetinaData:ExportsOutputFnGetAttMediaA721A567ArnB9989168",
    "RetinaData:ExportsOutputFnGetAttSiteE53D7754ArnEE3E64EC",
    "RetinaData:ExportsOutputRefCdn9963B1AD647ADBA7",
    "RetinaData:ExportsOutputRefDbSecretAttachment7AED447C36A58A6F",
    "RetinaData:ExportsOutputRefMediaA721A567DB895657",
    "RetinaData:ExportsOutputRefSiteE53D7754CFC914EC",
    "RetinaJobs:ExportsOutputFnGetAttPublishGeojson58CBEF2BArn1D2B81FB",
    "RetinaJobs:ExportsOutputRefPublishGeojson58CBEF2B042E374F",
}

Template = dict[str, Any]


def _synth(extra_context: dict[str, str] | None = None) -> dict[str, Template]:
    assembly = build_app({**CONTEXT, **(extra_context or {})}).synth()
    return {name: assembly.get_stack_by_name(name).template for name in STACKS}


@pytest.fixture(scope="module", name="current")
def current_templates() -> dict[str, Template]:
    """Templates of the target topology (no flags)."""
    return _synth()


@pytest.fixture(scope="module", name="legacy")
def legacy_templates() -> dict[str, Template]:
    """Templates of the first cutover step (`-c legacyAlb=true`)."""
    return _synth({"legacyAlb": "true"})


def _resources(template: Template, resource_type: str) -> dict[str, dict]:
    return {
        logical_id: resource
        for logical_id, resource in template["Resources"].items()
        if resource["Type"] == resource_type
    }


def _all_resources(templates: dict[str, Template], resource_type: str) -> dict[str, dict]:
    found: dict[str, dict] = {}
    for template in templates.values():
        found.update(_resources(template, resource_type))
    return found


def _exports(template: Template) -> set[str]:
    return {
        output["Export"]["Name"]
        for output in template.get("Outputs", {}).values()
        if "Export" in output
    }


def _imports(node: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(node, dict):
        value = node.get("Fn::ImportValue")
        if isinstance(value, str):
            found.add(value)
        for child in node.values():
            found |= _imports(child)
    elif isinstance(node, list):
        for child in node:
            found |= _imports(child)
    return found


def _render(node: Any) -> str:
    """Flatten a CloudFormation string expression; intrinsics become <...>."""
    if isinstance(node, str):
        return node
    if "Fn::Base64" in node:
        return _render(node["Fn::Base64"])
    if "Fn::Join" in node:
        separator, parts = node["Fn::Join"]
        return separator.join(_render(part) for part in parts)
    return f"<{json.dumps(node, sort_keys=True)}>"


def _web_instance(templates: dict[str, Template]) -> tuple[str, dict]:
    instances = _resources(templates["RetinaApp"], "AWS::EC2::Instance")
    assert len(instances) == 1
    return next(iter(instances.items()))


def _django_origin(templates: dict[str, Template]) -> dict:
    distributions = _resources(templates["RetinaData"], "AWS::CloudFront::Distribution")
    config = next(iter(distributions.values()))["Properties"]["DistributionConfig"]
    custom = [o for o in config["Origins"] if "CustomOriginConfig" in o]
    assert len(custom) == 1
    targets = {
        behavior["PathPattern"]: behavior["TargetOriginId"]
        for behavior in config["CacheBehaviors"]
    }
    for path in ("/api/*", "/admin/*", "/static/*"):
        assert targets[path] == custom[0]["Id"]
    return custom[0]


# ---------------------------------------------------------------------------
# Target topology
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "resource_type",
    [
        "AWS::ElasticLoadBalancingV2::LoadBalancer",
        "AWS::ElasticLoadBalancingV2::Listener",
        "AWS::ElasticLoadBalancingV2::ListenerRule",
        "AWS::ElasticLoadBalancingV2::TargetGroup",
        "AWS::ECS::Service",
        "AWS::EC2::NatGateway",
    ],
)
def test_no_load_balancer_or_service(current: dict[str, Template], resource_type: str) -> None:
    """The target topology has no ALB, ECS service or NAT gateway."""
    assert not _all_resources(current, resource_type)


def test_web_instance_shape(current: dict[str, Template]) -> None:
    """The web instance is small, keyless, IMDSv2-only and health-signalled."""
    _, instance = _web_instance(current)
    props = instance["Properties"]
    assert props["InstanceType"] == "t4g.micro"
    assert props["CreditSpecification"] == {"CPUCredits": "standard"}
    assert "KeyName" not in props
    assert instance["CreationPolicy"]["ResourceSignal"]["Timeout"] == "PT15M"

    (interface,) = props["NetworkInterfaces"]
    assert interface["AssociatePublicIpAddress"] is True
    assert interface["GroupSet"] == [
        {"Fn::ImportValue": "RetinaNetwork:ExportsOutputFnGetAttAppSg898BCA4EGroupId325D937C"}
    ]
    assert "publicSubnet1" in interface["SubnetId"]["Fn::ImportValue"]

    (volume,) = props["BlockDeviceMappings"]
    assert volume["Ebs"]["Encrypted"] is True

    (template,) = _resources(current["RetinaApp"], "AWS::EC2::LaunchTemplate").values()
    assert template["Properties"]["LaunchTemplateData"]["MetadataOptions"] == {
        "HttpTokens": "required"
    }


def test_elastic_ip_is_associated_with_the_instance(current: dict[str, Template]) -> None:
    """The network stack's address is attached to the web instance."""
    logical_id, _ = _web_instance(current)
    assert list(_resources(current["RetinaNetwork"], "AWS::EC2::EIP")) == ["WebEip"]
    (association,) = _resources(current["RetinaApp"], "AWS::EC2::EIPAssociation").values()
    assert association["Properties"]["InstanceId"] == {"Ref": logical_id}
    assert "WebEipAllocationId" in association["Properties"]["AllocationId"]["Fn::ImportValue"]


def test_only_cloudfront_reaches_django(current: dict[str, Template]) -> None:
    """The app security group admits port 8000 from CloudFront only."""
    network = current["RetinaNetwork"]
    app_sg = network["Resources"]["AppSg898BCA4E"]
    assert "SecurityGroupIngress" not in app_sg["Properties"]

    ingress = [
        rule["Properties"]
        for rule in _resources(network, "AWS::EC2::SecurityGroupIngress").values()
        if rule["Properties"]["GroupId"] == {"Fn::GetAtt": ["AppSg898BCA4E", "GroupId"]}
    ]
    assert ingress == [
        {
            "Description": "CloudFront origin-facing to Django",
            "FromPort": APP_PORT,
            "ToPort": APP_PORT,
            "GroupId": {"Fn::GetAtt": ["AppSg898BCA4E", "GroupId"]},
            "IpProtocol": "tcp",
            "SourcePrefixListId": "pl-3b927c52",
        }
    ]


def test_cloudfront_origin_is_the_elastic_ip(current: dict[str, Template]) -> None:
    """Django paths route to the Elastic IP's DNS name on port 8000."""
    origin = _django_origin(current)
    assert origin["CustomOriginConfig"]["HTTPPort"] == APP_PORT
    assert origin["CustomOriginConfig"]["OriginProtocolPolicy"] == "http-only"
    domain = json.dumps(origin["DomainName"])
    assert "WebEipPublicIp" in domain
    assert _render(origin["DomainName"]).startswith("ec2-")
    assert _render(origin["DomainName"]).endswith(".compute-1.amazonaws.com")


def test_user_data_runs_the_container_and_signals(current: dict[str, Template]) -> None:
    """The boot script starts the container and reports health."""
    logical_id, instance = _web_instance(current)
    script = _render(instance["Properties"]["UserData"])
    assert script.startswith("#!/bin/bash")
    assert f"cfn-signal --stack RetinaApp --resource {logical_id} " in script
    assert "set -euo pipefail" in script
    assert "--restart unless-stopped --network host" in script
    assert f"http://127.0.0.1:{APP_PORT}/healthz/" in script
    # One proxy hop (CloudFront), so the throttle keys on the last XFF entry.
    assert "\nNUM_PROXIES=1\n" in script
    # Plain Docker does not inject the region the way ECS does; boto3 needs it.
    assert "\nAWS_DEFAULT_REGION=us-east-1\n" in script
    assert "\nAWS_REGION=us-east-1\n" in script
    assert "\nALLOWED_HOSTS=map.example.org,map.example.com," in script
    assert "elb.amazonaws.com" not in script


def test_user_data_carries_no_secret_values(current: dict[str, Template]) -> None:
    """User data names secrets by ARN and never embeds or traces them."""
    _, instance = _web_instance(current)
    script = _render(instance["Properties"]["UserData"])
    # Secrets are named by ARN and fetched at boot; none is resolved into the
    # template, and tracing is off so the fetched key never reaches the log.
    assert "{{resolve:" not in script
    assert "DB_PASSWORD" not in script
    assert "set -x" not in script and "xtrace" not in script
    assert '--secret-id <{"Ref": "DjangoSecretKey0A000B3C"}>' in script
    assert "\nDATABASE_SECRET_ARN=<" in script


def test_instance_role_matches_the_task_role_grants(current: dict[str, Template]) -> None:
    """The instance role is the task role plus pull, key and logs."""
    resources = current["RetinaApp"]["Resources"]
    statements = resources["WebInstanceRoleDefaultPolicyD0D50BA9"]["Properties"][
        "PolicyDocument"
    ]["Statement"]
    task_statements = resources["WebTaskTaskRoleDefaultPolicy9E67E471"]["Properties"][
        "PolicyDocument"
    ]["Statement"]
    def flat(statement: dict, key: str) -> list:
        value = statement[key]
        return value if isinstance(value, list) else [value]

    def allowed(policy: list[dict]) -> set[tuple[str, str]]:
        return {
            (action, json.dumps(resource, sort_keys=True))
            for statement in policy
            for action in flat(statement, "Action")
            for resource in flat(statement, "Resource")
        }

    assert all(s["Effect"] == "Allow" for s in statements + task_statements)
    extra = allowed(statements) - allowed(task_statements)
    assert allowed(task_statements) <= allowed(statements)

    # Beyond what Django's task role has: pull the image, read the Django
    # secret key, write the container log, signal its own stack. Nothing else.
    assert {action.split(":")[0] for action, _ in extra} == {
        "ecr",
        "secretsmanager",
        "logs",
        "cloudformation",
    }
    assert {a for a, _ in extra if a.startswith("cloudformation:")} == {
        "cloudformation:SignalResource"
    }
    wildcards = {action for action, resource in allowed(statements) if resource == '"*"'}
    assert wildcards == {"ecr:GetAuthorizationToken"}
    django_key = json.dumps({"Ref": "DjangoSecretKey0A000B3C"}, sort_keys=True)
    assert ("secretsmanager:GetSecretValue", django_key) in extra
    assert {r for a, r in extra if a.startswith("secretsmanager:")} == {django_key}


def test_one_off_tasks_survive(current: dict[str, Template]) -> None:
    """The cluster, task definition and daily import stay for scripts/."""
    app = current["RetinaApp"]
    assert len(_resources(app, "AWS::ECS::Cluster")) == 1
    assert len(_resources(app, "AWS::ECS::TaskDefinition")) == 1
    assert "ImportSheetDailyD1BC66F5" in app["Resources"]
    for output in ("ClusterName", "TaskDefinitionArn", "TaskSubnetIds", "LogGroupName"):
        assert output in app["Outputs"]
    assert "ServiceName" not in app["Outputs"]
    assert "WebInstanceId" in app["Outputs"]


@pytest.mark.parametrize("mode", ["current", "legacy"])
def test_every_import_has_an_export(mode: str, request: pytest.FixtureRequest) -> None:
    """Each mode is self-consistent: no dangling Fn::ImportValue."""
    templates = request.getfixturevalue(mode)
    exported = set().union(*(_exports(t) for t in templates.values()))
    for name, template in templates.items():
        assert _imports(template) <= exported, name


# ---------------------------------------------------------------------------
# Staged cutover
# ---------------------------------------------------------------------------
def test_step_one_keeps_the_alb_path_untouched(legacy: dict[str, Template]) -> None:
    """Step one adds the instance and leaves CloudFront on the ALB."""
    assert len(_all_resources(legacy, "AWS::ElasticLoadBalancingV2::LoadBalancer")) == 1
    assert len(_all_resources(legacy, "AWS::ECS::Service")) == 1
    assert len(_all_resources(legacy, "AWS::EC2::Instance")) == 2  # NAT + web

    origin = _django_origin(legacy)
    assert "Alb16C2F182DNSName" in json.dumps(origin["DomainName"])
    assert "HTTPPort" not in origin["CustomOriginConfig"] or (
        origin["CustomOriginConfig"]["HTTPPort"] == 80
    )


def test_step_one_removes_no_export_in_use(legacy: dict[str, Template]) -> None:
    """Step one keeps every export the old deployment imports."""
    exported = set().union(*(_exports(t) for t in legacy.values()))
    assert PRE_MIGRATION_EXPORTS <= exported


def test_step_two_can_deploy_consumers_before_the_network_stack(
    current: dict[str, Template], legacy: dict[str, Template]
) -> None:
    """Step two's stacks only import what is exported at that moment."""
    # Step two deploys RetinaData, RetinaJobs and RetinaApp from the target
    # templates while RetinaNetwork is still the step-one template.
    network_exports = _exports(legacy["RetinaNetwork"])
    for name in ("RetinaData", "RetinaJobs", "RetinaApp"):
        needed = {i for i in _imports(current[name]) if i.startswith("RetinaNetwork:")}
        assert needed <= network_exports, name

    # RetinaData and RetinaJobs update before RetinaApp, which at that moment
    # is still the step-one template.
    app_imports = _imports(legacy["RetinaApp"])
    for name in ("RetinaData", "RetinaJobs"):
        needed = {i for i in app_imports if i.startswith(f"{name}:")}
        assert needed <= _exports(current[name]), name


def test_step_two_does_not_replace_the_web_instance(
    current: dict[str, Template], legacy: dict[str, Template]
) -> None:
    """The instance verified in step one is the one that serves."""
    # The logical id embeds a hash of the user data; a different id would
    # mean a second boot during the cutover.
    assert _web_instance(current) == _web_instance(legacy)


def test_step_three_drops_only_the_alb_from_the_network_stack(
    current: dict[str, Template], legacy: dict[str, Template]
) -> None:
    """Step three removes the ALB resources and nothing else."""
    before, after = legacy["RetinaNetwork"]["Resources"], current["RetinaNetwork"]["Resources"]
    removed = {before[k]["Type"] for k in before if k not in after}
    assert removed == {
        "AWS::ElasticLoadBalancingV2::LoadBalancer",
        "AWS::ElasticLoadBalancingV2::Listener",
        "AWS::EC2::SecurityGroup",
        "AWS::EC2::SecurityGroupIngress",
    }
    assert not [k for k in after if k not in before]
    assert "AppSg898BCA4E" in after and "LambdaSg30A6108C" in after


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("region", "expected"),
    [
        ("us-east-1", "ec2-203-0-113-25.compute-1.amazonaws.com"),
        ("us-west-2", "ec2-203-0-113-25.us-west-2.compute.amazonaws.com"),
    ],
)
def test_ec2_public_dns_name(region: str, expected: str) -> None:
    """The helper builds EC2's public DNS name for a region."""
    stack = Stack(App(), "Probe")
    assert stack.resolve(ec2_public_dns_name("203.0.113.25", region)) == expected


def test_ec2_public_dns_name_needs_a_concrete_region() -> None:
    """A token region is rejected instead of guessing a suffix."""
    stack = Stack(App(), "Probe")
    with pytest.raises(ValueError, match="concrete region"):
        ec2_public_dns_name("203.0.113.25", stack.region)
