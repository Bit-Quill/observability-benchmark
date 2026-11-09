#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Add an extra AWS account to a campaign environment created by deploy/up.sh: a private data bucket there, a role
# that only the campaign controller's role may assume (scoped like the controller's own), the controller's
# permission to assume it, and the account in the bindings and on the controller.
#   deploy/account-add.sh --profile HOME_PROFILE --campaign-id ID --account-profile KEY=PROFILE [--state DIR]
# KEY is a short name for the account (e.g. b); deploy/down.sh then needs the same --account-profile KEY=PROFILE.
set -euo pipefail
for a in "$@"; do case $a in -h|--help) awk 'NR > 2 && /^#/ { sub(/^# ?/, ""); print; next } NR > 2 { exit }' "$0"; exit 0;; esac; done
cd "$(dirname "$0")/.."
ID=""; STATE=""; args=("$@")
while [ $# -gt 0 ]; do case $1 in --campaign-id) ID=$2; shift 2;; --state) STATE=$2; shift 2;; *) shift;; esac; done
[ -n "$ID" ] || { echo "--campaign-id is required" >&2; exit 2; }
STATE=${STATE:-$HOME/.obench/$ID}
[ -x "$STATE/venv/bin/python" ] || { echo "no environment state in $STATE: run deploy/up.sh first" >&2; exit 2; }
exec "$STATE/venv/bin/python" deploy/oneclick.py account-add --state "$STATE" "${args[@]}"
