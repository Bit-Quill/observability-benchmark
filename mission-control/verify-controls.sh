#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Run-control checks on the commands endpoint (BRIEF section 8), from the allowlisted controller (over SSH) and from
# this host (outside the allowlist). The password and CSRF tokens are read in-process and never printed.
#   mission-control/verify-controls.sh --url URL --secret-id ID --campaign C --job J --ssh-key K --ssh-host USER@IP \
#       --known-hosts F --inbox DIR [--region R] [--round-trip]
# Checks: no credentials 401; wrong password 401; outside the allowlist 403; no or wrong CSRF token 403; a
# cross-origin POST 403 (and no CORS preflight); an action off the allowlist refused by the API, and the same
# command dropped into the engine's local inbox rejected and recorded in the audit log. --round-trip also sends hold
# then release for J through the gate and waits for both to be applied in the audit log.
set -uo pipefail
URL=""; SID=""; CAMP=""; JOB=""; KEY=""; HOST=""; KH=""; INBOX=""; REGION=${AWS_REGION:-us-west-2}; RT=0
while [ $# -gt 0 ]; do
  case $1 in --url) URL=$2; shift 2;; --secret-id) SID=$2; shift 2;; --campaign) CAMP=$2; shift 2;; --job) JOB=$2; shift 2;;
    --ssh-key) KEY=$2; shift 2;; --ssh-host) HOST=$2; shift 2;; --known-hosts) KH=$2; shift 2;; --inbox) INBOX=$2; shift 2;;
    --region) REGION=$2; shift 2;; --round-trip) RT=1; shift;; *) echo "unknown $1" >&2; exit 2;; esac
done
fails=0
pass() { echo "PASS $*"; }
fail() { echo "FAIL $*"; fails=$((fails+1)); }
c=$(curl -s -m 20 -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' -d '{}' "${URL}api/commands")
[ "$c" = 403 ] && pass "outside the allowlist, POST -> 403" || fail "outside the allowlist, POST -> $c (want 403)"
REMOTE=$(cat <<'R'
set -uo pipefail
URL=$1; SID=$2; CAMP=$3; JOB=$4; REGION=$5; INBOX=$6; RT=$7
PW=$(aws secretsmanager get-secret-value --region "$REGION" --secret-id "$SID" --query SecretString --output text)
cfg() { printf 'user = "obench:%s"\n' "$PW"; }
H="Content-Type: application/json"
code() { cfg | curl -s -m 20 -K - -o /tmp/vc.$$ -w '%{http_code}' "$@"; }
echo "nocreds $(curl -s -m 20 -o /dev/null -w '%{http_code}' -X POST -H "$H" -d '{}' "${URL}api/commands")"
echo "wrongpw $(curl -s -m 20 -o /dev/null -w '%{http_code}' -u obench:wrong-wrong-wrong -X POST -H "$H" -d '{}' "${URL}api/commands")"
TOK=$(cfg | curl -s -m 20 -K - "${URL}api/session" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["token"] if d.get("controls") else "OFF")')
echo "controls $([ "$TOK" = OFF ] && echo off || echo on)"
B='{"campaign":"'$CAMP'","action":"hold","target":"'$JOB'","params":{"reason":"control check"}}'
echo "notoken $(code -X POST -H "$H" -d "$B" "${URL}api/commands")"
echo "badtoken $(code -X POST -H "$H" -H 'X-Obench-CSRF: 1700000000.deadbeef' -d "$B" "${URL}api/commands")"
echo "crossorigin $(code -X POST -H "$H" -H "X-Obench-CSRF: $TOK" -H 'Origin: https://attacker.example' -H 'Sec-Fetch-Site: cross-site' -d "$B" "${URL}api/commands")"
echo "preflight $(code -X OPTIONS -H 'Origin: https://attacker.example' -H 'Access-Control-Request-Method: POST' "${URL}api/commands")"
echo "offlist $(code -X POST -H "$H" -H "X-Obench-CSRF: $TOK" -d '{"campaign":"'$CAMP'","action":"shell","target":"'$JOB'","params":{}}' "${URL}api/commands")"
# the same off-allowlist command handed to the engine directly (local inbox): it must be rejected and audited
N="offlist$(date +%s)"
printf '{"action":"shell","target":"%s","params":{},"nonce":"%s","requested_at":"%s"}' "$JOB" "$N" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$INBOX/.$N.tmp"
mv "$INBOX/.$N.tmp" "$INBOX/$N.json"
for i in $(seq 1 24); do sleep 5; grep -q "$N" "$INBOX/../www/audit.json" 2>/dev/null && break; done
echo "engine_offlist $(python3 -c 'import json,sys; a=json.load(open(sys.argv[1])); r=[x for x in a if (x.get("command") or {}).get("nonce")==sys.argv[2] or sys.argv[2] in str((x.get("command") or {}).get("raw",""))]; print(r[-1]["result"] if r else "missing")' "$INBOX/../www/audit.json" "$N")"
if [ "$RT" = 1 ] && [ "$TOK" != OFF ]; then
  for act in hold release; do
    P='{}'; [ $act = hold ] && P='{"reason":"control check"}'
    R=$(cfg | curl -s -m 20 -K - -X POST -H "$H" -H "X-Obench-CSRF: $TOK" -d '{"campaign":"'$CAMP'","action":"'$act'","target":"'$JOB'","params":'"$P"'}' "${URL}api/commands")
    NO=$(echo "$R" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("nonce",""))')
    res=missing
    for i in $(seq 1 30); do sleep 5
      res=$(python3 -c 'import json,sys; a=json.load(open(sys.argv[1])); r=[x for x in a if (x.get("command") or {}).get("nonce")==sys.argv[2] or sys.argv[2] in str((x.get("command") or {}).get("raw",""))]; print(r[-1]["result"] if r else "missing")' "$INBOX/../www/audit.json" "$NO" 2>/dev/null)
      [ "$res" != missing ] && break
    done
    echo "roundtrip_$act $res"
    [ $act = hold ] && sleep 70     # the engine sees the hold signal before the release is checked
  done
fi
rm -f /tmp/vc.$$; unset PW
R
)
OUT=$(ssh -F /dev/null -i "$KEY" ${OBENCH_SSH_PROXY:+-o "ProxyCommand=$OBENCH_SSH_PROXY"} -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$KH" "$HOST" \
  bash -s -- "$URL" "$SID" "$CAMP" "$JOB" "$REGION" "$INBOX" "$RT" <<< "$REMOTE")
while read -r k v; do
  case $k in
    nocreds) [ "$v" = 401 ] && pass "no credentials -> 401" || fail "no credentials -> $v";;
    wrongpw) [ "$v" = 401 ] && pass "wrong password -> 401" || fail "wrong password -> $v";;
    controls) echo "INFO controls are $v on this deployment"; CTL=$v;;
    notoken) [ "$v" = 403 ] && pass "no CSRF token -> 403" || fail "no CSRF token -> $v";;
    badtoken) [ "$v" = 403 ] && pass "wrong CSRF token -> 403" || fail "wrong CSRF token -> $v";;
    crossorigin) [ "$v" = 403 ] && pass "cross-origin POST -> 403" || fail "cross-origin POST -> $v";;
    preflight) [ "$v" != 200 ] && [ "$v" != 204 ] && pass "no CORS preflight -> $v" || fail "CORS preflight answered $v";;
    offlist) { [ "$v" = 400 ] || { [ "${CTL:-}" = off ] && [ "$v" = 403 ]; }; } && pass "off-allowlist action refused by the API -> $v" || fail "off-allowlist action -> $v";;
    engine_offlist) [ "$v" = rejected ] && pass "off-allowlist command in the inbox -> rejected and recorded in the audit log" || fail "engine off-allowlist -> $v";;
    roundtrip_hold) [ "$v" = applied ] && pass "hold through the gate -> applied (audit)" || fail "hold -> $v";;
    roundtrip_release) [ "$v" = applied ] && pass "release through the gate -> applied (audit)" || fail "release -> $v";;
  esac
done <<< "$OUT"
[ "$fails" = 0 ] && echo "VERIFY controls=ok" || echo "VERIFY controls=fail ($fails)"
[ "$fails" = 0 ]
