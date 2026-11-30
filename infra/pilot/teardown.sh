#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Tear down what provision.sh created, except the S3 bucket (samples + evidence are kept on purpose).
# Usage: PROFILE=<profile> TAG=obench-pilot bash teardown.sh   (reads $TAG.state.env written by provision.sh)
set -euo pipefail
: "${PROFILE:?set PROFILE to your AWS profile}"
TAG="${TAG:-obench-pilot}"; REGION="${REGION:-us-west-2}"
# shellcheck disable=SC1090
. "./$TAG.state.env"
A=(aws --profile "$PROFILE" --region "$REGION")
t0=$(date -u +%s)
"${A[@]}" opensearch delete-domain --domain-name "$DOMAIN" --query 'DomainStatus.Deleted' --output text
"${A[@]}" ec2 terminate-instances --instance-ids "$IID" --query 'TerminatingInstances[0].CurrentState.Name' --output text
"${A[@]}" ec2 wait instance-terminated --instance-ids "$IID"
while "${A[@]}" opensearch describe-domain --domain-name "$DOMAIN" >/dev/null 2>&1; do sleep 30; done
echo "domain gone after $(( $(date -u +%s) - t0 )) s"
# the domain's VPC ENIs are released asynchronously; retry the SG deletes until they succeed
for sg in "$DSG" "$HSG"; do
  for _ in $(seq 1 40); do "${A[@]}" ec2 delete-security-group --group-id "$sg" 2>/dev/null && break; sleep 15; done
done
"${A[@]}" ec2 delete-key-pair --key-name "$TAG"
"${A[@]}" iam remove-role-from-instance-profile --instance-profile-name "$ROLE" --role-name "$ROLE"
"${A[@]}" iam delete-instance-profile --instance-profile-name "$ROLE"
"${A[@]}" iam delete-role-policy --role-name "$ROLE" --policy-name "$ROLE"
"${A[@]}" iam delete-role --role-name "$ROLE"
rm -f "$TAG.pem"
# verify-empty (Project=obench): expect no domain, no instance, only the bucket
"${A[@]}" opensearch list-domain-names --query "DomainNames[?DomainName=='$DOMAIN']" --output text
"${A[@]}" ec2 describe-instances --filters Name=tag:Project,Values=obench Name=instance-state-name,Values=pending,running,stopping,stopped --query 'length(Reservations)'
"${A[@]}" ec2 describe-security-groups --filters Name=tag:Project,Values=obench --query 'length(SecurityGroups)'
"${A[@]}" ec2 describe-volumes --filters Name=tag:Project,Values=obench --query 'length(Volumes)'
