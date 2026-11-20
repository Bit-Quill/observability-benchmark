#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Build dataset tiers into a bucket on a temporary builder host, from the workstation or the controller, in one
# command: builder.py up, the tracked tree to the host, boot.sh, regen.sh (SEED=repo), the logs back, builder.py down.
#   tools/regen/build-datasets.sh --bucket BUCKET [--tiers "XS S"] [--name NAME] [--profile P] [--region R]
#       [--az-id ID] [--subnet SUBNET] [--type TYPE] [--root-gb GB] [--workers N] [--ssh-from CIDR] [--ttl ISO]
#       [--state DIR] [--keep] [--no-prebuilt] [--first-build TIERS] [--legacy-v3]
# The bucket must exist. --tiers is a subset of "XS S M" (default "XS S"); with M the builder defaults to an
# r8g.48xlarge with 800 GB, otherwise an r8g.8xlarge with 150 GB (tier S has 100M rows per signal, D-123, and
# `obgen check` runs one worker per 20 GiB), and M's pre-built OS-OPT bulk bodies are built too unless --no-prebuilt.
# Every tier goes to datasets/v5/<tier>/42/ from seed v4 (D-164, D-167; regen.sh refuses to upload a manifest other
# than the pinned one). --legacy-v3 builds the v3 tiers M and S instead (seed v3, datasets/v3/<tier>/42/, compared with
# samples/M.manifest.json and samples/S.manifest.json). --ssh-from defaults to this host's public address
# (OBENCH_PROBE_IP, else https://checkip.amazonaws.com) as /32; the builder is reached on its public address, or
# through OBENCH_SSH_PROXY (an ssh ProxyCommand) when set. --subnet defaults to the default subnet of --az-id
# (default usw2-az2, as for `up`; another region needs its own AZ ID).
# The builder is removed and verified gone on every exit unless --keep is given. Logs: STATE/logs/. Ends with
# DATASETS=ok when every built tier's manifest equals the repository's (samples/v5/<tier>.manifest.json; with
# --legacy-v3 samples/<tier>.manifest.json), the hash the campaign specs pin. A tier with no committed reference yet
# (the first build of a version) is built only when --first-build names it (regen.sh FIRST_BUILD; it is generated
# with the numpy and pyarrow pair of samples/v5/XS and S); its manifest, pools and check are then copied to
# samples/v5/ for commit, and the run ends with DATASETS=new: commit them and paste the printed pins into the campaign
# specs (STATE/logs/spec-pins.yaml).
# Needs: aws CLI v2, python3 (3.9+), ssh, scp, curl, git. Python packages go into a venv in the state directory.
set -euo pipefail
for a in "$@"; do case $a in -h|--help) awk 'NR > 2 && /^#/ { sub(/^# ?/, ""); print; next } NR > 2 { exit }' "$0"; exit 0;; esac; done
cd "$(dirname "$0")/../.."
BUCKET=""; TIERS="XS S"; NAME=datasets; PROFILE=""; REGION=us-west-2; AZ_ID=usw2-az2; SUBNET=""; TYPE=""; ROOT_GB=""
WORKERS=""; SSH_FROM=""; TTL=""; STATE=""; KEEP=0; PREBUILT=""; FIRST=""; LEGACY=0
while [ $# -gt 0 ]; do
  case $1 in
    --bucket) BUCKET=$2; shift 2;; --tiers) TIERS=$2; shift 2;; --name) NAME=$2; shift 2;;
    --profile) PROFILE=$2; shift 2;; --region) REGION=$2; shift 2;; --az-id) AZ_ID=$2; shift 2;;
    --subnet) SUBNET=$2; shift 2;;
    --type) TYPE=$2; shift 2;; --root-gb) ROOT_GB=$2; shift 2;; --workers) WORKERS=$2; shift 2;;
    --ssh-from) SSH_FROM=$2; shift 2;; --ttl) TTL=$2; shift 2;; --state) STATE=$2; shift 2;; --keep) KEEP=1; shift;;
    --no-prebuilt) PREBUILT="PREBUILT=0"; shift;;
    --first-build) FIRST=$2; shift 2;; --legacy-v3) LEGACY=1; shift;;
    *) echo "unknown $1" >&2; exit 2;;
  esac
done
[ -n "$BUCKET" ] || { echo "--bucket is required" >&2; exit 2; }
for t in $TIERS; do case $t in XS|S|M) ;; *) echo "--tiers: unknown tier $t (XS, S, M)" >&2; exit 2;; esac; done
refpath() { if [ $LEGACY = 1 ]; then echo samples/$1.manifest.json; else echo samples/v5/$1.manifest.json; fi; }
for t in $FIRST; do
  case " $TIERS " in *" $t "*) ;; *) echo "--first-build: $t is not in --tiers" >&2; exit 2;; esac
  [ ! -f "$(refpath "$t")" ] || { echo "--first-build: $t already has $(refpath "$t")" >&2; exit 2; }
done
for t in $TIERS; do
  [ $LEGACY = 0 ] || case $t in M|S) ;; *) echo "--legacy-v3: tier $t has no v3 build (M, S)" >&2; exit 2;; esac
  [ $LEGACY = 1 ] || [ -f "$(refpath "$t")" ] || case " $FIRST " in *" $t "*) ;; *)
    echo "tier $t has no $(refpath "$t"): a first build needs --first-build $t" >&2; exit 2;; esac
done
[ $LEGACY = 0 ] || [ -z "$FIRST" ] || { echo "--legacy-v3 takes no --first-build" >&2; exit 2; }
PFX=datasets/v5; [ $LEGACY = 1 ] && PFX=datasets/v3
case " $TIERS " in
  *" M "*) TYPE=${TYPE:-r8g.48xlarge}; ROOT_GB=${ROOT_GB:-800};;
  *) TYPE=${TYPE:-r8g.8xlarge}; ROOT_GB=${ROOT_GB:-150};;
esac
STATE=${STATE:-$HOME/.obench/datasets-$NAME}
TTL=${TTL:-$(python3 -c 'import datetime as d; print((d.datetime.now(d.timezone.utc) + d.timedelta(hours=8)).strftime("%Y-%m-%dT%H:%MZ"))')}
AWS=(aws --region "$REGION"); [ -n "$PROFILE" ] && AWS+=(--profile "$PROFILE")
"${AWS[@]}" s3api head-bucket --bucket "$BUCKET" > /dev/null || { echo "bucket $BUCKET not found or not readable" >&2; exit 2; }
log() { echo "$(date -u +%H:%M:%SZ) $*"; }
mkdir -p "$STATE/logs" && chmod 700 "$STATE"
if [ ! -x "$STATE/venv/bin/python" ]; then
  python3 -m venv "$STATE/venv"
  "$STATE/venv/bin/pip" install -q --disable-pip-version-check boto3==1.35.99
fi
PY="$STATE/venv/bin/python"
BLD=("$PY" tools/regen/builder.py)
OPT=(--region "$REGION"); [ -n "$PROFILE" ] && OPT+=(--profile "$PROFILE")

if [ -z "$SUBNET" ]; then
  SUBNET=$("${AWS[@]}" ec2 describe-subnets --filters Name=availability-zone-id,Values="$AZ_ID" Name=default-for-az,Values=true \
    --query 'Subnets[0].SubnetId' --output text)
  [ "$SUBNET" != None ] || { echo "no default subnet in AZ ID $AZ_ID of $REGION; pass --az-id or --subnet" >&2; exit 2; }
fi
if [ -z "$SSH_FROM" ]; then
  ip=${OBENCH_PROBE_IP:-$(curl -s --max-time 10 https://checkip.amazonaws.com)}
  [ -n "$ip" ] || { echo "cannot read this host's public address; pass --ssh-from" >&2; exit 2; }
  SSH_FROM=$ip/32
fi

down() {
  rc=$?
  [ -f "$STATE/builder.json" ] || exit $rc
  if [ $KEEP = 1 ]; then log "builder kept (--keep): ${BLD[*]} down --state $STATE ${OPT[*]}"; exit $rc; fi
  log "removing the builder"
  if ! "${BLD[@]}" down --state "$STATE" "${OPT[@]}"; then
    echo "builder not verified gone: rerun ${BLD[*]} down --state $STATE ${OPT[*]}" >&2; exit 4
  fi
  exit $rc
}

log "builder $TYPE ($ROOT_GB GB) in $SUBNET, SSH from $SSH_FROM, tiers $TIERS into s3://$BUCKET/"
trap down EXIT
"${BLD[@]}" up --name "$NAME" --subnet "$SUBNET" --type "$TYPE" --root-gb "$ROOT_GB" --ttl "$TTL" --state "$STATE" \
  --bucket "$BUCKET" --ssh-from "$SSH_FROM" "${OPT[@]}" > "$STATE/logs/builder-up.json"
IP=$("${BLD[@]}" ip --public --state "$STATE")
KEY="$STATE/obench-$NAME.pem"
PROXY=${OBENCH_SSH_PROXY:-}
SSH=(ssh -F /dev/null -i "$KEY" ${PROXY:+-o "ProxyCommand=$PROXY"} -o ConnectTimeout=10 -o ServerAliveInterval=30
     -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$STATE/known_hosts" -o BatchMode=yes ubuntu@"$IP")
SCP=(scp -F /dev/null -i "$KEY" ${PROXY:+-o "ProxyCommand=$PROXY"} -o UserKnownHostsFile="$STATE/known_hosts" -o BatchMode=yes)
for _ in $(seq 1 30); do
  "${SSH[@]}" 'cloud-init status --wait > /dev/null 2>&1; echo ready' < /dev/null 2> /dev/null | grep -q ready && break
  sleep 10
done
if ! "${SSH[@]}" true < /dev/null; then
  # checkip sees the HTTPS egress; on a network whose egress is a NAT pool, SSH can leave through another address
  echo "builder $IP not reachable over SSH from $SSH_FROM. If this host's SSH egress is another address (a NAT" \
    "pool), pass --ssh-from with the egress range" >&2
  exit 1
fi

log "copying the tracked tree"
# every tracked file that exists in the working tree, as deploy/oneclick.py ships it to the controller. On macOS bsdtar
# adds an AppleDouble ._<name> entry for a file with extended attributes (every file of a clone has
# com.apple.provenance) even with --no-xattrs; COPYFILE_DISABLE stops that, and GNU tar ignores it
git ls-files -z | while IFS= read -r -d '' f; do if [ -f "$f" ]; then printf '%s\0' "$f"; fi; done \
  | COPYFILE_DISABLE=1 tar --null --no-xattrs -T - -czf - \
  | "${SSH[@]}" 'rm -rf ~/obench && mkdir ~/obench && tar -xzf - -C ~/obench'

log "boot.sh"
"${SSH[@]}" 'bash ~/obench/tools/regen/boot.sh' < /dev/null > "$STATE/logs/boot.log" 2>&1 || true
grep -q '^BOOT_EXIT=0' "$STATE/logs/boot.log" || { tail -20 "$STATE/logs/boot.log" >&2; echo "boot.sh failed" >&2; exit 1; }

log "regen.sh (SEED=repo TIERS=\"$TIERS\" FIRST_BUILD=\"$FIRST\" LEGACY_V3=$LEGACY); progress in ~/regen/regen.log on the builder"
# shellcheck disable=SC2016  # $(nproc) is expanded on the builder
W=${WORKERS:-'$(nproc)'}
# only nohup is backgrounded, with every stream redirected, so this ssh returns at once
"${SSH[@]}" "rm -f ~/regen/regen.done; cd ~/obench || exit 1
  SEED=repo TIERS='$TIERS' FIRST_BUILD='$FIRST' LEGACY_V3=$LEGACY $PREBUILT nohup bash tools/regen/regen.sh '$BUCKET' - $W > /dev/null 2>&1 < /dev/null &" < /dev/null
done_line=""; lost=0; last=""
while [ -z "$done_line" ]; do
  sleep 30
  if ! done_line=$("${SSH[@]}" 'cat ~/regen/regen.done 2> /dev/null || true' < /dev/null 2> "$STATE/logs/poll.err"); then
    lost=$((lost + 1)); done_line=""
    log "  builder not answering ($lost/20): $(tail -n 1 "$STATE/logs/poll.err" | cut -c1-100)"
    [ $lost -lt 20 ] || { echo "builder unreachable for 10 minutes" >&2; exit 1; }
    continue
  fi
  lost=0
  [ -z "$done_line" ] || break
  now=$("${SSH[@]}" 'tail -n 1 ~/regen/regen.log 2> /dev/null' < /dev/null 2> /dev/null | cut -c1-120 || true)
  [ "$now" = "$last" ] || log "  $now"
  last=$now
done
"${SCP[@]}" "ubuntu@$IP:regen/regen.log" "ubuntu@$IP:regen/regen-summary.json" "ubuntu@$IP:regen/spec-pins.yaml" \
  "$STATE/logs/" 2> /dev/null || true
[ "$done_line" = "EXIT=0" ] || { tail -20 "$STATE/logs/regen.log" >&2; echo "regen.sh failed: $done_line" >&2; exit 1; }

# the built manifests against the repository's, which the campaign specs pin
rc=0; new=""
for t in $TIERS; do
  ref=$(refpath "$t")                                     # D-164, D-167
  got=$($PY -c 'import json,sys; print(json.load(open(sys.argv[1]))["datasets"][sys.argv[2]]["manifest_sha256"])' \
    "$STATE/logs/regen-summary.json" "$t")
  if [ ! -f "$ref" ]; then          # first build of this tier (--first-build): record its reference files for commit
    mkdir -p samples/v5
    for f in manifest pools check; do
      "${AWS[@]}" s3 cp --only-show-errors "s3://$BUCKET/$PFX/$t/42/$f.json" "samples/v5/$t.$f.json"
    done
    log "$t manifest $got recorded as $ref (new: commit samples/v5/$t.*.json)"; new="$new $t"
    continue
  fi
  want=$($PY -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$ref")
  if [ "$got" = "$want" ]; then log "$t manifest $got = $ref"; else log "$t manifest $got != $ref ($want)"; rc=1; fi
done
pb=$($PY -c 'import json,sys; print((json.load(open(sys.argv[1])).get("prebuilt_M") or {}).get("manifest_sha256", ""))' \
  "$STATE/logs/regen-summary.json")
[ -z "$pb" ] || log "M pre-built bulk bodies manifest $pb (campaigns pin it in dataset.prebuilt)"
[ $rc = 0 ] || { echo "a manifest differs from the repository's: campaigns that pin it will refuse this tier" >&2; exit 1; }
[ -f "$STATE/logs/spec-pins.yaml" ] && log "spec lines (STATE/logs/spec-pins.yaml):" && cat "$STATE/logs/spec-pins.yaml"
if [ -n "$new" ]; then log "DATASETS=new s3://$BUCKET/ ($TIERS; first build of$new)"; else log "DATASETS=ok s3://$BUCKET/ ($TIERS)"; fi
