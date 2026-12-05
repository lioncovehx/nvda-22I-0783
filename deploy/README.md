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

Inside the Session Manager shell, run `sudo -i`, then complete bootstrap. Share the generated setup code privately with the instructor. Keep the API token out of shell commands and use the HTTPS form when the instructor is ready.

```bash
cloud-init status --wait
cd /opt/nvda
umask 077
test -f .env || cp .env.example .env
test -s .registry-key.pem || openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out .registry-key.pem
openssl rand -hex 24
nano .env
```

Keep `DATA_MODE=offline`. Set `HOSTED_SETUP_CODE` to the generated code and add the exact instructor API base URL to `HOSTED_MARKET_API_URL` when it is issued. The page displays a waiting state until that URL is set. After changing the host environment file, recreate the app using its current digest. Add `SLACK_WEBHOOK_URL` on the host if alerts should reach the class channel.

```bash
chmod 600 .env .registry-key.pem
docker compose up -d prometheus grafana alertmanager
docker run -d --name nvda-edge --restart unless-stopped --network host \
  -e SETUP_HOSTNAME=guess.theworkpc.com \
  -v /opt/nvda/deploy/Caddyfile:/etc/caddy/Caddyfile:ro \
  -v nvda-caddy-data:/data -v nvda-caddy-config:/config caddy:2.10-alpine
openssl req -new -x509 -key .registry-key.pem -out .registry-cert.pem -days 365 -subj /CN=nvda-ghcr-deploy
cat .registry-cert.pem
```

The last command prints the **public** encryption certificate. Copy that certificate for the Actions configuration. The matching private key stays on EC2 in `/opt/nvda/.registry-key.pem`.

## Enable deployment from Actions

Install the reviewed SSM document, then set the repository deployment variables from your authenticated workstation. The workflow ships the app image only. When deployment files or monitoring configuration change, apply the config bundle separately.

```bash
aws ssm create-document --region ap-southeast-2 --name NVDA-DeployApp \
  --document-type Command --document-format YAML --content file://deploy/ssm-deploy-app.yaml
gh variable set AWS_REGION --body ap-southeast-2
gh variable set AWS_DEPLOY_ROLE_ARN --body REPLACE_DEPLOY_ROLE_ARN
gh variable set AWS_INSTANCE_ID --body REPLACE_INSTANCE_ID
gh variable set AWS_REGISTRY_CERTIFICATE < host-certificate.pem
gh variable set AWS_DEPLOY_ENABLED --body true
```

Push the tested revision and verify that the deployment job finishes after image publication. The job encrypts its short-lived, read-only GHCR token for the host. The host removes the temporary Docker login immediately after pulling the digest. Verify local `/ready` and the HTTPS setup page. Verify the setup status again after a host reboot. Preserve the runtime evidence before removing the stack at the end of the assignment.
