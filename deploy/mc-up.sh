#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Deploy (or update) Mission Control for one campaign, in the fixed gate order:
#   1. create/update the stack (the bucket starts empty), redeploy the API stage so the resource policy applies;
#   2. wait with anonymous requests until the new allowlist is served, then verify the denials once
#      (mission-control/verify.sh outside, then deny, D-198); on any failure stop here, nothing is uploaded;
#   3. upload the built app and install/start the publisher on the controller;
#   4. verify the correct credentials give 200 (mission-control/verify.sh allow).
# The same checks run on every deploy. The deny check probes from this host and the allowed checks run from the
# controller (--ssh-host). Behind a NAT pool this host's requests may leave through any of several addresses, so when
# the allowlist holds entries other than the controller's, the stack is first deployed with the controller's entries
# alone, the gate is proven on those, and the other entries are added at the end with deploy/mc-allow.sh
# (deploy/allowlist.py). The allowlist must contain the controller's address.
#   deploy/mc-up.sh --campaign-id ID (--cidrs-file F | --allow-cidr CIDR ...) --ttl ISO --app APP.tgz \
#       --ssh-key K --ssh-host USER@IP --known-hosts F --bindings-remote PATH --python-remote PATH \
#       [--profile P] [--region R] [--user U] [--state DIR] [--controls true|false] [--instance NAME] \
#       [--deployment D] [--keep-cidr CIDR ...]
# --controls true enables the run controls (POST /api/commands); the default false keeps the dashboard read-only.
# --instance NAME feeds this stack from an extra publisher on the controller (infra/mission-control/publisher-install.sh),
# for example to keep one dashboard URL for the campaigns of a newer controller. Such a stack is read-only: the engine
# reads its commands from its own Mission Control bucket, so --controls true is refused.
# --deployment D installs the hub publisher (D-109): campaigns under <D>-<campaign> keys, D's own index file, and
# only D's own documents cleaned first. --campaign-id hub (the account's hub stack, run by deploy/mc-hub.sh) needs it,
# since the plain publisher clears all of data/. --keep-cidr: entries kept during the deny check besides the
# controller's (the hub's other controllers).
# Prints the URL and the command a human runs to read the password; the password itself is never printed.
set -euo pipefail
for a in "$@"; do case $a in -h|--help) awk 'NR > 2 && /^#/ { sub(/^# ?/, ""); print; next } NR > 2 { exit }' "$0"; exit 0;; esac; done
cd "$(dirname "$0")/.."
ID=""; CF=""; CIDRS=(); TTL=""; APP=""; KEY=""; HOST=""; KH=""; BR=""; PYR=""; PROFILE=""; REGION=${AWS_REGION:-us-west-2}
USER_=obench; STATE=""; CONTROLS=false; INSTANCE=""; DEP=""; HELD=()
while [ $# -gt 0 ]; do
  case $1 in
    --campaign-id) ID=$2; shift 2;; --cidrs-file) CF=$2; shift 2;; --allow-cidr) CIDRS+=("$2"); shift 2;;
    --ttl) TTL=$2; shift 2;; --app) APP=$2; shift 2;; --ssh-key) KEY=$2; shift 2;; --ssh-host) HOST=$2; shift 2;;
    --known-hosts) KH=$2; shift 2;; --bindings-remote) BR=$2; shift 2;; --python-remote) PYR=$2; shift 2;;
    --profile) PROFILE=$2; shift 2;; --region) REGION=$2; shift 2;; --user) USER_=$2; shift 2;; --state) STATE=$2; shift 2;; --controls) CONTROLS=$2; shift 2;; --instance) INSTANCE=$2; shift 2;;
    --deployment) DEP=$2; shift 2;; --keep-cidr) HELD+=("$2"); shift 2;;
    *) echo "unknown $1" >&2; exit 2;;
  esac
done
for v in ID TTL APP KEY HOST KH BR PYR; do [ -n "${!v}" ] || { echo "missing --${v,,}" >&2; exit 2; }; done
case "$CONTROLS" in true|false) ;; *) echo "--controls must be true or false" >&2; exit 2;; esac
if [ -n "$INSTANCE" ]; then
  [[ $INSTANCE =~ ^[a-z0-9][a-z0-9-]{0,39}$ ]] || { echo "bad --instance $INSTANCE" >&2; exit 2; }
  [ "$CONTROLS" = false ] || { echo "--instance stacks are read-only: the engine reads commands from its own Mission Control bucket" >&2; exit 2; }
fi
if [ -n "$DEP" ]; then
  [[ $DEP =~ ^[a-z0-9]{2,21}$ ]] && [ "$DEP" != hub ] || { echo "bad --deployment $DEP (2 to 21 of a-z 0-9, no '-')" >&2; exit 2; }
  [ "$ID" = hub ] || { echo "--deployment feeds the hub: use --campaign-id hub (deploy/mc-hub.sh)" >&2; exit 2; }
fi
[ "$ID" != hub ] || [ -n "$DEP" ] || { echo "the hub needs --deployment (the plain publisher would clear all of data/)" >&2; exit 2; }
if [ -n "$CF" ]; then while read -r l; do l=${l%%#*}; l=$(echo "$l" | tr -d '[:space:]'); [ -n "$l" ] && CIDRS+=("$l"); done < "$CF"; fi
[ ${#CIDRS[@]} -gt 0 ] || { echo "no allowlist CIDR given (the allowlist is mandatory)" >&2; exit 2; }
python3 deploy/allowlist.py check "${CIDRS[@]}" || exit 2
JOINED=$(IFS=,; echo "${CIDRS[*]}")
export OBENCH_PROBE_IP=${OBENCH_PROBE_IP:-$(curl -s -m 10 https://checkip.amazonaws.com | tr -d '[:space:]' || true)}
CTL_IP=${HOST#*@}
S=$(python3 deploy/allowlist.py hold "$CTL_IP" "$(IFS=,; echo "${HELD[*]+${HELD[*]}}")" "${CIDRS[@]}") || exit 2
REST=$(sed -n 1p <<< "$S"); KEEP=$(sed -n 2p <<< "$S")
[ -n "$(python3 deploy/allowlist.py split "$CTL_IP" "${CIDRS[@]}" | sed -n 2p)" ] || { echo "the allowlist must contain the controller's address $CTL_IP: the allowed checks run from it" >&2; exit 2; }
DEPLOYED=$JOINED
if [ -n "$REST" ]; then
  DEPLOYED=$KEEP
  echo "the gate is proven on the controller's entries ($KEEP); $REST are added at the end"
fi
AWS=(aws --region "$REGION"); [ -n "$PROFILE" ] && AWS+=(--profile "$PROFILE")
STACK=obench-mc-$ID

echo "[1/4] stack $STACK (allowlist: $DEPLOYED)"
"${AWS[@]}" cloudformation deploy --stack-name "$STACK" --template-file infra/mission-control/template.yaml \
  --capabilities CAPABILITY_NAMED_IAM --no-fail-on-empty-changeset \
  --parameter-overrides "CampaignId=$ID" "AllowedCidrs=$DEPLOYED" "Ttl=$TTL" "BasicAuthUser=$USER_" "ControlsEnabled=$CONTROLS" \
  --tags Project=obench "TTL=$TTL" "Run=${ID}mc" > /dev/null
out() { "${AWS[@]}" cloudformation describe-stacks --stack-name "$STACK" --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
URL=$(out Url); API=$(out ApiId); BUCKET=$(out Bucket); SID=$(out SecretId); PWCMD=$(out PasswordCommand)
"${AWS[@]}" apigateway create-deployment --rest-api-id "$API" --stage-name mc \
  --description "mc-up $(date -u +%Y-%m-%dT%H:%M:%SZ): apply the current resource policy" > /dev/null
[ -n "$STATE" ] && mkdir -p "$STATE" && printf 'URL=%s\nSTACK=%s\nBUCKET=%s\nSECRET_ID=%s\n' "$URL" "$STACK" "$BUCKET" "$SID" > "$STATE/mc.env"

echo "[2/4] gate checks before any upload"
V=(mission-control/verify.sh --url "$URL" --secret-id "$SID" --ssh-key "$KEY" --ssh-host "$HOST" --known-hosts "$KH" --region "$REGION" --user "$USER_")
# The deny proof runs once (D-198). The new resource policy is served some time after the stage deployment (30 s was
# not always enough), and until then the old one is: on an attach the old list still holds this host's address, so
# a request with credentials from here could get 200. So first this host sends anonymous requests only (an address
# of the old list gets the authorizer's 401 and no content) until MC_GATE_SETTLE_PASSES of them in a row (default 3,
# one every MC_GATE_POLL_S = 10 s, at most MC_GATE_POLL_N = 18) get the resource policy's 403; then the proof sends
# its requests, credentials included. A proof that fails after that is a refusal for the operator to look at.
GATE_S=${MC_GATE_POLL_S:-10}; GATE_N=${MC_GATE_POLL_N:-18}; GATE_K=${MC_GATE_SETTLE_PASSES:-3}
settle() {   # $@: verify.sh arguments after the phase. 0: served; 3: an anonymous request got content; 1: not served
  local i n=0 rc log; log=$(mktemp)
  for i in $(seq 1 "$GATE_N"); do
    sleep "$GATE_S"
    rc=0; mission-control/verify.sh outside "$@" > "$log" 2>&1 || rc=$?
    if [ "$rc" = 0 ]; then
      n=$((n + 1))
      if [ "$n" -ge "$GATE_K" ]; then
        echo "the new allowlist is served: $n anonymous probes in a row got its 403"; rm -f "$log"; return 0
      fi
    elif [ "$rc" = 3 ]; then
      cat "$log"; rm -f "$log"; return 3
    else
      n=0
      echo "the new allowlist is not served yet: anonymous probe $i of $GATE_N got HTTP $(sed -n 's/.*(want 403, got \([0-9]*\).*/\1/p' "$log")"
    fi
  done
  cat "$log"; rm -f "$log"; return 1
}
rc=0; settle "${V[@]:1}" || rc=$?
case $rc in
  0) ;;
  3) echo "MC-UP=refused: an anonymous request from this host got content, the gate is open; nothing was uploaded" >&2; exit 1;;
  *) echo "MC-UP=refused: this host was still not denied after $GATE_N anonymous probes; nothing was uploaded" >&2; exit 1;;
esac
"${V[0]}" deny "${V[@]:1}" ${PROFILE:+--profile "$PROFILE"} || {
  echo "MC-UP=refused: the gate's first denial proof failed after the new allowlist was served; nothing was uploaded." \
    "It is not retried: look at the checks above before running the command again" >&2; exit 1; }

echo "[3/4] upload the app and start the publisher"
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
tar -xzf "$APP" -C "$T"
[ -f "$T/index.html" ] || { echo "app archive has no index.html" >&2; exit 1; }
"${AWS[@]}" s3 sync "$T/" "s3://$BUCKET/app/" --delete --sse AES256 --only-show-errors
SCP=(scp -F /dev/null -i "$KEY" ${OBENCH_SSH_PROXY:+-o "ProxyCommand=$OBENCH_SSH_PROXY"} -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$KH")
SSH=(ssh -F /dev/null -i "$KEY" ${OBENCH_SSH_PROXY:+-o "ProxyCommand=$OBENCH_SSH_PROXY"} -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$KH" "$HOST")
"${SCP[@]}" harness/obench/mc/publish.py "$HOST":/tmp/obench-mc-publish.py
"${SCP[@]}" harness/obench/mc/explain.py "$HOST":/tmp/obench-mc-explain.py
"${SCP[@]}" harness/obench/mc/truthcheck.py "$HOST":/tmp/obench-mc-truthcheck.py
"${SCP[@]}" harness/obench/mc/tunnel_server.py "$HOST":/tmp/obench-mc-tunnel_server.py
"${SCP[@]}" "$APP" "$HOST":/tmp/obench-mc-app.tgz
"${SCP[@]}" harness/obench/campaign/status.py "$HOST":/tmp/obench-mc-campaign_status.py
# the obench modules publish.py imports, as the package obench_mc_lib (D-192)
python3 tools/mc_publisher_lib.py "$T/obench-mc-lib.tgz" > /dev/null
"${SCP[@]}" "$T/obench-mc-lib.tgz" "$HOST":/tmp/obench-mc-lib.tgz
# explanations from the repository (the workloads-appendix generator; it refuses environment identifiers)
python3 tools/workloads_appendix.py --json "$T/explain-static.json" > /dev/null
"${SCP[@]}" "$T/explain-static.json" "$HOST":/tmp/obench-mc-explain-static.json
# ssh joins its arguments into one command line, so an empty argument would vanish and shift the ones after it:
# empty optional values travel as "-"
"${SSH[@]}" bash -s -- "$BUCKET" "$BR" "$PYR" "$URL" "$SID" "$REGION" "${INSTANCE:--}" "${DEP:--}" < infra/mission-control/publisher-install.sh
sleep "${MC_UP_PUBLISH_WAIT_S:-75}"   # first publisher cycle

echo "[4/4] correct credentials from the allowlisted host"
"${V[0]}" allow "${V[@]:1}" || { echo "MC-UP=fail: correct credentials did not get 200" >&2; exit 1; }
if [ -n "$REST" ]; then
  echo "adding the other entries: $REST"
  tr ',' '\n' <<< "$JOINED" > "$T/cidrs"
  KA=(); for c in ${HELD[@]+"${HELD[@]}"}; do KA+=(--keep-cidr "$c"); done
  deploy/mc-allow.sh --campaign-id "$ID" --cidrs-file "$T/cidrs" --ssh-key "$KEY" --ssh-host "$HOST" --known-hosts "$KH" \
    --region "$REGION" ${PROFILE:+--profile "$PROFILE"} ${KA[@]+"${KA[@]}"} || { echo "MC-UP=fail: adding $REST failed" >&2; exit 1; }
fi
echo "MC-UP=ok"
echo "URL=$URL"
echo "User: $USER_. Read the password yourself with: $PWCMD${PROFILE:+ --profile $PROFILE}"
