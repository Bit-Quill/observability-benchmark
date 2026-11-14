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
python3 deploy/allowlist.py check "${CIDRS[@]}" || exit 2
JOINED=$(IFS=,; echo "${CIDRS[*]}")
AWS=(aws --region "$REGION"); [ -n "$PROFILE" ] && AWS+=(--profile "$PROFILE")
STACK=obench-mc-$ID
ERR=$(mktemp); trap 'rm -f "$ERR"' EXIT
out() { "${AWS[@]}" cloudformation describe-stacks --stack-name "$STACK" --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
apply() {   # comma-separated CIDRs: update the stack's allowlist, then redeploy the API stage so the policy applies
  "${AWS[@]}" cloudformation update-stack --stack-name "$STACK" --use-previous-template --capabilities CAPABILITY_NAMED_IAM \
    --parameters "ParameterKey=AllowedCidrs,ParameterValue='$1'" ParameterKey=CampaignId,UsePreviousValue=true \
    ParameterKey=Ttl,UsePreviousValue=true ParameterKey=BasicAuthUser,UsePreviousValue=true ParameterKey=RateLimit,UsePreviousValue=true ParameterKey=ControlsEnabled,UsePreviousValue=true \
    > /dev/null 2> "$ERR" || grep -q "No updates are to be performed" "$ERR" \
    || { cat "$ERR" >&2; exit 1; }
  "${AWS[@]}" cloudformation wait stack-update-complete --stack-name "$STACK" 2> /dev/null || true
  "${AWS[@]}" apigateway create-deployment --rest-api-id "$(out ApiId)" --stage-name mc --description "mc-allow: apply the allowlist" > /dev/null
}
# The resource-policy change takes effect some time after the stage deployment (30 s was not always enough, 90 s
# was): each check is retried every POLL_S seconds, up to POLL_N times (about 3 minutes by default).
POLL_S=${MC_ALLOW_POLL_S:-15}; POLL_N=${MC_ALLOW_POLL_N:-12}
poll() {   # verify.sh phase: until it passes or the attempts run out
  local i log; log=$(mktemp)
  for i in $(seq 1 "$POLL_N"); do
    sleep "$POLL_S"
    if mission-control/verify.sh "$1" --url "$(out Url)" --secret-id "$(out SecretId)" --ssh-key "$KEY" --ssh-host "$HOST" \
         --known-hosts "$KH" --region "$REGION" ${PROFILE:+--profile "$PROFILE"} > "$log" 2>&1; then
      cat "$log"; rm -f "$log"; return 0
    fi
    echo "verify $1 not passed yet (attempt $i of $POLL_N)"
  done
  cat "$log"; rm -f "$log"; return 1
}
# The deny check probes from this host. When this host's address is in the new list, prove the deny on the entries
# that do not contain it first, then add the rest and check that this host is allowlisted (deploy/allowlist.py).
PROBE_IP=${OBENCH_PROBE_IP:-$(curl -s -m 10 https://checkip.amazonaws.com | tr -d '[:space:]')}
[ -n "$PROBE_IP" ] || { echo "cannot tell this host's public address (set OBENCH_PROBE_IP)" >&2; exit 2; }
S=$(python3 deploy/allowlist.py split "$PROBE_IP" "${CIDRS[@]}") || exit 2
OUTSIDE=$(sed -n 1p <<< "$S"); HOLDING=$(sed -n 2p <<< "$S")
if [ -n "$HOLDING" ]; then
  [ -n "$OUTSIDE" ] || { echo "every entry contains this host's address $PROBE_IP, so the deny check cannot run from here; keep the controller's /32 in the list" >&2; exit 2; }
  echo "this host ($PROBE_IP) is in $HOLDING: the denial is proven on the other entries first, then those are added"
  apply "$OUTSIDE"
  poll deny || { echo "MC-ALLOW=fail: the gate did not deny as required" >&2; exit 1; }
  apply "$JOINED"
  poll listed || { echo "MC-ALLOW=fail: this host is not allowlisted after the update" >&2; exit 1; }
else
  apply "$JOINED"
  poll deny || { echo "MC-ALLOW=fail: the gate did not deny as required" >&2; exit 1; }
fi
echo "MC-ALLOW=ok (${#CIDRS[@]} CIDR(s))"
