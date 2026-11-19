#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Regenerate every dataset from the stored captures on a data builder host (tools/regen/builder.py, D-72).
#   regen.sh DATA_BUCKET PILOT_BUCKET WORKERS
# PILOT_BUCKET holds the stored captures; with SEED=repo nothing is read from it or written to it: pass - instead.
# Environment (all optional):
#   TIERS="XS S" the tiers to generate, a subset of XS S M (default: all three). A smoke or quick campaign needs XS and
#                S only (10M and 100M rows per signal, D-123: about 20 minutes on a 32-vCPU host with 120 GB of disk);
#                M needs a 64+ vCPU host and about 140 GB.
#                The pre-built bodies of step 4 are built only when M is in TIERS;
#   PREBUILT=0   skip step 4 (the pre-built bodies are rebuilt when they are needed);
#   REUSE=1      keep the stored seed tables and the generated tiers already in ~/regen (a dataset is reused only if
#                its manifest.json and gen-report.json exist) and start at the first missing step: a rerun after a
#                failed check does not repeat the capture, the seed or the generation;
#   SEED=repo    start from the committed seed v3 tables (generator/seed/v3/<capture>/, checked against their
#                SHA256SUMS) instead of the stored captures: steps 1-2 are skipped and nothing is read from PILOT_BUCKET.
# Per tier (D-164), the seed, the upload prefix and the repository reference its pinned campaigns need:
#   XS, S  seed v4 (generator/seed/v4/u200, always the committed tables, checked against their SHA256SUMS: the seed
#          carries the type table), datasets/v5/<tier>/42/, samples/v5/<tier>.manifest.json;
#   M      seed v3 (u200), datasets/v3/M/42/, samples/M.manifest.json; the G-15 sample: seed v3 (u50),
#          samples/v3/XS-sortbug-repro/.
# Library versions: a tier with a repository reference is generated and checked in a venv with the numpy and pyarrow
# versions that reference records (`numpy`, `pyarrow` of the manifest; ~/venv-np<numpy>-pa<pyarrow>, made once:
# the Parquet bytes match only with the same versions), and a reference that names no versions is refused. A tier
# without a reference (a first build, the G-15 sample) uses ~/venv (tools/regen/boot.sh).
# Guard: before uploading a tier, its manifest must equal the repository reference when the repository has one, and
# a prefix that already holds a manifest.json is only written with the same manifest; otherwise the run fails
# without uploading (a pinned prefix never gets other bytes).
# Expects the repository tree in ~/obench. Steps, each logged to ~/regen/regen.log:
#   1. scrub the captures (obgen scrub-capture) and store the scrubbed captures under capture/v3/;
#   2. seed v3 tables from the scrubbed captures (u200: tier M; u50: the G-15 sample) under seed/v3/;
#   3. generate + check each of TIERS (seed 42) to <version>/<tier>/42/ (the table above); the G-15 sample (the frozen
#      `XS-sortbug-repro` shape, 100k rows) to samples/v3/XS-sortbug-repro/;
#   4. pre-built OS-OPT bulk bodies of M to datasets/v3/M/42/os-bulk/;
#   5. every upload verified (object count and sizes against its manifest), then `_VERIFIED` (not `_READY`: the
#      campaign marks the data ready once the spec pins these manifests) and datasets/regen-summary.json.
# Done file ~/regen/regen.done: EXIT=0 or EXIT=<step>.
set -uo pipefail
B=${1:?DATA_BUCKET}; PB=${2:?PILOT_BUCKET (- with SEED=repo)}; W=${3:?WORKERS}
PREBUILT=${PREBUILT:-1}; REUSE=${REUSE:-0}; SEED=${SEED:-capture}; TIERS=${TIERS:-XS S M}
for T in $TIERS; do case $T in XS|S|M) ;; *) echo "TIERS: unknown tier $T (XS, S, M)" >&2; exit 2;; esac; done
if [ "$SEED" != repo ] && [ "$PB" = - ]; then echo "PILOT_BUCKET is needed unless SEED=repo" >&2; exit 2; fi
case " $TIERS " in *" M "*) ;; *) PREBUILT=0;; esac     # the pre-built bodies are those of tier M
R=~/regen; mkdir -p $R; L=$R/regen.log; D=$R/regen.done; rm -f $D
PY=~/venv/bin/python
ds_prefix() { case $1 in M) echo datasets/v3;; *) echo datasets/v5;; esac; }   # D-123, D-164
seed_dir() { case $1 in M|XSR) echo $R/seed/u200;; *) echo $R/seed/v4-u200;; esac; }   # D-164: seed v4 for XS, S
ref_of() { case $1 in M) echo samples/M.manifest.json;; XS|S) echo samples/v5/$1.manifest.json;; *) echo "";; esac; }
MKVENV=${MKVENV:-}
mkvenv() {   # mkvenv DIR NUMPY PYARROW: a venv with the generator and these library versions
  if [ -n "$MKVENV" ]; then "$MKVENV" "$@"; return; fi
  python3 -m venv "$1" && "$1/bin/pip" -q install "numpy==$2" "pyarrow==$3" boto3 requests PyYAML &&
    "$1/bin/pip" -q install -e ~/obench/generator
}
py_for() {   # py_for TIER: the python that generates and checks the tier (prints it; fails on a reference without
             # versions or a venv that cannot be made)
  local ref v np pa dir
  ref=$(ref_of $1)
  if [ -z "$ref" ] || [ ! -f ~/obench/$ref ]; then echo $PY; return; fi
  v=$(python3 -c 'import json,sys; m=json.load(open(sys.argv[1])); print(m.get("numpy") or "", m.get("pyarrow") or "")' \
    ~/obench/$ref) || return 1
  read -r np pa <<< "$v"
  if [ -z "$np" ] || [ -z "$pa" ]; then echo "versions $1: $ref names no numpy or pyarrow version" >&2; return 1; fi
  dir=~/venv-np$np-pa$pa
  [ -x $dir/bin/python ] || mkvenv $dir $np $pa >&2 || { echo "versions $1: venv $dir not made" >&2; return 1; }
  echo $dir/bin/python
}
guard() {   # guard TIER LOCAL_DIR S3_URI: refuse an upload whose manifest is not the pinned one (D-164)
  local got want ref rmf
  got=$(sha256sum "$2/manifest.json" | cut -d' ' -f1)
  ref=$(ref_of $1)
  if [ -n "$ref" ] && [ -f ~/obench/$ref ]; then
    want=$(sha256sum ~/obench/$ref | cut -d' ' -f1)
    [ "$got" = "$want" ] || { echo "guard $1: manifest $got differs from the repository's $ref ($want)"; return 1; }
  fi
  rmf=$R/remote-manifest-$1.json; rm -f "$rmf"
  aws s3 cp --only-show-errors "$3manifest.json" "$rmf" > /dev/null 2>&1 || true
  if [ -f "$rmf" ]; then
    want=$(sha256sum "$rmf" | cut -d' ' -f1)
    [ "$got" = "$want" ] || { echo "guard $1: $3 holds manifest $want, not $got: not overwritten"; return 1; }
  fi
  echo "guard $1: manifest $got may go to $3"
}
fail() { echo "EXIT=$1" > $D; echo "FAILED $1 $(date -u +%FT%TZ)" >> $L; exit 1; }
verify() {   # verify LOCAL_DIR S3_URI: every manifest file present in S3 with its size
  $PY - "$1" "$2" <<'P' || return 1
import json, sys, boto3
d, u = sys.argv[1], sys.argv[2]
b, _, p = u[5:].partition("/")
m = json.load(open(d + "/manifest.json"))
s3 = boto3.client("s3", region_name="us-west-2")
have = {}
for pg in s3.get_paginator("list_objects_v2").paginate(Bucket=b, Prefix=p):
    for o in pg.get("Contents", []):
        have[o["Key"][len(p):]] = o["Size"]
bad = [f["path"] for f in m["files"] if have.get(f["path"]) != f["bytes"]]
print(json.dumps({"uri": u, "files": len(m["files"]), "bad": bad[:10]}))
sys.exit(1 if bad or "manifest.json" not in have else 0)
P
}
upload_ds() {   # upload_ds LOCAL_DIR S3_URI
  aws s3 sync --only-show-errors --sse AES256 "$1" "$2" --exclude "*.tmp" || return 1
  verify "$1" "$2" || return 1
  sha256sum "$1/manifest.json" | cut -d' ' -f1 > "$1/.manifest.sha256"
  printf '{"manifest_sha256":"%s","verified_utc":"%s","generator":"%s"}\n' "$(cat $1/.manifest.sha256)" \
    "$(date -u +%FT%TZ)" "$($PY -c 'import obgen;print(obgen.__version__)')" > "$1/_VERIFIED"
  aws s3 cp --only-show-errors --sse AES256 "$1/_VERIFIED" "$2_VERIFIED"
}
{
echo "start $(date -u +%FT%TZ) workers $W tiers $TIERS seed $SEED"
cd ~/obench/generator || fail cd
case " $TIERS " in *" XS "*|*" S "*)       # D-164: seed v4 from the repository whatever SEED is
  (cd ~/obench/generator/seed/v4/u200 && sha256sum -c --quiet SHA256SUMS) || fail seed-sums-v4-u200
  mkdir -p $R/seed/v4-u200 && cp ~/obench/generator/seed/v4/u200/seed_* $R/seed/v4-u200/ || fail seed-copy-v4-u200
  echo "seed v4 u200 from the repository";;
esac
for c in u200 u50; do
  if [ "$SEED" = repo ]; then
    (cd ~/obench/generator/seed/v3/$c && sha256sum -c --quiet SHA256SUMS) || fail seed-sums-$c
    mkdir -p $R/seed/$c && cp ~/obench/generator/seed/v3/$c/seed_* $R/seed/$c/ || fail seed-copy-$c
    echo "seed $c from the repository"; continue
  fi
  if [ "$REUSE" = 1 ] && [ -f $R/seed/$c/seed_meta.json ]; then echo "seed $c reused"; continue; fi
  mkdir -p $R/raw/$c $R/cap/$c
  aws s3 cp --only-show-errors s3://$PB/capture/capture-$c.tar.zst $R/raw/ || fail fetch-$c
  zstd -dc $R/raw/capture-$c.tar.zst | tar -x -C $R/raw/ || fail untar-$c
  $PY -m obgen.cli scrub-capture --capture $R/raw/$c --out $R/cap/$c || fail scrub-$c
  tar -C $R/cap -cf - $c | zstd -q -10 -o $R/capture-$c.tar.zst || fail tar-$c
  aws s3 cp --only-show-errors --sse AES256 $R/capture-$c.tar.zst s3://$PB/capture/v3/capture-$c.tar.zst || fail up-cap-$c
  $PY -m obgen.cli seed --capture $R/cap/$c --out $R/seed/$c || fail seed-$c
  aws s3 sync --only-show-errors --sse AES256 $R/seed/$c s3://$PB/seed/v3/$c/ || fail up-seed-$c
  echo "seed $c $(sha256sum $R/seed/$c/* | tr '\n' ' ')"
done
for T in $TIERS; do
  TPY=$(py_for $T) || fail versions-$T
  echo "$(date -u +%FT%TZ) generate $T with $TPY ($($TPY -c 'import numpy, pyarrow; print("numpy", numpy.__version__, "pyarrow", pyarrow.__version__)'))"
  if [ "$REUSE" = 1 ] && [ -f $R/out/$T/manifest.json ] && [ -f $R/out/$T/gen-report.json ]; then
    echo "$T generated data reused"
  else
    $TPY -m obgen.cli generate --seed-dir $(seed_dir $T) --out $R/out/$T --tier $T --seed 42 --workers $W || fail gen-$T
  fi
  echo "$(date -u +%FT%TZ) check $T"
  $TPY -m obgen.cli check --seed-dir $(seed_dir $T) --dir $R/out/$T --workers $W > $R/check-$T.json || fail check-$T
  echo "$(date -u +%FT%TZ) check $T done: $(cat $R/check-$T.json | cut -c1-300)"
  guard $T $R/out/$T s3://$B/$(ds_prefix $T)/$T/42/ || fail guard-$T
  upload_ds $R/out/$T s3://$B/$(ds_prefix $T)/$T/42/ || fail upload-$T
  echo "$T manifest $(cat $R/out/$T/.manifest.sha256)"
done
echo "$(date -u +%FT%TZ) G-15 sample"
$PY -m obgen.cli generate --seed-dir $R/seed/u50 --out $R/out/XSR --tier XS-sortbug-repro --seed 42 --workers 4 || fail gen-XSR
$PY -m obgen.cli check --seed-dir $R/seed/u50 --dir $R/out/XSR --workers 4 > $R/check-XSR.json || fail check-XSR
guard XSR $R/out/XSR s3://$B/samples/v3/XS-sortbug-repro/ || fail guard-XSR
upload_ds $R/out/XSR s3://$B/samples/v3/XS-sortbug-repro/ || fail upload-XSR
if [ "$PREBUILT" = 1 ]; then
echo "$(date -u +%FT%TZ) pre-built bulk bodies of M"
printf '{"kind":"aws","region":"us-west-2","datasets":{"M":{"manifest":"%s","root":"%s"}}}\n' \
  "$R/out/M/manifest.json" "$R/out/M" > $R/env-pb.json
cd ~/obench/harness || fail cd-harness
$PY -m obench.loaders.prebuilt build --env $R/env-pb.json --tier M --targets logs,spans --part 0/1 \
  --out $R/pb --procs $W --bulk-mb 10 --s3 s3://$B/datasets/v3/M/42/os-bulk/ > $R/pb-build.log 2>&1 || fail pb-build
$PY -m obench.loaders.prebuilt merge --parts $R/pb/part-0.json --out $R/pb/manifest.json --expect-parts 1 || fail pb-merge
aws s3 cp --only-show-errors --sse AES256 $R/pb/manifest.json s3://$B/datasets/v3/M/42/os-bulk/manifest.json || fail pb-up
$PY - $R/pb s3://$B/datasets/v3/M/42/os-bulk/ <<'P' || fail pb-verify
import json, sys, boto3
d, u = sys.argv[1], sys.argv[2]
b, _, p = u[5:].partition("/")
m = json.load(open(d + "/manifest.json"))
s3 = boto3.client("s3", region_name="us-west-2")
have = {}
for pg in s3.get_paginator("list_objects_v2").paginate(Bucket=b, Prefix=p):
    for o in pg.get("Contents", []):
        have[o["Key"][len(p):]] = o["Size"]
bad = [f["path"] for f in m["files"] if have.get(f["path"]) != f["bytes"]]
print(json.dumps({"uri": u, "files": len(m["files"]), "bad": bad[:10]}))
sys.exit(1 if bad else 0)
P
sha256sum $R/pb/manifest.json | cut -d' ' -f1 > $R/pb/.manifest.sha256
printf '{"manifest_sha256":"%s","verified_utc":"%s"}\n' "$(cat $R/pb/.manifest.sha256)" "$(date -u +%FT%TZ)" > $R/pb/_VERIFIED
aws s3 cp --only-show-errors --sse AES256 $R/pb/_VERIFIED s3://$B/datasets/v3/M/42/os-bulk/_VERIFIED || fail pb-verified
fi
$PY - $R "$TIERS" > $R/regen-summary.json <<'P'
import json, os, sys, hashlib
r, tiers = sys.argv[1], sys.argv[2].split()
def sha(p): return hashlib.sha256(open(p, "rb").read()).hexdigest()
out = {"datasets": {}, "seeds": {}, "tiers": tiers}
for t, d in [(t, "out/" + t) for t in tiers] + [("XS-sortbug-repro", "out/XSR")]:
    m = json.load(open(os.path.join(r, d, "manifest.json")))
    out["datasets"][t] = {"manifest_sha256": sha(os.path.join(r, d, "manifest.json")),
                          "pools_sha256": sha(os.path.join(r, d, "pools.json")), "rows": m["rows"],
                          "generator_version": m.get("version")}
if os.path.exists(os.path.join(r, "pb", "manifest.json")):
    out["prebuilt_M"] = {"manifest_sha256": sha(os.path.join(r, "pb", "manifest.json"))}
for c in ("u200", "u50", "v4-u200"):
    if os.path.isdir(os.path.join(r, "seed", c)):
        out["seeds"][c] = {f: sha(os.path.join(r, "seed", c, f)) for f in sorted(os.listdir(os.path.join(r, "seed", c)))}
print(json.dumps(out, indent=1))
P
aws s3 cp --only-show-errors --sse AES256 $R/regen-summary.json s3://$B/datasets/regen-summary.json || fail summary
# D-118: the spec lines these datasets need (a campaign spec keeps the previous pins until they are pasted)
$PY - $R/regen-summary.json > $R/spec-pins.yaml <<'P'
import json, sys
s = json.load(open(sys.argv[1]))
print("# paste under `dataset:` of the campaign spec")
print("  pins:")
for t, d in s["datasets"].items():
    if t in ("XS", "S", "M"):
        print("    %s: %s" % (t, d["manifest_sha256"]))
print("  tiers: {%s}" % ", ".join("%s: %s/%s/42" % (t, "datasets/v3" if t == "M" else "datasets/v5", t)
                                  for t in s["datasets"] if t in ("XS", "S", "M")))
if s.get("prebuilt_M"):
    print("  prebuilt:")
    print("    M: {prefix: datasets/v3/M/42/os-bulk, manifest_sha256: %s}" % s["prebuilt_M"]["manifest_sha256"])
P
cat $R/spec-pins.yaml
aws s3 cp --only-show-errors --sse AES256 $R/spec-pins.yaml s3://$B/datasets/spec-pins.yaml || fail spec-pins
echo "done $(date -u +%FT%TZ)"
echo EXIT=0 > $D
} >> $L 2>&1
