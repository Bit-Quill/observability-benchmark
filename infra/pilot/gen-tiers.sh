#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# E6: build tiers from a seed with obgen, prove worker-count independence, upload to S3.
# Usage: bash gen-tiers.sh <seed dir> <out root> <s3 prefix, e.g. s3://bucket/samples> [workers]
set -euo pipefail
SEED="$1"; OUT="$2"; S3="$3"; W="${4:-14}"
PY=~/work/venv/bin/python
cd ~/work/generator
mkdir -p "$OUT"
# determinism on the real seed: XS with 1 and 8 workers, and a 2M-row slice of S with 4 and 12 workers
$PY -m obgen.cli generate --seed-dir "$SEED" --out "$OUT/XS" --tier XS --seed 42 --workers 1 | tee "$OUT/xs-w1.json"
$PY -m obgen.cli generate --seed-dir "$SEED" --out "$OUT/XS-w8" --tier XS --seed 42 --workers 8 | tee "$OUT/xs-w8.json"
$PY -m obgen.cli generate --seed-dir "$SEED" --out "$OUT/S2M-w4" --tier S --seed 42 --workers 4 --override spans=1000000 --override logs=1000000 | tee "$OUT/s2m-w4.json"
$PY -m obgen.cli generate --seed-dir "$SEED" --out "$OUT/S2M-w12" --tier S --seed 42 --workers 12 --override spans=1000000 --override logs=1000000 | tee "$OUT/s2m-w12.json"
$PY - "$OUT" <<'EOF' | tee "$OUT/determinism.txt"
import json, sys
o = sys.argv[1]
def h(d):
    m = json.load(open(f"{o}/{d}/manifest.json"))
    return {f["path"]: f["sha256"] for f in m["files"]}, m["checksums"]
for a, b in (("XS", "XS-w8"), ("S2M-w4", "S2M-w12")):
    ha, ca = h(a); hb, cb = h(b)
    print(a, b, "files", len(ha), "identical_sha256", ha == hb, "identical_checksums", ca == cb)
EOF
# tier S
$PY -m obgen.cli generate --seed-dir "$SEED" --out "$OUT/S" --tier S --seed 42 --workers "$W" > "$OUT/s-gen.json"
cat "$OUT/s-gen.json"
$PY - "$OUT" "$S3" <<'EOF'
import os, sys, boto3
out, s3 = sys.argv[1], sys.argv[2]
bucket, prefix = s3[5:].split("/", 1)
c = boto3.client("s3")
for tier in ("S", "XS"):
    for root, _, files in os.walk(os.path.join(out, tier)):
        for f in files:
            p = os.path.join(root, f)
            key = f"{prefix.rstrip('/')}/{tier}/" + os.path.relpath(p, os.path.join(out, tier))
            c.upload_file(p, bucket, key)
print("uploaded")
EOF
echo EXIT=0
