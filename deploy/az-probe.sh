#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# D-171: latency from every AZ ID of a region to an endpoint, to place a stack in the AZ closest to it (logic in
# deploy/azprobe.py; CloudFormation template infra/network/az-probe.yaml; deleted and verified gone at the end).
#   deploy/az-probe.sh --region R --url https://HOST [--auth-file F] [--profile P] [--n 300] [--ssh-cidr X/32 ...] \
#       [--topology headline-v2-extos] [--ttl ISO] [--out result.json] [--keep-on-failure]
# OBENCH_SSH_PROXY (an ssh ProxyCommand) is used when set; add the proxy's address as an --ssh-cidr.
# Needs: aws CLI v2, python3 with PyYAML, ssh, scp, ssh-keygen.
set -euo pipefail
for a in "$@"; do case $a in -h|--help) awk 'NR > 2 && /^#/ { sub(/^# ?/, ""); print; next } NR > 2 { exit }' "$0"; exit 0;; esac; done
cd "$(dirname "$0")/.."
exec python3 deploy/azprobe.py "$@"
