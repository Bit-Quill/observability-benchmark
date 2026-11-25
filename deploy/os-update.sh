#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Update the OpenSearch domains of kept stacks to a service-software build (D-343; see deploy/oneclick.py and
# harness/obench/swupdate.py for the steps).
#   deploy/os-update.sh --campaign-id ID --stacks RUN[,RUN...] --to <build> --tree <commit> [--dry-run]
#       [--parallel] [--timeout-h 6] [--state DIR] [--profile P] [--region R]
#   deploy/os-update.sh --campaign-id ID --stacks RUN[,RUN...] --status
# The code is `git archive` of --tree (from this checkout), unpacked once on the controller in
# /opt/obench-campaign/tools/os-update-<commit>; nothing else of the controller's code changes. Each stack first gets
# a dry run (every refusal check, the before capture, the D-294 data check and the D-249 settings check; read-only);
# only when every dry run passes does the update start, detached on the controller: one stack after the other in
# the order given, stopping at the first failure, or with --parallel all at once. Each stack's log and record are in
# /opt/obench-campaign/stacks/<run>/ (software-update-<UTC>.log and .json). --dry-run stops after the dry runs.
# --status prints, read-only, each stack's latest record (result, last step) and the end of its log.
# Needs: aws CLI v2, python3 (3.9+), ssh, git. Python packages go into a venv in the state directory.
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
exec "$STATE/venv/bin/python" deploy/oneclick.py os-update --state "$STATE" "${args[@]}"
