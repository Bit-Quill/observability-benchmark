#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Tear down everything deploy/up.sh created for a campaign and verify that nothing is left (see deploy/oneclick.py for the steps).
#   deploy/down.sh --profile P --campaign-id ID [--account-profile KEY=PROFILE ...] [--state DIR]
# Every stack with an env.json in the controller's stacks/ is torn down and verified, the stacks a campaign added with
# deploy/campaign-add.sh --new-stack deployed included (D-341).
# Every account added with deploy/account-add.sh needs its --account-profile again. A rerun continues from what is left.
# A deployment that feeds the Mission Control hub gets a final publish (its campaigns ended, their documents kept in
# the hub) and its controller's allowlist entry removed; the hub itself is never deleted here (deploy/mc-hub.sh down).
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
exec "$STATE/venv/bin/python" deploy/oneclick.py down --state "$STATE" "${args[@]}"
