# SPDX-License-Identifier: Apache-2.0
"""tools/regen/regen.sh with TIERS and SEED=repo against a fake generator, python and aws (no AWS, no data): only the
named tiers are generated, nothing is read from a pilot bucket, and tier M's pre-built bodies are skipped without M."""
import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

FAKE_PY = """#!/bin/bash
echo "py $*" >> "$LOG"
if [ "$1" = -m ] && [ "$2" = obgen.cli ]; then
  cmd=$3; shift 3; out=""; tier=""
  while [ $# -gt 0 ]; do case $1 in --out|--dir) out=$2; shift 2;; --tier) tier=$2; shift 2;; *) shift;; esac; done
  if [ "$cmd" = generate ]; then
    mkdir -p "$out"
    echo '{"rows": {"logs": 1}, "version": "t", "files": []}' > "$out/manifest.json"
    echo '{}' > "$out/pools.json"; echo '{}' > "$out/gen-report.json"
  fi
  echo '{}'; exit 0
fi
[ "$1" = -m ] && exit 0
[ "$1" = -c ] && { echo t; exit 0; }
if [ "$1" = - ]; then case "${3:-}" in s3://*) cat > /dev/null; exit 0;; esac; fi
exec "$REAL_PY" "$@"
"""


def _exe(p: Path, text: str):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    p.chmod(p.stat().st_mode | stat.S_IEXEC)


def run_regen(tmp_path, pb, **env):
    home = tmp_path / "home"
    for c in ("u200", "u50"):
        d = home / "obench" / "generator" / "seed" / "v3" / c
        d.mkdir(parents=True)
        (d / "seed_x.parquet").write_bytes(c.encode())
        (d / "SHA256SUMS").write_text("%s  seed_x.parquet\n" % hashlib.sha256(c.encode()).hexdigest())
    _exe(home / "venv" / "bin" / "python", FAKE_PY)
    _exe(tmp_path / "bin" / "aws", '#!/bin/sh\necho "aws $*" >> "$LOG"\nexit 0\n')
    log = tmp_path / "calls.log"
    log.write_text("")
    e = dict(os.environ, HOME=str(home), LOG=str(log), REAL_PY=sys.executable,
             PATH="%s%s%s" % (tmp_path / "bin", os.pathsep, os.environ["PATH"]), **env)
    r = subprocess.run(["bash", str(ROOT / "tools" / "regen" / "regen.sh"), "data-bkt", pb, "4"], capture_output=True,
                       text=True, env=e, timeout=120)
    done = home / "regen" / "regen.done"
    return r, (done.read_text().strip() if done.exists() else None), log.read_text(), home


def test_regen_builds_only_the_named_tiers_from_the_repo_seed(tmp_path):
    r, done, calls, home = run_regen(tmp_path, "-", SEED="repo", TIERS="XS S")
    assert r.returncode == 0 and done == "EXIT=0", (r.stderr, (home / "regen" / "regen.log").read_text())
    gens = [ln.split("--tier ")[1].split()[0] for ln in calls.splitlines() if "obgen.cli generate" in ln]
    assert gens == ["XS", "S", "XS-sortbug-repro"]                # XS, S, then the G-15 sample (u50, D-123)
    assert "--out %s/regen/out/XSR" % home in calls and "/out/M" not in calls
    assert "obench.loaders.prebuilt" not in calls and "s3://-" not in calls and "capture" not in calls
    assert "s3://data-bkt/datasets/v4/S/42/" in calls and "s3://data-bkt/datasets/v4/XS/42/" in calls  # D-123
    assert "s3://data-bkt/samples/v3/XS-sortbug-repro/" in calls and "datasets/v3/S/" not in calls
    summary = json.loads((home / "regen" / "regen-summary.json").read_text())
    assert summary["tiers"] == ["XS", "S"] and set(summary["datasets"]) == {"XS", "S", "XS-sortbug-repro"}


def test_regen_refuses_a_missing_pilot_bucket_and_unknown_tiers(tmp_path):
    r, done, _, _ = run_regen(tmp_path, "-")
    assert r.returncode == 2 and "PILOT_BUCKET is needed unless SEED=repo" in r.stderr and done is None
    r, _, _, _ = run_regen(tmp_path / "b", "-", SEED="repo", TIERS="S L")
    assert r.returncode == 2 and "unknown tier L" in r.stderr
