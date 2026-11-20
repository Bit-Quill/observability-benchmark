# SPDX-License-Identifier: Apache-2.0
"""X1: `_bulk` latency against request size and against requests in flight, on an OS-OPT domain.

Bodies are built once from the tier's log files (the `logs` documents of the index layout the dataset's manifest
needs, D-164, and the scratch indexes have that layout's body) and written to disk, so the client spends
no CPU on encoding while it measures. Each in-flight request has its own process (no shared interpreter lock), signs
its request before the clock starts and sends the next one as soon as the previous answer is read (closed loop).
Each step loads into a fresh scratch index that is deleted afterwards. Per request: send and answer wall times,
client round trip, the server's `took`, HTTP status, item errors. Per step: requests, latency percentiles, docs/s and
MB/s, plus `_nodes/stats` (CPU, every thread pool, indexing) over the measured window.

A fixed per-request floor shows up as a positive intercept of latency over size at one request in flight, and as
throughput that rises in proportion to the requests in flight until the domain saturates.
"""
from __future__ import annotations

import json
import multiprocessing as mp
import os
import time
from pathlib import Path

from .common import NodeSampler, linfit, pct, save, summarize_nodes

MB = 1024 * 1024
# pre-encoded: the signer and the HTTP layer must see the same query string (`,` and `*` escaped)
FILTER = "filter_path=took%2Cerrors%2Citems.%2A.error.type"


def dataset_layout(data_dir: str) -> str:
    """The index layout the dataset in data_dir needs (its manifest, D-164)."""
    from ..osmapping import layout_of
    return layout_of(json.loads(Path(data_dir, "manifest.json").read_text()))


def build_bodies(data_dir: str, out: Path, sizes_mb: list, n_bodies: int = 8, max_docs: int = 400_000) -> dict:
    """NDJSON bodies per size from the first log files: out/bodies/<size>/<i>.ndjson + index.json (docs, bytes), the
    documents of the dataset's index layout (index.json `layout`; bodies of another layout are built again). An
    attribute value the layout cannot take raises RuntimeError (D-142)."""
    from collections import Counter

    import pyarrow.parquet as pq

    from ..loaders.osdocs import docs
    man = json.loads(Path(data_dir, "manifest.json").read_text())
    from ..osmapping import layout_of
    lay = layout_of(man)
    idx = out / "bodies" / "index.json"
    if idx.exists():
        have = json.loads(idx.read_text())
        if have.pop("layout", None) == lay and all(str(s) in have for s in sizes_mb):
            return have
    files = [str(Path(data_dir) / f["path"]) for f in sorted(man["files"], key=lambda f: f["path"])
             if f["signal"] == "logs"]
    action = json.dumps({"index": {}}).encode() + b"\n"
    lines = []
    unmapped = Counter()
    for f in files:
        for batch in pq.ParquetFile(f).iter_batches(batch_size=20000):
            for d in docs(batch, "logs", unmapped, lay):
                lines.append(action + json.dumps(d, separators=(",", ":"), ensure_ascii=False).encode() + b"\n")
            if unmapped:
                raise RuntimeError("%s: unmapped attribute values %s" % (f, dict(unmapped)))
            if len(lines) >= max_docs:
                break
        if len(lines) >= max_docs:
            break
    res = {}
    pos = 0
    for s in sizes_mb:
        d = out / "bodies" / str(s)
        d.mkdir(parents=True, exist_ok=True)
        lim = int(s * MB)
        recs = []
        for i in range(n_bodies):
            buf, nb = [], 0
            while True:
                ln = lines[pos % len(lines)]
                if buf and nb + len(ln) > lim:
                    break
                buf.append(ln)
                nb += len(ln)
                pos += 1
            p = d / f"{i}.ndjson"
            p.write_bytes(b"".join(buf))
            recs.append({"file": str(p), "docs": len(buf), "bytes": nb})
        res[str(s)] = recs
    idx.write_text(json.dumps(dict(res, layout=lay), indent=1))
    return res


def _worker(args):
    """One request in flight: closed loop until `t_end` (wall clock), records written to `rec_path` as JSONL."""
    endpoint, region, index, bodies, t_start, t_end, rec_path, wid = args[:8]
    from ..backends.ppl import OsHttp
    http = OsHttp(endpoint, region, **(args[8] if len(args) > 8 else {}))   # D-171: auth_opts of the parent's client
    data = [(Path(b["file"]).read_bytes(), b["docs"], b["bytes"]) for b in bodies]
    http.json("GET", "/", timeout_s=10)  # warm the connection and the credentials before the start barrier
    while time.time() < t_start:
        time.sleep(min(0.05, max(0.0, t_start - time.time())))
    k = wid
    with open(rec_path, "w") as f:
        while time.time() < t_end:
            body, ndocs, nbytes = data[k % len(data)]
            k += 1
            prep = http.prepare("POST", f"/{index}/_bulk?{FILTER}", body, ndjson=True)
            w0 = time.time()
            st, c, t0, t1, err = http.send_prepared(prep, timeout_s=300)
            w1 = time.time()
            took, errors, item_err = None, None, 0
            if st == 200 and c:
                try:
                    j = json.loads(c)
                    took, errors = j.get("took"), j.get("errors")
                    item_err = len(j.get("items") or [])
                except ValueError:
                    pass
            f.write(json.dumps({"w": wid, "w0": round(w0, 4), "w1": round(w1, 4), "ms": round((t1 - t0) / 1e6, 2),
                                "took": took, "st": st, "errors": errors, "item_err": item_err, "docs": ndocs,
                                "bytes": nbytes, "err": err[:200] if err else (None if st == 200 else
                                                                               c[:300].decode("utf-8", "replace"))})
                    + "\n")
            if st == 429:
                time.sleep(0.2)
    return rec_path


def run_step(env: dict, out: Path, sampler: NodeSampler, bodies: dict, size, conc: int, *, warmup_s: float,
             measure_s: float, extra_settings: dict | None, label: str, layout: str) -> dict:
    from ..backends.ppl import os_http
    from ..loaders.os_bulk import index_body
    http = os_http(env)
    index = f"exp-{label}".lower().replace(".", "-")
    body = index_body(env, "logs", layout_=layout)       # the body of the layout the bodies were built for
    if extra_settings:
        body["settings"].update(extra_settings)
    http.json("DELETE", f"/{index}")
    code, j = http.json("PUT", f"/{index}", body)
    if code >= 300:
        return {"label": label, "size_mb": size, "conc": conc, "error": f"create index HTTP {code}: {json.dumps(j)[:1500]}"}
    recs_dir = out / "requests" / label
    recs_dir.mkdir(parents=True, exist_ok=True)
    t_start = time.time() + 6 + conc * 0.08
    t_m0, t_end = t_start + warmup_s, t_start + warmup_s + measure_s
    sampler.label = label
    bl = bodies[str(size)]
    jobs = [(http.endpoint, env["region"], index, [bl[(w + i) % len(bl)] for i in range(2)], t_start, t_end,
             str(recs_dir / f"w{w:03d}.jsonl"), w) + ((http.auth_opts(),) if http.auth_opts() else ())
            for w in range(conc)]
    ctx = mp.get_context("spawn")
    with ctx.Pool(conc) as pool:
        pool.map(_worker, jobs, chunksize=1)
    t_done = time.time()
    sampler.label = None
    rows = []
    for p in sorted(recs_dir.glob("w*.jsonl")):
        rows += [json.loads(x) for x in open(p)]
    win = [r for r in rows if r["w0"] >= t_m0 and r["w1"] <= t_end]
    ok = [r for r in win if r["st"] == 200]
    lat = [r["ms"] for r in ok]
    took = [r["took"] for r in ok if r.get("took") is not None]
    # throughput: requests completed inside the measured window
    done = [r for r in rows if t_m0 <= r["w1"] <= t_end and r["st"] == 200]
    res = {"label": label, "size_mb": size, "conc": conc, "index": index, "extra_settings": extra_settings,
           "t_start": t_start, "t_measure": [t_m0, t_end], "requests_total": len(rows), "requests_window": len(win),
           "ok": len(ok), "status_counts": {}, "item_errors": sum(r["item_err"] for r in win),
           "errors_flag": sum(1 for r in win if r.get("errors")),
           "latency_ms": {"min": min(lat) if lat else None, "p50": pct(lat, .5), "p90": pct(lat, .9),
                          "p99": pct(lat, .99), "max": max(lat) if lat else None,
                          "mean": sum(lat) / len(lat) if lat else None},
           "took_ms": {"min": min(took) if took else None, "p50": pct(took, .5), "p90": pct(took, .9)},
           "docs_per_s": round(sum(r["docs"] for r in done) / measure_s, 1),
           "mb_per_s": round(sum(r["bytes"] for r in done) / measure_s / MB, 3),
           "req_per_s": round(len(done) / measure_s, 3),
           "body_docs": bl[0]["docs"], "body_bytes": bl[0]["bytes"],
           "error_samples": [r["err"] for r in win if r.get("err")][:3]}
    for r in win:
        res["status_counts"][str(r["st"])] = res["status_counts"].get(str(r["st"]), 0) + 1
    res["domain"] = summarize_nodes(sampler.path, label, t_m0, t_end)
    http.json("DELETE", f"/{index}")
    res["wall_s"] = round(time.time() - t_start, 1)
    res["tail_s"] = round(t_done - t_end, 1)
    return res


def run(env: dict, out: Path, *, data_dir: str, sizes=(0.01, 0.1, 1, 5, 10), conc_size=10,
        conc_grid=(1, 2, 4, 8, 16, 24, 32, 48, 64, 96, 128), conc_small=(1, 4, 16, 64), small_size=1,
        warmup_s=15.0, measure_s=60.0, settle_s=15.0, extra_settings=None, prefix="x1", log=print) -> dict:
    from ..backends.ppl import os_http
    out = Path(out)
    all_sizes = sorted(set(list(sizes) + [conc_size] + ([small_size] if conc_small else [])))
    bodies = build_bodies(data_dir, out, all_sizes)
    lay = dataset_layout(data_dir)
    http = os_http(env)
    sampler = NodeSampler(http, out / "nodes_stats.jsonl").start()
    steps = []
    res = {"experiment": prefix, "domain": env["os"]["domain"], "instance_type": env["os"]["instance_type"],
           "data_nodes": env["os"]["count"], "service_software": (env["os"].get("service_software") or {})
           .get("CurrentVersion"), "warmup_s": warmup_s, "measure_s": measure_s, "steps": steps,
           "client": os.uname().nodename, "client_cpus": os.cpu_count(), "layout": lay}

    def step(size, conc, phase):
        label = f"{prefix}-{phase}-s{size}-c{conc}"
        log(f"step {label}")
        r = run_step(env, out, sampler, bodies, size, conc, warmup_s=warmup_s, measure_s=measure_s,
                     extra_settings=extra_settings, label=label, layout=lay)
        r["phase"] = phase
        steps.append(r)
        save(out, "result.json", res)
        log(json.dumps({k: r.get(k) for k in ("label", "ok", "docs_per_s", "mb_per_s")} |
                       {"p50": r.get("latency_ms", {}).get("p50"), "took50": r.get("took_ms", {}).get("p50")}))
        time.sleep(settle_s)
        return r
    try:
        for s in sizes:
            step(s, 1, "size")
        best, flat = 0.0, 0
        for c in conc_grid:
            r = step(conc_size, c, "conc")
            th = r.get("docs_per_s") or 0
            if th > best * 1.05:
                best, flat = th, 0
            else:
                flat += 1
            if flat >= 2 or (r.get("status_counts", {}).get("429", 0) > r.get("ok", 0)):
                break
        for c in conc_small:
            step(small_size, c, "conc-small")
    finally:
        sampler.stop()
    res["analysis"] = analyse(steps)
    save(out, "result.json", res)
    return res


def analyse(steps: list) -> dict:
    sz = [s for s in steps if s.get("phase") == "size" and s.get("latency_ms", {}).get("p50") is not None]
    fit = linfit([s["body_bytes"] / MB for s in sz], [s["latency_ms"]["p50"] for s in sz])
    fit_took = linfit([s["body_bytes"] / MB for s in sz if s["took_ms"]["p50"] is not None],
                      [s["took_ms"]["p50"] for s in sz if s["took_ms"]["p50"] is not None])
    conc = [s for s in steps if s.get("phase") == "conc" and s.get("docs_per_s")]
    base = conc[0]["docs_per_s"] if conc else None
    best = max(conc, key=lambda s: s["docs_per_s"]) if conc else None
    return {"size_fit_p50_ms": fit, "size_fit_took_ms": fit_took,
            "size_table": [{"mb": round(s["body_bytes"] / MB, 3), "p50_ms": s["latency_ms"]["p50"],
                            "min_ms": s["latency_ms"]["min"], "took_p50": s["took_ms"]["p50"],
                            "mb_per_s": s["mb_per_s"]} for s in sz],
            "conc_table": [{"conc": s["conc"], "docs_per_s": s["docs_per_s"], "mb_per_s": s["mb_per_s"],
                            "p50_ms": s["latency_ms"]["p50"], "p99_ms": s["latency_ms"]["p99"],
                            "speedup": round(s["docs_per_s"] / base, 2) if base else None,
                            "cpu_mean": _mean([n.get("cpu_mean") for n in s["domain"]["nodes"].values()]),
                            "pools": {k: v for k, v in list(s["domain"]["pools"].items())[:6]},
                            "status": s["status_counts"]} for s in conc],
            "best_conc": best and {"conc": best["conc"], "docs_per_s": best["docs_per_s"],
                                   "mb_per_s": best["mb_per_s"]}}


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 1) if xs else None
