#!/usr/bin/env python3
"""Retina CDK app.

Stack graph (arrows = depends on):

    NetworkStack  <-  DataStack  <-  JobsStack  <-  AppStack
         ^                ^               ^            |
         |                |               +------------+
         +----------------+--------------------------- +

- NetworkStack: VPC (NAT instance), the web Elastic IP + security groups shared
                by the others.
- DataStack:    RDS Postgres, S3 media/site buckets, CloudFront.
- JobsStack:    scheduled Lambdas (incl. publish_geojson, which AppStack invokes).
- AppStack:     Django on one EC2 instance; ECS task definition for one-off jobs.

Synth needs no AWS credentials: nothing uses `from_lookup`, and with no
account in the environment the VPC's AZ validation doesn't look anything up.
Do NOT set CDK_DEFAULT_ACCOUNT to a dummy value for synth (a concrete account
makes the CDK CLI try to resolve AZs for it). `cdk deploy` sets it from your
credentials automatically. CDK_DEFAULT_REGION defaults to us-east-1.

Deployment-specific context (custom domains, the ACM cert, the sheet URL) is
read from infra/deploy.local.json, which is not in git; see
deploy.example.json. `-c key=value` on the command line still wins.
"""
import json
import os
import sys
from pathlib import Path

import aws_cdk as cdk

from stacks.data import DataStack
from stacks.jobs import JobsStack
from stacks.network import NetworkStack
from stacks.web import AppStack

LOCAL_CONTEXT = Path(__file__).parent / "deploy.local.json"


def build_app(context: dict | None = None) -> cdk.App:
    """Define the four Retina stacks.

    Args:
        context: Extra CDK context, merged under any `-c key=value` given on
            the command line. The CLI entry point passes deploy.local.json.

    Returns:
        The app, not yet synthesized.
    """
    app = cdk.App(context=context or {})

    env = cdk.Environment(
        account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
        region=os.environ.get("CDK_DEFAULT_REGION", "us-east-1"),
    )

    network = NetworkStack(app, "RetinaNetwork", env=env)
    data = DataStack(app, "RetinaData", network=network, env=env)
    jobs = JobsStack(app, "RetinaJobs", network=network, data=data, env=env)
    web = AppStack(app, "RetinaApp", network=network, data=data, jobs=jobs, env=env)

    # Cross-stack references already imply these, but make the order explicit.
    data.add_stack_dependency(network)
    jobs.add_stack_dependency(data)
    web.add_stack_dependency(jobs)

    cdk.Tags.of(app).add("Project", "retina")
    return app


def main() -> None:
    """Synthesize the app with the local deployment context, if present."""
    if LOCAL_CONTEXT.exists():
        local_context = json.loads(LOCAL_CONTEXT.read_text())
    else:
        # Deploying without it would drop the custom domains and the sheet schedule.
        print(
            f"note: {LOCAL_CONTEXT.name} not found;"
            " synthesizing without deployment-specific context",
            file=sys.stderr,
        )
        local_context = {}
    build_app(local_context).synth()


if __name__ == "__main__":
    main()
