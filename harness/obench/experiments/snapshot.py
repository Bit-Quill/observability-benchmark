# SPDX-License-Identifier: Apache-2.0
"""X3: manual snapshot of a loaded tier to S3 and restore onto a second domain of the same type.

Steps (each request and answer recorded verbatim; a refused step ends the experiment with that answer):
  register   PUT _snapshot/<repo> (type s3, bucket, base_path under exp/<run>/, role_arn) on the source domain
  snapshot   PUT _snapshot/<repo>/<snap> for the loaded indexes, polled until it ends; wall time
  register   the same repository on the restore domain with readonly: true; list the snapshots it sees
  restore    POST _snapshot/<repo>/<snap>/_restore, polled until the indexes answer the G-03 identity; wall time
  identity   G-03 (counts and checksums) on the restored indexes against the dataset manifest
  answers    the TC-VAL-01 answer check (every catalog query, OS-OPT against ClickHouse) on the source and on the
             restored indexes; the verdicts must agree query by query
  latency    a few queries on both domains: identical query plans (`_explain`) and median latency of 9 runs
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from .common import save

REPO = "obench-exp"
LAT_QUERIES = ("Q7", "Q26", "Q4", "Q19", "Q12", "Q17", "Q18")   # D-104: the unified ids of the earlier set


def _req(http, method, path, body=None, timeout_s=120.0):
    code, j = http.json(method, path, body, timeout_s=timeout_s)
    return {"request": f"{method} {path}", "body": body, "status": code, "response": j}


def repo_body(env: dict, readonly: bool = False) -> dict:
    b, _, p = env["exp"]["s3"][5:].partition("/")
    s = {"bucket": b, "base_path": p.rstrip("/") + "/os-snapshots", "region": env["region"],
         "role_arn": env["exp"]["snap_role_arn"], "server_side_encryption": True}
    if readonly:
        s["readonly"] = True
    return {"type": "s3", "settings": s}


def _wait_snapshot(http, snap, timeout_s=7200):
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout_s:
        code, j = http.json("GET", f"/_snapshot/{REPO}/{snap}")
        s = ((j or {}).get("snapshots") or [{}])[0] if code == 200 else {}
        last = s or {"status": code, "response": j}
        if s.get("state") in ("SUCCESS", "FAILED", "PARTIAL", "INCOMPATIBLE"):
            return s, round(time.time() - t0, 1)
        time.sleep(3)
    return last, None


def _identity(env, man, data_dir):
    from ..loaders import OsLoader
    from ..rowcheck import check_systems
    g = check_systems(env, data_dir, man, [("os", OsLoader(), t) for t in ("logs", "spans")])
    return g, g["results"]


def _lat_texts(env, pools):
    from ..env import names
    from ..qualify.e10 import literals, load_catalog, render
    params, qs = load_catalog()
    nm = {k: v for k, v in names(env).items() if k != "load"}
    return [(q["id"], render(q["ppl"], q["macros"], {**literals(params, pools, q), **nm}))
            for q in qs if q["id"] in LAT_QUERIES]


def _latency(env, texts, n=9):
    from ..backends.ppl import PplBackend
    be = PplBackend(env)
    out = {}
    for qid, t in texts:
        ex = be.explain(t)
        be.execute(t, timeout_s=120, query_id=f"x3-warm-{qid}")
        ms = []
        for i in range(n):
            r = be.execute(t, timeout_s=120, query_id=f"x3-{qid}-{i}", capture=False)
            if r.status == "ok":
                ms.append((r.t_end_ns - r.t_start_ns) / 1e6)
        ms.sort()
        out[qid] = {"median_ms": ms[len(ms) // 2] if ms else None, "runs": len(ms),
                    "plan": (ex.rows or [[None]])[0][0] if ex.status == "ok" else ex.error}
    return out


def run(env: dict, out: Path, *, data_dir: str, pools_path: str, restore_env: dict | None, log=print) -> dict:
    from ..backends.ppl import os_http
    from ..env import names
    from ..qualify.e10 import run_e10
    out = Path(out)
    src = os_http(env)
    man = json.loads(Path(data_dir, "manifest.json").read_text())
    nm = names(env)
    indices = [nm["os_logs"], nm["os_spans"]]
    res = {"experiment": "x3", "source": env["os"]["domain"], "restore": restore_env and restore_env["os"]["domain"],
           "indices": indices, "steps": {}}
    st = res["steps"]

    def done(conclusion):
        res["conclusion"] = conclusion
        save(out, "result.json", res)
        log(conclusion)
        return res
    st["register_source"] = _req(src, "PUT", f"/_snapshot/{REPO}", repo_body(env))
    save(out, "result.json", res)
    if st["register_source"]["status"] != 200:
        return done("repository registration refused on the source domain")
    st["verify_source"] = _req(src, "POST", f"/_snapshot/{REPO}/_verify")
    snap = "x3-" + time.strftime("%Y%m%dt%H%M%S", time.gmtime())
    t0 = time.time()
    st["snapshot_request"] = _req(src, "PUT", f"/_snapshot/{REPO}/{snap}",
                                  {"indices": ",".join(indices), "include_global_state": False})
    if st["snapshot_request"]["status"] != 200:
        return done("snapshot request refused")
    info, secs = _wait_snapshot(src, snap)
    st["snapshot"] = {"info": info, "seconds": secs, "wall_s": round(time.time() - t0, 1)}
    code, j = src.json("GET", f"/_snapshot/{REPO}/{snap}/_status")
    st["snapshot_status"] = {"status": code, "stats": ((j or {}).get("snapshots") or [{}])[0].get("stats")
                             if code == 200 else j}
    save(out, "result.json", res)
    if (info or {}).get("state") != "SUCCESS":
        return done(f"snapshot did not succeed: {(info or {}).get('state')}")
    if not restore_env:
        return done("snapshot ok; no restore domain given")
    dst = os_http(restore_env)
    st["register_restore"] = _req(dst, "PUT", f"/_snapshot/{REPO}", repo_body(env, readonly=True))
    if st["register_restore"]["status"] != 200:
        return done("read-only registration refused on the restore domain")
    st["list_restore"] = _req(dst, "GET", f"/_snapshot/{REPO}/_all")
    for i in indices:
        dst.json("DELETE", f"/{i}")
    t0 = time.time()
    st["restore_request"] = _req(dst, "POST", f"/_snapshot/{REPO}/{snap}/_restore",
                                 {"indices": ",".join(indices), "include_global_state": False}, timeout_s=300)
    if st["restore_request"]["status"] != 200:
        return done("restore refused")
    polls = []
    g = None
    while time.time() - t0 < 7200:
        code, h = dst.json("GET", "/_cluster/health?level=indices", timeout_s=30)
        rec = {"t": round(time.time() - t0, 1), "status": (h or {}).get("status"),
               "initializing": (h or {}).get("initializing_shards"), "unassigned": (h or {}).get("unassigned_shards")}
        polls.append(rec)
        if rec["status"] == "green" and not rec["initializing"] and not rec["unassigned"]:
            g, rs = _identity(restore_env, man, data_dir)
            rec["identity_pass"] = g["pass"]
            if g["pass"]:
                break
        time.sleep(5)
    st["restore"] = {"seconds_to_identity": round(time.time() - t0, 1) if g and g["pass"] else None,
                     "polls": polls[-20:], "first_green_s": next((p["t"] for p in polls if p["status"] == "green"),
                                                                 None)}
    code, j = dst.json("GET", f"/_cat/indices/{','.join(indices)}?format=json&bytes=b")
    st["restored_indices"] = j
    code, j = src.json("GET", f"/_cat/indices/{','.join(indices)}?format=json&bytes=b")
    st["source_indices"] = j
    g, rs = _identity(restore_env, man, data_dir)
    st["identity_restored"] = {"pass": g["pass"], "results": rs, "checks": g["checks"]}
    save(out, "result.json", res)
    pools = json.loads(Path(pools_path).read_text())
    log("answers on the source")
    a = run_e10(env, pools, str(out / "e10-source"))
    log("answers on the restored indexes")
    b = run_e10(restore_env, pools, str(out / "e10-restored"))
    va = json.loads((out / "e10-source" / "compare.json").read_text())
    vb = json.loads((out / "e10-restored" / "compare.json").read_text())
    st["answers"] = {"source_summary": a if not isinstance(a, dict) else {k: v for k, v in a.items()
                                                                          if not isinstance(v, list)},
                     "restored_summary": b if not isinstance(b, dict) else {k: v for k, v in b.items()
                                                                            if not isinstance(v, list)},
                     "verdicts_differ": _verdict_diff(va, vb)}
    save(out, "result.json", res)
    texts = _lat_texts(env, pools)
    la, lb = _latency(env, texts), _latency(restore_env, texts)
    st["latency"] = {q: {"source_ms": la[q]["median_ms"], "restored_ms": lb[q]["median_ms"],
                         "ratio": round(lb[q]["median_ms"] / la[q]["median_ms"], 2)
                         if la[q]["median_ms"] and lb[q]["median_ms"] else None,
                         "same_plan": _plan_norm(la[q]["plan"]) == _plan_norm(lb[q]["plan"])} for q in la}
    (out / "plans.json").write_text(json.dumps({"source": la, "restored": lb}, indent=1))
    res["pass"] = bool(st["identity_restored"]["pass"] and not st["answers"]["verdicts_differ"])
    return done("snapshot and restore ok" if res["pass"] else "restore finished with differences")


def _plan_norm(p):
    import re
    return re.sub(r"obench-[a-z]+-r\b|\d+", "#", str(p))


def _verdict_diff(a, b) -> list:
    def m(x):
        items = x.get("queries") if isinstance(x, dict) else x
        return {r.get("id"): (r.get("ppl") or {}).get("verdict", r.get("verdict")) for r in items or []}
    ma, mb = m(a), m(b)
    return [{"query": q, "source": ma.get(q), "restored": mb.get(q)} for q in sorted(set(ma) | set(mb))
            if ma.get(q) != mb.get(q)]
