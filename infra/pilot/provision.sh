#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Provision the pilot environment: S3 bucket, host IAM role/instance profile, security groups, OS-OPT domain
# (VPC, single AZ), and one arm64 EC2 host in the same subnet. Run from a workstation with AWS CLI v2.
# Every resource is tagged Project/Owner/TTL. No secrets. Inbound SSH only from the given /32 addresses.
#
# Usage: PROFILE=<profile> ACCOUNT=<account-id> SUBNET=subnet-... SSH_CIDRS="1.2.3.4/32 5.6.7.8/32" bash provision.sh
# Optional: REGION (us-west-2) DOMAIN (obench-pilot)
#           OS_VERSION (default: os_engine_version in infra/deploy/targets.yaml)
#           OS_TYPE (or2.xlarge.search) OS_COUNT (3) OS_GB (100) HOST_TYPE (r7g.4xlarge) HOST_GB (300)
#           OWNER TTL TAG
set -euo pipefail
: "${PROFILE:?set PROFILE to your AWS profile}" "${ACCOUNT:?}" "${SUBNET:?}" "${SSH_CIDRS:?}"
REGION="${REGION:-us-west-2}"; DOMAIN="${DOMAIN:-obench-pilot}"
OS_VERSION="${OS_VERSION:-$(sed -n 's/^os_engine_version: *\([^ #]*\).*/\1/p' "$(dirname "$0")/../deploy/targets.yaml")}"
OS_TYPE="${OS_TYPE:-or2.xlarge.search}"; OS_COUNT="${OS_COUNT:-3}"
OS_GB="${OS_GB:-100}"; HOST_TYPE="${HOST_TYPE:-r7g.4xlarge}"; HOST_GB="${HOST_GB:-300}"
OWNER="${OWNER:-$USER}"; TTL="${TTL:-$(date -u -d '+1 day' +%Y-%m-%dT%H:00Z)}"; TAG="${TAG:-obench-pilot}"
BUCKET="${BUCKET:-obench-pilot-$ACCOUNT}"; ROLE="${ROLE:-obench-pilot-host}"
A=(aws --profile "$PROFILE" --region "$REGION")
TAGS_KV="Key=Project,Value=obench Key=Owner,Value=$OWNER Key=TTL,Value=$TTL"
TAGS_JSON="[{\"Key\":\"Project\",\"Value\":\"obench\"},{\"Key\":\"Owner\",\"Value\":\"$OWNER\"},{\"Key\":\"TTL\",\"Value\":\"$TTL\"}]"
VPC=$("${A[@]}" ec2 describe-subnets --subnet-ids "$SUBNET" --query 'Subnets[0].VpcId' --output text)

# S3 bucket (private) for samples and evidence
"${A[@]}" s3api create-bucket --bucket "$BUCKET" --create-bucket-configuration LocationConstraint="$REGION" >/dev/null || true
"${A[@]}" s3api put-public-access-block --bucket "$BUCKET" --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
"${A[@]}" s3api put-bucket-tagging --bucket "$BUCKET" --tagging "TagSet=[{Key=Project,Value=obench},{Key=Owner,Value=$OWNER},{Key=TTL,Value=$TTL}]"

# Host role: SigV4 to the domain + the bucket only
"${A[@]}" iam create-service-linked-role --aws-service-name opensearchservice.amazonaws.com >/dev/null 2>&1 || true
"${A[@]}" iam create-role --role-name "$ROLE" --tags "$TAGS_JSON" --assume-role-policy-document \
  '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"ec2.amazonaws.com"},"Action":"sts:AssumeRole"}]}' >/dev/null
"${A[@]}" iam put-role-policy --role-name "$ROLE" --policy-name "$ROLE" --policy-document "{\"Version\":\"2012-10-17\",\"Statement\":[
 {\"Effect\":\"Allow\",\"Action\":[\"es:ESHttpGet\",\"es:ESHttpPost\",\"es:ESHttpPut\",\"es:ESHttpDelete\",\"es:ESHttpHead\",\"es:DescribeDomain\"],
  \"Resource\":[\"arn:aws:es:$REGION:$ACCOUNT:domain/$DOMAIN\",\"arn:aws:es:$REGION:$ACCOUNT:domain/$DOMAIN/*\"]},
 {\"Effect\":\"Allow\",\"Action\":[\"s3:ListBucket\",\"s3:GetBucketLocation\"],\"Resource\":\"arn:aws:s3:::$BUCKET\"},
 {\"Effect\":\"Allow\",\"Action\":[\"s3:GetObject\",\"s3:PutObject\"],\"Resource\":\"arn:aws:s3:::$BUCKET/*\"}]}"
"${A[@]}" iam create-instance-profile --instance-profile-name "$ROLE" --tags "$TAGS_JSON" >/dev/null
"${A[@]}" iam add-role-to-instance-profile --instance-profile-name "$ROLE" --role-name "$ROLE"

# Security groups: host = SSH from the listed /32s; domain = 443 from the host SG only
ST="ResourceType=security-group,Tags=[{Key=Project,Value=obench},{Key=Owner,Value=$OWNER},{Key=TTL,Value=$TTL}"
HSG=$("${A[@]}" ec2 create-security-group --group-name "$TAG-host" --description "$TAG host ssh only" --vpc-id "$VPC" \
  --tag-specifications "$ST,{Key=Name,Value=$TAG-host}]" --query GroupId --output text)
DSG=$("${A[@]}" ec2 create-security-group --group-name "$TAG-domain" --description "$TAG domain 443 from host sg" --vpc-id "$VPC" \
  --tag-specifications "$ST,{Key=Name,Value=$TAG-domain}]" --query GroupId --output text)
for c in $SSH_CIDRS; do "${A[@]}" ec2 authorize-security-group-ingress --group-id "$HSG" --protocol tcp --port 22 --cidr "$c" >/dev/null; done
"${A[@]}" ec2 authorize-security-group-ingress --group-id "$DSG" --protocol tcp --port 443 --source-group "$HSG" >/dev/null

# OS-OPT domain (start first: it takes the longest). The access policy must be a single-line JSON string.
AP="{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Principal\":{\"AWS\":\"arn:aws:iam::$ACCOUNT:role/$ROLE\"},\"Action\":\"es:ESHttp*\",\"Resource\":\"arn:aws:es:$REGION:$ACCOUNT:domain/$DOMAIN/*\"}]}"
"${A[@]}" opensearch create-domain --domain-name "$DOMAIN" --engine-version "$OS_VERSION" \
  --engine-mode OPTIMIZED --use-case OBSERVABILITY \
  --cluster-config "InstanceType=$OS_TYPE,InstanceCount=$OS_COUNT,DedicatedMasterEnabled=false,ZoneAwarenessEnabled=false" \
  --ebs-options "EBSEnabled=true,VolumeType=gp3,VolumeSize=$OS_GB" \
  --vpc-options "SubnetIds=$SUBNET,SecurityGroupIds=$DSG" \
  --encryption-at-rest-options Enabled=true --node-to-node-encryption-options Enabled=true \
  --domain-endpoint-options EnforceHTTPS=true,TLSSecurityPolicy=Policy-Min-TLS-1-2-PFS-2023-10 \
  --access-policies "$AP" --software-update-options AutoSoftwareUpdateEnabled=false \
  --tag-list $TAGS_KV --query 'DomainStatus.ARN' --output text
date -u +%FT%TZ > "$TAG.domain-create-issued"

# Host: Ubuntu 24.04 arm64, IMDSv2, same subnet as the domain
AMI=$("${A[@]}" ssm get-parameter --name /aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id --query Parameter.Value --output text)
"${A[@]}" ec2 create-key-pair --key-name "$TAG" --key-type ed25519 --query KeyMaterial --output text > "$TAG.pem"; chmod 600 "$TAG.pem"
T="{Key=Project,Value=obench},{Key=Owner,Value=$OWNER},{Key=TTL,Value=$TTL},{Key=Name,Value=$TAG-host}"
IID=$("${A[@]}" ec2 run-instances --image-id "$AMI" --instance-type "$HOST_TYPE" --count 1 --key-name "$TAG" \
  --security-group-ids "$HSG" --subnet-id "$SUBNET" --iam-instance-profile Name="$ROLE" \
  --block-device-mappings "DeviceName=/dev/sda1,Ebs={VolumeSize=$HOST_GB,VolumeType=gp3,DeleteOnTermination=true}" \
  --metadata-options HttpTokens=required,HttpEndpoint=enabled,HttpPutResponseHopLimit=2 \
  --tag-specifications "ResourceType=instance,Tags=[$T]" "ResourceType=volume,Tags=[$T]" --query 'Instances[0].InstanceId' --output text)
"${A[@]}" ec2 wait instance-running --instance-ids "$IID"
printf 'IID=%s\nHSG=%s\nDSG=%s\nBUCKET=%s\nROLE=%s\nDOMAIN=%s\n' "$IID" "$HSG" "$DSG" "$BUCKET" "$ROLE" "$DOMAIN" > "$TAG.state.env"
"${A[@]}" ec2 describe-instances --instance-ids "$IID" --query 'Reservations[0].Instances[0].[PublicIpAddress,PrivateIpAddress]' --output text
