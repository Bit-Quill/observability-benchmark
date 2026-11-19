# SPDX-License-Identifier: Apache-2.0
"""tools/regen/regen.sh with TIERS and SEED=repo against a fake generator, python and aws (no AWS, no data): only the
named tiers are generated, nothing is read from a pilot bucket, and tier M's pre-built bodies are skipped without M.
D-164: XS and S come from seed v4 and go to datasets/v5; an upload whose manifest is not the pinned one is refused."""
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
    echo '{"rows": {"logs": 1}, "version": "t", "files": [], "numpy": "2.1.3", "pyarrow": "18.1.0"}' > "$out/manifest.json"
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


FAKE_AWS = """#!/bin/sh
echo "aws $*" >> "$LOG"
# `aws s3 cp <prefix>manifest.json DEST`: the manifest a prefix already holds (REMOTE_MANIFEST names its content)
if [ "$1" = s3 ] && [ "$2" = cp ] && [ -n "${REMOTE_MANIFEST:-}" ]; then
  for a in "$@"; do case $a in s3://*manifest.json) src=$a;; esac; last=$a; done
  [ -n "${src:-}" ] && [ "$last" != "$src" ] && printf %s "$REMOTE_MANIFEST" > "$last"
fi
exit 0
"""
GEN_MANIFEST = '{"rows": {"logs": 1}, "version": "t", "files": [], "numpy": "2.1.3", "pyarrow": "18.1.0"}\n'


def run_regen(tmp_path, pb, refs=None, **env):
    home = tmp_path / "home"
    for v, c in (("v3", "u200"), ("v3", "u50"), ("v4", "u200")):
        d = home / "obench" / "generator" / "seed" / v / c
        d.mkdir(parents=True)
        (d / "seed_x.parquet").write_bytes((v + c).encode())
        (d / "SHA256SUMS").write_text("%s  seed_x.parquet\n" % hashlib.sha256((v + c).encode()).hexdigest())
    for rel, text in (refs or {}).items():       # repository references (samples/...)
        (home / "obench" / rel).parent.mkdir(parents=True, exist_ok=True)
        (home / "obench" / rel).write_text(text)
    _exe(home / "venv" / "bin" / "python", FAKE_PY)
    _exe(tmp_path / "bin" / "aws", FAKE_AWS)
    # the venv of a version pair (regen.sh mkvenv): a fake python, the call logged
    (tmp_path / "fakepy").write_text(FAKE_PY)
    _exe(tmp_path / "bin" / "mkvenv", '#!/bin/sh\necho "mkvenv $*" >> "$LOG"\nmkdir -p "$1/bin" && '
                                      'cp "%s" "$1/bin/python" && chmod +x "$1/bin/python"\n' % (tmp_path / "fakepy"))
    env.setdefault("MKVENV", str(tmp_path / "bin" / "mkvenv"))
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
    assert "s3://data-bkt/datasets/v5/S/42/" in calls and "s3://data-bkt/datasets/v5/XS/42/" in calls  # D-164
    assert "datasets/v4/" not in calls
    seeds = {ln.split("--tier ")[1].split()[0]: ln.split("--seed-dir ")[1].split()[0] for ln in calls.splitlines()
             if "obgen.cli generate" in ln}
    assert seeds == {"XS": "%s/regen/seed/v4-u200" % home, "S": "%s/regen/seed/v4-u200" % home,
                     "XS-sortbug-repro": "%s/regen/seed/u50" % home}
    assert "s3://data-bkt/samples/v3/XS-sortbug-repro/" in calls and "datasets/v3/S/" not in calls
    summary = json.loads((home / "regen" / "regen-summary.json").read_text())
    assert summary["tiers"] == ["XS", "S"] and set(summary["datasets"]) == {"XS", "S", "XS-sortbug-repro"}
    assert set(summary["seeds"]) == {"u200", "u50", "v4-u200"}
    assert "XS: datasets/v5/XS/42" in (home / "regen" / "spec-pins.yaml").read_text()


def test_regen_uploads_a_manifest_equal_to_the_pinned_reference(tmp_path):
    r, done, calls, home = run_regen(tmp_path, "-", refs={"samples/v5/XS.manifest.json": GEN_MANIFEST},
                                     SEED="repo", TIERS="XS")
    assert done == "EXIT=0", (home / "regen" / "regen.log").read_text()
    assert "aws s3 sync --only-show-errors --sse AES256 %s/regen/out/XS s3://data-bkt/datasets/v5/XS/42/" % home \
        in calls
    # generated and checked with the reference's library versions, in a venv made once for that pair
    venv = "%s/venv-np2.1.3-pa18.1.0" % home
    assert calls.count("mkvenv %s 2.1.3 18.1.0" % venv) == 1
    gen = [ln for ln in calls.splitlines() if "obgen.cli generate" in ln and "--tier XS " in ln]
    assert gen and (home / "venv-np2.1.3-pa18.1.0" / "bin" / "python").exists()
    assert "with %s/bin/python" % venv in (home / "regen" / "regen.log").read_text()


def test_regen_refuses_a_reference_without_library_versions(tmp_path):
    r, done, calls, home = run_regen(tmp_path, "-", refs={"samples/v5/S.manifest.json": '{"rows": {}}\n'},
                                     SEED="repo", TIERS="S")
    assert r.returncode == 1 and done == "EXIT=versions-S"
    assert "names no numpy or pyarrow version" in r.stderr + (home / "regen" / "regen.log").read_text()
    assert "obgen.cli generate" not in calls and "s3 sync" not in calls


def test_regen_refuses_a_manifest_other_than_the_pinned_reference(tmp_path):
    r, done, calls, home = run_regen(tmp_path, "-", refs={"samples/v5/XS.manifest.json":
                                                                '{"other": 1, "numpy": "2.1.3", "pyarrow": "18.1.0"}\n'},
                                     SEED="repo", TIERS="XS")
    assert r.returncode == 1 and done == "EXIT=guard-XS"
    assert "differs from the repository's samples/v5/XS.manifest.json" in (home / "regen" / "regen.log").read_text()
    assert "s3 sync" not in calls                                           # nothing uploaded


def test_regen_never_overwrites_a_prefix_holding_another_manifest(tmp_path):
    r, done, calls, home = run_regen(tmp_path, "-", SEED="repo", TIERS="S", REMOTE_MANIFEST='{"pinned": 1}\n')
    assert r.returncode == 1 and done == "EXIT=guard-S"
    assert "s3://data-bkt/datasets/v5/S/42/ holds manifest" in (home / "regen" / "regen.log").read_text()
    assert "s3 sync" not in calls
    r, done, calls, home = run_regen(tmp_path / "same", "-", SEED="repo", TIERS="S", REMOTE_MANIFEST=GEN_MANIFEST)
    assert done == "EXIT=0" and "s3://data-bkt/datasets/v5/S/42/" in calls         # the same bytes: allowed


def test_build_datasets_compares_xs_and_s_with_samples_v5():
    src = (ROOT / "tools" / "regen" / "build-datasets.sh").read_text()
    assert "ref=samples/v5/$t.manifest.json" in src and "datasets/v5/$t/42/" in src and "samples/v4" not in src


def test_regen_refuses_a_missing_pilot_bucket_and_unknown_tiers(tmp_path):
    r, done, _, _ = run_regen(tmp_path, "-")
    assert r.returncode == 2 and "PILOT_BUCKET is needed unless SEED=repo" in r.stderr and done is None
    r, _, _, _ = run_regen(tmp_path / "b", "-", SEED="repo", TIERS="S L")
    assert r.returncode == 2 and "unknown tier L" in r.stderr
