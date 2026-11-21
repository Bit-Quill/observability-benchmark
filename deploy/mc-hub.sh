#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# The account's Mission Control hub (D-109): one long-lived stack, obench-mc-hub, per account (its bucket and role names
# carry the account, not the region), that every deployment's publisher feeds. Each campaign is published under its
# key <deployment>-<campaign>, so past and current runs of every deployment are switched in the same dashboard. The
# hub keeps the mandatory IP allowlist plus HTTP Basic, and every allowlist change proves the denial again
# (deploy/mc-up.sh, deploy/mc-allow.sh). deploy/down.sh never deletes the hub; `down` here is its own explicit command.
#   deploy/mc-hub.sh attach --deployment D --ssh-key K --ssh-host USER@IP --known-hosts F --bindings-remote P \
#       --python-remote P [--app APP.tgz] [--ttl ISO] [--controls true|false] [--allow-cidr CIDR ...]
#     Creates the hub when it is missing (--app is then required), else updates it with the repository's template;
#     adds the controller's address (and each --allow-cidr as an operator entry) to the allowlist; installs the hub
#     publisher and truth check on the controller in place of its own publisher (the engine is not touched). The
#     denial is proven on the controllers' entries before the operator entries are added. An existing hub keeps its
#     app (read from its bucket), TTL and controls setting unless they are given.
#   deploy/mc-hub.sh allow (--add CIDR | --remove CIDR) ... --ssh-key K --ssh-host USER@IP --known-hosts F
#     Adds or removes operator entries (IPv4, /24 or narrower). --ssh-host is any controller attached to the hub; on
#     a closed hub (below), a host whose address is on the new list and is not the host this runs on (the allowed
#     checks run from it, the deny check from here). An addition reopens a closed hub.
#   deploy/mc-hub.sh backfill --deployment D --ssh-key K --ssh-host USER@IP --known-hosts F --bindings-remote P \
#       --python-remote P [--final]
#     One publish from an existing controller into the hub, run from a temporary directory at the lowest CPU and IO
#     priority: nothing on the controller is installed, stopped or changed, and its address is not allowlisted.
#     --final marks the deployment's campaigns ended.
#   deploy/mc-hub.sh detach --deployment D --ssh-key K --ssh-host USER@IP --known-hosts F --bindings-remote P \
#       --python-remote P
#     The end of a deployment (deploy/down.sh): stops the hub publisher and truth check on the controller, publishes
#     once more with every campaign ended (the documents and reports stay in the hub, frozen), then removes the
#     controller's address from the allowlist and proves from that controller that it is denied. When that was the
#     last entry, the hub is closed: the allowlist (mandatory) holds only 192.0.2.1/32, from the never-routed
#     documentation range TEST-NET-1 (RFC 5737), so nobody can reach the hub until `allow --add` or `attach` adds an
#     entry, which drops the placeholder.
#   deploy/mc-hub.sh forget --deployment D --confirm D
#     Deletes an ended deployment's documents and index file from the hub (to reuse its deployment id).
#   deploy/mc-hub.sh status
#     URL, controls, TTL, allowlist and every deployment's index (final or not, generated, campaign states).
#   deploy/mc-hub.sh down --confirm obench-mc-hub [--force]
#     Deletes the hub and everything in it; refused while a deployment that has not ended feeds it, unless --force.
# Common options: [--profile P] [--region R]. The password is never printed; the command to read it is.
# attach, allow and detach hold admin/allowlist.lock in the hub bucket while they change the allowlist and write
# admin/allowlist.txt only over the version they read (the AWS CLI needs `s3api put-object --if-match`). They wait up
# to MC_HUB_LOCK_WAIT_S (default 1800) for another holder; a lock left by a killed command is deleted by hand.
set -euo pipefail
for a in "$@"; do case $a in -h|--help) awk 'NR > 2 && /^#/ { sub(/^# ?/, ""); print; next } NR > 2 { exit }' "$0"; exit 0;; esac; done
cd "$(dirname "$0")/.."
CMD=${1:-}; [ $# -gt 0 ] && shift
DEP=""; KEY=""; HOST=""; KH=""; BR=""; PYR=""; APP=""; TTL=""; CONTROLS=""; PROFILE=""; REGION=${AWS_REGION:-us-west-2}
EXTRA=(); ADD=(); DEL=(); FINAL=""; CONFIRM=""; FORCE=""
while [ $# -gt 0 ]; do
  case $1 in
    --deployment) DEP=$2; shift 2;; --ssh-key) KEY=$2; shift 2;; --ssh-host) HOST=$2; shift 2;;
    --known-hosts) KH=$2; shift 2;; --bindings-remote) BR=$2; shift 2;; --python-remote) PYR=$2; shift 2;;
    --app) APP=$2; shift 2;; --ttl) TTL=$2; shift 2;; --controls) CONTROLS=$2; shift 2;;
    --allow-cidr) EXTRA+=("$2"); shift 2;; --add) ADD+=("$2"); shift 2;; --remove) DEL+=("$2"); shift 2;;
    --final) FINAL=--final; shift;; --confirm) CONFIRM=$2; shift 2;; --force) FORCE=1; shift;;
    --profile) PROFILE=$2; shift 2;; --region) REGION=$2; shift 2;;
    *) echo "unknown $1" >&2; exit 2;;
  esac
done
STACK=obench-mc-hub
AWS=(aws --region "$REGION"); [ -n "$PROFILE" ] && AWS+=(--profile "$PROFILE")
T=$(mktemp -d); LOCKED=""
trap '[ -z "$LOCKED" ] || unlock; rm -rf "$T"' EXIT
need() { for v in "$@"; do n=${v%%:*}; [ -n "${!n}" ] || { echo "missing --${v#*:}" >&2; exit 2; }; done; }
# A hub deployment id has no '-': the key <deployment>-<campaign> is split at its first '-' (campaign ids have '-').
dep_ok() { [[ $DEP =~ ^[a-z0-9]{2,21}$ ]] && [ "$DEP" != hub ] || { echo "bad --deployment $DEP (2 to 21 of a-z 0-9, no '-', not hub)" >&2; exit 2; }; }
exists() { "${AWS[@]}" cloudformation describe-stacks --stack-name "$STACK" > /dev/null 2>&1; }
out() { "${AWS[@]}" cloudformation describe-stacks --stack-name "$STACK" --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
param() { "${AWS[@]}" cloudformation describe-stacks --stack-name "$STACK" --query "Stacks[0].Parameters[?ParameterKey=='$1'].ParameterValue" --output text; }
SCP=(scp -F /dev/null -i "$KEY" ${OBENCH_SSH_PROXY:+-o "ProxyCommand=$OBENCH_SSH_PROXY"} -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$KH")
SSH=(ssh -F /dev/null -i "$KEY" ${OBENCH_SSH_PROXY:+-o "ProxyCommand=$OBENCH_SSH_PROXY"} -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$KH" "$HOST")

# The hub's allowlist with each entry's kind ("CIDR # controller D" or "CIDR # operator") is kept in the hub bucket
# (admin/allowlist.txt, read by no Lambda) and written after each change has passed its checks; while a change is
# proven the stack holds fewer entries, so the stack parameter is used only when the file does not exist yet.
# Two commands that read and write the list at once would drop each other's entries, a live controller's included
# (D-109 (4)): the lock serialises them and the conditional write catches a writer that does not take it.
LOCK_S=${MC_HUB_LOCK_POLL_S:-30}; LOCK_WAIT=${MC_HUB_LOCK_WAIT_S:-1800}
lock() {   # $1: bucket
  local waited=0
  printf '{"by": "%s", "pid": %s, "command": "%s", "at": "%s"}\n' "$(hostname)" $$ "$CMD" \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$T/lock.json"
  until "${AWS[@]}" s3api put-object --bucket "$1" --key admin/allowlist.lock --body "$T/lock.json" \
      --if-none-match '*' --server-side-encryption AES256 > /dev/null 2> "$T/lock.err"; do
    if grep -q "Unknown options" "$T/lock.err"; then
      echo "this AWS CLI has no S3 conditional writes (s3api put-object --if-none-match, --if-match): update it" >&2
      exit 1
    fi
    grep -Eq "PreconditionFailed|ConditionalRequestConflict" "$T/lock.err" || { cat "$T/lock.err" >&2; exit 1; }
    if [ "$waited" -ge "$LOCK_WAIT" ]; then
      echo "the hub allowlist is locked by another command: $("${AWS[@]}" s3 cp "s3://$1/admin/allowlist.lock" - \
        2> /dev/null || echo '?'); when that command no longer runs, delete s3://$1/admin/allowlist.lock" >&2
      exit 1
    fi
    sleep "$LOCK_S"; waited=$((waited + LOCK_S))
  done
  LOCKED=$1
}
unlock() {
  "${AWS[@]}" s3api delete-object --bucket "$LOCKED" --key admin/allowlist.lock > /dev/null || true
  LOCKED=""
}
load_list() {   # -> $T/list.txt and $T/etag (the version read; empty when there is no file)
  : > "$T/list.txt"; : > "$T/etag"
  if "${AWS[@]}" s3api get-object --bucket "$1" --key admin/allowlist.txt "$T/list.txt" --query ETag --output text \
      > "$T/etag" 2> /dev/null; then
    return
  fi
  : > "$T/list.txt"; : > "$T/etag"
  for c in $(param AllowedCidrs | tr ',' ' '); do echo "$c # operator" >> "$T/list.txt"; done
}
save_list() {   # $1: bucket. Refused when the file is no longer the version load_list read.
  local cond=(--if-none-match '*')
  [ ! -s "$T/etag" ] || cond=(--if-match "$(cat "$T/etag")")
  if ! "${AWS[@]}" s3api put-object --bucket "$1" --key admin/allowlist.txt --body "$T/list.txt" \
      --server-side-encryption AES256 "${cond[@]}" --query ETag --output text > "$T/etag.new" 2> "$T/save.err"; then
    cat "$T/save.err" >&2
    echo "admin/allowlist.txt was changed by another command while this one ran (it did not hold the lock): the" \
      "stack's allowlist is this command's; compare it with deploy/mc-hub.sh status and run allow again" >&2
    exit 1
  fi
  mv "$T/etag.new" "$T/etag"
}
cidrs() { awk '{print $1}' "$T/list.txt"; }
controllers_but() { awk -v me="$1" '$3 == "controller" && $1 != me {print $1}' "$T/list.txt"; }

publish_once() {   # $1: --final or empty. One publish from a temporary directory on the controller.
  local R
  python3 tools/workloads_appendix.py --json "$T/explain-static.json" > /dev/null
  R=$("${SSH[@]}" "mktemp -d")
  [[ $R =~ ^/[A-Za-z0-9._/-]+$ ]] || { echo "unexpected temporary directory on the controller: $R" >&2; exit 1; }
  for f in publish explain truthcheck; do "${SCP[@]}" "harness/obench/mc/$f.py" "$HOST:$R/$f.py" > /dev/null; done
  "${SCP[@]}" harness/obench/campaign/status.py "$HOST:$R/campaign_status.py" > /dev/null
  "${SCP[@]}" "$T/explain-static.json" "$HOST:$R/explain-static.json" > /dev/null
  python3 tools/mc_publisher_lib.py "$T/obench-mc-lib.tgz" > /dev/null    # obench_mc_lib (D-192)
  "${SCP[@]}" "$T/obench-mc-lib.tgz" "$HOST:$R/obench-mc-lib.tgz" > /dev/null
  "${SSH[@]}" bash -s -- "$R" "$PYR" "$BR" "$BUCKET" "$DEP" "$1" <<'R'
set -u
R=$1; PY=$2; B=$3; BUCKET=$4; DEP=$5; FINAL=${6:-}
cd "$R" && tar -xzf "$R/obench-mc-lib.tgz" -C "$R" && \
  nice -n 19 ionice -c3 "$PY" "$R/publish.py" --bindings "$B" --bucket "$BUCKET" --deployment "$DEP" \
  --out "$R/out" --explain-static "$R/explain-static.json" --once $FINAL > "$R/publish.log" 2>&1
rc=$?
tail -c 2000 "$R/publish.log"
rm -rf "$R"
exit $rc
R
}

case "$CMD" in
  attach)
    need DEP:deployment KEY:ssh-key HOST:ssh-host KH:known-hosts BR:bindings-remote PYR:python-remote; dep_ok
    CTL_IP=${HOST#*@}
    if exists; then
      BUCKET=$(out Bucket)
      TTL=${TTL:-$(param Ttl)}; CONTROLS=${CONTROLS:-$(param ControlsEnabled)}
      if [ -z "$APP" ]; then   # the hub's own app, as uploaded by the last attach
        mkdir -p "$T/app" && "${AWS[@]}" s3 sync "s3://$BUCKET/app/" "$T/app/" --only-show-errors
        [ -f "$T/app/index.html" ] || { echo "the hub bucket has no app: pass --app" >&2; exit 1; }
        tar -czf "$T/app.tgz" -C "$T/app" . && APP=$T/app.tgz
      fi
      lock "$BUCKET"; load_list "$BUCKET"
    else
      [ -n "$APP" ] || { echo "the hub does not exist yet: --app is required to create it" >&2; exit 2; }
      TTL=${TTL:-$(python3 -c 'import datetime as d; print((d.datetime.now(d.timezone.utc) + d.timedelta(days=180)).strftime("%Y-%m-%dT%H:%M:%SZ"))')}
      CONTROLS=${CONTROLS:-false}
      BUCKET=""; : > "$T/list.txt"
      echo "creating the hub $STACK (TTL $TTL, controls $CONTROLS)"
    fi
    EA=(--controller "$DEP" "$CTL_IP/32"); for c in ${EXTRA[@]+"${EXTRA[@]}"}; do EA+=(--operator "$c"); done
    python3 deploy/allowlist.py edit "$T/list.txt" "${EA[@]}" > /dev/null || exit 2
    cidrs > "$T/cidrs"
    KA=(); for c in $(controllers_but "$CTL_IP/32"); do KA+=(--keep-cidr "$c"); done
    bash deploy/mc-up.sh --campaign-id hub --deployment "$DEP" --cidrs-file "$T/cidrs" --ttl "$TTL" --app "$APP" \
      --ssh-key "$KEY" --ssh-host "$HOST" --known-hosts "$KH" --bindings-remote "$BR" --python-remote "$PYR" \
      --region "$REGION" --controls "$CONTROLS" ${PROFILE:+--profile "$PROFILE"} ${KA[@]+"${KA[@]}"}
    save_list "$(out Bucket)"
    echo "MC-HUB=ok attached $DEP"
    echo "URL=$(out Url)"
    echo "Read the password yourself with: $(out PasswordCommand)${PROFILE:+ --profile $PROFILE}"
    ;;
  allow)
    need KEY:ssh-key HOST:ssh-host KH:known-hosts
    [ ${#ADD[@]} -gt 0 ] || [ ${#DEL[@]} -gt 0 ] || { echo "nothing to change: --add or --remove" >&2; exit 2; }
    exists || { echo "the hub does not exist" >&2; exit 1; }
    BUCKET=$(out Bucket); lock "$BUCKET"; load_list "$BUCKET"
    EA=(); for c in ${ADD[@]+"${ADD[@]}"}; do EA+=(--operator "$c"); done; for c in ${DEL[@]+"${DEL[@]}"}; do EA+=(--remove "$c"); done
    python3 deploy/allowlist.py edit "$T/list.txt" "${EA[@]}" > /dev/null || exit 2
    [ -s "$T/list.txt" ] || { echo "the allowlist would be empty (it is mandatory)" >&2; exit 2; }
    cidrs > "$T/cidrs"
    CTL_IP=${HOST#*@}
    KA=(); for c in $(controllers_but "$CTL_IP/32"); do KA+=(--keep-cidr "$c"); done
    bash deploy/mc-allow.sh --campaign-id hub --cidrs-file "$T/cidrs" --ssh-key "$KEY" --ssh-host "$HOST" --known-hosts "$KH" \
      --region "$REGION" ${PROFILE:+--profile "$PROFILE"} ${KA[@]+"${KA[@]}"}
    save_list "$BUCKET"
    echo "MC-HUB=ok allowlist: $(cidrs | paste -sd, -)"
    ;;
  backfill)
    need DEP:deployment KEY:ssh-key HOST:ssh-host KH:known-hosts BR:bindings-remote PYR:python-remote; dep_ok
    exists || { echo "the hub does not exist: create it with attach" >&2; exit 1; }
    BUCKET=$(out Bucket)
    publish_once "$FINAL"
    echo "MC-HUB=ok backfilled $DEP${FINAL:+ (final: its campaigns are ended)}"
    ;;
  detach)
    need DEP:deployment KEY:ssh-key HOST:ssh-host KH:known-hosts BR:bindings-remote PYR:python-remote; dep_ok
    exists || { echo "the hub does not exist" >&2; exit 1; }
    BUCKET=$(out Bucket); CTL_IP=${HOST#*@}
    echo "[1/3] stop the hub publisher and truth check on $CTL_IP"
    "${SSH[@]}" "sudo systemctl disable --now obench-mc-publisher.service obench-mc-truth.timer > /dev/null 2>&1; \
      sudo systemctl stop obench-mc-truth.service > /dev/null 2>&1; true"
    echo "[2/3] final publish: every campaign of $DEP ended, documents frozen in the hub"
    publish_once --final
    echo "[3/3] remove $CTL_IP/32 from the allowlist"
    lock "$BUCKET"; load_list "$BUCKET"
    if ! cidrs | grep -qx "$CTL_IP/32"; then
      echo "$CTL_IP/32 is not on the allowlist"
    else
      python3 deploy/allowlist.py edit "$T/list.txt" --remove "$CTL_IP/32" --close > /dev/null || exit 2
      CLOSED=$(awk '$3 == "closed" {print $1}' "$T/list.txt")
      [ -z "$CLOSED" ] || echo "$CTL_IP/32 is the last entry: the hub is closed (its allowlist holds only $CLOSED)"
      cidrs > "$T/cidrs"
      bash deploy/mc-allow.sh --campaign-id hub --cidrs-file "$T/cidrs" --ssh-key "$KEY" --removed-host "$HOST" \
        --known-hosts "$KH" --region "$REGION" ${PROFILE:+--profile "$PROFILE"}
      save_list "$BUCKET"
      if [ -n "$CLOSED" ]; then
        echo "the hub is closed: its allowlist holds only $CLOSED (TEST-NET-1, RFC 5737, never routed), so nobody can" \
          "reach it. Reopen it with: deploy/mc-hub.sh allow --add <your /32> [--add <H>/32] --ssh-key K" \
          "--ssh-host USER@<H> --known-hosts F --region $REGION${PROFILE:+ --profile $PROFILE}, where H is a host" \
          "you reach over SSH whose address is on the new list and is not this host; attaching a controller" \
          "(deploy/up.sh) reopens it too"
      fi
    fi
    echo "MC-HUB=ok detached $DEP"
    ;;
  forget)
    need DEP:deployment; dep_ok
    [ "$CONFIRM" = "$DEP" ] || { echo "forget deletes $DEP's documents from the hub: pass --confirm $DEP" >&2; exit 2; }
    exists || { echo "the hub does not exist" >&2; exit 1; }
    BUCKET=$(out Bucket)
    "${AWS[@]}" s3 cp "s3://$BUCKET/data/index/$DEP.json" "$T/idx.json" --only-show-errors || { echo "no index for $DEP" >&2; exit 1; }
    KEYS=$(python3 - "$T/idx.json" "$DEP" "$FORCE" <<'PY'
import json, re, sys
d = json.load(open(sys.argv[1]))
if not d.get("final") and not sys.argv[3]:
    sys.exit("deployment %s still feeds the hub (its index is not final): detach it first, or pass --force" % sys.argv[2])
for r in d.get("campaigns") or []:
    k = str(r.get("id"))
    if re.match(r"^[a-z0-9][a-z0-9-]{0,39}$", k) and k.startswith(sys.argv[2] + "-"):
        print(k)
PY
)
    for k in $KEYS; do "${AWS[@]}" s3 rm "s3://$BUCKET/data/$k/" --recursive --only-show-errors; done
    "${AWS[@]}" s3 rm "s3://$BUCKET/data/index/$DEP.json" --only-show-errors
    echo "MC-HUB=ok forgot $DEP ($(wc -w <<< "$KEYS") campaign(s))"
    ;;
  status)
    exists || { echo "the hub does not exist"; exit 0; }
    BUCKET=$(out Bucket); load_list "$BUCKET"
    echo "URL=$(out Url)"; echo "controls=$(param ControlsEnabled) ttl=$(param Ttl)"
    echo "allowlist (stack now): $(param AllowedCidrs)"; echo "allowlist (kept):"; sed 's/^/  /' "$T/list.txt"
    if grep -q ' # closed$' "$T/list.txt"; then echo "the hub is closed (no controller or operator entry): reopen it with allow --add"; fi
    mkdir -p "$T/idx" && "${AWS[@]}" s3 sync "s3://$BUCKET/data/index/" "$T/idx/" --only-show-errors
    python3 - "$T/idx" <<'PY'
import json, pathlib, sys
for f in sorted(pathlib.Path(sys.argv[1]).glob("*.json")):
    try:
        d = json.loads(f.read_text())
    except ValueError:
        print("%s: unreadable" % f.stem)
        continue
    rows = ", ".join("%s %s" % (r.get("campaign") or r.get("id"), r.get("status")) for r in d.get("campaigns") or [])
    print("%s: %s, generated %s: %s" % (f.stem, "final" if d.get("final") else "live", d.get("generated"), rows or "-"))
PY
    ;;
  down)
    [ "$CONFIRM" = "$STACK" ] || { echo "down deletes the hub and every past run in it: pass --confirm $STACK" >&2; exit 2; }
    if exists; then
      BUCKET=$(out Bucket)
      mkdir -p "$T/idx" && "${AWS[@]}" s3 sync "s3://$BUCKET/data/index/" "$T/idx/" --only-show-errors
      LIVE=$(python3 -c 'import json, pathlib, sys; print(" ".join(f.stem for f in sorted(pathlib.Path(sys.argv[1]).glob("*.json")) if not json.loads(f.read_text() or "{}").get("final")))' "$T/idx")
      [ -z "$LIVE" ] || [ -n "$FORCE" ] || { echo "deployments still feed the hub: $LIVE (detach them, or pass --force)" >&2; exit 1; }
      "${AWS[@]}" s3 rm "s3://$BUCKET/" --recursive --only-show-errors
      "${AWS[@]}" cloudformation delete-stack --stack-name "$STACK"
      "${AWS[@]}" cloudformation wait stack-delete-complete --stack-name "$STACK"
    fi
    for s in basic csrf; do
      "${AWS[@]}" secretsmanager delete-secret --secret-id "obench-mc-hub-$s" --force-delete-without-recovery > /dev/null 2>&1 || true
    done
    echo "MC-HUB=ok deleted $STACK"
    ;;
  *) echo "usage: deploy/mc-hub.sh attach|allow|backfill|detach|forget|status|down ... (--help)" >&2; exit 2;;
esac
