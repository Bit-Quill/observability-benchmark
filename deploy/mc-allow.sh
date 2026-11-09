#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Update the Mission Control allowlist from a file (one IPv4 CIDR per line, '#' comments) and re-run the gate checks.
# Content already uploaded stays; if the denials no longer hold, the script fails loudly so the operator can act.
#   deploy/mc-allow.sh --campaign-id ID --cidrs-file F --ssh-key K --ssh-host USER@IP --known-hosts F [--profile P] [--region R]
set -euo pipefail
for a in "$@"; do case $a in -h|--help) awk 'NR > 2 && /^#/ { sub(/^# ?/, ""); print; next } NR > 2 { exit }' "$0"; exit 0;; esac; done
cd "$(dirname "$0")/.."
ID=""; CF=""; KEY=""; HOST=""; KH=""; PROFILE=""; REGION=${AWS_REGION:-us-west-2}
while [ $# -gt 0 ]; do
  case $1 in
    --campaign-id) ID=$2; shift 2;; --cidrs-file) CF=$2; shift 2;; --ssh-key) KEY=$2; shift 2;; --ssh-host) HOST=$2; shift 2;;
    --known-hosts) KH=$2; shift 2;; --profile) PROFILE=$2; shift 2;; --region) REGION=$2; shift 2;; *) echo "unknown $1" >&2; exit 2;;
  esac
done
[ -n "$ID" ] && [ -n "$CF" ] && [ -n "$KEY" ] && [ -n "$HOST" ] && [ -n "$KH" ] || { echo "missing arguments" >&2; exit 2; }
CIDRS=(); while read -r l; do l=${l%%#*}; l=$(echo "$l" | tr -d '[:space:]'); [ -n "$l" ] && CIDRS+=("$l"); done < "$CF"
[ ${#CIDRS[@]} -gt 0 ] || { echo "the allowlist file is empty (the allowlist is mandatory)" >&2; exit 2; }
python3 - "${CIDRS[@]}" <<'P' || exit 2
import ipaddress, sys
for c in sys.argv[1:]:
    n = ipaddress.ip_network(c, strict=True)
    if n.version != 4 or n.prefixlen < 24 or n.network_address == ipaddress.ip_address("0.0.0.0"):
        sys.exit("refusing allowlist entry %s: IPv4 /24 or narrower only" % c)
P
AWS=(aws --region "$REGION"); [ -n "$PROFILE" ] && AWS+=(--profile "$PROFILE")
STACK=obench-mc-$ID
"${AWS[@]}" cloudformation update-stack --stack-name "$STACK" --use-previous-template --capabilities CAPABILITY_NAMED_IAM \
  --parameters "ParameterKey=AllowedCidrs,ParameterValue='$(IFS=,; echo "${CIDRS[*]}")'" ParameterKey=CampaignId,UsePreviousValue=true \
  ParameterKey=Ttl,UsePreviousValue=true ParameterKey=BasicAuthUser,UsePreviousValue=true ParameterKey=RateLimit,UsePreviousValue=true ParameterKey=ControlsEnabled,UsePreviousValue=true \
  > /dev/null 2> "${TMPDIR:-/tmp}/mc-allow.err" || grep -q "No updates are to be performed" "${TMPDIR:-/tmp}/mc-allow.err" \
  || { cat "${TMPDIR:-/tmp}/mc-allow.err" >&2; exit 1; }
"${AWS[@]}" cloudformation wait stack-update-complete --stack-name "$STACK" 2> /dev/null || true
out() { "${AWS[@]}" cloudformation describe-stacks --stack-name "$STACK" --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
"${AWS[@]}" apigateway create-deployment --rest-api-id "$(out ApiId)" --stage-name mc --description "mc-allow: apply the allowlist" > /dev/null
sleep 30
mission-control/verify.sh deny --url "$(out Url)" --secret-id "$(out SecretId)" --ssh-key "$KEY" --ssh-host "$HOST" \
  --known-hosts "$KH" --region "$REGION" ${PROFILE:+--profile "$PROFILE"}
echo "MC-ALLOW=ok (${#CIDRS[@]} CIDR(s))"
