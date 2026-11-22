#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Mission Control gate checks. Exit 0 only when every check of the phase passes.
#   mission-control/verify.sh deny  --url URL --secret-id ID --ssh-key K --ssh-host USER@IP --known-hosts F [--region R] [--profile P] [--user U]
#   mission-control/verify.sh allow --url URL --secret-id ID --ssh-key K --ssh-host USER@IP --known-hosts F [--region R] [--user U]
#   mission-control/verify.sh listed --url URL --secret-id ID --ssh-key K --ssh-host USER@IP --known-hosts F
#   mission-control/verify.sh revoked --url URL --secret-id ID --ssh-key K --ssh-host USER@IP --known-hosts F [--region R] [--user U]
#   mission-control/verify.sh outside --url URL --secret-id ID --ssh-key K --ssh-host USER@IP --known-hosts F
# deny  (before any content is uploaded):
#   on the allowlisted host (over SSH): no credentials -> 401 with WWW-Authenticate: Basic; wrong password -> 401;
#   here (an address outside the allowlist): no credentials -> 403 from the resource policy (its explicit-deny
#   message identifies it); correct credentials -> the same 403.
# allow (after the upload): on the allowlisted host, correct credentials -> 200 on / and on /api/campaigns (the campaign list).
# listed: here, no credentials -> 401 with WWW-Authenticate: Basic, i.e. this host is now in the allowlist (used by
#   deploy/mc-allow.sh after it added an entry that contains this host's address; the deny phase ran before that).
# outside: here, no credentials -> 403 from the resource policy, one anonymous request and nothing else. The scripts
#   poll it after a change that drops this host's address, until the new list is served, before the deny phase sends
#   its requests with credentials (D-198). Exit 0 on the 403, 3 when the anonymous request got 2xx (content without
#   credentials: stop at once), else 1 (an address of the old list still gets the authorizer's 401).
# revoked: on --ssh-host, a controller whose entry was just removed (deploy/mc-hub.sh detach, D-109): no credentials
#   -> 403 from the resource policy, correct credentials -> the same 403. It proves the denial after a removal.
# The password is read in-process from Secrets Manager and handed to curl on stdin; it is never printed or put on a
# command line.
set -uo pipefail
PHASE=${1:?deny|allow|listed|revoked|outside}; shift
case "$PHASE" in deny|allow|listed|revoked|outside) ;; *) echo "phase must be deny, allow, listed, revoked or outside" >&2; exit 2;; esac
URL=""; SID=""; KEY=""; HOST=""; KH=""; REGION=${AWS_REGION:-us-west-2}; PROFILE=""; USER_=obench
while [ $# -gt 0 ]; do
  case $1 in
    --url) URL=$2; shift 2;; --secret-id) SID=$2; shift 2;; --ssh-key) KEY=$2; shift 2;; --ssh-host) HOST=$2; shift 2;;
    --known-hosts) KH=$2; shift 2;; --region) REGION=$2; shift 2;; --profile) PROFILE=$2; shift 2;; --user) USER_=$2; shift 2;;
    *) echo "unknown $1" >&2; exit 2;;
  esac
done
[ -n "$URL" ] && [ -n "$SID" ] && [ -n "$KEY" ] && [ -n "$HOST" ] && [ -n "$KH" ] || { echo "missing arguments" >&2; exit 2; }
case "$URL" in https://*/) ;; *) echo "--url must be https and end with /" >&2; exit 2;; esac
fails=0
check() {  # name expected-code got-code [header-requirement-ok]
  if [ "$2" = "$3" ] && [ "${4:-1}" = 1 ]; then echo "PASS $1 (HTTP $3)"; else echo "FAIL $1 (want $2, got $3${4:+, header ok=$4})"; fails=$((fails+1)); fi
}

REMOTE=$(cat <<'R'
set -uo pipefail
PHASE=$1; URL=$2; SID=$3; REGION=$4; U=$5
code() { sed -n 's#^HTTP/[0-9.]* \([0-9]*\).*#\1#p' "$1" | tail -1; }
h=$(mktemp); trap 'rm -f "$h"' EXIT
if [ "$PHASE" = deny ]; then
  curl -s -m 20 -o /dev/null -D "$h" "${URL}api/campaigns"
  echo "nocreds $(code "$h") $(grep -ci '^www-authenticate: basic' "$h")"
  printf 'user = "%s:%s"\n' "$U" "wrong-$(head -c 12 /dev/urandom | od -An -tx1 | tr -d ' \n')" | curl -s -m 20 -K - -o /dev/null -D "$h" "${URL}api/campaigns"
  echo "wrong $(code "$h") $(grep -ci '^www-authenticate: basic' "$h")"
elif [ "$PHASE" = revoked ]; then
  echo "rnone $(curl -s -m 20 -o "$h" -w '%{http_code}' "${URL}api/campaigns") $(grep -c 'explicit deny in a resource-based policy' "$h")"
  c=$(printf 'user = "%s:%s"\n' "$U" "$(aws secretsmanager get-secret-value --region "$REGION" --secret-id "$SID" --query SecretString --output text)" \
    | curl -s -m 20 -K - -o "$h" -w '%{http_code}' "${URL}api/campaigns")
  echo "rok $c $(grep -c 'explicit deny in a resource-based policy' "$h")"
else
  for p in "" "api/campaigns"; do
    printf 'user = "%s:%s"\n' "$U" "$(aws secretsmanager get-secret-value --region "$REGION" --secret-id "$SID" --query SecretString --output text)" \
      | curl -s -m 30 -K - -o /dev/null -D "$h" "${URL}${p}"
    echo "ok:/${p} $(code "$h") $(grep -ci '^content-security-policy:' "$h")"
  done
fi
R
)
if [ "$PHASE" = listed ]; then
  h=$(mktemp); trap 'rm -f "$h"' EXIT
  c=$(curl -s -m 20 -o /dev/null -D "$h" -w '%{http_code}' "${URL}api/campaigns")
  check "this host allowlisted, no credentials -> 401 + WWW-Authenticate: Basic" 401 "$c" \
    "$([ "$(grep -ci '^www-authenticate: basic' "$h")" -ge 1 ] && echo 1 || echo 0)"
  [ "$fails" = 0 ] && echo "VERIFY listed=ok" || echo "VERIFY listed=fail ($fails)"
  [ "$fails" = 0 ]
  exit
fi
if [ "$PHASE" = outside ]; then
  h=$(mktemp); trap 'rm -f "$h"' EXIT
  c=$(curl -s -m 20 -o "$h" -w '%{http_code}' "${URL}api/campaigns")
  check "not allowlisted, no credentials -> 403 from the allowlist" 403 "$c" \
    "$([ "$(grep -c 'explicit deny in a resource-based policy' "$h")" -ge 1 ] && echo 1 || echo 0)"
  [ "$fails" = 0 ] && { echo "VERIFY outside=ok"; exit 0; }
  echo "VERIFY outside=fail ($fails)"
  case $c in 2??) exit 3;; esac
  exit 1
fi
SSH=(ssh -F /dev/null -i "$KEY" ${OBENCH_SSH_PROXY:+-o "ProxyCommand=$OBENCH_SSH_PROXY"} -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$KH" "$HOST")
out=$("${SSH[@]}" bash -s -- "$PHASE" "$URL" "$SID" "$REGION" "$USER_" <<< "$REMOTE") || { echo "FAIL remote checks did not run"; exit 1; }
while read -r name c hdr; do
  case $name in
    nocreds) check "allowlisted, no credentials -> 401 + WWW-Authenticate: Basic" 401 "$c" "$([ "${hdr:-0}" -ge 1 ] && echo 1 || echo 0)";;
    wrong) check "allowlisted, wrong password -> 401" 401 "$c";;
    ok:*) check "allowlisted, correct credentials ${name#ok:} -> 200 (with CSP)" 200 "$c" "$([ "${hdr:-0}" -ge 1 ] && echo 1 || echo 0)";;
    rnone) check "removed host, no credentials -> 403 from the allowlist" 403 "$c" "$([ "${hdr:-0}" -ge 1 ] && echo 1 || echo 0)";;
    rok) check "removed host, correct credentials -> 403 from the allowlist" 403 "$c" "$([ "${hdr:-0}" -ge 1 ] && echo 1 || echo 0)";;
  esac
done <<< "$out"
if [ "$PHASE" = revoked ] && ! { grep -q '^rnone ' <<< "$out" && grep -q '^rok ' <<< "$out"; }; then
  echo "FAIL revoked checks did not run"; fails=$((fails+1))
fi

if [ "$PHASE" = deny ]; then
  AWS=(aws --region "$REGION"); [ -n "$PROFILE" ] && AWS+=(--profile "$PROFILE")
  h=$(mktemp); trap 'rm -f "$h"' EXIT
  # the resource policy is evaluated before the authorizer; its denial is identified by its own message
  c=$(curl -s -m 20 -o "$h" -w '%{http_code}' "${URL}api/campaigns")
  g=$(grep -c 'explicit deny in a resource-based policy' "$h")
  check "not allowlisted, no credentials -> 403 from the allowlist" 403 "$c" "$([ "$g" -ge 1 ] && echo 1 || echo 0)"
  c=$(printf 'user = "%s:%s"\n' "$USER_" "$("${AWS[@]}" secretsmanager get-secret-value --secret-id "$SID" --query SecretString --output text)" \
      | curl -s -m 20 -K - -o "$h" -w '%{http_code}' "${URL}api/campaigns")
  g=$(grep -c 'explicit deny in a resource-based policy' "$h")
  check "not allowlisted, correct credentials -> 403 from the allowlist" 403 "$c" "$([ "$g" -ge 1 ] && echo 1 || echo 0)"
fi
[ "$fails" = 0 ] && echo "VERIFY $PHASE=ok" || echo "VERIFY $PHASE=fail ($fails)"
[ "$fails" = 0 ]
