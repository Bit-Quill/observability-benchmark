#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Mission Control in tunnel mode: an SSH local forward to the controller's loopback-only copy of the dashboard,
# whose run controls write into each campaign's local inbox. Nothing is exposed beyond the SSH connection.
#   deploy/mc.sh --ssh-key K --ssh-host USER@IP --known-hosts F [--port 8766]
# Then open http://127.0.0.1:<port>/ (Ctrl-C ends the tunnel).
set -euo pipefail
for a in "$@"; do case $a in -h|--help) awk 'NR > 2 && /^#/ { sub(/^# ?/, ""); print; next } NR > 2 { exit }' "$0"; exit 0;; esac; done
KEY=""; HOST=""; KH=""; PORT=8766
while [ $# -gt 0 ]; do
  case $1 in --ssh-key) KEY=$2; shift 2;; --ssh-host) HOST=$2; shift 2;; --known-hosts) KH=$2; shift 2;;
    --port) PORT=$2; shift 2;; *) echo "unknown $1" >&2; exit 2;; esac
done
[ -n "$KEY" ] && [ -n "$HOST" ] && [ -n "$KH" ] || { echo "missing arguments" >&2; exit 2; }
echo "Mission Control (tunnel mode, controls write to the local inbox): http://127.0.0.1:$PORT/  (Ctrl-C to stop)"
exec ssh -F /dev/null -i "$KEY" -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o StrictHostKeyChecking=accept-new \
  -o UserKnownHostsFile="$KH" -N -L "127.0.0.1:$PORT:127.0.0.1:8766" "$HOST"
