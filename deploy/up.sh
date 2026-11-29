#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# One command from a clean checkout to a running campaign with its dashboard (see deploy/oneclick.py for the steps).
#   deploy/up.sh --profile P --campaign-id ID --spec campaigns/<spec>.yaml --ssh-cidr X/32 \
#       --dataset-root s3://BUCKET/ [--allow-cidr Y/32 ...] [--controls true|false] [--no-start] [--app APP.tgz] \
#       [--state DIR] [--ttl ISO] [--keep-free-vcpu N] [--subnet ID] [--az-id usw2-az2] [--region us-west-2] \
#       [--controller-type c7g.large] [--owner NAME] [--mc hub|own] [--os-external FILE]
# --spec is required (a spec in campaigns/); --ttl defaults to now + 60 days (the TTL tag of what up creates);
# --controls defaults to false (read-only dashboard; true writes the engine's commands_s3); --app skips the temporary
# build host.
# --mc hub (default) feeds the account's Mission Control hub obench-mc-hub (deploy/mc-hub.sh attach; created when
# missing): one dashboard for every run, past and current; --mc own deploys a dashboard stack for this deployment only.
# --ssh-cidr and --allow-cidr are repeatable; OBENCH_SSH_PROXY (an ssh ProxyCommand) is used when set.
# Needs: aws CLI v2, python3 (3.9+), ssh, curl, git. Python packages go into a venv in the state directory.
set -euo pipefail
for a in "$@"; do case $a in -h|--help) awk 'NR > 2 && /^#/ { sub(/^# ?/, ""); print; next } NR > 2 { exit }' "$0"; exit 0;; esac; done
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
