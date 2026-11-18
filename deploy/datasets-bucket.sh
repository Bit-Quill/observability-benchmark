#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# The long-lived dataset bucket (infra/datasets/bucket.yaml): create it once per account and region, then build tiers
# into it with tools/regen/build-datasets.sh and pass it to deploy/up.sh as --dataset-root s3://<bucket>/.
#   deploy/datasets-bucket.sh --profile P [--region us-west-2] [--name datasets]
# Prints DATASET_BUCKET=<name>. Rerunnable. Deleting the stack (aws cloudformation delete-stack) keeps the bucket.
set -euo pipefail
for a in "$@"; do case $a in -h|--help) awk 'NR > 2 && /^#/ { sub(/^# ?/, ""); print; next } NR > 2 { exit }' "$0"; exit 0;; esac; done
cd "$(dirname "$0")/.."
PROFILE=""; REGION=us-west-2; NAME=datasets
while [ $# -gt 0 ]; do
  case $1 in
    --profile) PROFILE=$2; shift 2;; --region) REGION=$2; shift 2;; --name) NAME=$2; shift 2;;
    *) echo "unknown $1" >&2; exit 2;;
  esac
done
AWS=(aws --region "$REGION"); [ -n "$PROFILE" ] && AWS+=(--profile "$PROFILE")
STACK="obench-$NAME-bucket"
"${AWS[@]}" cloudformation deploy --stack-name "$STACK" --template-file infra/datasets/bucket.yaml \
  --parameter-overrides "Name=$NAME" --tags Project=obench --no-fail-on-empty-changeset > /dev/null
B=$("${AWS[@]}" cloudformation describe-stacks --stack-name "$STACK" \
  --query 'Stacks[0].Outputs[?OutputKey==`DatasetBucket`].OutputValue' --output text)
echo "DATASET_BUCKET=$B"
