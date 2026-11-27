# SPDX-License-Identifier: Apache-2.0
"""D-317: the caches of both systems as a run found them, for both report views.

OS-OPT: the two index caches (`index.queries.cache.enabled`, the node query cache of filter results;
`index.requests.cache.enable`, the shard request cache) of every index the run reads: the logs index or every index
behind the daily logs alias (day indices and the write index), and the spans index (or the W2 index). Each is read live
(`GET /<index>/_settings/<both>?include_defaults=true&flat_settings=true`) with its source: `set` on the index, or the
engine default. The benchmark keeps both at the engine defaults (on) in both layouts (D-251); D-249's settings check
fails on an index that sets either (ossettings.UNSET_UNLESS_BODY).

ClickHouse: the query-level cache settings of the harness's session (`system.settings`) and the server's cache sizes
(`system.server_settings`), read live on one node, with their `changed` flag.

`capture` runs once per run, right before the first OS-OPT step after the run's logs load (so the day indices exist);
the record is caches.json in the run directory.

D-321 (reverses D-317 and D-251 for the runs that ask for it): the run's OS-OPT cache policy is env `os_index_caches`
(the campaign engine writes it from the job's `params.os_index_caches`): `off` sets both index caches to false on every
OS-OPT index the run creates (obench.loaders.os_bulk.index_body adds them to every body at create time: the single logs
and current spans bodies, every day index through the daily template, the daily write index, the Improved spans index
and the W2 index), so the schema files, and obench.loaders.prebuilt.code_hash(), stay as they are; `default` (or no
value: every run before D-321) leaves both at the engine defaults (on). D-249's settings check compares a reused index
with the same bodies, so an index created under the other policy is reported with both values.

D-322: `convert` changes an existing index to the policy without a reload: `index.requests.cache.enable` is dynamic,
`index.queries.cache.enabled` is static, so the step closes the index, sets both, opens it again, and compares the
documents, the segment list of every shard (name, documents, size), the sort, every other setting and the mapping
before and after (the store size and the translog are recorded: a close flushes the translog); any difference, or
a close or update the domain refuses, makes it refuse with a message that the index must be loaded again.

D-365: W01-W19 of a W2 run have no time window, so their texts repeat on a load. The conductor checks the capture of a
W2 run (`w2_problems`) and halts the run before that step (`preflight_failed`, each setting and its value in the
reason) when the OS-OPT W2 index has either cache not false, or the ClickHouse queries are not sent with
`use_query_condition_cache = 0` or have the query cache on. A capture that halted the run is kept with the problems
(`w2_refused`) and read again on the next resume.
"""
from __future__ import annotations

import time

FILE = "caches.json"
POLICY_KEY = "os_index_caches"
POLICIES = ("default", "off")
CONVERT_FILE = "caches-convert.json"
PARQUET_KEYS = ("index.parquet.compression_type", "index.parquet.compression_level",
                "index.parquet.compression.field", "index.parquet.compression.value")
OS_KEYS = ("index.queries.cache.enabled", "index.requests.cache.enable")
CH_SETTINGS = ("use_query_cache", "enable_reads_from_query_cache", "enable_writes_to_query_cache", "query_cache_ttl",
               "use_query_condition_cache", "use_uncompressed_cache", "use_page_cache_for_local_disks",
               "use_text_index_tokens_cache", "use_text_index_postings_cache", "use_text_index_header_cache",
               "enable_filesystem_cache")
CH_SERVER = ("mark_cache_size", "index_mark_cache_size", "uncompressed_cache_size", "index_uncompressed_cache_size",
             "primary_index_cache_size", "query_cache.max_size_in_bytes", "query_cache.max_entries",
             "query_condition_cache_size", "page_cache_max_size", "text_index_tokens_cache_size",
             "text_index_postings_cache_size", "text_index_header_cache_size", "filesystem_caches_path")


def policy(env: dict) -> str:
    """D-321: the run's OS-OPT index cache policy, `off` or `default` (no value: `default`, every run before D-321)."""
    v = (env or {}).get(POLICY_KEY)
    if v is False:                  # YAML 1.1 reads an unquoted `off` as false
        v = "off"
    v = v or "default"
    if v not in POLICIES:
        raise ValueError("%s must be one of %s, got %r" % (POLICY_KEY, ", ".join(POLICIES), v))
    return v


def create_settings(env: dict) -> dict:
    """The index settings the policy adds to every OS-OPT body at create time ({} for `default`)."""
    return {k: False for k in OS_KEYS} if policy(env) == "off" else {}


def want_value(pol: str) -> str:
    return "false" if pol == "off" else "true"


def explain(diff: list) -> list:
    """D-321: a D-249 difference on a cache key whose live value is absent reads `true (engine default)`."""
    for x in diff or []:
        if x.get("setting") in OS_KEYS and x.get("live") is None:
            x["live"] = "true (engine default)"
    return diff


def os_indices(env: dict, http=None) -> list:
    """[(index, kind)] the run reads: the logs (a daily alias expanded to its members), the spans, the W2 index."""
    from . import oslayout
    from .env import names
    nm = names(env)
    out = []
    lg = oslayout.logs_name(env)
    if env.get("workload") != "w2":
        if lg and nm.get("os_logs") == lg:
            o = http
            if o is None:
                from .backends.ppl import os_http
                o = os_http(env)
            w = oslayout.object_names(lg)["write"]
            for ix in oslayout.members(o, lg):
                out.append((ix, "daily logs, write index" if ix == w else "daily logs, day index"))
        else:
            lab = {"ch-exact": "ch-exact logs, one index", "ch-exact-svc": "ch-exact-svc logs, one index"}
            out.append((nm["os_logs"], lab.get(oslayout.of(env), "single logs")))
        from . import osspans
        lay = osspans.of(env)
        out.append((nm["os_spans"], "spans (both logs layouts)" if lay == "current" else "spans, %s" % lay))
    if nm.get("os_w2"):
        out.append((nm["os_w2"], "W2"))
    return out


def os_capture(env: dict, http=None) -> dict:
    o = http
    if o is None:
        from .backends.ppl import os_http
        o = os_http(env)
    out = {}
    for ix, kind in os_indices(env, o):
        code, j = o.json("GET", "/%s/_settings/%s?include_defaults=true&flat_settings=true" % (ix, ",".join(OS_KEYS)),
                         timeout_s=120)
        d = (j or {}).get(ix) if isinstance(j, dict) else None
        if code != 200 or not isinstance(d, dict):
            out[ix] = {"kind": kind, "readable": False, "http": code}
            continue
        rec = {"kind": kind}
        pc, pj = o.json("GET", "/%s/_settings/index.parquet.compression*?include_defaults=true&flat_settings=true"
                        % ix, timeout_s=120)
        pd = (pj or {}).get(ix) if isinstance(pj, dict) else None
        if pc == 200 and isinstance(pd, dict):           # D-319: the Parquet compression next to the caches
            pq = {}
            for k in PARQUET_KEYS:
                if k in (pd.get("settings") or {}):
                    pq[k] = {"value": pd["settings"][k], "source": "set on the index"}
                elif k in (pd.get("defaults") or {}):
                    pq[k] = {"value": pd["defaults"][k], "source": "engine default"}
            rec["parquet"] = pq
        for k in OS_KEYS:
            if k in (d.get("settings") or {}):
                rec[k] = {"value": str(d["settings"][k]), "source": "set on the index"}
            elif k in (d.get("defaults") or {}):
                rec[k] = {"value": str(d["defaults"][k]), "source": "engine default"}
            else:
                rec[k] = {"value": None, "source": "not returned"}
        out[ix] = rec
    return out


def ch_capture(env: dict, ch=None) -> dict:
    if ch is None:
        from .backends.chhttp import ChHttp
        ch = ChHttp(env)
    host = ch.hosts[0] if getattr(ch, "hosts", None) else None
    out = {"host_index": 0}
    for key, table, names in (("settings", "system.settings", CH_SETTINGS),
                              ("server_settings", "system.server_settings", CH_SERVER)):
        q = "SELECT name, value, changed FROM %s WHERE name IN (%s) ORDER BY name" % (
            table, ", ".join("'%s'" % n for n in names))
        r = ch.query(q, host=host, timeout_s=60)
        out[key] = {row[0]: {"value": str(row[1]), "changed": bool(int(row[2]))} for row in (r or {}).get("rows") or []}
    # D-323: which disks have a filesystem cache (none on a MergeTree on a local disk) and how much it holds
    r = ch.query("SELECT name, type, path, cache_path FROM system.disks ORDER BY name", host=host, timeout_s=60)
    out["disks"] = [list(x) for x in (r or {}).get("rows") or []]
    r = ch.query("SELECT count() FROM system.filesystem_cache", host=host, timeout_s=60)
    try:
        out["filesystem_cache_entries"] = int(((r or {}).get("rows") or [[0]])[0][0])
    except (TypeError, ValueError, IndexError):
        out["filesystem_cache_entries"] = None
    return out


def capture(env_os: dict | None, env_ch: dict | None) -> dict:
    rec = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    if env_os is not None:
        rec["os_policy"] = policy(env_os)
    if env_ch is not None:
        rec["ch_query_settings"] = dict(env_ch.get("ch_query_settings") or {})     # D-323: the run's CH policy
    for side, fn, e in (("os", os_capture, env_os), ("ch", ch_capture, env_ch)):
        if e is None:
            continue
        try:
            rec[side] = fn(e)
        except Exception as ex:  # noqa: BLE001  recorded; the report says it could not be read
            rec[side + "_error"] = "%s: %s" % (type(ex).__name__, str(ex)[:300])
    return rec


def os_problems(rec: dict) -> list:
    """The indices of a capture with a cache other than the run's policy gives (D-317: on; D-321: `off` gives off)."""
    out = []
    want = want_value((rec or {}).get("os_policy") or "default")
    for ix, r in sorted(((rec or {}).get("os") or {}).items()):
        for k in OS_KEYS:
            v = (r.get(k) or {}).get("value")
            if r.get("readable") is False or str(v).lower() != want:
                out.append("%s %s=%s" % (ix, k, v))
    return out


def _off(v) -> bool:
    return str(v).strip().lower() in ("0", "false")


def w2_problems(rec: dict) -> list:
    """D-365: the cache settings of a capture that let a W2 round repeat its texts unsafely, each named with its value
    ([] when none). W01-W19 have no time window, so their texts repeat on a load; that is safe only while no result
    or filter cache can answer them: both index caches of the OS-OPT W2 index false, and ClickHouse queries sent with
    `use_query_condition_cache = 0` (D-323) and without the query cache (`use_query_cache`, the run's query settings
    over the live session value)."""
    rec = rec or {}
    out = []
    if "os" in rec or rec.get("os_error"):
        w2 = {ix: r for ix, r in (rec.get("os") or {}).items() if r.get("kind") == "W2"}
        if rec.get("os_error") or not w2:
            out.append("OS-OPT W2 index caches not readable (%s)" % (rec.get("os_error") or "no W2 index in the capture"))
        for ix, r in sorted(w2.items()):
            for k in OS_KEYS:
                v = (r.get(k) or {}).get("value")
                if r.get("readable") is False or v is None or not _off(v):
                    out.append("%s %s=%s (%s)" % (ix, k, "not readable" if r.get("readable") is False else v,
                                                  (r.get(k) or {}).get("source") or "no value"))
    if "ch_query_settings" in rec:
        qs = rec.get("ch_query_settings") or {}
        v = qs.get("use_query_condition_cache")
        if v is None or not _off(v):
            out.append("ClickHouse use_query_condition_cache=%s (the run's ch_query_settings must send 0, D-323)"
                       % ("not set" if v is None else v))
        if "use_query_cache" in qs:
            v, src = qs["use_query_cache"], "the run's ch_query_settings"
        else:
            v = ((((rec.get("ch") or {}).get("settings") or {}).get("use_query_cache")) or {}).get("value")
            src = "session value" if v is not None else (rec.get("ch_error") or "not readable")
        if v is None or not _off(v):
            out.append("ClickHouse use_query_cache=%s (%s)" % ("not readable" if v is None else v, src))
    return out


# ------------------------------------------------------------------ D-322: conversion without a reload
class ConvertRefused(RuntimeError):
    """The index cannot be converted in place; the message says why and that it must be loaded again."""


CONVERT_IGNORE = OS_KEYS + ("index.verified_before_close", "index.blocks.write", "index.blocks.read_only")


def _snapshot(o, index: str) -> dict:
    """What the conversion must leave unchanged: docs, store, primaries, segment count, every set setting, mapping."""
    import hashlib
    import json
    c, cat = o.json("GET", "/_cat/indices/%s?format=json&bytes=b&h=health,status,pri,docs.count,store.size" % index,
                    timeout_s=120)
    row = (cat or [{}])[0] if c == 200 and isinstance(cat, list) else {}
    c2, seg = o.json("GET", "/%s/_stats/segments,docs,store,translog" % index, timeout_s=120)
    c5, sl = o.json("GET", "/_cat/segments/%s?format=json&h=shard,segment,docs.count,size&bytes=b" % index,
                    timeout_s=120)
    seglist = sorted((str(x.get("shard")), str(x.get("segment")), str(x.get("docs.count")), str(x.get("size")))
                     for x in sl) if c5 == 200 and isinstance(sl, list) else None
    prim = (((seg or {}).get("_all") or {}).get("primaries") or {}) if c2 == 200 and isinstance(seg, dict) else {}
    c3, st = o.json("GET", "/%s/_settings?flat_settings=true" % index, timeout_s=120)
    sets = (((st or {}).get(index) or {}).get("settings") or {}) if c3 == 200 and isinstance(st, dict) else {}
    c4, mp = o.json("GET", "/%s/_mapping" % index, timeout_s=120)
    m = ((mp or {}).get(index) or {}).get("mappings") if c4 == 200 and isinstance(mp, dict) else None
    return {"health": row.get("health"), "status": row.get("status"), "primaries": row.get("pri"),
            "docs": row.get("docs.count"), "store_bytes": row.get("store.size"),
            "segments": (prim.get("segments") or {}).get("count"), "docs_primaries": (prim.get("docs") or {}).get("count"),
            "segments_list_sha256": hashlib.sha256(json.dumps(seglist).encode()).hexdigest() if seglist else None,
            "segments_bytes": sum(int(x[3]) for x in seglist) if seglist else None,
            "translog_bytes": (prim.get("translog") or {}).get("size_in_bytes"),
            "settings": {k: v for k, v in sets.items() if k not in CONVERT_IGNORE},
            "caches": {k: sets.get(k) for k in OS_KEYS},
            "sort": {k: sets.get(k) for k in ("index.sort.field", "index.sort.order")},
            "mapping_sha256": hashlib.sha256(json.dumps(m, sort_keys=True).encode()).hexdigest() if m else None,
            "http": [c, c2, c3, c4]}


def _step(o, rec: dict, name: str, method: str, path: str, body=None, timeout_s: float = 600) -> tuple:
    t0 = time.monotonic()
    code, j = o.json(method, path, body, timeout_s=timeout_s)
    import json
    rec["steps"].append({"step": name, "request": "%s %s" % (method, path), "body": body, "http": code,
                         "response": json.dumps(j, sort_keys=True)[:600], "s": round(time.monotonic() - t0, 3),
                         "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    return code, j


def convert(o, index: str, pol: str = "off", *, allowed: tuple = (), green_timeout_s: int = 600) -> dict:
    """D-322: set both index caches of `index` to the policy's value without a reload: close, update, open, wait for
    green, then every check of `_snapshot` against the value read before. `allowed` must name the index (the run's
    own targets): the step never touches another index. Raises ConvertRefused on a refused close or update, a
    reopened index that is not green, or any change; the record (with exact responses and timings) is in the
    exception's `record`. -> {index, status: converted | already, before, after, steps, health_closed}."""
    if index not in allowed:
        raise ConvertRefused("cache conversion refused: %s is not one of the run's indices (%s)" % (
            index, ", ".join(allowed) or "none"))
    want = want_value(pol)
    rec = {"index": index, "policy": pol, "steps": [], "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    before = _snapshot(o, index)
    rec["before"] = before
    live = {k: (str(v).lower() if v is not None else "true") for k, v in before["caches"].items()}
    if all(v == want for v in live.values()):
        rec["status"] = "already"
        return rec
    if before["health"] != "green" or before["status"] != "open":
        rec["status"] = "refused"
        e = ConvertRefused("cache conversion refused on %s: the index is %s/%s before the step; load it again with the "
                           "cache policy (%s) instead" % (index, before["status"], before["health"], pol))
        e.record = rec
        raise e
    body = {k: (want == "true") for k in OS_KEYS}
    t0 = time.monotonic()
    code, _ = _step(o, rec, "close", "POST", "/%s/_close" % index)
    if not (isinstance(code, int) and 200 <= code < 300):
        rec["status"] = "refused"
        e = ConvertRefused("cache conversion refused on %s: the domain refused to close it (HTTP %s); "
                           "index.queries.cache.enabled is a static setting, so the index must be loaded again with "
                           "the cache policy (%s)" % (index, code, pol))
        e.record = rec
        raise e
    _step(o, rec, "health while closed", "GET", "/_cluster/health")
    rec["health_closed"] = rec["steps"][-1]["response"]
    ucode, _ = _step(o, rec, "update settings", "PUT", "/%s/_settings" % index, body)
    ocode, _ = _step(o, rec, "open", "POST", "/%s/_open" % index)
    _step(o, rec, "wait for green", "GET", "/_cluster/health/%s?wait_for_status=green&timeout=%ds" % (
        index, green_timeout_s), timeout_s=green_timeout_s + 60)
    rec["total_s"] = round(time.monotonic() - t0, 3)
    after = _snapshot(o, index)
    rec["after"] = after
    # the data are the segments: every shard's segment list (name, docs, size) must be the same; the store size is
    # recorded, not compared: a close flushes and trims the translog, so the store of a freshly loaded index shrinks
    # by its translog while the segments stay as they were (seen on the S preview)
    changed = [k for k in ("health", "status", "primaries", "docs", "segments", "docs_primaries",
                           "segments_list_sha256", "segments_bytes", "settings", "sort", "mapping_sha256")
               if before.get(k) != after.get(k)]
    rec["store_change"] = {"store_bytes": [before.get("store_bytes"), after.get("store_bytes")],
                           "translog_bytes": [before.get("translog_bytes"), after.get("translog_bytes")]}
    got = {k: str(after["caches"].get(k)).lower() for k in OS_KEYS}
    problems = []
    if not (isinstance(ucode, int) and 200 <= ucode < 300):
        problems.append("the settings update answered HTTP %s" % ucode)
    if not (isinstance(ocode, int) and 200 <= ocode < 300):
        problems.append("the open answered HTTP %s" % ocode)
    if any(v != want for v in got.values()):
        problems.append("caches after the step: %s" % got)
    if changed:
        problems.append("changed by close and reopen: " + ", ".join(
            "%s %s -> %s" % (k, str(before[k])[:80], str(after[k])[:80]) for k in changed))
    rec["changed"], rec["problems"] = changed, problems
    if problems:
        rec["status"] = "refused"
        e = ConvertRefused("cache conversion of %s did not leave the index as it was (%s); load it again with the "
                           "cache policy (%s)" % (index, "; ".join(problems)[:900], pol))
        e.record = rec
        raise e
    rec["status"] = "converted"
    return rec


# ------------------------------------------------------------------ cache statistics around a timed unit
STATS_KEY = "cache_stats"
OS_STAT_FIELDS = {"query_cache": ("hit_count", "miss_count", "memory_size_in_bytes", "evictions", "cache_count"),
                  "request_cache": ("hit_count", "miss_count", "memory_size_in_bytes", "evictions")}


def os_node_stats(o) -> dict:
    """The node query cache and the shard request cache counters summed over the domain's nodes."""
    code, j = o.json("GET", "/_nodes/stats/indices/query_cache,request_cache", timeout_s=60)
    out = {c: {f: 0 for f in fs} for c, fs in OS_STAT_FIELDS.items()}
    if code != 200 or not isinstance(j, dict):
        return {"http": code}
    for n in (j.get("nodes") or {}).values():
        for c, fs in OS_STAT_FIELDS.items():
            for f in fs:
                out[c][f] += int((((n.get("indices") or {}).get(c) or {}).get(f)) or 0)
    out["nodes"] = len(j.get("nodes") or {})
    return out


def ch_events(ch) -> dict:
    """The cache events of system.events (QueryConditionCache*, QueryCache*, Mark*, Uncompressed*, ...) summed over
    the ClickHouse nodes."""
    out = {}
    for h in getattr(ch, "hosts", None) or [None]:
        r = ch.query("SELECT event, value FROM system.events WHERE event ILIKE '%Cache%' ORDER BY event", host=h,
                     timeout_s=60)
        for ev, v in (r or {}).get("rows") or []:
            out[ev] = out.get(ev, 0) + int(v)
    return out


def _delta(a, b):
    if isinstance(a, dict) and isinstance(b, dict):
        return {k: _delta(a.get(k), b[k]) for k in b if k != "http"}
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return b - a
    return None


def stats_reader(be):
    """A reader of the counters for a backend (OS-OPT or ClickHouse), or None (the fake backend, any other)."""
    if getattr(be, "system", None) == "os" and hasattr(getattr(be, "http", None), "json"):
        return lambda: os_node_stats(be.http)
    if getattr(be, "system", None) in ("ch", "cs") and hasattr(getattr(be, "http", None), "query"):
        return lambda: ch_events(be.http)
    return None


def around(be, fn):
    """Run fn() and read the cache counters before and after it. -> (fn's result, {before, after, delta} | None)."""
    rd = stats_reader(be)
    before = None
    if rd:
        try:
            before = rd()
        except Exception as e:  # noqa: BLE001  recorded, the unit goes on
            before = {"error": "%s: %s" % (type(e).__name__, str(e)[:200])}
    res = fn()
    if not rd:
        return res, None
    try:
        after = rd()
    except Exception as e:  # noqa: BLE001
        after = {"error": "%s: %s" % (type(e).__name__, str(e)[:200])}
    return res, {"before": before, "after": after, "delta": _delta(before, after),
                 "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
