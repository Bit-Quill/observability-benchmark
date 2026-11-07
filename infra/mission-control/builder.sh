#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Temporary build host for Mission Control (npm build in a pinned Node container, cfn-lint, tests), so no build runs
# on the operator machine or on the campaign controller.
#   infra/mission-control/builder.sh up   --name NAME --subnet SUBNET --ssh-cidr CIDR [--ssh-cidr ...] --state DIR --ttl ISO [--profile P] [--region R]
#   infra/mission-control/builder.sh down --state DIR [--profile P] [--region R]
# up writes DIR/builder.env (instance id, address, key path); down terminates the instance, deletes its key pair and
# security group and verifies each is gone (a resource counts as gone only on a not-found answer).
set -euo pipefail
cmd=${1:?up|down}; shift
NAME=""; SUBNET=""; CIDRS=(); STATE=""; TTL=""; PROFILE=""; REGION=${AWS_REGION:-us-west-2}; TYPE=c7g.xlarge
while [ $# -gt 0 ]; do
  case $1 in
    --name) NAME=$2; shift 2;; --subnet) SUBNET=$2; shift 2;; --ssh-cidr) CIDRS+=("$2"); shift 2;;
    --state) STATE=$2; shift 2;; --ttl) TTL=$2; shift 2;; --profile) PROFILE=$2; shift 2;;
    --region) REGION=$2; shift 2;; --type) TYPE=$2; shift 2;; *) echo "unknown $1" >&2; exit 2;;
  esac
done
[ -n "$STATE" ] || { echo "--state is required" >&2; exit 2; }
mkdir -p "$STATE"
AWS=(aws --region "$REGION"); [ -n "$PROFILE" ] && AWS+=(--profile "$PROFILE")

if [ "$cmd" = up ]; then
  [ -n "$NAME" ] && [ -n "$SUBNET" ] && [ ${#CIDRS[@]} -gt 0 ] && [ -n "$TTL" ] || { echo "missing arguments" >&2; exit 2; }
  case "$NAME" in obench-*) ;; *) echo "--name must start with obench-" >&2; exit 2;; esac
  for c in "${CIDRS[@]}"; do
    python3 -c 'import ipaddress,sys; n=ipaddress.ip_network(sys.argv[1]); sys.exit(0 if n.version==4 and n.prefixlen>=24 else 1)' "$c" \
      || { echo "refusing SSH CIDR $c (IPv4 /24 or narrower only)" >&2; exit 2; }
  done
  TAGS="{Key=Project,Value=obench},{Key=TTL,Value=$TTL},{Key=Name,Value=$NAME},{Key=Run,Value=$NAME}"
  VPC=$("${AWS[@]}" ec2 describe-subnets --subnet-ids "$SUBNET" --query 'Subnets[0].VpcId' --output text)
  SG=$("${AWS[@]}" ec2 describe-security-groups --filters "Name=group-name,Values=$NAME" --query 'SecurityGroups[0].GroupId' --output text)
  if [ "$SG" = None ]; then
    SG=$("${AWS[@]}" ec2 create-security-group --group-name "$NAME" --description "temporary build host: SSH from operator ranges" \
      --vpc-id "$VPC" --tag-specifications "ResourceType=security-group,Tags=[$TAGS]" --query GroupId --output text)
    PERM=$(python3 -c 'import json,sys; print(json.dumps([{"IpProtocol":"tcp","FromPort":22,"ToPort":22,"IpRanges":[{"CidrIp":c} for c in sys.argv[1:]]}]))' "${CIDRS[@]}")
    "${AWS[@]}" ec2 authorize-security-group-ingress --group-id "$SG" --ip-permissions "$PERM" > /dev/null
  fi
  KEY="$STATE/$NAME.pem"
  if [ ! -s "$KEY" ]; then
    "${AWS[@]}" ec2 delete-key-pair --key-name "$NAME" > /dev/null 2>&1 || true
    umask 077
    "${AWS[@]}" ec2 create-key-pair --key-name "$NAME" --key-type ed25519 \
      --tag-specifications "ResourceType=key-pair,Tags=[$TAGS]" --query KeyMaterial --output text > "$KEY"
  fi
  AMI=$("${AWS[@]}" ssm get-parameter --name /aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id --query Parameter.Value --output text)
  ID=$("${AWS[@]}" ec2 describe-instances --filters "Name=tag:Name,Values=$NAME" "Name=instance-state-name,Values=pending,running" \
    --query 'Reservations[0].Instances[0].InstanceId' --output text)
  if [ "$ID" = None ]; then
    ID=$("${AWS[@]}" ec2 run-instances --image-id "$AMI" --instance-type "$TYPE" --key-name "$NAME" --subnet-id "$SUBNET" \
      --security-group-ids "$SG" --associate-public-ip-address --metadata-options HttpTokens=required,HttpEndpoint=enabled \
      --block-device-mappings 'DeviceName=/dev/sda1,Ebs={VolumeSize=40,VolumeType=gp3,Encrypted=true,DeleteOnTermination=true}' \
      --tag-specifications "ResourceType=instance,Tags=[$TAGS]" "ResourceType=volume,Tags=[$TAGS]" \
      --instance-initiated-shutdown-behavior terminate --query 'Instances[0].InstanceId' --output text)
  fi
  "${AWS[@]}" ec2 wait instance-running --instance-ids "$ID"
  IP=$("${AWS[@]}" ec2 describe-instances --instance-ids "$ID" --query 'Reservations[0].Instances[0].PublicIpAddress' --output text)
  printf 'ID=%s\nIP=%s\nKEY=%s\nSG=%s\nNAME=%s\n' "$ID" "$IP" "$KEY" "$SG" "$NAME" > "$STATE/builder.env"
  : > "$STATE/known_hosts"
  for i in $(seq 1 30); do
    if ssh -F /dev/null -i "$KEY" -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$STATE/known_hosts" \
        ubuntu@"$IP" 'cloud-init status --wait > /dev/null 2>&1; echo ready' < /dev/null 2>/dev/null | grep -q ready; then
      echo "BUILDER=up $ID"; exit 0
    fi
    sleep 10
  done
  echo "builder did not become reachable" >&2; exit 1
fi

if [ "$cmd" = down ]; then
  # shellcheck disable=SC1091
  . "$STATE/builder.env"
  "${AWS[@]}" ec2 terminate-instances --instance-ids "$ID" > /dev/null 2>&1 || true
  "${AWS[@]}" ec2 wait instance-terminated --instance-ids "$ID"
  "${AWS[@]}" ec2 delete-key-pair --key-name "$NAME" > /dev/null
  for i in $(seq 1 20); do
    "${AWS[@]}" ec2 delete-security-group --group-id "$SG" > /dev/null 2>&1 && break
    sleep 10
  done
  rc=0
  st=$("${AWS[@]}" ec2 describe-instances --instance-ids "$ID" --query 'Reservations[0].Instances[0].State.Name' --output text)
  [ "$st" = terminated ] || { echo "instance $ID state $st" >&2; rc=4; }
  out=$("${AWS[@]}" ec2 describe-security-groups --group-ids "$SG" 2>&1) && { echo "security group $SG still exists" >&2; rc=4; } \
    || echo "$out" | grep -q InvalidGroup.NotFound || { echo "security group $SG: unknown ($out)" >&2; rc=4; }
  out=$("${AWS[@]}" ec2 describe-key-pairs --key-names "$NAME" 2>&1) && { echo "key pair $NAME still exists" >&2; rc=4; } \
    || echo "$out" | grep -q InvalidKeyPair.NotFound || { echo "key pair $NAME: unknown ($out)" >&2; rc=4; }
  [ $rc = 0 ] && echo "BUILDER=down verified" && rm -f "$STATE/builder.env"
  exit $rc
fi
echo "unknown command $cmd" >&2; exit 2
