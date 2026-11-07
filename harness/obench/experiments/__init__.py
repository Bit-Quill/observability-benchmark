# SPDX-License-Identifier: Apache-2.0
"""`obench experiment <name> ...`: load experiments, each a rerunnable command with its outputs in one directory.

Client side (run on a client host of the stack; outputs to --out and, with --s3, to s3://.../<name>/):
  x1-bulk-floor   --env E --out O --data-dir D [--sizes 0.01,0.1,1,5,10] [--conc 1,2,4,..] [--measure-s 60]
  x2-translog     --env E --out O --data-dir D [--no-floor]
  x3-snapshot     --env E --out O --data-dir D --pools P [--restore-env E2]
  x4-ch-backup    --env E --out O --data-dir D
  (--load ID names the loaded indexes/database, as in `obench.qualify e2e --load`; default r1)
Operator side (AWS control plane; where `obench deploy` runs):
  setup           --env E [--profile P] [--restore-domain]
  restore-env     --env E [--profile P] --write E2
  x5-service-updates --domain NAME [--profile P] --out O
  cleanup         --env E [--profile P]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path


def _floats(s):
    return [float(x) if "." in x else int(x) for x in s.split(",")] if s else None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="obench experiment")
    ap.add_argument("name")
    ap.add_argument("--env")
    ap.add_argument("--out")
    ap.add_argument("--s3", help="upload the output directory to this S3 prefix (default: <data bucket>/exp/<run>/"
                                 "<name>/ when --env is given; 'none' to skip)")
    ap.add_argument("--data-dir")
    ap.add_argument("--pools")
    ap.add_argument("--load", help="load id of the loaded indexes and database (default: env.json, else r1)")
    ap.add_argument("--restore-env")
    ap.add_argument("--profile")
    ap.add_argument("--region", default="us-west-2")
    ap.add_argument("--domain")
    ap.add_argument("--write")
    ap.add_argument("--restore-domain", action="store_true")
    ap.add_argument("--no-floor", action="store_true")
    ap.add_argument("--sizes")
    ap.add_argument("--conc")
    ap.add_argument("--conc-small")
    ap.add_argument("--measure-s", type=float, default=60.0)
    ap.add_argument("--warmup-s", type=float, default=15.0)
    a = ap.parse_args(argv)
    from . import infra
    if a.name == "setup":
        print(json.dumps(infra.setup(a.env, a.profile, a.restore_domain), indent=1))
        return 0
    if a.name == "restore-env":
        print(json.dumps(infra.restore_env(a.env, a.profile, a.write), indent=1, default=str))
        return 0
    if a.name == "cleanup":
        r = infra.cleanup(a.env, a.profile)
        print(json.dumps(r, indent=1))
        return 0 if r["empty"] else 2
    if a.name == "x5-service-updates":
        r = infra.x5(a.domain, a.profile, a.region, a.out)
        print(json.dumps(r["reading"], indent=1, default=str))
        return 0
    from ..env import load_env
    env = load_env(a.env)
    if a.load:
        env["load"] = a.load
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    t0 = time.time()

    def log(m):
        print(f"{time.strftime('%H:%M:%S')} {m}", flush=True)
    kw = {}
    if a.sizes:
        kw["sizes"] = _floats(a.sizes)
    if a.conc:
        kw["conc_grid"] = _floats(a.conc)
    if a.conc_small is not None:
        kw["conc_small"] = _floats(a.conc_small) or ()
    kw.update(measure_s=a.measure_s, warmup_s=a.warmup_s)
    if a.name == "x1-bulk-floor":
        from . import bulkfloor
        r = bulkfloor.run(env, out, data_dir=a.data_dir, log=log, **kw)
        summary = r["analysis"]
    elif a.name == "x2-translog":
        from . import translog
        r = translog.run(env, out, data_dir=a.data_dir, floor=not a.no_floor, log=log, **kw)
        summary = {"async_allowed": r["async_allowed"], "buffer_allowed": r["buffer_allowed"], "probes": [(p["what"], p["status"]) for p in r["probes"]]}
    elif a.name == "x3-snapshot":
        from . import snapshot
        renv = load_env(a.restore_env) if a.restore_env else None
        if renv and a.load:
            renv["load"] = a.load
        r = snapshot.run(env, out, data_dir=a.data_dir, pools_path=a.pools, restore_env=renv, log=log)
        summary = {"conclusion": r.get("conclusion"), "pass": r.get("pass")}
    elif a.name == "x4-ch-backup":
        from . import chbackup
        r = chbackup.run(env, out, data_dir=a.data_dir, s3_base=env["exp"]["s3"] + "ch-backup/", log=log)
        summary = {"pass": r.get("pass"), "backup_s": r["steps"].get("backup", {}).get("wall_s"),
                   "restore_s": r["steps"].get("restore", {}).get("wall_s")}
    else:
        ap.error(f"unknown experiment {a.name}")
        return 2
    s3 = a.s3 or (f"{env['exp']['s3']}{a.name}/" if env.get("exp") else None)
    n = 0 if s3 == "none" else _upload(out, s3, env["region"])
    print(json.dumps({"experiment": a.name, "seconds": round(time.time() - t0, 1), "uploaded": n, "s3": s3,
                      "summary": summary}, indent=1, default=str))
    return 0


def _upload(out, s3, region):
    from .common import upload
    try:
        return upload(out, s3, region)
    except Exception as e:  # noqa: BLE001 - results stay on disk
        print(f"upload failed: {e}", file=sys.stderr)
        return 0


if __name__ == "__main__":
    sys.exit(main())
