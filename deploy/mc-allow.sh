#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Update the Mission Control allowlist from a file (one IPv4 CIDR per line, '#' comments) and re-run the gate checks.
# Content already uploaded stays; if the denials no longer hold, the script fails loudly so the operator can act.
#   deploy/mc-allow.sh --campaign-id ID --cidrs-file F --ssh-key K --ssh-host USER@IP --known-hosts F [--profile P] [--region R]
#       [--keep-cidr CIDR ...]
#   deploy/mc-allow.sh --campaign-id ID --cidrs-file F --ssh-key K --removed-host USER@IP --known-hosts F [--profile P] [--region R]
# --keep-cidr: entries kept during the deny check besides the controller's (the hub's other controllers, D-109).
# --removed-host: the list no longer holds that controller's address; after the update the denial is proven from that
# controller (mission-control/verify.sh revoked: 403 with and without credentials).
set -euo pipefail
for a in "$@"; do case $a in -h|--help) awk 'NR > 2 && /^#/ { sub(/^# ?/, ""); print; next } NR > 2 { exit }' "$0"; exit 0;; esac; done
cd "$(dirname "$0")/.."
ID=""; CF=""; KEY=""; HOST=""; KH=""; PROFILE=""; REGION=${AWS_REGION:-us-west-2}; HELD=(); REMOVED=""
while [ $# -gt 0 ]; do
  case $1 in
    --campaign-id) ID=$2; shift 2;; --cidrs-file) CF=$2; shift 2;; --ssh-key) KEY=$2; shift 2;; --ssh-host) HOST=$2; shift 2;;
    --known-hosts) KH=$2; shift 2;; --profile) PROFILE=$2; shift 2;; --region) REGION=$2; shift 2;;
    --keep-cidr) HELD+=("$2"); shift 2;; --removed-host) REMOVED=$2; shift 2;; *) echo "unknown $1" >&2; exit 2;;
  esac
done
[ -n "$ID" ] && [ -n "$CF" ] && [ -n "$KEY" ] && { [ -n "$HOST" ] || [ -n "$REMOVED" ]; } && [ -n "$KH" ] || { echo "missing arguments" >&2; exit 2; }
[ -z "$HOST" ] || [ -z "$REMOVED" ] || { echo "--ssh-host and --removed-host exclude each other" >&2; exit 2; }
CIDRS=(); while read -r l; do l=${l%%#*}; l=$(echo "$l" | tr -d '[:space:]'); [ -n "$l" ] && CIDRS+=("$l"); done < "$CF"
[ ${#CIDRS[@]} -gt 0 ] || { echo "the allowlist file is empty (the allowlist is mandatory)" >&2; exit 2; }
python3 deploy/allowlist.py check "${CIDRS[@]}" || exit 2
JOINED=$(IFS=,; echo "${CIDRS[*]}")
AWS=(aws --region "$REGION"); [ -n "$PROFILE" ] && AWS+=(--profile "$PROFILE")
STACK=obench-mc-$ID
ERR=$(mktemp); trap 'rm -f "$ERR"' EXIT
out() { "${AWS[@]}" cloudformation describe-stacks --stack-name "$STACK" --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
apply() {   # comma-separated CIDRs: update the stack's allowlist, then redeploy the API stage so the policy applies
  if "${AWS[@]}" cloudformation update-stack --stack-name "$STACK" --use-previous-template --capabilities CAPABILITY_NAMED_IAM \
    --parameters "ParameterKey=AllowedCidrs,ParameterValue='$1'" ParameterKey=CampaignId,UsePreviousValue=true \
    ParameterKey=Ttl,UsePreviousValue=true ParameterKey=BasicAuthUser,UsePreviousValue=true ParameterKey=RateLimit,UsePreviousValue=true ParameterKey=ControlsEnabled,UsePreviousValue=true \
    > /dev/null 2> "$ERR"; then
    "${AWS[@]}" cloudformation wait stack-update-complete --stack-name "$STACK" 2> /dev/null || true
  elif ! grep -q "No updates are to be performed" "$ERR"; then
    cat "$ERR" >&2; exit 1
  fi   # no update started: waiting for one would block until the waiter gives up (about an hour)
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
# The deny check probes from this host, and the allowed checks run from the controller (--ssh-host). This host's
# address cannot be told reliably (behind a NAT pool each request may leave through another address), so the denial
# is proven on the controller's entries alone; the other entries are added afterwards. When this host's address
# (https://checkip.amazonaws.com, or OBENCH_PROBE_IP) is in the final list, the script checks that it is allowlisted.
PROBE_IP=${OBENCH_PROBE_IP:-$(curl -s -m 10 https://checkip.amazonaws.com | tr -d '[:space:]' || true)}
LISTED=""
if [ -n "$PROBE_IP" ]; then LISTED=$(python3 deploy/allowlist.py split "$PROBE_IP" "${CIDRS[@]}" | sed -n 2p) || exit 2; fi
if [ -n "$REMOVED" ]; then
  RIP=${REMOVED#*@}
  S=$(python3 deploy/allowlist.py split "$RIP" "${CIDRS[@]}") || exit 2
  [ -z "$(sed -n 2p <<< "$S")" ] || { echo "the list still contains the removed host's address $RIP" >&2; exit 2; }
  echo "removing $RIP: the denial is proven from it after the update"
  apply "$JOINED"
  HOST=$REMOVED
  poll revoked || { echo "MC-ALLOW=fail: the removed host $RIP is not denied" >&2; exit 1; }
  if [ -n "$LISTED" ]; then
    poll listed || { echo "MC-ALLOW=fail: this host ($PROBE_IP) is not allowlisted after the update" >&2; exit 1; }
  fi
  echo "MC-ALLOW=ok (${#CIDRS[@]} CIDR(s), $RIP removed)"
  exit 0
fi
CTL_IP=${HOST#*@}
S=$(python3 deploy/allowlist.py hold "$CTL_IP" "$(IFS=,; echo "${HELD[*]+${HELD[*]}}")" "${CIDRS[@]}") || exit 2
REST=$(sed -n 1p <<< "$S"); KEEP=$(sed -n 2p <<< "$S")
[ -n "$(python3 deploy/allowlist.py split "$CTL_IP" "${CIDRS[@]}" | sed -n 2p)" ] || {
  echo "the allowlist must contain the controller's address $CTL_IP: the allowed checks run from it" >&2; exit 2; }
if [ -n "$REST" ]; then
  echo "the denial is proven on the controller's entries ($KEEP) first, then $REST are added"
  apply "$KEEP"
  poll deny || { echo "MC-ALLOW=fail: the gate did not deny as required" >&2; exit 1; }
  apply "$JOINED"
  if [ -n "$LISTED" ]; then
    poll listed || { echo "MC-ALLOW=fail: this host ($PROBE_IP) is not allowlisted after the update" >&2; exit 1; }
  fi
else
  apply "$JOINED"
  poll deny || { echo "MC-ALLOW=fail: the gate did not deny as required" >&2; exit 1; }
fi
echo "MC-ALLOW=ok (${#CIDRS[@]} CIDR(s))"
