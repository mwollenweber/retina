# Retina infrastructure (AWS CDK, Python)

Everything Retina needs on AWS, as four CloudFormation stacks in one CDK app:

| Stack | What's in it |
|---|---|
| `RetinaNetwork` | VPC (2 AZs; public / private / isolated subnets), a `t4g.micro` NAT **instance** (not a NAT Gateway), the web instance's Elastic IP and the shared security groups |
| `RetinaData` | RDS PostgreSQL 16 (`db.t4g.micro`, 20 GB gp3), S3 `media` + `site` buckets, CloudFront distribution (OAC to S3, `/api/*` etc. to the web instance) |
| `RetinaJobs` | Scheduled Lambdas `sync_traffic`, `sync_rtcc`, `sync_osm`, `publish_geojson`, `push_osm`, the OSM token secret |
| `RetinaApp` | Django in Docker on one `t4g.micro` EC2 instance (arm64, no load balancer); an ECS task definition for one-off Fargate tasks (`migrate` / `createsuperuser` / the daily sheet import) |

Default region is `us-east-1`. Every resource is tagged `Project=retina`.

Why the web instance's Elastic IP lives in `RetinaNetwork` rather than
`RetinaApp`: CloudFront (`RetinaData`) uses the address's EC2 public DNS name
as an origin, and the instance (`RetinaApp`) needs CloudFront's domain, the
buckets and the DB secret. Creating the address in the app stack would create
a dependency cycle, so it sits in the base stack and `RetinaApp` only
associates it with the instance.

How the web instance works:

- CloudFront is the only way in. The instance's security group accepts port
  8000 from CloudFront's origin-facing prefix list and nothing else; there is
  no SSH key and no SSH port. Shell access is through Session Manager.
- The instance is disposable. Its first-boot script installs Docker, pulls the
  backend image, starts it and waits for `/healthz/`. A new image, a changed
  setting or a newer Amazon Linux AMI makes `cdk deploy` start a replacement,
  wait for it to report healthy, move the Elastic IP and terminate the old
  one. If the replacement never becomes healthy, CloudFormation rolls back and
  the old instance keeps serving. Redeploying is also how the OS gets patched.
- The CloudFront-to-origin hop is plain HTTP over the internet, as it was with
  the ALB. Terminating TLS at the origin is still a TODO (see `stacks/data.py`).

## Prerequisites

- Node.js 22 or 24 (jsii warns on other majors; 26 works). The `cdk` CLI is
  run via `npx` so nothing global is needed; `npm i -g aws-cdk` also works.
- Python 3.12+ (3.14 tested). Keep the venv **outside** the repo if the repo
  lives in iCloud Drive:

  ```sh
  python3 -m venv ~/.venvs/retina-infra
  source ~/.venvs/retina-infra/bin/activate
  pip install -r infra/requirements.txt
  ```
- Docker (with buildx / arm64 support; native on Apple Silicon) for the
  Django image. Only needed for `cdk deploy`, not `cdk synth`.
- AWS CLI v2 with credentials for the target account.

All `cdk` commands below are run from `infra/` with the venv active:

```sh
cd infra
alias cdk='npx --yes aws-cdk@2'
```

> macOS/Homebrew note: if `node` dies with `Library not loaded: ... libsimdjson`,
> Homebrew upgraded `simdjson` underneath `node`. `brew reinstall node` fixes it.

## Context parameters

Set with `-c key=value` or in `cdk.json` → `context`. Values that identify a
particular deployment (`domainNames`, `certificateArn`, `sheetCsvUrl`) go in
`infra/deploy.local.json` instead, which is not in git: copy
`deploy.example.json` and fill it in. Deploying without that file removes the
custom domains and the scheduled sheet import.

| Key | Default | Purpose |
|---|---|---|
| `cloudfrontPrefixListId` | `pl-3b927c52` (us-east-1) | Managed prefix list `com.amazonaws.global.cloudfront.origin-facing`; the web instance only accepts port 8000 from it. Other regions: `aws ec2 describe-managed-prefix-lists --filters Name=prefix-list-name,Values=com.amazonaws.global.cloudfront.origin-facing` |
| `availabilityZones` | `<region>a,<region>b` | AZs for the VPC (avoids a credentialed lookup at synth) |
| `domainNames` + `certificateArn` | unset | Comma-separated custom domains for CloudFront; the first is canonical (used for MEDIA_URL). The ACM cert must be in `us-east-1` and cover every name. Both or neither. |
| `sheetCsvUrl` | unset | CSV export URL of the Project NOLA Google Sheet; when set, the sheet is re-imported daily. |
| `legacyAlb` | unset | `true` keeps the pre-migration ALB and Fargate service alongside the web instance. Only for the one-time cutover below. |

## Bootstrap, synth, deploy

```sh
export CDK_DEFAULT_REGION=us-east-1   # optional; this is the default

cdk synth                    # needs no credentials; writes cdk.out/
cdk bootstrap                # once per account/region (needs credentials)
cdk deploy --all             # ~20 min the first time (RDS + CloudFront)
```

`cdk` picks the account up from your AWS credentials. Don't export a dummy
`CDK_DEFAULT_ACCOUNT` for a credential-less `cdk synth`: a concrete account
makes the CLI try to resolve availability zones for it and synth fails.

`cdk synth` warns `lambdas/build/<name>.zip not found` and substitutes an inline
placeholder so the template still builds. Before a real deploy, build the
Lambda zips into `lambdas/build/`; each zip must contain `<name>.py` exposing
`handler(event, context)` (e.g. `publish_geojson.zip` → `publish_geojson.py`).

Grab the outputs you'll need:

```sh
aws cloudformation describe-stacks --stack-name RetinaApp  --query "Stacks[0].Outputs" --output table
aws cloudformation describe-stacks --stack-name RetinaData --query "Stacks[0].Outputs" --output table
aws cloudformation describe-stacks --stack-name RetinaJobs --query "Stacks[0].Outputs" --output table
```

## Migrating off the ALB (one time)

Deployments created before the web instance run Django on Fargate behind an
ALB. CloudFormation will not delete an export that another stack still
imports, so the ALB cannot go away in the same deploy that moves CloudFront
off it. The cutover is three deploys. CloudFront never points at an origin
that is not serving; the only interruption is the usual brief Fargate restart
if step 1 ships a new backend image:

```sh
# 1. Add the Elastic IP and the web instance next to the ALB. CloudFront still
#    sends Django traffic to the ALB. The deploy only succeeds if the instance
#    passes /healthz/ (database included).
cdk deploy RetinaNetwork RetinaApp --exclusively -c legacyAlb=true

#    Before step 2, check the origin name CloudFront will use: it must
#    resolve to the WebPublicIp output.
net() { aws cloudformation describe-stacks --stack-name RetinaNetwork \
          --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
dig +short "$(net WebOriginDomain)"; net WebPublicIp

#    Optional: look at the instance before sending it traffic.
INSTANCE=$(aws cloudformation describe-stacks --stack-name RetinaApp \
  --query "Stacks[0].Outputs[?OutputKey=='WebInstanceId'].OutputValue" --output text)
aws ssm start-session --target "$INSTANCE"
#    sudo docker ps
#    curl -s -H 'Host: <your domain>' http://127.0.0.1:8000/api/cameras/ | head -c 300

# 2. Point CloudFront at the instance, then delete the Fargate service.
cdk deploy RetinaData RetinaApp --exclusively

# 3. Delete the ALB.
cdk deploy RetinaNetwork --exclusively
```

`cdk deploy --all` without the flag cannot replace steps 2 and 3: it updates
`RetinaNetwork` first and fails on the exports that are still imported.

No step touches `RetinaJobs`, and the stack names are spelled out on purpose.
If you run the cutover from a fresh checkout or worktree, `lambdas/build/` is
empty there, and `cdk deploy --all` would replace the live Lambdas with the
inline placeholder (see "Bootstrap, synth, deploy"). Copy `deploy.local.json`
into that checkout's `infra/` first; without it the deploy drops the custom
domains and the sheet import.

To back out before step 3, rerun step 1; CloudFront returns to the ALB and the
Fargate service is recreated. After step 3, delete the `legacyAlb` code paths
(`_add_legacy_alb` in `stacks/network.py`, `_add_legacy_service` in
`stacks/web.py`, the origin branch in `stacks/data.py`) and the tests for them.

## Run database migrations (one-off ECS task)

The web container migrates on start, so a normal deploy needs no extra step.
To run a management command by hand, the task definition doubles as a job
runner; override the command:

```sh
out() { aws cloudformation describe-stacks --stack-name RetinaApp \
          --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
CLUSTER=$(out ClusterName)
TASKDEF=$(out TaskDefinitionArn)
SUBNETS=$(out TaskSubnetIds)          # comma-separated private subnets
SG=$(out TaskSecurityGroupId)

aws ecs run-task \
  --cluster "$CLUSTER" \
  --task-definition "$TASKDEF" \
  --launch-type FARGATE \
  --network-configuration "awsvpcConfiguration={subnets=[$SUBNETS],securityGroups=[$SG],assignPublicIp=DISABLED}" \
  --overrides '{"containerOverrides":[{"name":"web","command":["python","manage.py","migrate"]}]}'
```

The first migration runs `CREATE EXTENSION postgis` (RDS ships PostGIS; the
`retina` master user may create extensions). Follow the task in CloudWatch
Logs (`LogGroupName` output) or `aws ecs describe-tasks`.

## Re-import the Project NOLA spreadsheet

`scripts/import-sheet.sh` wraps the run-task recipe above for
`manage.py import_sheet --publish` and prints the task's log. Pass
`--dry-run` to geocode and report without writing. Set `SHEET_URL` to point
at a different CSV export.

## Create the admin superuser

Same pattern, with `DJANGO_SUPERUSER_*` env overrides:

```sh
aws ecs run-task \
  --cluster "$CLUSTER" \
  --task-definition "$TASKDEF" \
  --launch-type FARGATE \
  --network-configuration "awsvpcConfiguration={subnets=[$SUBNETS],securityGroups=[$SG],assignPublicIp=DISABLED}" \
  --overrides '{"containerOverrides":[{"name":"web",
      "command":["python","manage.py","createsuperuser","--noinput"],
      "environment":[
        {"name":"DJANGO_SUPERUSER_USERNAME","value":"admin"},
        {"name":"DJANGO_SUPERUSER_EMAIL","value":"you@example.com"},
        {"name":"DJANGO_SUPERUSER_PASSWORD","value":"CHANGE-ME"}]}]}'
```

For an interactive shell in the running web container, use Session Manager
(needs the Session Manager plugin for the AWS CLI):

```sh
aws ssm start-session --target "$(out WebInstanceId)"
sudo docker exec -it retina-web /bin/sh      # inside the session
sudo tail /var/log/cloud-init-output.log     # first-boot script output
```

Application logs go to the same CloudWatch log group as before (`LogGroupName`
output), in streams named `web/instance/<container id>`.

## Upload the frontend

The `site` bucket holds the static frontend; `data/cameras.geojson` is written
there by `publish_geojson` (and by Django on approve), so exclude `data/`:

```sh
SITE_BUCKET=$(aws cloudformation describe-stacks --stack-name RetinaData \
  --query "Stacks[0].Outputs[?OutputKey=='SiteBucketName'].OutputValue" --output text)
DIST_ID=$(aws cloudformation describe-stacks --stack-name RetinaData \
  --query "Stacks[0].Outputs[?OutputKey=='DistributionId'].OutputValue" --output text)

aws s3 sync ../frontend "s3://$SITE_BUCKET/" --exclude "data/*" --delete
aws cloudfront create-invalidation --distribution-id "$DIST_ID" --paths "/*"
```

## Set the OSM token

`RetinaJobs` creates the secret with a random placeholder. Put the real
OAuth2 access token in it, then flip the Lambda env var `OSM_PUSH_ENABLED` to
`true` (and `OSM_API_URL` to `https://api.openstreetmap.org/api/0.6` when you
leave the sandbox) in `stacks/jobs.py` and redeploy:

```sh
OSM_SECRET=$(aws cloudformation describe-stacks --stack-name RetinaJobs \
  --query "Stacks[0].Outputs[?OutputKey=='OsmTokenSecretArn'].OutputValue" --output text)
aws secretsmanager put-secret-value --secret-id "$OSM_SECRET" --secret-string 'YOUR_OSM_TOKEN'
```

## Things the Django app must honour

- Listen on `$PORT` (8000); respond `200` on `GET /healthz/` without a valid
  `Host` header (the boot check calls it on `127.0.0.1`).
- Store uploads under the `media/` key prefix (`AWS_LOCATION = "media"` with
  django-storages). CloudFront maps `https://<domain>/media/<key>` straight
  to that key in the media bucket, and `MEDIA_URL` is set accordingly.
- Read DB settings from `DATABASE_SECRET_ARN` (the web instance; Django
  fetches the RDS secret itself) or from `DB_USER` / `DB_PASSWORD` /
  `DB_HOST` / `DB_PORT` / `DB_NAME` (one-off ECS tasks, injected from the
  same secret), plus `DJANGO_SECRET_KEY`, `ALLOWED_HOSTS` and
  `CSRF_TRUSTED_ORIGINS` (comma-separated).
- Treat the last `NUM_PROXIES` entries of `X-Forwarded-For` as trusted. The
  web instance sets `NUM_PROXIES=1`: CloudFront is the only proxy.
- To republish after approving a submission, invoke the Lambda named in
  `PUBLISH_FUNCTION_NAME` (the instance and task roles may `lambda:InvokeFunction` it), or
  write `DATA_KEY` to `DATA_BUCKET` and invalidate `CLOUDFRONT_DISTRIBUTION_ID`.

## Estimated monthly cost (us-east-1, on-demand, light traffic)

| Item | ~USD / month |
|---|---|
| RDS `db.t4g.micro` + 20 GB gp3 (+ backups within free allowance) | 14.0 |
| Public IPv4 addresses (web instance, NAT instance), 730 h each | 7.3 |
| Web instance `t4g.micro` + 10 GB gp3 root | 6.9 |
| NAT instance `t4g.micro` + 8 GB gp3 root (nano OOM-kills its own setup) | 6.9 |
| Secrets Manager (3 secrets) | 1.2 |
| CloudWatch Logs (1-month retention) | ~1 |
| S3 (a few GB) + ECR image storage | ~1 |
| Data transfer out of EC2/NAT | ~1 |
| CloudFront (1 TB/mo free tier), Lambda (free tier), EventBridge, one-off Fargate tasks | ~0 |
| **Total** | **~39** |

RDS is the single biggest fixed line; everything else is already at the
cheapest practical tier. The previous ALB + Fargate layout cost about $21/mo
more (ALB ~17.5, its two public IPv4 addresses ~7.3, Fargate ~7.2). Switching
the NAT instance for a NAT Gateway would add ~$33/mo; Multi-AZ RDS would
roughly double the RDS line.

## Tear down

1. Disable RDS deletion protection (it is on by default):
   ```sh
   DB_ID=$(aws rds describe-db-instances --query "DBInstances[?TagList[?Key=='Project' && Value=='retina']].DBInstanceIdentifier" --output text)
   aws rds modify-db-instance --db-instance-identifier "$DB_ID" --no-deletion-protection --apply-immediately
   ```
   (or set `deletion_protection=False` in `stacks/data.py` and `cdk deploy RetinaData`).
2. `cdk destroy --all`. RDS is deleted with a final snapshot (`RemovalPolicy.SNAPSHOT`).
3. The `media` and `site` buckets are **retained**; empty and delete them by
   hand when you're sure:
   ```sh
   aws s3 rb "s3://$SITE_BUCKET" --force
   aws s3 rb "s3://<media-bucket>" --force   # versioned: use `aws s3api delete-objects` for old versions first if needed
   ```
4. Delete the final RDS snapshot and the ECR repository (`cdk-hnb659fds-container-assets-*`) images if you want them gone too.
