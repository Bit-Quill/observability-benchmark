#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Add a campaign to a running controller as its own engine instance (see deploy/oneclick.py and
# harness/obench/campaign/instance.py for the steps).
#   deploy/campaign-add.sh --campaign-id ID --spec campaigns/<spec>.yaml --stack LOGICAL=RUN [--stack ...]
#       [--new-stack LOGICAL ...] [--keep-free-vcpu N] [--tree <commit>] [--hold] [--replace] [--ttl <UTC time>]
#       [--wait-s 600] [--state DIR] [--profile P] [--region R]
# The spec must be the same file here and in the controller's code tree. With --tree <commit> the instance runs from
# its own code tree instead: `git archive` of that commit (from this checkout) in /opt/obench-campaign/src-<name>, the
# spec checked against that commit, the unit pointed at the tree by a drop-in; the shared /opt/obench-campaign/src,
# and every campaign that runs from it, is not touched. Every --stack binds a stack of the spec to a
# kept stack of the controller as an existing stack (env.json from the controller's stacks/<run>/): nothing is
# deployed. Each --new-stack names a stack of the spec that the instance deploys instead (D-340), run id
# <campaign-id><name> in lower case, after a vCPU, Elastic IP and dataset preflight; it becomes a kept stack of the
# controller (D-341), bindable by a later --stack. The command creates instances/<spec name>/ on the controller, starts obench-campaign@<spec name> and
# checks its first poll (every job checking its existing stack). --hold: every job waits for the signal <job>-go.
# It refuses an instance that exists unless --replace (which moves the old one aside).
# Needs: aws CLI v2, python3 (3.9+), ssh. Python packages go into a venv in the state directory.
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
exec "$STATE/venv/bin/python" deploy/oneclick.py campaign-add --state "$STATE" "${args[@]}"
