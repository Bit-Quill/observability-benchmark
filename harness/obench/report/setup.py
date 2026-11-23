# SPDX-License-Identifier: Apache-2.0
"""\"Setup for comparison\" (D-267): one block per run that answers, from the run's own records, how each system was set
up when it was timed. Every row names the record it comes from; a derived value says so and how; a value the run did
not record reads "not recorded in this run", followed by the indirect evidence the run holds, if any.

Rows: ClickHouse (version, hardware, cluster, tables, server and session settings), the per-query settings and the
query condition cache of the timed ClickHouse units (system.query_log), merges before timing on ClickHouse, OpenSearch
at timing (index sort, auto force merge settings, force_merge counters, segments, primaries per data node, the time
without writes before timing) and the timing protocol. Host names and addresses are never shown: ClickHouse nodes are
numbered in the environment's host order (as in the Schemas section), OpenSearch data nodes in node-id order.
"""
from __future__ import annotations

import glob
import importlib.util
import json
import os
import re
import time
from html import escape

from .html import table

NR = "not recorded in this run"
TIMED_CH = ("TC-SER-02", "TC-SER-01", "TC-SER-04")
TIMED_OS = ("TC-SER-02", "TC-SER-01")
GAP_S = 10                  # a span without an OS unit shorter than this is the step from one unit to the next
_ADDR = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b|\bip-\d+-\d+-\d+-\d+\b|password", re.I)


def _rj(p, default=None):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _safe(v) -> str:
    """A setting value as text; one that looks like a host address or names a password is withheld."""
    s = str(v)
    return "(withheld: host address or secret)" if _ADDR.search(s) else s


def _iso(t) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t)) + " UTC" if t is not None else "n/a"


def _mins(a, b) -> str:
    return "%s (%.1f min)" % (_dur(b - a), (b - a) / 60.0)


def _dur(s) -> str:
    s = int(round(s))
    return "%d min %02d s" % (s // 60, s % 60) if s >= 60 else "%d s" % s


def _n(x) -> str:
    return "{:,}".format(x) if isinstance(x, int) else str(x)


# ------------------------------------------------------------------ the run's units

def units(run_path) -> list:
    """[{name, test, system, ad, manifest, t0, t1}] of the run's latest attempts, by start time (wall clock, s)."""
    out = []
    for d in sorted(glob.glob(os.path.join(run_path, "r*-*"))):
        a = sorted(glob.glob(os.path.join(d, "a*")), key=lambda p: int(re.sub(r"\D", "", os.path.basename(p)) or 0))
        if not a:
            continue
        m = _rj(os.path.join(a[-1], "manifest.json"), {}) or {}
        if not m.get("wall_start_ns"):
            continue
        out.append({"name": os.path.basename(d), "test": m.get("test"), "system": m.get("system"), "ad": a[-1],
                    "manifest": m, "t0": m["wall_start_ns"] / 1e9,
                    "t1": (m.get("wall_end_ns") or m["wall_start_ns"]) / 1e9})
    return sorted(out, key=lambda u: u["t0"])


def _one(us, test, system):
    return next((u for u in us if u["test"] == test and u["system"] == system), None)


def _src(u, f) -> str:
    return "%s/%s" % (u["name"], f) if u else f


def _parquet(path, columns=None, filters=None) -> list:
    """Rows of a parquet file as dicts (pyarrow only), reading only `columns` and the rows `filters` keeps (pyarrow
    filter tuples), so a long load unit's telemetry is never held whole; [] when the file is missing or unreadable."""
    if not os.path.exists(path):
        return []
    try:
        import pyarrow.parquet as pq
        t = pq.read_table(path, columns=columns, filters=filters)
    except Exception:  # noqa: BLE001  a missing or partial telemetry file reads as no rows
        return []
    cols = t.to_pydict()
    del t
    names = list(cols)
    out = []
    for vals in zip(*(cols[n] for n in names)):
        out.append({n: (v.decode("utf-8", "replace") if isinstance(v, bytes) else v) for n, v in zip(names, vals)})
    return out


def _map(v) -> dict:
    """A parquet map column (a list of key/value pairs, or a dict) as a dict."""
    if isinstance(v, dict):
        return v
    return {k: x for k, x in (v or [])}


# ------------------------------------------------------------------ ClickHouse

def _overrides(repo_root):
    p = os.path.join(repo_root, "infra", "deploy", "host", "ch_config.py")
    spec = importlib.util.spec_from_file_location("obench_ch_config", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def sharding_key(create: str) -> str | None:
    """The 4th argument of a Distributed engine clause (the sharding key), or None."""
    i = (create or "").find("Distributed(")
    if i < 0:
        return None
    depth, args, cur = 0, [], ""
    for ch in create[i + len("Distributed("):]:
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                args.append(cur.strip())
                break
            depth -= 1
        if ch == "," and depth == 0:
            args.append(cur.strip())
            cur = ""
            continue
        cur += ch
    return args[3] if len(args) > 3 else None


def split_server_settings(nodes: list, repo_root) -> dict:
    """{override: [...], host: [...], package: [...]}: the changed server settings of node 1 by origin, each
    {name, value, differs (values per node when they differ)}. `override`: set by the deploy's override file
    (ch_config.OVERRIDE_KEYS); `host`: computed by the server at start-up from its host's memory (chinfo.HOST_DERIVED);
    `package`: every other changed one, from the release package's own configuration files."""
    from ..qualify.chinfo import HOST_DERIVED
    cfg = _overrides(repo_root)
    per = [{r["name"]: r.get("value") for r in (n.get("server_settings_changed") or [])} for n in nodes]
    names = list(dict.fromkeys(k for p in per for k in p))
    out = {"override": [], "host": [], "package": []}
    for k in names:
        vals = [p.get(k) for p in per]
        e = {"name": k, "value": _safe(vals[0]), "differs": [_safe(v) for v in vals] if len(set(map(str, vals))) > 1
             else None}
        out["override" if cfg.from_override(k) else "host" if k in HOST_DERIVED else "package"].append(e)
    return out


def _settings_text(rows) -> str:
    return "; ".join("%s = %s%s" % (e["name"], e["value"], " (differs between nodes: %s)" % " / ".join(e["differs"])
                                    if e["differs"] else "") for e in rows) or "none"


def ch_rows(run_path, repo_root, env, us, chs) -> tuple:
    from .schemas import ch_live, _load_db
    rec = ch_live(run_path)
    ing = _one(us, "TC-ING-01", chs)
    src = _src(ing, "ch-tables.json")
    rows, vals = [], {}
    nodes = rec.get("nodes") or []
    ch = env.get("ch") or {}
    if not nodes:
        rows.append(["ClickHouse capture", NR + " (no ch-tables.json in the CH load unit)", src])
        return rows, vals
    vals["versions"] = [n.get("version") for n in nodes]
    rows.append(["version per node", ", ".join("node %s v%s" % (n.get("node"), n.get("version")) for n in nodes),
                 src + " (SELECT version() on every node)"])
    d = ch.get("data") or {}
    vals["hardware"] = {"count": ch.get("count"), "instance_type": ch.get("instance_type"), "gb": d.get("gb"),
                        "iops": d.get("iops"), "throughput": d.get("throughput")}
    rows.append(["nodes and hardware", "%s x %s; data volume per node %s GiB, %s IOPS, %s MiB/s" % (
        ch.get("count"), ch.get("instance_type"), d.get("gb"), d.get("iops"), d.get("throughput")),
        "env.redacted.json (ch.count, ch.instance_type, ch.data)"])
    aud = _rj(os.path.join(run_path, "env", "qualified-audit.json"), {}) or {}
    img = sorted({"%s, kernel %s" % (v.get("os"), v.get("kernel")) for k, v in aud.items()
                  if k.startswith("ch-") and isinstance(v, dict)})
    rows.append(["OS image", "; ".join(img) if img else NR, "env/qualified-audit.json (os, kernel per CH host)"])
    cl = ch.get("cluster") or "obench"
    cls = [((n.get("clusters") or {}).get(cl) or {}) for n in nodes]
    vals["cluster"] = cls[0]
    same = len({json.dumps(c, sort_keys=True) for c in cls}) == 1
    rows.append(["shards x replicas", "%s shards x %s replica(s) per shard (cluster %s, %s)" % (
        cls[0].get("shards"), "/".join(str(x) for x in cls[0].get("replicas_per_shard") or []), cl,
        "the same on every node" if same else "differs between nodes"), src + " (system.clusters)"])
    keeper = sorted({r["name"] for n in nodes for r in n.get("server_settings_changed") or []
                     if re.search(r"zookeeper|keeper", r.get("name", ""), re.I)})
    vals["keeper_rows"] = keeper
    rows.append(["Keeper / ZooKeeper", ("none: no zookeeper or keeper row among the changed server settings of any "
                                        "node; the deploy's override file writes none" if not keeper else
                                        "changed rows: " + ", ".join(keeper)),
                 src + " (system.server_settings); infra/deploy/host/ch_config.py (OVERRIDE_KEYS)"])
    db = _load_db(run_path, rec, env)
    vals["tables"] = {}
    for k, t in sorted((rec.get("tables") or {}).items()):
        if db and k.split(".", 1)[0] != db:
            continue
        codecs = sorted({c.get("codec") for c in t.get("columns") or [] if c.get("codec")})
        ix = ["%s (%s, %s)" % (i.get("name"), i.get("expr"), i.get("type")) for i in t.get("indices") or []]
        sk = sharding_key(t.get("create"))
        vals["tables"][k] = {"engine": t.get("engine"), "partition_key": t.get("partition_key"),
                             "sorting_key": t.get("sorting_key"), "codecs": codecs,
                             "indices": [i.get("name") for i in t.get("indices") or []], "sharding_key": sk}
        parts = ["engine %s" % t.get("engine")]
        if t.get("engine") == "Distributed":
            parts.append("sharding key %s" % sk)
        else:
            parts += ["partition key %s" % (t.get("partition_key") or "none"),
                      "sorting key %s" % (t.get("sorting_key") or "none"),
                      "codecs used %s" % (", ".join(codecs) or "none"),
                      "skip indexes %s" % ("; ".join(ix) or "none")]
        rows.append(["table %s" % k, "; ".join(parts), src + " (system.tables, system.columns, "
                     "system.data_skipping_indices, SHOW CREATE TABLE)"])
    rows.append(["SHOW CREATE TABLE text", "<a href=\"#schemas\">Schemas section</a>, Live ClickHouse tables, "
                 "\"Live tables in full\"", src, True])
    sp = split_server_settings(nodes, repo_root)
    vals["server_settings"] = {k: [e["name"] for e in v] for k, v in sp.items()}
    vals["server_settings_differ"] = sorted(e["name"] for v in sp.values() for e in v if e["differs"])
    rows.append(["server settings set by the deploy's override file (%d)" % len(sp["override"]),
                 _settings_text(sp["override"]), src + " (system.server_settings, changed rows); split by "
                 "infra/deploy/host/ch_config.py OVERRIDE_KEYS"])
    rows.append(["server settings computed at start-up from the host's memory (%d)" % len(sp["host"]),
                 _settings_text(sp["host"]), src + " (system.server_settings); qualify/chinfo.py HOST_DERIVED"])
    rows.append(["server settings from the release package's own files (%d)" % len(sp["package"]),
                 _settings_text(sp["package"]), src + " (system.server_settings, changed rows not set by the "
                 "override file)"])
    mt = [r for n in nodes[:1] for r in n.get("merge_tree_settings_changed") or []]
    vals["merge_tree_changed"] = [r["name"] for r in mt]
    rows.append(["MergeTree settings changed", "; ".join("%s = %s" % (r["name"], _safe(r.get("value"))) for r in mt)
                 or "none", src + " (system.merge_tree_settings, changed rows)"])
    ss = [r for n in nodes[:1] for r in n.get("settings_changed") or []]
    vals["session_changed"] = [r["name"] for r in ss]
    rows.append(["session settings of the benchmark user", "; ".join("%s = %s%s" % (
        r["name"], _safe(r.get("value")), " (set by %s)" % r["set_by"] if r.get("set_by") else "") for r in ss)
        or "none", src + " (system.settings, changed rows, read as the benchmark user)"])
    return rows, vals


def query_log(u, user) -> dict:
    """The initial SELECTs of `user` in a unit's query logs (every node): count, settings sets with counts,
    condition-cache and query-cache readings; and the OPTIMIZE statements of any user. With user None only the
    OPTIMIZE statements are counted (the loader's INSERTs and the SELECTs are never read)."""
    out = {"selects": 0, "settings": {}, "hits": 0, "misses": 0, "qcache": {}, "optimize": 0, "files": 0}
    for p in sorted(glob.glob(os.path.join(u["ad"], "telemetry", "ch_query_log_*.parquet"))):
        out["files"] += 1
        out["optimize"] += sum(1 for r in _parquet(p, ["type"], [("is_initial_query", "=", 1),
                                                                 ("query_kind", "=", "Optimize")])
                               if r.get("type") != "QueryStart")
        if user is None:
            continue
        for r in _parquet(p, ["type", "Settings", "ProfileEvents", "query_cache_usage"],
                          [("is_initial_query", "=", 1), ("user", "=", user), ("query_kind", "=", "Select")]):
            if r.get("type") == "QueryStart":
                continue
            out["selects"] += 1
            key = ", ".join("%s=%s" % (k, _safe(v)) for k, v in sorted(_map(r.get("Settings")).items()))
            out["settings"][key] = out["settings"].get(key, 0) + 1
            pe = _map(r.get("ProfileEvents"))
            out["hits"] += int(pe.get("QueryConditionCacheHits") or 0)
            out["misses"] += int(pe.get("QueryConditionCacheMisses") or 0)
            q = str(r.get("query_cache_usage"))
            out["qcache"][q] = out["qcache"].get(q, 0) + 1
    return out


def perquery_rows(us, env, chs) -> tuple:
    rows, vals = [], {}
    user = (env.get("ch") or {}).get("user")
    for tid in TIMED_CH:
        u = _one(us, tid, chs)
        if not u:
            continue
        q = query_log(u, user)
        src = _src(u, "telemetry/ch_query_log_<node>.parquet") + (
            " (system.query_log of every node; initial queries, type not QueryStart, the benchmark user, query_kind "
            "Select)")
        vals[tid] = q
        if not q["files"]:
            rows.append(["%s settings" % tid, NR + " (no query log in the unit's telemetry)", src])
            continue
        rows.append(["%s: settings the initial SELECTs carried" % tid, "%s initial SELECT(s): %s" % (
            _n(q["selects"]), "; ".join("%s x {%s}" % (_n(c), k) for k, c in sorted(q["settings"].items(),
                                                                                  key=lambda x: -x[1])) or "none"),
            src])
        off = [k for k in q["settings"] if "use_query_condition_cache=0" in k]
        state = ("off: every one carried use_query_condition_cache=0" if off and len(off) == len(q["settings"]) else
                 "on: no query set use_query_condition_cache, so the release default applies" if not off else
                 "mixed: %d of %d settings sets turn it off" % (len(off), len(q["settings"])))
        rows.append(["%s: query condition cache" % tid, state + "; QueryConditionCacheHits %s, "
                     "QueryConditionCacheMisses %s (sums of the initiating node's profile events)" % (
                         _n(q["hits"]), _n(q["misses"])), src + ", Settings and ProfileEvents"])
        rows.append(["%s: query cache" % tid, "; ".join("query_cache_usage %s: %s" % (k, _n(c)) for k, c in
                                                      sorted(q["qcache"].items())) or "none", src])
    return rows, vals


def merge_rows(run_path, us, env, chs) -> tuple:
    rows, vals = [], {"g04": [], "merges": {}, "optimize": 0}
    ch_units = [u for u in us if u["system"] == chs]
    timed = [u for u in ch_units if u["test"] in TIMED_CH]
    end = max((u["t1"] for u in timed), default=None)
    idx = {h.get("private_dns"): i for i, h in enumerate((env.get("ch") or {}).get("hosts") or [], 1)}
    for u in ch_units:
        if end is not None and u["t0"] > end:
            break
        h = _rj(os.path.join(u["ad"], "health-before.json"))
        if not h:
            continue
        ns = sorted(((idx.get(k, "?"), v) for k, v in (h.get("nodes") or {}).items()), key=lambda x: str(x[0]))
        vals["g04"].append({"unit": u["name"], "status": h.get("status"), "waited_s": h.get("waited_s"),
                            "merges": [v.get("merges") for _, v in ns], "mutations": [v.get("mutations") for _, v in ns]})
        rows.append(["G-04 before %s" % u["name"], "%s, waited %s s; merges %s, mutations %s (node %s)" % (
            h.get("status"), h.get("waited_s"), "/".join(str(v.get("merges")) for _, v in ns),
            "/".join(str(v.get("mutations")) for _, v in ns), "/".join(str(i) for i, _ in ns)),
            _src(u, "health-before.json")])
    ing = _one(us, "TC-ING-01", chs)
    st = _rj(os.path.join(ing["ad"], "settle.json")) if ing else None
    if st:
        vals["settle"] = {k: v.get("segments") for k, v in (st.get("targets") or {}).items()}
        rows.append(["active parts at settle", "; ".join("%s %s (settled %s after %s s)" % (
            k, v.get("segments"), "yes" if v.get("settled") else "no", v.get("time_to_settled_s"))
            for k, v in sorted((st.get("targets") or {}).items())), _src(ing, "settle.json") + " (segments = active "
                     "parts of the table on all nodes)"])
    else:
        rows.append(["active parts at settle", NR, _src(ing, "settle.json")])
    for u in timed:
        by = {}
        n = 0
        for p in sorted(glob.glob(os.path.join(u["ad"], "telemetry", "ch_merges_*.parquet"))):
            n += 1
            for r in _parquet(p, ["database", "table"]):
                k = "%s.%s" % (r.get("database"), r.get("table"))
                by[k] = by.get(k, 0) + 1
        vals["merges"][u["name"]] = by
        rows.append(["system.merges at the end of %s" % u["name"], (("; ".join("%s: %d" % kv for kv in sorted(
            by.items())) or "no rows") if n else NR), _src(u, "telemetry/ch_merges_<node>.parquet") +
            " (snapshot when the unit's telemetry stops, every node)"])
    opt = 0
    nf = 0
    for u in ch_units:
        if glob.glob(os.path.join(u["ad"], "telemetry", "ch_query_log_*.parquet")):
            nf += 1
            opt += query_log(u, None)["optimize"]
    vals["optimize"] = opt
    rows.append(["OPTIMIZE statements", "%d in the query logs of %d CH unit(s)" % (opt, nf),
                 "telemetry/ch_query_log_<node>.parquet of every CH unit (initial queries of any user, query_kind "
                 "Optimize; the logs cover each unit's own window)"])
    return rows, vals


# ------------------------------------------------------------------ OpenSearch

OS_METRICS = ["indices.docs.count", "indices.segments.count", "indices.merges.current",
              "thread_pool.force_merge.completed"]


def _stats(u) -> dict:
    """{node_id: {metric: [(t, value)]}} of a unit's os_nodes_stats.parquet, for the OS_METRICS only."""
    out = {}
    for r in _parquet(os.path.join(u["ad"], "telemetry", "os_nodes_stats.parquet"), ["t", "node_id", "metric", "value"],
                      [("metric", "in", OS_METRICS)]):
        out.setdefault(r["node_id"], {}).setdefault(r["metric"], []).append((r["t"], r["value"]))
    for m in out.values():
        for v in m.values():
            v.sort()
    return out


def _capture(us, point):
    u = _one(us, "TC-SER-02" if point == "start" else "TC-SER-01", "os")
    if point == "start" and not u:
        u = _one(us, "TC-SER-01", "os")
    r = _rj(os.path.join(u["ad"], "setup-capture-%s.json" % point)) if u else None
    return (u, r) if r and r.get("os") else (u, None)


def os_rows(run_path, us, env) -> tuple:
    rows, vals = [], {}
    ing = _one(us, "TC-ING-01", "os")
    oi = _rj(os.path.join(ing["ad"], "os-indices.json"), {}) if ing else {}
    ixs = (oi or {}).get("indices") or {}
    for k, v in sorted(ixs.items()):
        s = (v.get("settings") or {}).get("sort") or {}
        vals.setdefault("sort", {})[k] = s
        rows.append(["index sort of %s" % k, ", ".join("%s %s" % (f, o) for f, o in zip(
            s.get("field") or [], s.get("order") or [])) or "none", _src(ing, "os-indices.json") +
            " (live index settings after the load, captured %s)" % (oi or {}).get("captured_at")])
    caps = {p: _capture(us, p) for p in ("start", "end")}
    for p, (u, r) in caps.items():
        if not r:
            rows.append(["auto force merge settings (%s of timing)" % p, NR + "; indirect evidence: the force_merge "
                         "thread pool counters below", _src(u, "setup-capture-%s.json" % p)])
            continue
        o = r["os"]
        for k, v in sorted((o.get("indices") or {}).items()):
            st = v.get("settings") or {}
            df = v.get("defaults") or {}
            eff = {kk: st.get(kk, df.get(kk)) for kk in sorted(set(st) | set(df)) if "auto_force_merge" in kk}
            vals.setdefault("afm", {}).setdefault(p, {})[k] = eff
            rows.append(["auto force merge settings of %s (%s of timing)" % (k, p),
                         ("; ".join("%s = %s%s" % (kk, vv, "" if kk in st else " (default)") for kk, vv in eff.items())
                          or "no auto_force_merge key") if v.get("status") == 200 else
                         "request refused: HTTP %s" % v.get("status"), _src(u, "setup-capture-%s.json" % p)
                         + " (GET /<index>/_settings?include_defaults=true&flat_settings=true)"])
        c = o.get("cluster") or {}
        ceff = {}
        for g in ("defaults", "persistent", "transient"):
            ceff.update({kk: vv for kk, vv in (c.get(g) or {}).items() if "auto_force_merge" in kk})
        vals.setdefault("afm_cluster", {})[p] = ceff
        rows.append(["cluster and node auto force merge settings (%s of timing)" % p,
                     ("; ".join("%s = %s" % kv for kv in sorted(ceff.items())) or "no auto_force_merge key")
                     if c.get("status") == 200 else "request refused: HTTP %s" % c.get("status"),
                     _src(u, "setup-capture-%s.json" % p) + " (GET /_cluster/settings?include_defaults=true"
                     "&flat_settings=true)"])
    # the force_merge counters and segment counts per data node, from the load to the end of the hot pass
    hot = _one(us, "TC-SER-01", "os")
    last = hot["t1"] if hot else None
    span = [u for u in us if ing and u["t0"] >= ing["t0"] and (last is None or u["t0"] <= last)
            and u["system"] in ("os", "both")]
    stats = {u["name"]: _stats(u) for u in span}
    data_ids = sorted({nid for s in stats.values() for nid, m in s.items()
                       if any(v for _, v in m.get("indices.docs.count") or [])})
    label = {nid: "data node %d" % i for i, nid in enumerate(data_ids, 1)}
    vals["data_nodes"] = len(data_ids)
    fm = {}
    for u in span:
        s = stats[u["name"]]
        if not s:
            continue
        cells = []
        for nid in data_ids:
            v = (s.get(nid) or {}).get("thread_pool.force_merge.completed") or []
            cells.append("%s %s" % (label[nid], "%g -> %g" % (v[0][1], v[-1][1]) if v else "n/a"))
            fm.setdefault(u["name"], []).append([v[0][1], v[-1][1]] if v else None)
        rows.append(["force_merge completed, %s (first -> last sample)" % u["name"], "; ".join(cells),
                     _src(u, "telemetry/os_nodes_stats.parquet") + " (thread_pool.force_merge.completed)"])
    vals["force_merge"] = fm
    mf = _rj(os.path.join(ing["ad"], "merge-final.json"), {}) if ing else {}
    for k, v in sorted(((mf or {}).get("indices") or {}).items()):
        vals.setdefault("segments_per_shard", {})[k] = v.get("segments_per_shard")
        rows.append(["segments per shard of %s" % k, "%s (%s in all)" % (
            ", ".join(str(x) for x in v.get("segments_per_shard") or []), v.get("segments")),
            _src(ing, "merge-final.json") + " (%s)" % (mf.get("reading") or "G-21")])
    seg = {}
    for tid in TIMED_OS:
        u = _one(us, tid, "os")
        if not u or u["name"] not in stats:
            continue
        cells = []
        for nid in data_ids:
            v = (stats[u["name"]].get(nid) or {}).get("indices.segments.count") or []
            mc = max((x for _, x in (stats[u["name"]].get(nid) or {}).get("indices.merges.current") or []), default=None)
            ch = None if not v else v[0][1] != v[-1][1] or len({x for _, x in v}) > 1
            seg.setdefault(u["name"], []).append({"first": v[0][1] if v else None, "last": v[-1][1] if v else None,
                                                  "changed": ch, "merges_current_max": mc})
            cells.append("%s %s" % (label[nid], "n/a" if not v else "%g, %s" % (v[0][1], "changed" if ch else
                                                                                 "unchanged") +
                          (", merges.current max %g" % mc if mc is not None else "")))
        rows.append(["segment count per data node during %s" % u["name"], "; ".join(cells),
                     _src(u, "telemetry/os_nodes_stats.parquet") + " (indices.segments.count, indices.merges.current)"])
    vals["segments_during"] = seg
    # primaries per data node
    cu, cr = caps["end"] if caps["end"][1] else caps["start"]
    sh = ((cr or {}).get("os") or {}).get("shards") or {}
    if sh.get("rows"):
        per = {}
        for r in sh["rows"]:
            if r.get("prirep") == "p":
                per[r.get("node")] = per.get(r.get("node"), 0) + 1
        names = sorted(per)
        vals["primaries"] = {"source": "capture", "per_node": [per[n] for n in names]}
        rows.append(["primaries per data node", ", ".join("%s: %d" % ("data node %d" % i, per[n]) for i, n in
                                                          enumerate(names, 1)),
                     _src(cu, "setup-capture-%s.json" % cr["point"]) + " (GET /_cat/shards, prirep p)"])
    else:
        tot_docs = sum(v.get("docs") or 0 for v in ixs.values())
        tot_pri = sum(v.get("primaries") or 0 for v in ixs.values())
        s = stats.get(hot["name"]) if hot else None
        if s and tot_docs and tot_pri:
            per_shard = tot_docs / tot_pri
            docs = [((s.get(nid) or {}).get("indices.docs.count") or [(0, None)])[-1][1] for nid in data_ids]
            est = [int(round(d / per_shard)) if d is not None else None for d in docs]
            vals["primaries"] = {"source": "derived", "docs": docs, "per_node": est}
            rows.append(["primaries per data node", NR + "; derived: %s (each node's document count at the last "
                         "sample of %s divided by the mean documents per primary, %s documents over %d primaries, "
                         "rounded)" % (", ".join("%s %s docs -> %s" % (label[nid], _n(int(d)) if d is not None else
                                                                         "n/a", e) for nid, d, e in
                                                   zip(data_ids, docs, est)),
                                       hot["name"], _n(tot_docs), tot_pri),
                         _src(hot, "telemetry/os_nodes_stats.parquet") + " (indices.docs.count); " +
                         _src(ing, "os-indices.json") + " (docs, primaries)"])
        else:
            rows.append(["primaries per data node", NR, "setup-capture-*.json"])
    # the time without writes before timing
    res = _rj(os.path.join(ing["ad"], "result.json"), {}) if ing else {}
    acks = {k: v.get("last_ack_wall") for k, v in ((res or {}).get("targets") or {}).items() if v.get("last_ack_wall")}
    first = next((u for u in us if u["system"] == "os" and u["test"] in TIMED_OS), None)
    vals["acks"] = acks
    if acks and first:
        a = max(acks.values())
        rows.append(["last acknowledged write", "; ".join("%s %s" % (k, _iso(v)) for k, v in sorted(acks.items())),
                     _src(ing, "result.json") + " (targets.<index>.last_ack_wall)"])
        rows.append(["first timed query (start of %s)" % first["name"], "%s, %s after the last write" % (
            _iso(first["t0"]), _mins(a, first["t0"])), _src(first, "manifest.json") + " (wall_start_ns)"])
        if hot:
            rows.append(["start of the hot pass (%s)" % hot["name"], "%s, %s after the last write" % (
                _iso(hot["t0"]), _mins(a, hot["t0"])), _src(hot, "manifest.json") + " (wall_start_ns)"])
        vals["gap_min"] = {"first": (first["t0"] - a) / 60.0, "hot": ((hot["t0"] - a) / 60.0) if hot else None}
        busy = sorted((max(u["t0"], a), min(u["t1"], first["t0"]), u["name"]) for u in us
                      if u["system"] in ("os", "both") and u["t1"] > a and u["t0"] < first["t0"])
        idle, cur = [], a
        for b0, b1, _ in busy:
            if b0 - cur >= 1:
                idle.append((cur, b0))
            cur = max(cur, b1)
        if first["t0"] - cur >= 1:
            idle.append((cur, first["t0"]))
        vals["idle_s"] = [b - x for x, b in idle]
        other = {}
        for x, b in idle:
            other[(x, b)] = [u["name"] for u in us if u["t0"] < b and u["t1"] > x and u["system"] not in ("os", "both")]
        rows.append(["OS units between the last write and the first timed query",
                     ", ".join(n for _, _, n in busy) or "none",
                     "manifest.json of every unit (wall_start_ns, wall_end_ns)"])
        long_ = [(x, b) for x, b in idle if b - x >= GAP_S]
        short = [b - x for x, b in idle if b - x < GAP_S]
        rows.append(["spans with no OS unit running", ("; ".join("%s to %s (%s%s)" % (
            _iso(x)[11:19], _iso(b)[11:19], _dur(b - x), ", running: " + ", ".join(other[(x, b)]) if other[(x, b)]
            else "") for x, b in long_) or "none of %d s or more" % GAP_S) + (
            "; %d step(s) under %d s between units, %s in all" % (len(short), GAP_S, _dur(sum(short))) if short
            else ""), "manifest.json of every unit (wall_start_ns, wall_end_ns)"])
    else:
        rows.append(["last acknowledged write", NR, _src(ing, "result.json")])
    return rows, vals


# ------------------------------------------------------------------ protocol

def _requests(u) -> list:
    return _parquet(os.path.join(u["ad"], "requests.parquet"), ["qid", "purpose", "literal_key", "status"])


def protocol_rows(us, chs) -> tuple:
    rows, vals = [], {}
    sers = [_one(us, "TC-SER-01", s) for s in ("os", chs)]
    ps = [json.dumps(u["manifest"].get("params") or {}, sort_keys=True) for u in sers if u]
    if sers[0] or sers[1]:
        p = (sers[0] or sers[1])["manifest"].get("params") or {}
        vals["serial_params"] = p
        rows.append(["serial parameters (TC-SER-01)", "warm-ups %s, timed iterations %s to %s, max_s %s, timeout "
                     "%s s, shuffle %s%s" % (p.get("warmup"), p.get("min_iter"), p.get("max_iter"), p.get("max_s"),
                                             p.get("timeout_s"), p.get("shuffle"),
                                             "" if len(set(ps)) <= 1 else " (the two systems' units differ)"),
                     " and ".join(_src(u, "manifest.json") for u in sers if u) + " (params)"])
    for u in sers:
        if not u:
            continue
        r = _rj(os.path.join(u["ad"], "result.json"), {}) or {}
        ns = [len(v.get("hot") or []) for v in (r.get("queries") or {}).values() if isinstance(v, dict)]
        rec = {}
        for x in _requests(u):
            if x.get("purpose") == "hot":
                rec[x.get("qid")] = rec.get(x.get("qid"), 0) + 1
        rc = list(rec.values())
        vals.setdefault("timed_n", {})[u["name"]] = [min(ns), max(ns)] if ns else None
        vals.setdefault("timed_recorded", {})[u["name"]] = [min(rc), max(rc)] if rc else None
        rows.append(["timed executions per query, %s" % u["name"], "recorded: %s; with an answer: %s" % (
            "%d to %d over %d queries" % (min(rc), max(rc), len(rc)) if rc else NR,
            "%d to %d over %d queries" % (min(ns), max(ns), len(ns)) if ns else NR),
            _src(u, "requests.parquet") + " (purpose hot, every status); " + _src(u, "result.json") +
            " (queries.<q>.hot, the answered ones)"])
    for tid in ("TC-VAL-01", "TC-VAL-02"):
        u = next((x for x in us if x["test"] == tid), None)
        if u:
            vals.setdefault("literal_sets", {})[tid] = (u["manifest"].get("params") or {}).get("literal_sets")
            rows.append(["literal sets, %s" % tid, "%s per query" % (u["manifest"].get("params") or {}).get(
                "literal_sets"), _src(u, "manifest.json") + " (params.literal_sets)"])
    for tid, purpose in (("TC-SER-02", None), ("TC-SER-01", "hot")):
        for s in ("os", chs):
            u = _one(us, tid, s)
            if not u:
                continue
            rq = _requests(u)
            keys = {}
            for r in rq:
                if purpose and r.get("purpose") != purpose:
                    continue
                keys.setdefault(r.get("qid"), set()).add(r.get("literal_key"))
            c = [len(v) for v in keys.values()]
            vals.setdefault("literal_keys", {})[u["name"]] = [min(c), max(c)] if c else None
            rows.append(["distinct literal keys per query, %s%s" % (u["name"], " (timed executions)" if purpose else ""),
                         "%d to %d over %d queries" % (min(c), max(c), len(c)) if c else NR,
                         _src(u, "requests.parquet") + " (literal_key%s)" % (", purpose %s" % purpose if purpose
                                                                             else "")])
    if all(sers):
        a, b = sers
        ov = min(a["t1"], b["t1"]) - max(a["t0"], b["t0"])
        vals["concurrent"] = {"clients": [a["manifest"].get("client"), b["manifest"].get("client")], "overlap_s": ov}
        rows.append(["the two systems driven at the same time", "TC-SER-01 on OS-OPT from client %s and on CH from "
                     "client %s, overlapping for %s" % (a["manifest"].get("client"), b["manifest"].get("client"),
                                                        _dur(max(ov, 0))),
                     _src(a, "manifest.json") + ", " + _src(b, "manifest.json") + " (client, wall_start_ns, "
                     "wall_end_ns)"])
    rows.append(["queries in flight", "one per system: each serial unit sends its next request after the previous "
                 "answer is read", "harness/obench/drivers/serial.py"])
    rows.append(["latency", "measured on the client, from the request start to the last byte of the answer",
                 "harness/obench/backends/base.py (Result.t_start_ns, t_end_ns)"])
    return rows, vals


# ------------------------------------------------------------------ the block

SECTIONS = (("ch", "ClickHouse"), ("perquery", "Per-query settings of the timed ClickHouse units"),
            ("merges", "Merges before timing (ClickHouse)"), ("os", "OpenSearch at timing"),
            ("protocol", "Protocol"))


def collect(run_path, repo_root) -> dict:
    """{run, sections: [{id, title, rows: [[item, value, source, html?]]}], values: {...}} of one run."""
    from .model import ch_system
    env = _rj(os.path.join(run_path, "env.redacted.json")) or _rj(os.path.join(run_path, "env.json")) or {}
    rid = (_rj(os.path.join(run_path, "run.json"), {}) or {}).get("id") or os.path.basename(run_path.rstrip("/"))
    chs = ch_system()
    us = units(run_path)
    out = {"run": rid, "sections": [], "values": {}}
    for sid, title in SECTIONS:
        try:
            if sid == "ch":
                rows, v = ch_rows(run_path, repo_root, env, us, chs)
            elif sid == "perquery":
                rows, v = perquery_rows(us, env, chs)
            elif sid == "merges":
                rows, v = merge_rows(run_path, us, env, chs)
            elif sid == "os":
                rows, v = os_rows(run_path, us, env)
            else:
                rows, v = protocol_rows(us, chs)
        except Exception as e:  # noqa: BLE001  one unreadable record never takes the report down
            rows, v = [["(this part)", "could not be read: %s: %s" % (type(e).__name__, str(e)[:200]), "-"]], {}
        if not rows:
            rows = [["(this part)", NR, "-"]]
        out["sections"].append({"id": sid, "title": title, "rows": rows})
        out["values"][sid] = v
    return out


NOTE = ('<p class="note">For comparing with another ClickHouse or OpenSearch setup: how each system was set up when '
        'it was timed, one block per run, each value with the record it comes from (paths relative to the run '
        'folder; <code>&lt;node&gt;</code> stands for each ClickHouse node\'s file). A derived value says so and how; '
        '"not recorded in this run" marks a reading the run did not take. ClickHouse nodes are numbered in the '
        'environment\'s host order, OpenSearch data nodes in node-id order; host names and addresses are not '
        'shown.</p>')


# a record path has no space to break at; on a narrow screen it may break anywhere, so the value column keeps its width
RECORD = '<code style="overflow-wrap:anywhere">%s</code>'


def block_html(doc: dict) -> str:
    out = ['<h3 id="setup-%s">%s</h3>' % (escape(doc["run"]), escape(doc["run"]))]
    for s in doc["sections"]:
        rows = [[escape(r[0]), r[1] if len(r) > 3 and r[3] else escape(str(r[1])), RECORD % escape(r[2])]
                for r in s["rows"]]
        out.append("<h4>%s</h4>%s" % (escape(s["title"]), table(["", "value", "record"], rows)))
    return "".join(out)


def derived_primaries(doc: dict) -> str | None:
    """What a run before D-274 recorded of its placement: the primaries per data node of its setup readings (D-269)
    or the count derived from its node stats, as the OpenSearch rows give them; None when it has neither."""
    pr = ((doc.get("values") or {}).get("os") or {}).get("primaries") or {}
    per = pr.get("per_node") or []
    if not per:
        return None
    txt = "/".join("n/a" if x is None else str(x) for x in per)
    return ("primaries per data node %s (setup readings, D-269)" % txt if pr.get("source") == "capture" else
            "primaries per data node %s, derived from each node's document count (see the OpenSearch rows)" % txt)


def section_html(docs: list, cluster: dict | None = None, placement: dict | None = None) -> str:
    """The appendix; `cluster` ({run: clustersettings.run_record}) adds the OpenSearch cluster settings block (D-271)
    before the per-run blocks: the tracked settings per round, as G-14 read them before every unit and as the setup
    readings took them at the start and end of the timed pass; `placement` ({run: shardplacement.run_record}) the
    shard placement block (D-274) after it."""
    from . import clustersettings, shardplacement
    cs = clustersettings.html(cluster, title='<h3 id="setup-cluster-settings">OpenSearch cluster settings</h3>') \
        if cluster else ""
    sp = shardplacement.html(placement, derived={d["run"]: derived_primaries(d) for d in docs}) \
        if placement is not None else ""
    return NOTE + cs + sp + "".join(block_html(d) for d in docs)


def run_section(run_path, repo_root) -> tuple:
    from . import clustersettings, shardplacement
    d = collect(run_path, repo_root)
    return section_html([d], {d["run"]: clustersettings.run_record(run_path)},
                        {d["run"]: shardplacement.run_record(run_path)}), d


def campaign_section(run_paths, repo_root) -> tuple:
    from . import clustersettings, shardplacement
    docs = [collect(p, repo_root) for p in run_paths]
    return section_html(docs, {d["run"]: clustersettings.run_record(p) for d, p in zip(docs, run_paths)},
                        {d["run"]: shardplacement.run_record(p) for d, p in zip(docs, run_paths)}), docs
