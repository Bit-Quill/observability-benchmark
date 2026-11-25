# SPDX-License-Identifier: Apache-2.0
"""obgen command line.

  python -m obgen.cli scrub-capture --capture RAW_DIR --out DIR   # the capture without capture-host identity
  python -m obgen.cli seed --capture DIR --out SEED_DIR
  python -m obgen.cli generate --seed-dir SEED_DIR --out OUT --tier S --seed 42 --workers 16
  python -m obgen.cli check --seed-dir SEED_DIR --dir OUT --workers 16     # writes pools.json, check.json
  python -m obgen.cli w2-generate --out OUT --tier S --seed 42 --workers 16  # W2 (obgen.w2): Parquet, manifest, pools
  python -m obgen.cli w2-check --dir OUT --workers 16                        # W2 data check (exit 1 on a problem)
"""
import argparse
import json
import sys

from .check import check
from .gen import TIERS, generate
from .seed import build_seed


def main(argv=None):
    ap = argparse.ArgumentParser(prog="obgen")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("seed", help="normalise an OTLP JSON capture into seed tables")
    s.add_argument("--capture", required=True)
    s.add_argument("--out", required=True)
    s.add_argument("--trim-start-s", type=int, default=120)
    s.add_argument("--trim-end-s", type=int, default=30)
    x = sub.add_parser("scrub-capture", help="copy a capture without capture-host identity (scrub.py)")
    x.add_argument("--capture", required=True)
    x.add_argument("--out", required=True)
    x.add_argument("--account-id", action="append", default=[],
                   help="an account id to replace in every string besides those the capture's cloud.account.id "
                        "values give (repeatable)")
    g = sub.add_parser("generate", help="amplify a seed into canonical Parquet")
    g.add_argument("--seed-dir", required=True)
    g.add_argument("--out", required=True)
    g.add_argument("--tier", default="S", choices=sorted(TIERS))
    g.add_argument("--seed", type=int, default=42)
    g.add_argument("--workers", type=int, default=1)
    g.add_argument("--override", action="append", default=[], help="tier field override, e.g. spans=2000000")
    c = sub.add_parser("check", help="verify a generated dataset and write pools.json")
    c.add_argument("--seed-dir", required=True)
    c.add_argument("--dir", required=True)
    c.add_argument("--workers", type=int, default=1, help="capped by the available memory (check.mem_cap)")
    c.add_argument("--file-timeout-s", type=int, default=3600, help="fail when no file finishes for this long")
    w = sub.add_parser("w2-generate", help="generate the W2 container-logs dataset (obgen.w2)")
    w.add_argument("--out", required=True)
    w.add_argument("--tier", default="S", choices=("XS", "S", "M"))
    w.add_argument("--seed", type=int, default=42)
    w.add_argument("--workers", type=int, default=1)
    w.add_argument("--override", action="append", default=[], help="tier field override, e.g. rows=2000000")
    wc = sub.add_parser("w2-check", help="the W2 data check: checksums, rows, forbidden values (obgen.w2)")
    wc.add_argument("--dir", required=True)
    wc.add_argument("--workers", type=int, default=1)
    a = ap.parse_args(argv)
    if a.cmd in ("w2-generate", "w2-check"):
        from . import w2
        if a.cmd == "w2-check":
            r = w2.check_dataset(a.dir, a.workers)
            print(json.dumps({**r, "manifest_sha256": w2.digest(a.dir)}))
            return 0 if r["ok"] else 1
        ov = {k: (int(v) if v.lstrip("-").isdigit() else float(v)) for k, v in (kv.split("=", 1) for kv in a.override)}
        m, _, wall = w2.generate(a.out, a.tier, a.seed, a.workers, ov)
        print(json.dumps({"rows": m["rows"]["w2"], "files": len(m["files"]), "wall_s": round(wall, 2),
                          "workers": a.workers, "manifest_sha256": w2.digest(a.out)}))
        return 0
    if a.cmd == "check":
        from .check import CheckPoolError
        try:
            r = check(a.dir, a.seed_dir, a.workers, a.file_timeout_s)
        except CheckPoolError as e:
            print(json.dumps({"ok": False, "problems": [str(e)]}))
            return 2
        # an early failure (a type table mismatch, D-164) has no scan results: print the fields it has
        print(json.dumps({k: r[k] for k in ("ok", "problems", "invariants", "format_share", "cardinality", "wall_s")
                          if k in r}))
        return 0 if r["ok"] else 1
    if a.cmd == "scrub-capture":
        from .scrub import scrub_capture
        print(json.dumps(scrub_capture(a.capture, a.out, a.account_id)))
        return 0
    if a.cmd == "seed":
        meta = build_seed(a.capture, a.out, a.trim_start_s, a.trim_end_s)
        print(json.dumps({k: meta[k] for k in ("units", "seed_spans", "seed_logs_linked", "seed_logs_standalone")}))
        return 0
    ov = {}
    for kv in a.override:
        k, v = kv.split("=", 1)
        ov[k] = int(v) if v.lstrip("-").isdigit() else (v == "true" if v in ("true", "false") else v)
    m, wall = generate(a.seed_dir, a.out, a.tier, a.seed, a.workers, ov)
    rows = m["rows"]["logs"] + m["rows"]["spans"]
    print(json.dumps({"rows": m["rows"], "files": len(m["files"]), "wall_s": round(wall, 2), "workers": a.workers,
                      "rows_per_s": round(rows / wall), "rows_per_s_per_worker": round(rows / wall / a.workers)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
