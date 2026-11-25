#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Start a stopped deployment again: its controller, then the listed stacks (see deploy/oneclick.py for the steps).
#   deploy/start.sh --campaign-id ID [--state DIR] [--stacks RUN,...|all] [--profile P] [--region R]
# The controller is found by its Name tag and keeps its Elastic IP. Each listed stack is started on the controller
# with `obench env start` (hosts running with status checks ok, new addresses in env.json, known_hosts refreshed);
# stacks not listed stay as they are. --stacks all: every stack with an env.json in the controller's stacks/ that is
# not torn down, those an added campaign deployed included (D-341). A rerun continues from what is running.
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
exec "$STATE/venv/bin/python" deploy/oneclick.py start --state "$STATE" "${args[@]}"
