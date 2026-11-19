# SPDX-License-Identifier: Apache-2.0
"""Dataset check and literal pools (`obgen check`).

Re-reads every file of a generated dataset and verifies, per file and across files:
  * the manifest: SHA-256, size, rows, contiguous `row_id` ranges, the per-signal checksums of section 6;
  * row order: timestamps never decrease within a file or from one file to the next;
  * whole-millisecond log timestamps;
  * invariants I-1..I-6 of docs/data-generation.md section 3.3;
  * no capture identity (scrub.py rules: account id, instance id, cloud host names, private addresses, 12-digit
    numbers in resource attributes) in bodies or attributes, read one record batch at a time;
  * with a seed type table (D-164), every attribute value parses as its key's type (`attribute_type_errors`);
  * every planted pattern's measured row count equals the number of rows the generator planted it in (terms,
    phrases and fragments), so their selectivity is known exactly.
Files are checked in parallel processes, capped by the available memory; a worker that dies fails the check.
Then writes `pools.json` (the literal pools of queries/catalog/params.yaml, every element with its measured row count,
reserved first-run and cold elements, and the windowed pools of obgen.windowed, D-98) and `check.json` (all results).
`error_share` counts bodies containing the word "error" (invariant I-6, the selectivity of QB15);
`severity_error_share` counts records of severity >= ERROR (17), incident records included, which is what the error
filters of the persona queries select. Exit status 0 only if every check passes.
"""
import json
import os
import time
from collections import Counter, defaultdict
from multiprocessing import get_context

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from .gen import MS, NS, P, Plan, Tier, _sha_file
from .mix import hex128, khash, unit_float
from . import attrtypes, windowed
from .scrub import arrow_findings

WIN15 = 15 * 60 * NS
RX_I1 = (r'^logtype=ws:access http_status=(?P<st>[0-9]+) method=[A-Z?-]+ uri="[^"]*" bytes=[0-9]+ '
         r'duration_ms=-?[0-9]+ user_agent="[^"]*" true_client_ip=[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+ '
         r'request_id=[0-9a-f]{16}( [a-z0-9]+)*$')
RX_I2 = r"(^|[^a-z0-9_])logtype[^a-z0-9_]+ws:access"
RX_I3 = r"(^|[^a-z0-9_])level[^a-z0-9_]+error"
I1_FIELDS = ("logtype=ws:access", "http_status=", 'uri="', 'user_agent="', "true_client_ip=")

_CTX = {}


def _sum(a):
    return int(pc.sum(pc.cast(a, pa.int64())).as_py() or 0)


def _vc(arr):
    vc = pc.value_counts(arr)
    return {v: int(c) for v, c in zip(vc.field("values").to_pylist(), vc.field("counts").to_pylist())}


LOG_COLS = ["row_id", "timestamp", "observed_timestamp", "trace_id", "severity_text", "severity_number", "service_name",
            "k8s_namespace_name", "k8s_pod_name", "cluster_region", "logtype", "http_status", "body"]


def _file_logs(path, patterns, traces):
    t = pq.read_table(path, columns=LOG_COLS)
    n = t.num_rows
    body = t["body"].combine_chunks()
    low = pc.ascii_lower(body)
    ts = pc.cast(t["timestamp"], pa.int64()).to_numpy()
    obs = pc.cast(t["observed_timestamp"], pa.int64()).to_numpy()
    rid = t["row_id"].to_numpy().astype(np.int64)
    out = {"rows": n, "row_id_min": int(rid.min()), "row_id_max": int(rid.max()),
           "row_id_contiguous": bool(np.array_equal(rid, np.arange(rid[0], rid[0] + n))),
           "sums": [int((rid % P).sum()), int(((rid * 7919) % P).sum()), _sum(pc.utf8_length(body))],
           "ts_first": int(ts[0]), "ts_last": int(ts[-1]), "order_bad": int((np.diff(ts) < 0).sum()),
           "ms_bad": int((ts % MS != 0).sum() + (obs % MS != 0).sum())}
    logtype = t["logtype"].combine_chunks()
    acc = pc.equal(logtype, "access")
    accb = acc.to_numpy(zero_copy_only=False)
    # I-1
    ab = body.filter(acc)
    full = pc.match_substring_regex(ab, RX_I1)
    st = pc.extract_regex(ab, r"^logtype=ws:access http_status=(?P<st>[0-9]+) ").field("st")
    eq = pc.equal(pc.fill_null(st, "?"), t["http_status"].combine_chunks().filter(acc))
    bad1 = pc.invert(pc.and_(full, eq))
    for fld in I1_FIELDS:
        bad1 = pc.or_(bad1, pc.not_equal(pc.count_substring(ab, fld), 1))
    nonacc_status = pc.and_(pc.invert(acc), pc.not_equal(t["http_status"].combine_chunks(), ""))
    nonacc_line = pc.and_(pc.invert(acc), pc.match_substring(body, "logtype=ws:access"))
    out["I1_bad"] = _sum(bad1) + _sum(nonacc_status) + _sum(nonacc_line)
    # I-2, I-3: token pairs only inside the literal
    out["I2_bad"] = _sum(pc.not_equal(pc.count_substring_regex(low, RX_I2), pc.count_substring(low, "logtype=ws:access")))
    out["I3_bad"] = _sum(pc.not_equal(pc.count_substring_regex(low, RX_I3), pc.count_substring(low, '"level":"error"')))
    # I-4, I-5
    out["I4_bad"] = _sum(pc.invert(pc.match_substring_regex(body, "[A-Za-z0-9_]"))) + \
        _sum(pc.match_substring(body, '"LOG_LEVEL":""'))
    out["I5_bad"] = n - _sum(pc.string_is_ascii(body))
    # formats, attributes
    fmt = np.where(accb, "access", "plain").astype(object)
    jl = pc.starts_with(body, '{"level":"').to_numpy(zero_copy_only=False)
    jL = pc.starts_with(body, '{"LOG_LEVEL":"').to_numpy(zero_copy_only=False)
    fmt[jl] = "json-level"
    fmt[jL] = "json-LOG_LEVEL"
    out["formats"] = dict(Counter(fmt.tolist()))
    svc = t["service_name"].combine_chunks()
    out["services"] = _vc(svc)
    err = pc.match_substring(low, "error")
    out["error_rows_by_service"] = _vc(svc.filter(err))
    sev = pc.fill_null(pc.cast(t["severity_number"], pa.int64()), 0)
    out["error_rows_by_severity"] = _vc(svc.filter(pc.greater_equal(sev, 17)))
    for col in ("logtype", "http_status", "cluster_region", "k8s_namespace_name", "severity_text"):
        out[col] = _vc(t[col].combine_chunks())
    pod = t["k8s_pod_name"].combine_chunks()
    out["pods"] = _vc(pod)
    de = pc.dictionary_encode(pod)
    pidx = de.indices.to_numpy().astype(np.int64)
    win = (ts - _CTX["start_ns"]) // WIN15
    key, cnt = np.unique(win * 1_000_000 + pidx, return_counts=True)
    names = de.dictionary.to_pylist()
    out["pod_win"] = {f"{int(k // 1_000_000)}:{names[int(k % 1_000_000)]}": int(c) for k, c in zip(key, cnt)}
    out["patterns"] = [_sum(pc.match_substring(low, p) if kind == "substr" else pc.match_substring_regex(low, p))
                       for kind, p in patterns]
    tid = t["trace_id"].combine_chunks()
    out["traces"] = _vc(tid.filter(pc.is_in(tid, value_set=pa.array(traces, pa.string())))) if traces else {}
    return out


def _file_spans(path, traces):
    t = pq.read_table(path, columns=["row_id", "timestamp", "duration_ns", "trace_id", "parent_span_id", "http_route",
                                     "service_name", "service_version", "k8s_pod_name"])
    n = t.num_rows
    ts = pc.cast(t["timestamp"], pa.int64()).to_numpy()
    rid = t["row_id"].to_numpy().astype(np.int64)
    dur = t["duration_ns"].to_numpy()
    out = {"rows": n, "row_id_min": int(rid.min()), "row_id_max": int(rid.max()),
           "row_id_contiguous": bool(np.array_equal(rid, np.arange(rid[0], rid[0] + n))),
           "sums": [int((rid % P).sum()), int(((rid * 7919) % P).sum()), int((dur % P).sum())],
           "ts_first": int(ts[0]), "ts_last": int(ts[-1]), "order_bad": int((np.diff(ts) < 0).sum())}
    root = pc.equal(t["parent_span_id"], "")
    rr = t["http_route"].combine_chunks().filter(root)
    out["root_routes"] = _vc(rr.filter(pc.is_valid(rr)))
    out["services"] = _vc(t["service_name"].combine_chunks())
    out["versions"] = _vc(t["service_version"].combine_chunks())
    out["pods_distinct"] = len(_vc(t["k8s_pod_name"].combine_chunks()))
    tid = t["trace_id"].combine_chunks()
    out["traces"] = _vc(tid.filter(pc.is_in(tid, value_set=pa.array(traces, pa.string())))) if traces else {}
    return out


def _init(ctx):
    _CTX.update(ctx)


def _map_values(col):
    import pyarrow as pa_
    a = col.combine_chunks() if hasattr(col, "combine_chunks") else col
    if pa_.types.is_list(a.type):                 # span events: list<struct<..., attributes: map>>
        a = pc.list_flatten(a).field("attributes")
    return pc.unique(pa_.concat_arrays([a.keys, a.items]))


IDENTITY_BATCH_ROWS = 65536
WORKER_MEM_GIB = 20          # peak resident memory of one check worker on a 10M-row M file, with headroom


def _identity(path, signal, batch_rows=IDENTITY_BATCH_ROWS) -> dict:
    """Findings per column: values of the attribute maps (unique within a batch) and every body (D-72).

    Reads the file one record batch at a time, so memory stays bounded by the batch size. Flattening whole map
    columns per file held about 250M strings for a 10M-row file (about 16 GB per worker) and got workers killed
    for memory."""
    cols = ["resource_attributes"] + (["log_attributes", "body"] if signal == "logs" else
                                      ["span_attributes", "events", "status_message"])
    out = Counter()
    for b in pq.ParquetFile(path).iter_batches(batch_size=batch_rows, columns=cols):
        for c in cols:
            a = b.column(c)
            if c in ("body", "status_message"):
                n = arrow_findings(a)
            else:
                n = arrow_findings(_map_values(a), resource=(c == "resource_attributes"))
            if n:
                out[c] += n
        acct = pc.map_lookup(b.column("resource_attributes"), "cloud.account.id", "first")
        bad = pc.sum(pc.cast(pc.and_(pc.is_valid(acct), pc.not_equal(acct, "000000000000")), "int64")).as_py()
        if bad:
            out["cloud.account.id"] += int(bad)
    return dict(out)


def _types(path, signal, table, batch_rows=IDENTITY_BATCH_ROWS) -> dict:
    """{map: {key: values that do not parse as the key's type}} of one file (D-164), one record batch at a time."""
    cols = {"resource_attributes": "resource_attributes"}
    cols.update({"log_attributes": "log_attributes"} if signal == "logs" else
                {"span_attributes": "span_attributes", "events": "event_attributes"})
    out = defaultdict(Counter)
    for b in pq.ParquetFile(path).iter_batches(batch_size=batch_rows, columns=list(cols)):
        for c, m in cols.items():
            a = b.column(c)
            if pa.types.is_list(a.type):
                a = pc.struct_field(pc.list_flatten(a), "attributes")
            if len(a) == 0:
                continue
            off = a.offsets.to_numpy()
            k = a.keys.slice(int(off[0]), int(off[-1] - off[0]))
            v = a.items.slice(int(off[0]), int(off[-1] - off[0]))
            for key, n in attrtypes.bad_values(k, v, attrtypes.of(table, m)).items():
                out[m][key] += n
    return {m: dict(c) for m, c in out.items()}


def mem_cap(workers, per_worker_gib=WORKER_MEM_GIB, meminfo="/proc/meminfo") -> int:
    """`workers` capped so that every worker fits in 90% of the available memory (at least 1)."""
    try:
        with open(meminfo) as fh:
            kb = next(int(ln.split()[1]) for ln in fh if ln.startswith("MemAvailable:"))
    except (OSError, StopIteration, ValueError):
        return max(1, workers)
    return max(1, min(workers, int(kb * 0.9 / (per_worker_gib * 1024 * 1024))))


class CheckPoolError(RuntimeError):
    """A check worker died (for example killed for memory) or no file finished within the timeout."""


def run_pool(fn, jobs, workers, ctx, timeout_s):
    """`fn` over `jobs` in `workers` spawned processes, results in job order.

    ProcessPoolExecutor, not multiprocessing.Pool: a worker that dies breaks the executor and is reported, where
    Pool loses the task and waits for it forever. `timeout_s` bounds the wait for the next finished file."""
    from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
    from concurrent.futures.process import BrokenProcessPool
    ex = ProcessPoolExecutor(max_workers=workers, mp_context=get_context("spawn"), initializer=_init,
                             initargs=(ctx,))
    futs = {ex.submit(fn, j): i for i, j in enumerate(jobs)}
    res = [None] * len(jobs)
    pending = set(futs)
    ok = False
    try:
        while pending:
            done, pending = wait(pending, timeout=timeout_s, return_when=FIRST_COMPLETED)
            if not done:
                raise CheckPoolError("no check worker finished a file in %d s (%d files left)" %
                                     (timeout_s, len(pending)))
            for f in done:
                try:
                    res[futs[f]] = f.result()
                except BrokenProcessPool as e:
                    raise CheckPoolError("a check worker died (killed for memory?): %s" % e) from e
        ok = True
    finally:
        procs = list((getattr(ex, "_processes", None) or {}).values())
        ex.shutdown(wait=ok, cancel_futures=True)
        if not ok:
            for p in procs:
                if p.is_alive():
                    p.terminate()
    return res


def _job(job):
    path, f = job
    full = os.path.join(_CTX["root"], f["path"])
    sha = _sha_file(full)
    size = os.path.getsize(full)
    if f["signal"] == "logs":
        st = _file_logs(full, _CTX["patterns"], _CTX["traces"])
    else:
        st = _file_spans(full, _CTX["traces"])
    st.update({"path": f["path"], "sha_ok": sha == f["sha256"], "size_ok": size == f["bytes"],
               "identity": _identity(full, f["signal"])})
    if _CTX.get("types") is not None:
        st["type_bad"] = _types(full, f["signal"], _CTX["types"])
    return st


def trace_pool(plan: Plan, lo_ns, hi_ns, n, salt):
    """Trace instances of the kept-trace stream starting inside [lo, hi) with 5-200 spans and 5-50 logs, away from
    the window edges and from the incidents that add or drop log records (INC4, INC5). Counts follow from the seed
    unit, so no scan is needed; `obgen check` measures them anyway."""
    S = plan.seed_obj
    margin = 10 * 60 * NS
    span_hi = max(plan.span_off_hi, plan.log_off_hi)
    excl = []
    for key in ("INC4", "INC5"):
        inc = plan.inc.get(key)
        if inc:
            a = plan.end_ns + inc.get("silent_from_s", inc["from_s"]) * NS - margin - span_hi
            excl.append((a, plan.end_ns + inc["to_s"] * NS + margin))
    a_i, b_i = plan._inst_range(plan.n_inst, lo_ns + margin, hi_ns - margin - span_hi)
    out, seen, j = [], set(), 0
    width = max(1, b_i - a_i)
    while len(out) < n and j < 200 * n + 1000:
        i = a_i + int(khash(plan.k["unit"], np.array([j]), np.array([salt]))[0] % np.uint64(width))
        j += 1
        if i in seen:
            continue
        seen.add(i)
        inst = np.array([i], np.int64)
        t = int(plan._times(inst, plan.n_inst, plan.k["jit"])[0])
        if t < lo_ns + margin + max(0, -plan.log_off_lo) or t + span_hi >= hi_ns - margin:
            continue
        if any(x <= t < y for x, y in excl):
            continue
        u = int(plan._units(inst)[0])
        ns_, nl = int(S.span_count[u]), int(S.log_count[u])
        if 5 <= ns_ <= 200 and 5 <= nl <= 50:
            tid = hex128(khash(plan.k["trace_hi"], inst), khash(plan.k["trace_lo"], inst)).to_pylist()[0]
            out.append({"value": tid, "rows": {"logs": nl, "spans": ns_}, "start_ns": t})
    return out


def table_problems(man: dict, seed_types: dict | None) -> list:
    """D-164: the manifest's `attribute_types` against the seed's seed_types.json. Both absent (a dataset of a seed
    without a type table): no problem. One of them absent, or the two different: a problem."""
    mt = man.get("attribute_types")
    if mt is None and seed_types is None:
        return []
    if mt is None:
        return ["the seed has a type table (seed_types.json) but the manifest has no attribute_types"]
    if seed_types is None:
        return ["the manifest has attribute_types but the seed has no type table (seed_types.json)"]
    if mt != seed_types:
        diff = sorted("%s.%s" % (m, k) for m in set(mt.get("types", {})) | set(seed_types.get("types", {}))
                      for k in set((mt.get("types") or {}).get(m) or {}) | set((seed_types.get("types") or {}).get(m)
                                                                                 or {})
                      if ((mt.get("types") or {}).get(m) or {}).get(k) !=
                      ((seed_types.get("types") or {}).get(m) or {}).get(k))
        return ["the manifest's attribute_types differ from the seed's seed_types.json: %s" % (
            ", ".join(diff[:20]) or "outside the type maps (mixed keys or version)")]
    return []


def _check_types(plan) -> dict | None:
    """The type table the value check applies: the seed's, with every remapped port key checked as a port (int)
    whatever its type, since the generator writes a port for it (D-164)."""
    t = plan.seed_obj.types
    if t is None:
        return None
    t = json.loads(json.dumps(t))
    for m, keys in (("span_attributes", plan.seed_obj.remap_span_keys),
                    ("log_attributes", plan.seed_obj.remap_log_keys)):
        for k in keys.to_pylist():
            if attrtypes.is_port(k):
                t["types"].setdefault(m, {})[k] = "int"
    return t


def check(root, seed_dir, workers=1, file_timeout_s=3600):
    t0 = time.time()
    with open(os.path.join(root, "manifest.json")) as fh:
        man = json.load(fh)
    tier = Tier(**man["tier"])
    plan = Plan(seed_dir, tier, man["seed"])
    tprob = table_problems(man, plan.seed_obj.types)
    if tprob:               # before any scan: the values cannot be checked against a table that is not the data's
        result = {"ok": False, "problems": tprob, "dataset_rows": man.get("rows"), "wall_s": round(time.time() - t0, 1)}
        with open(os.path.join(root, "check.json"), "w") as fh:
            json.dump(result, fh, indent=1, sort_keys=True)
        return result
    patterns = plan.planted.patterns()
    end = plan.end_ns
    day = 86400 * NS
    tp = {f"{d}d": trace_pool(plan, end - (d + 1) * day, end - d * day, 72 if d == 0 else 64, d)
          for d in range(min(6, tier.days))}
    traces = sorted({x["value"] for v in tp.values() for x in v})
    ctx = {"root": root, "patterns": patterns, "traces": traces, "start_ns": plan.start_ns,
           "types": _check_types(plan)}
    jobs = [(root, f) for f in man["files"]]
    workers = mem_cap(workers)
    if workers <= 1:
        _init(ctx)
        res = [_job(j) for j in jobs]
    else:
        res = run_pool(_job, jobs, workers, ctx, file_timeout_s)
    by = {r["path"]: r for r in res}
    problems = []
    agg = {"logs": defaultdict(Counter), "spans": defaultdict(Counter)}
    sums = {"logs": [0, 0, 0], "spans": [0, 0, 0]}
    inv = Counter()
    type_bad = defaultdict(Counter)
    pat = np.zeros(len(patterns), np.int64)
    trace_logs, trace_spans = Counter(), Counter()
    pod_win = Counter()
    for sig in ("logs", "spans"):
        files = sorted([f for f in man["files"] if f["signal"] == sig], key=lambda f: f["row_id_first"])
        nxt, prev_last = 0, None
        for f in files:
            r = by[f["path"]]
            if not (r["sha_ok"] and r["size_ok"]):
                problems.append(f"{f['path']}: sha256/size differ from the manifest")
            if r.get("identity"):
                problems.append(f"{f['path']}: capture identity found {r['identity']}")
            for m, kc in (r.get("type_bad") or {}).items():
                for k, n in kc.items():
                    type_bad[m][k] += n
            if r["rows"] != f["rows"] or r["row_id_min"] != f["row_id_first"] or r["row_id_max"] != f["row_id_last"] \
                    or not r["row_id_contiguous"] or f["row_id_first"] != nxt:
                problems.append(f"{f['path']}: row ids not contiguous or not as in the manifest")
            nxt = f["row_id_last"] + 1
            if r["order_bad"] or (prev_last is not None and r["ts_first"] < prev_last):
                problems.append(f"{f['path']}: timestamps out of order")
            prev_last = r["ts_last"]
            for i in range(3):
                sums[sig][i] += r["sums"][i]
            for k in ("services", "logtype", "http_status", "cluster_region", "k8s_namespace_name", "severity_text",
                      "formats", "pods", "error_rows_by_service", "error_rows_by_severity", "root_routes", "versions"):
                if k in r:
                    agg[sig][k].update(r[k])
            if sig == "logs":
                for k in ("I1_bad", "I2_bad", "I3_bad", "I4_bad", "I5_bad", "ms_bad"):
                    inv[k] += r[k]
                pat += np.array(r["patterns"], np.int64)
                trace_logs.update(r["traces"])
                pod_win.update(r["pod_win"])
            else:
                trace_spans.update(r["traces"])
        if nxt != man["rows"][sig]:
            problems.append(f"{sig}: rows {nxt} != manifest {man['rows'][sig]}")
    mc = man["checksums"]
    want = {"logs": [mc["logs"]["sum_rid_mod_p"], mc["logs"]["sum_rid7919_mod_p"], mc["logs"]["sum_body_chars"]],
            "spans": [mc["spans"]["sum_rid_mod_p"], mc["spans"]["sum_rid7919_mod_p"], mc["spans"]["sum_duration_mod_p"]]}
    for sig in sums:
        if sums[sig] != want[sig]:
            problems.append(f"{sig}: checksums {sums[sig]} != manifest {want[sig]}")
    for k, v in inv.items():
        if v:
            problems.append(f"invariant {k}: {v} rows")
    if type_bad:
        problems.append("attribute values that do not parse as their key's type: %s" % {
            m: dict(c) for m, c in sorted(type_bad.items())})
    # planted counts: measured == planted for literal tokens (regex patterns are measured only)
    planted_rows = man["planted"]["rows_planted"]
    strings = man["planted"]["tokens"]
    meas = {p: int(c) for (kind, p), c in zip(patterns, pat)}
    planted_by_text = Counter()
    for i, s in enumerate(strings):
        planted_by_text[s] += planted_rows[i]
    pattern_mismatch = {p: [meas[p], planted_by_text[p]] for kind, p in patterns
                        if kind == "substr" and meas[p] != planted_by_text[p]}
    if pattern_mismatch:
        problems.append(f"planted patterns with measured != planted rows: {len(pattern_mismatch)}")
    # trace pool counts: measured == seed-derived
    tp_bad = []
    for d, lst in tp.items():
        for x in lst:
            m = {"logs": trace_logs.get(x["value"], 0), "spans": trace_spans.get(x["value"], 0)}
            if m != x["rows"]:
                tp_bad.append([x["value"], x["rows"], m])
            x["rows"] = m
    if tp_bad:
        problems.append(f"trace pool counts differ from the seed-derived counts: {len(tp_bad)}")
    # I-6 error share per service
    svc_logs = agg["logs"]["services"]
    err = agg["logs"]["error_rows_by_service"]
    error_share = {s: {"rows": int(n), "error_rows": int(err.get(s, 0)), "share": round(err.get(s, 0) / n, 6)}
                   for s, n in sorted(svc_logs.items())}
    esev = agg["logs"]["error_rows_by_severity"]
    sev_share = {s: {"rows": int(n), "error_rows": int(esev.get(s, 0)), "share": round(esev.get(s, 0) / n, 6)}
                 for s, n in sorted(svc_logs.items())}
    pools = build_pools(plan, man, agg, meas, tp, error_share, sev_share)
    # cardinality facts (pods per 15-minute window, busiest pod per window)
    per_win = defaultdict(int)
    max_pod = 0
    for k, c in pod_win.items():
        per_win[int(k.split(":", 1)[0])] += 1
        max_pod = max(max_pod, c)
    wins = sorted(per_win.values())
    card = {"pods_distinct_total": len(agg["logs"]["pods"]),
            "pods_per_15m": {"min": wins[0], "median": wins[len(wins) // 2], "max": wins[-1]} if wins else {},
            "max_logs_one_pod_15m": max_pod,
            "pods_over_1000_logs_in_a_15m_window": sum(1 for c in pod_win.values() if c > 1000)}
    result = {"ok": not problems, "problems": problems, "invariants": dict(inv), "dataset_rows": man["rows"],
              "formats": dict(agg["logs"]["formats"]),
              "format_share": {k: round(v / max(1, man["rows"]["logs"]), 4) for k, v in agg["logs"]["formats"].items()},
              "logtype": dict(agg["logs"]["logtype"]), "http_status": dict(agg["logs"]["http_status"]),
              "cluster_region": dict(agg["logs"]["cluster_region"]),
              "k8s_namespace_name": dict(agg["logs"]["k8s_namespace_name"]),
              "severity_text": dict(agg["logs"]["severity_text"]), "cardinality": card,
              "pattern_mismatch": pattern_mismatch, "trace_pool_mismatch": tp_bad[:20],
              "wall_s": round(time.time() - t0, 1), "workers": workers}
    if plan.seed_obj.types is not None:
        result["attribute_type_errors"] = {m: dict(c) for m, c in sorted(type_bad.items())}
    with open(os.path.join(root, "pools.json"), "w") as fh:
        json.dump(pools, fh, indent=1, sort_keys=True)
    with open(os.path.join(root, "check.json"), "w") as fh:
        json.dump(result, fh, indent=1, sort_keys=True)
    return result


def build_pools(plan, man, agg, meas, tp, error_share, severity_error_share=None):
    n_logs, n_spans = man["rows"]["logs"], man["rows"]["spans"]
    pl = plan.planted.pool_lists()
    el = lambda v: {"value": v, "rows": meas.get(v.lower(), meas.get(v))}  # noqa: E731
    svc_l, svc_s = agg["logs"]["services"], agg["spans"]["services"]
    svcs = sorted([s for s in svc_l if svc_l[s] >= n_logs / 100 and svc_s.get(s, 0) >= n_spans / 100],
                  key=lambda s: (-svc_l[s], s))
    pods = sorted(agg["logs"]["pods"].items(), key=lambda x: (-x[1], x[0]))
    routes = sorted(agg["spans"]["root_routes"].items(), key=lambda x: (-x[1], x[0]))
    t0 = tp.get("0d", [])
    strip = lambda lst: [{"value": x["value"], "rows": x["rows"]} for x in lst]  # noqa: E731
    return {
        "_meta": {"generator": man["generator"], "version": man["version"], "tier": man["tier"]["name"],
                  "seed": man["seed"], "n_logs": n_logs, "n_spans": n_spans,
                  "derived_from": "obgen check: exact scan of the dataset files; row counts are measured",
                  "trace_ids_window": "the 24 h ending at the dataset end; trace_ids_by_window_offset gives pools for "
                                      "the 24 h windows ending 0d..5d before the end"},
        "services_top": [{"value": s, "rows": svc_l[s]} for s in svcs[:12]],
        "fulltext_terms": [el(t) for t in pl["fulltext_terms"]],
        "phrases": [el(p) for p in pl["phrases"]],
        "like_fragments": [el(f) for f in pl["like_fragments"]],
        "regexes": [el(r) for r in pl["regexes"]],
        "trace_ids": strip(t0[:64]),
        "trace_ids_by_window_offset": {d: strip(v[:64]) for d, v in tp.items()},
        "pods": [{"value": p, "rows": c} for p, c in pods[:24]],
        "routes": [{"value": r, "rows": c} for r, c in routes[:10]],
        "versions": [{"value": v, "rows": c} for v, c in sorted(agg["spans"]["versions"].items())],
        "error_share": error_share,
        "severity_error_share": severity_error_share or {},
        **windowed.build(plan, [s for s in svcs[:12]]),
        "reserved": {
            "first_run": {**{k: [el(v) for v in vs] for k, vs in pl["reserved"]["first_run"].items()},
                          "trace_ids": strip(t0[64:68]), "pods": [{"value": p, "rows": c} for p, c in pods[24:25]]},
            "cold": {**{k: [el(v) for v in vs] for k, vs in pl["reserved"]["cold"].items()},
                     "trace_ids": strip(t0[68:72]), "pods": [{"value": p, "rows": c} for p, c in pods[25:26]]},
        },
    }
