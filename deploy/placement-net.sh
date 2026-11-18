#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# The network of one placement (infra/network/placement.yaml): a VPC with one public subnet in one AZ ID (D-115).
#   deploy/placement-net.sh up   --profile P --name NAME --az-id AZID [--cidr 10.80.0.0/16] [--region us-west-2]
#   deploy/placement-net.sh down --profile P --name NAME [--region us-west-2]
#   deploy/placement-net.sh show --profile P --name NAME [--region us-west-2]
# `up` prints PLACEMENT_SUBNET=<AZID>=<subnet>, the value deploy/up.sh takes as --placement-subnet. The subnet is the
# first /20 of the VPC range. `down` refuses while any instance or OpenSearch domain still uses the VPC, then deletes
# the stack and waits for it.
set -euo pipefail
for a in "$@"; do case $a in -h|--help) awk 'NR > 2 && /^#/ { sub(/^# ?/, ""); print; next } NR > 2 { exit }' "$0"; exit 0;; esac; done
cd "$(dirname "$0")/.."
CMD=${1:-}; shift || true
PROFILE=""; REGION=us-west-2; NAME=""; AZ_ID=""; CIDR=10.80.0.0/16
while [ $# -gt 0 ]; do
  case $1 in
    --profile) PROFILE=$2; shift 2;; --region) REGION=$2; shift 2;; --name) NAME=$2; shift 2;;
    --az-id) AZ_ID=$2; shift 2;; --cidr) CIDR=$2; shift 2;;
    *) echo "unknown $1" >&2; exit 2;;
  esac
done
[ -n "$NAME" ] || { echo "--name is required" >&2; exit 2; }
AWS=(aws --region "$REGION"); [ -n "$PROFILE" ] && AWS+=(--profile "$PROFILE")
STACK="obench-net-$NAME"
out() { "${AWS[@]}" cloudformation describe-stacks --stack-name "$STACK" \
  --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
case $CMD in
  up)
    [ -n "$AZ_ID" ] || { echo "--az-id is required" >&2; exit 2; }
    case $CIDR in */16) ;; *) echo "--cidr must be a /16" >&2; exit 2;; esac
    SUB=${CIDR%/16}/20
    "${AWS[@]}" cloudformation deploy --stack-name "$STACK" --template-file infra/network/placement.yaml \
      --parameter-overrides "Name=$NAME" "AzId=$AZ_ID" "VpcCidr=$CIDR" "SubnetCidr=$SUB" --tags Project=obench \
      --no-fail-on-empty-changeset > /dev/null
    echo "PLACEMENT_SUBNET=$(out AzId)=$(out SubnetId)"
    ;;
  show)
    echo "VPC=$(out VpcId) PLACEMENT_SUBNET=$(out AzId)=$(out SubnetId)"
    ;;
  down)
    VPC=$(out VpcId)
    n=$("${AWS[@]}" ec2 describe-instances --filters "Name=vpc-id,Values=$VPC" \
      "Name=instance-state-name,Values=pending,running,stopping,stopped" --query 'length(Reservations[].Instances[])')
    [ "$n" = 0 ] || { echo "$n instances still in $VPC; tear the stacks down first" >&2; exit 1; }
    for d in $("${AWS[@]}" opensearch list-domain-names --query 'DomainNames[].DomainName' --output text); do
      v=$("${AWS[@]}" opensearch describe-domain --domain-name "$d" --query 'DomainStatus.VPCOptions.VPCId' --output text)
      [ "$v" != "$VPC" ] || { echo "domain $d still in $VPC; tear the stacks down first" >&2; exit 1; }
    done
    "${AWS[@]}" cloudformation delete-stack --stack-name "$STACK"
    "${AWS[@]}" cloudformation wait stack-delete-complete --stack-name "$STACK"
    echo "NET_DOWN=ok $STACK"
    ;;
  *) echo "usage: $0 up|down|show ..." >&2; exit 2;;
esac
