#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# One command from a clean checkout to a running campaign with its dashboard (see deploy/oneclick.py for the steps).
#   deploy/up.sh --profile P --campaign-id ID --spec campaigns/smoke-v1.yaml --ssh-cidr X/32 \
#       --dataset-from s3://BUCKET/datasets/S/42/ [--allow-cidr Y/32 ...] [--state DIR] [--ttl ISO]
# Needs: aws CLI v2, python3 (3.9+), ssh, curl, git. Python packages go into a venv in the state directory.
set -euo pipefail
cd "$(dirname "$0")/.."
ID=""; STATE=""; args=("$@")
while [ $# -gt 0 ]; do case $1 in --campaign-id) ID=$2; shift 2;; --state) STATE=$2; shift 2;; *) shift;; esac; done
[ -n "$ID" ] || { echo "--campaign-id is required" >&2; exit 2; }
STATE=${STATE:-$HOME/.obench/$ID}
mkdir -p "$STATE" && chmod 700 "$STATE"
if [ ! -x "$STATE/venv/bin/python" ]; then
  python3 -m venv "$STATE/venv"
  "$STATE/venv/bin/pip" install -q --disable-pip-version-check boto3==1.35.99 PyYAML==6.0.2
fi
exec "$STATE/venv/bin/python" deploy/oneclick.py up --state "$STATE" "${args[@]}"
