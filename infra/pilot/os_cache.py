# SPDX-License-Identifier: Apache-2.0
"""E5/E8 helpers for OS-OPT.
  python os_cache.py repeat <label> <n> <logs idx> <spans idx>   run 2 probe queries n times, record latency and
                                                                  cache-related node stats before/after
  python os_cache.py clear                                        POST /_cache/clear (accepted?)
  python os_cache.py watch <seconds> <label>                      poll health + nodes every 2 s (maintenance runs)
  python os_cache.py telemetry <seconds>                          sample _nodes/stats at 1 Hz, record call cost
All timings go to ~/work/evidence/e5 (local evidence) only."""
import json
import os
import sys
import time

from osclient import OS

OUT = os.path.expanduser("~/work/evidence/e5")
os.makedirs(OUT, exist_ok=True)
o = OS()


def cache_stats():
    code, j = o.req("GET", "/_nodes/stats")
    out = {}
    for nid, n in (j.get("nodes") or {}).items():
        flat = {}

        def walk(p, v):
            if isinstance(v, dict):
                for k, x in v.items():
                    walk(f"{p}.{k}" if p else k, x)
            elif isinstance(v, (int, float)) and "cache" in p.lower():
                flat[p] = v
        walk("", n)
        out[nid[:8]] = flat
    return out


def diff(a, b):
    d = {}
    for nid in b:
        for k, v in b[nid].items():
            dv = v - a.get(nid, {}).get(k, 0)
            if dv:
                d.setdefault(nid, {})[k] = dv
    return d


QUERIES = {
    "A2_red_24h": "source={S} | where span_kind = 'Server' and timestamp >= '2026-01-07 00:00:00' and timestamp < "
                  "'2026-01-08 00:00:00' | eval is_err = if(status_code = 'Error', 1, 0) | stats count() as req, "
                  "sum(is_err) as errors, avg(duration_ns) as avg_ns by span(timestamp, 5m) as bucket, service_name",
    "L1_hourly_7d": "source={L} | stats count() as n by span(timestamp, 1h) as hour, service_name",
}

cmd = sys.argv[1]
if cmd == "repeat":
    label, n, L, S = sys.argv[2], int(sys.argv[3]), sys.argv[4], sys.argv[5]
    rec = {"label": label, "runs": {}}
    before = cache_stats()
    for name, q in QUERIES.items():
        q = q.replace("{L}", L).replace("{S}", S)
        lat = []
        for i in range(n):
            code, j, el = o.ppl(q)
            lat.append({"i": i, "status": code, "elapsed_s": round(el, 4), "rows": len(j.get("datarows", [])),
                        "meta": {k: v for k, v in j.items() if k not in ("datarows", "schema")}})
        rec["runs"][name] = lat
    after = cache_stats()
    rec["cache_stat_delta"] = diff(before, after)
    rec["cache_stat_keys"] = sorted({k for v in after.values() for k in v})
    json.dump(rec, open(os.path.join(OUT, f"repeat-{label}.json"), "w"), indent=1)
    for name, lat in rec["runs"].items():
        print(label, name, [x["elapsed_s"] for x in lat], "status", {x["status"] for x in lat})
    print("cache delta (first node):", json.dumps(next(iter(rec["cache_stat_delta"].values()), {}))[:800])
elif cmd == "clear":
    code, j = o.req("POST", "/_cache/clear")
    print(code, json.dumps(j)[:500])
    for p in ("/_cache/clear?request=true", "/_cache/clear?query=true", "/_cache/clear?fielddata=true"):
        c, jj = o.req("POST", p)
        print(p, c, json.dumps(jj)[:200])
elif cmd == "watch":
    secs, label = int(sys.argv[2]), sys.argv[3]
    end = time.time() + secs
    with open(os.path.join(OUT, f"watch-{label}.jsonl"), "a") as f:
        while time.time() < end:
            t = time.time()
            try:
                c1, h = o.req("GET", "/_cluster/health", timeout=10)
                c2, nodes = o.req("GET", "/_cat/nodes?h=id,uptime,heap.percent,cpu&format=json", timeout=10)
            except Exception as e:  # endpoint can drop during maintenance
                c1, h, c2, nodes = 0, {"error": str(e)[:200]}, 0, []
            f.write(json.dumps({"t": round(t, 1), "health": h.get("status") if isinstance(h, dict) else None,
                                "nodes": h.get("number_of_nodes") if isinstance(h, dict) else None,
                                "unassigned": h.get("unassigned_shards") if isinstance(h, dict) else None,
                                "http": [c1, c2], "cat_nodes": nodes}) + "\n")
            f.flush()
            time.sleep(max(0, 2 - (time.time() - t)))
elif cmd == "telemetry":
    secs = int(sys.argv[2])
    samples = []
    end = time.time() + secs
    while time.time() < end:
        t = time.time()
        code, j = o.req("GET", "/_nodes/stats/os,jvm,thread_pool,fs,process,indices,breaker")
        samples.append({"t": t, "call_s": time.time() - t, "status": code})
        time.sleep(max(0, 1 - (time.time() - t)))
    n = next(iter(j["nodes"].values()))
    fields = {
        "os": list(n.get("os", {}).keys()), "os.cpu": n.get("os", {}).get("cpu"),
        "jvm.mem": list(n.get("jvm", {}).get("mem", {}).keys()), "jvm.gc": n.get("jvm", {}).get("gc"),
        "thread_pools": sorted(n.get("thread_pool", {}).keys()), "fs.io_stats": n.get("fs", {}).get("io_stats"),
        "breakers": sorted(n.get("breakers", {}).keys()), "indices": sorted(n.get("indices", {}).keys()),
    }
    json.dump({"samples": samples, "fields": fields, "example": n}, open(os.path.join(OUT, "telemetry.json"), "w"), indent=1)
    cs = sorted(s["call_s"] for s in samples)
    print("samples", len(samples), "call_s p50", round(cs[len(cs) // 2], 3), "max", round(cs[-1], 3))
    print(json.dumps(fields)[:3000])
