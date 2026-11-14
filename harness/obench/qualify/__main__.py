# SPDX-License-Identifier: Apache-2.0
"""Engine-side end-to-end check on a deployed environment, run on a client host:

  python -m obench.qualify e2e --env /opt/obench/env.json --load s --dataset samples/S --out /opt/obench/out/s
      [--steps configure,compat,envqual,cal,fetch,load,identity,pools,e10,cold,cloudwatch] [--fio-s 60] [--noop 1000]

Steps write JSON files under OUT; telemetry runs from the first to the last step and lands in OUT/telemetry/.
Each step's outcome (ok/failed, seconds, short result) is appended to OUT/e2e.json as it finishes. The last line
printed is `EXIT=<0|1>`; 1 when any step failed.

Other commands: load, identity, pools, e10, cold, compat, envqual, cal, mark-catalog (see --help).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
from pathlib import Path

from ..env import load_env, names

ALL_STEPS = ("configure", "compat", "envqual", "cal", "fetch", "load", "identity", "pools", "e10", "cold",
             "cloudwatch")
CAL_QUERIES = ("Q18", "Q4", "Q1")   # plans/headline-T0.yaml set cal_cross


def _cross_queries(env, pools):
    from .e10 import literals, load_catalog, render
    params, qs = load_catalog()
    nm = {k: v for k, v in names(env).items() if k != "load"}
    out = {"os": [], "ch": []}
    for q in qs:
        if q["id"] in CAL_QUERIES:
            vals = {**literals(params, pools, q), **nm}
            out["os"].append((q["id"], render(q["ppl"], q["macros"], vals)))
            out["ch"].append((q["id"], render(q["clickhouse_sql"], q["macros"], vals)))
    return out


def e2e(a) -> int:
    from ..cold import EngColdCycler
    from ..loaders import ChLoader, OsLoader, check_identity, fetch_dataset, files_for
    from ..loaders.pools import derive_pools
    from ..telemetry import EngTelemetry, pull_cloudwatch
    from . import cal, compat, hosts
    from .e10 import run_e10
    env = load_env(a.env)
    env["load"] = a.load
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    steps = a.steps.split(",") if a.steps else list(ALL_STEPS)
    log = {"env": a.env, "load": a.load, "dataset": a.dataset, "steps": []}
    state = {}
    tel = EngTelemetry()
    tel.start(env, str(out))
    t_tel0 = time.time()
    failed = False

    def step(name, fn):
        nonlocal failed
        if name not in steps:
            return None
        t0 = time.time()
        rec = {"step": name, "start": round(t0, 3)}
        print(f"== {name}", flush=True)
        try:
            r = fn()
            rec.update({"ok": True, "result": r})
        except Exception as e:
            failed = True
            rec.update({"ok": False, "error": str(e)[:2000], "trace": traceback.format_exc()[-4000:]})
            r = None
        rec["seconds"] = round(time.time() - t0, 1)
        log["steps"].append(rec)
        (out / "e2e.json").write_text(json.dumps(log, indent=1, default=str))
        print(json.dumps({k: rec[k] for k in ("step", "ok", "seconds")}), flush=True)
        return r

    step("configure", lambda: compat.configure_os_t0(env, str(out))["ok"])
    step("compat", lambda: {"g01": compat.g01(env, str(out))["pass"], "g11": compat.g11(env, str(out))["pass"],
                            "g14": compat.g14(env, str(out))["pass"],
                            "facts": bool(compat.os_facts(env, str(out)))})
    step("envqual", lambda: hosts.run_all(env, str(out), fio_s=a.fio_s, iperf_s=a.iperf_s, cpu_s=a.cpu_s))

    def fetch():
        r = fetch_dataset(env, a.dataset, a.data_dir)
        state["man"] = r["manifest"]
        return {"files": r["files"], "rows": r["manifest"].get("rows")}
    step("fetch", fetch)
    if "man" not in state and Path(a.data_dir, "manifest.json").exists():
        state["man"] = json.loads(Path(a.data_dir, "manifest.json").read_text())

    def load():
        man = state["man"]
        res = {}
        ch, os_ = ChLoader(), OsLoader()
        for t in ("logs", "spans"):
            r = ch.load(env, man, t, files_for(a.data_dir, man, t), str(out / "load"))
            res[f"ch_{t}"] = {"errors": r["errors"], "files": r["files"]}
        for t, sig in (("logs", "logs"), ("spans", "spans"), ("qlogs", "logs")):
            r = os_.load(env, man, t, files_for(a.data_dir, man, sig), str(out / "load"))
            res[f"os_{t}"] = r["totals"]
        return res
    step("load", load)

    def identity():
        ch, os_ = ChLoader(), OsLoader()
        rs = [ch.identity(env, "logs"), ch.identity(env, "spans"), os_.identity(env, "logs"),
              os_.identity(env, "spans"), os_.identity(env, "qlogs")]
        g = check_identity(state["man"], rs)
        g["results"] = rs
        (out / "load-check.json").write_text(json.dumps(g, indent=1))
        return {"pass": g["pass"], "checks": [(c["system"], c["target"], c["ok"]) for c in g["checks"]]}
    step("identity", identity)

    def pools():
        state["pools"] = derive_pools(env, str(out / "pools.json"))
        return {k: len(v) for k, v in state["pools"].items() if not k.startswith("_")}
    step("pools", pools)
    if "pools" not in state and (out / "pools.json").exists():
        state["pools"] = json.loads((out / "pools.json").read_text())

    step("cal", lambda: (lambda r: {"pass": r["pass"], "noop": r["noop"],
                                    "cross": [(c["system"], c["query"], c["agree"]) for c in r["cross"]]})(
        cal.cal01(env, str(out), n_noop=a.noop, n_cross=a.cross,
                  cross=_cross_queries(env, state.get("pools", {})) if state.get("pools") else None)))
    step("e10", lambda: run_e10(env, state["pools"], str(out / "e10"), timeout_s=a.query_timeout))
    cold = EngColdCycler()
    step("cold", lambda: {s: (lambda r: {"g16_pass": r["g16_pass"], "total_s": r["total_s"]})(
        cold.cycle(env, s, str(out))) for s in ("ch", "os")})
    tel.stop()
    log["telemetry"] = json.loads((out / "telemetry" / "coverage.json").read_text())
    if "cloudwatch" in steps:
        time.sleep(a.cw_wait_s)
    step("cloudwatch", lambda: pull_cloudwatch(env, t_tel0, time.time(), str(out)))
    (out / "e2e.json").write_text(json.dumps(log, indent=1, default=str))
    print(f"EXIT={1 if failed else 0}", flush=True)
    return 1 if failed else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="obench-qualify")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("e2e")
    e.add_argument("--env", required=True)
    e.add_argument("--load", required=True)
    e.add_argument("--dataset", required=True, help="S3 prefix of the dataset, e.g. samples/S")
    e.add_argument("--data-dir", default=None)
    e.add_argument("--out", required=True)
    e.add_argument("--steps", default="")
    e.add_argument("--fio-s", type=int, default=60)
    e.add_argument("--iperf-s", type=int, default=30)
    e.add_argument("--cpu-s", type=int, default=10)
    e.add_argument("--noop", type=int, default=1000)
    e.add_argument("--cross", type=int, default=100)
    e.add_argument("--query-timeout", type=float, default=120.0)
    e.add_argument("--cw-wait-s", type=int, default=240)
    m = sub.add_parser("mark-catalog")
    m.add_argument("--compare", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "e2e":
        a.data_dir = a.data_dir or f"/opt/obench/data/{a.dataset.rstrip('/').split('/')[-1]}"
        return e2e(a)
    if a.cmd == "mark-catalog":
        from .e10 import mark_catalog
        print(json.dumps(mark_catalog(a.compare), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
