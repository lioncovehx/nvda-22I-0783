# AWS deployment

Deploy the published app image to one Ubuntu EC2 host. The CloudFormation stack creates a Sydney t3.small by default, with 2 GiB of swap on the encrypted disk. It also provisions a 20 GiB gp3 root disk, Elastic IP, HTTPS security group, and narrowly scoped GitHub deployment role. Existing VPC, internet-routed subnet and GitHub OIDC provider are required. The deployment preserves `/opt/nvda/.env`, its `runtime/` bind mount, and the Compose volumes.

## Provision from your AWS CLI

Run from the repository root with the default AWS profile. Verify the account, pick a public subnet in the selected VPC, and use an existing GitHub OIDC provider if available.

```bash
aws sts get-caller-identity
aws ec2 describe-vpcs --region ap-southeast-2 --filters Name=isDefault,Values=true \
  --query 'Vpcs[].VpcId' --output text
aws ec2 describe-subnets --region ap-southeast-2 --filters "Name=vpc-id,Values=REPLACE_VPC_ID" \
  --query 'Subnets[].[SubnetId,AvailabilityZone,MapPublicIpOnLaunch]' --output table
aws iam list-open-id-connect-providers
```

If the account has no `token.actions.githubusercontent.com` provider, create it once. Then deploy the template with the selected VPC and public subnet IDs.

```bash
aws iam create-open-id-connect-provider \
  --url https://token.actions.githubusercontent.com --client-id-list sts.amazonaws.com
```

```bash
aws cloudformation deploy --region ap-southeast-2 --stack-name nvda-open-lab-vps \
  --template-file deploy/ec2.yaml --capabilities CAPABILITY_IAM \
  --parameter-overrides VpcId=REPLACE_VPC_ID PublicSubnetId=REPLACE_SUBNET_ID InstanceType=t3.small
aws cloudformation describe-stacks --region ap-southeast-2 --stack-name nvda-open-lab-vps \
  --query 'Stacks[0].Outputs' --output table
```

If the account restricts instance types, check Sydney eligibility with `aws ec2 describe-instance-types --region ap-southeast-2 --filters Name=free-tier-eligible,Values=true`. The 2 GiB t3.small is the smaller supported host.

Point the hostname’s DNS A record to `PublicIPv4`. Supply the approved instructor API base URL in the host configuration before enabling browser setup.

## Bootstrap the host

Use the stack's `InstanceId` below. The host only accepts inbound HTTP and HTTPS. Session Manager provides administrative access. Wait until the instance is managed and cloud-init has finished.

```bash
aws ssm describe-instance-information --region ap-southeast-2 \
  --filters Key=InstanceIds,Values=REPLACE_INSTANCE_ID
aws ssm start-session --region ap-southeast-2 --target REPLACE_INSTANCE_ID
```

Transfer the deployment configuration from your local checkout. Run the following locally, outside the Session Manager shell. The bundle contains only committed deployment configuration, with no keys or runtime state.

```bash
bundle=$(git archive --format=tar.gz HEAD .env.example compose.yaml monitoring deploy | base64 -w0)
parameters=$(jq -nc --arg bundle "$bundle" \
  '{commands:["install -d -m 0755 /opt/nvda", ("printf %s " + $bundle + " | base64 -d | tar -xz -C /opt/nvda")]}')
aws ssm send-command --region ap-southeast-2 --instance-ids REPLACE_INSTANCE_ID \
  --document-name AWS-RunShellScript --parameters "$parameters" \
  --query Command.CommandId --output text
```

Inside the Session Manager shell, run `sudo -i`, then `cloud-init status --wait`. Authenticate Docker as root for the private package using an account with package read access. At the Docker password prompt enter a GitHub classic token with `read:packages`. Keep personal AWS keys on your workstation. Keep the package credential and configuration private on the host.

```bash
cd /opt/nvda
docker login ghcr.io -u lioncovehx
umask 077
test -f .env || cp .env.example .env
openssl rand -hex 24
nano .env
```

Set `DATA_MODE=offline`, the roll number, `HOSTED_SETUP_CODE` to the generated code, and `HOSTED_MARKET_API_URL` to the exact approved HTTPS instructor base URL. Add `SLACK_WEBHOOK_URL` if alerts should reach the class channel. Exchange the one-time code with the instructor privately.

```bash
chmod 600 .env
docker compose up -d prometheus grafana alertmanager
bash deploy/update-app.sh 'ghcr.io/lioncovehx/nvda-22i-0783@sha256:REPLACE_DIGEST'
docker run -d --name nvda-edge --restart unless-stopped --network host \
  -e SETUP_HOSTNAME=guess.theworkpc.com \
  -v /opt/nvda/deploy/Caddyfile:/etc/caddy/Caddyfile:ro \
  -v nvda-caddy-data:/data -v nvda-caddy-config:/config caddy:2.10-alpine
curl -fsS http://127.0.0.1:8000/ready
```

Confirm the setup page loads at `https://guess.theworkpc.com/setup` without a certificate warning. A successful one-time activation stores a private file under `runtime/` and restores that session on restart. Keep all hosted app replicas at one.

## Enable deployment from Actions

Install the reviewed SSM document, then set the repository deployment variables from your authenticated workstation. The workflow ships the app image only. When deployment files or monitoring configuration change, apply the config bundle separately.

```bash
aws ssm create-document --region ap-southeast-2 --name NVDA-DeployApp \
  --document-type Command --document-format YAML --content file://deploy/ssm-deploy-app.yaml
gh variable set AWS_REGION --body ap-southeast-2
gh variable set AWS_DEPLOY_ROLE_ARN --body REPLACE_DEPLOY_ROLE_ARN
gh variable set AWS_INSTANCE_ID --body REPLACE_INSTANCE_ID
gh variable set AWS_DEPLOY_ENABLED --body true
```

Push the tested revision and verify that the deployment job finishes after image publication. Verify the setup status again after a host reboot. Preserve the runtime evidence before removing the stack at the end of the assignment.
