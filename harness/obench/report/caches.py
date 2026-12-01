# SPDX-License-Identifier: Apache-2.0
"""D-317: the cache block of both report views ("Systems, hardware and data" in the full view, the setup summary in
the concise view): the OS-OPT index caches per layout and per index, as read live with their source, and the
ClickHouse query-level and server caches, as read live (obench.caches, caches.json). A run without caches.json (before
D-317) has no block, so its reports do not change."""
from __future__ import annotations

import glob
import json
import os
from html import escape

from .html import table

POLICY = ("Both OpenSearch index caches (index.queries.cache.enabled, the node query cache; "
          "index.requests.cache.enable, the shard request cache) are left at the engine defaults, on, in both logs "
          "layouts and on the spans index (D-251, D-317). The spans index is one index that both layouts read, so its "
          "cache state is the same for both. ClickHouse's caches are its defaults; the values below are read live.")


POLICY_OFF = ("Both OpenSearch index caches (index.queries.cache.enabled, the node query cache; "
              "index.requests.cache.enable, the shard request cache) are off on every OpenSearch index of this run "
              "(D-321, which reverses D-251 and D-317): the request cache keeps whole shard-level results, so a repeated "
              "query can be answered from it instead of being executed, and with both caches off a test can be run "
              "again on the loaded data without a reload. They are set at create time, or by the in-place conversion "
              "of a reused index (D-322). ClickHouse runs with its own matching policy, read below (D-323).")
EARLIER = ("Earlier rounds ran with both OpenSearch index caches on (the engine defaults) and with ClickHouse's query "
           "condition cache on (its default); a number of this run compared with an earlier round compares runs with "
           "different cache settings.")
STATS_NOTE = ("Cache counters summed over the nodes, read right before and right after each TC-SER-01 unit's scored "
              "pass (OpenSearch: _nodes/stats/indices/query_cache,request_cache; ClickHouse: system.events on every "
              "node). A delta is what that unit's queries did to the cache.")
CH_FS = ("enable_filesystem_cache = 0 is set for parity with the OpenSearch caches-off policy. The setting does not "
         "turn a disk's cache on or off (that is disk configuration); it only lets a query bypass a filesystem cache "
         "(the setting's own description: \"Use cache for remote filesystem. This setting does not turn on/off cache "
         "for disks (must be done via disk config), but allows to bypass cache for some queries if intended\").")
CH_FS_NONE = ("It has no effect on these nodes: no disk has a filesystem cache (system.disks: no cache_path) and "
              "system.filesystem_cache holds no entry; the TC-SER-01 counters CachedReadBufferReadFromCacheBytes and "
              "CachedReadBufferReadFromSourceBytes below show what the queries read through such a cache.")
CH_KEPT = ("ClickHouse's data and index block caches (mark cache, uncompressed cache, primary index cache, text index "
           "caches, the OS page cache) stay as they are, as OpenSearch keeps its own page and Lucene caches: they hold "
           "the stored data, not query results or filter results.")
CH_EVENTS = ("CachedReadBufferReadFromCacheBytes", "CachedReadBufferReadFromSourceBytes",
             "QueryConditionCacheHits", "QueryConditionCacheMisses", "QueryCacheHits", "QueryCacheMisses",
             "MarkCacheHits", "MarkCacheMisses", "PrimaryIndexCacheHits", "PrimaryIndexCacheMisses",
             "UncompressedCacheHits", "UncompressedCacheMisses")


def _rj(p, default=None):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def run_record(run_path: str) -> dict | None:
    rec = _rj(os.path.join(run_path, "caches.json"))
    conv = _rj(os.path.join(run_path, "caches-convert.json"))
    stats = {}
    for d in sorted(glob.glob(os.path.join(run_path, "r*-TC-SER-01-*"))):
        atts = sorted(glob.glob(os.path.join(d, "a*")), key=lambda x: int(os.path.basename(x)[1:] or 0)
                      if os.path.basename(x)[1:].isdigit() else 0)
        res = _rj(os.path.join(atts[-1], "result.json"), {}) if atts else {}
        cs = (res or {}).get("cache_stats")
        if cs:
            stats[os.path.basename(d)] = cs
    if rec is None and not conv and not stats:
        return None
    rec = dict(rec or {})
    if conv:
        rec["convert"] = conv
    if stats:
        rec["stats"] = stats
    return rec


def _pq(d) -> str:
    """The Parquet compression of one index (D-319), as read live with its source."""
    p = (d or {}).get("parquet") or {}
    if not p:
        return "not read"
    t, lv = p.get("index.parquet.compression_type") or {}, p.get("index.parquet.compression_level") or {}
    f = (p.get("index.parquet.compression.field") or {}).get("value")
    n = len(f) if isinstance(f, list) else 0
    return "%s level %s (%s)%s" % (escape(str(t.get("value"))), escape(str(lv.get("value"))),
                                   escape(str(t.get("source"))), "; %d per-field entries" % n if n else "")


def stats_rows(stats: dict) -> list:
    rows = []
    for unit, cs in sorted((stats or {}).items()):
        d = cs.get("delta") or {}
        if "query_cache" in d or "request_cache" in d:
            q, r = d.get("query_cache") or {}, d.get("request_cache") or {}
            after = cs.get("after") or {}
            rows.append([escape(unit), "query cache: hits %s, misses %s, memory %s B (now %s B); request cache: hits %s, "
                         "misses %s, memory %s B" % (q.get("hit_count"), q.get("miss_count"),
                                                     q.get("memory_size_in_bytes"),
                                                     (after.get("query_cache") or {}).get("memory_size_in_bytes"),
                                                     r.get("hit_count"), r.get("miss_count"),
                                                     r.get("memory_size_in_bytes"))])
        elif d:
            # the two CachedReadBuffer events have no row in system.events until a read goes through a filesystem
            # cache: an absent event is 0
            rows.append([escape(unit), ", ".join("%s %s" % (k, d.get(k, 0)) for k in CH_EVENTS
                                                 if k in d or k.startswith("CachedReadBuffer"))])
        else:
            rows.append([escape(unit), "not read: %s" % escape(json.dumps(cs.get("before") or cs.get("after"))[:200])])
    return rows


def _cell(r):
    if not r or r.get("value") is None:
        return "not read"
    return "<b>%s</b> (%s)" % (escape(str(r["value"])), escape(str(r.get("source"))))


def html(recs: dict, concise: bool = False) -> str:
    """The block for {run id: caches.json record}; "" when no run has one."""
    recs = {k: v for k, v in (recs or {}).items() if v}
    if not recs:
        return ""
    off = any((r or {}).get("os_policy") == "off" for r in recs.values())
    on = any((r or {}).get("os_policy", "default") == "default" and r.get("os") for r in recs.values())
    out = ['<p class="note"><b>Caches.</b> %s</p>' % escape(POLICY_OFF if off and not on else POLICY if not off else
                                                          POLICY_OFF + " Runs without the policy: " + POLICY)]
    if off:
        out.append('<p class="note"><b>Comparability.</b> %s</p>' % escape(EARLIER))
    from ..systems import is_general
    pq = not is_general()          # D-417: a general-engine index has no Parquet data: no Parquet column
    for rid, r in sorted(recs.items()):
        head = "<h4>%s</h4>" % escape(rid) if len(recs) > 1 else ""
        rows = []
        for ix, d in sorted((r.get("os") or {}).items(), key=lambda x: (x[1].get("kind", ""), x[0])):
            if d.get("readable") is False:
                rows.append(["<code>%s</code>" % escape(ix), escape(d.get("kind", "")), "not readable (HTTP %s)" %
                             escape(str(d.get("http"))), ""] + ([""] if pq else []))
                continue
            rows.append(["<code>%s</code>" % escape(ix), escape(d.get("kind", "")),
                         _cell(d.get("index.queries.cache.enabled")), _cell(d.get("index.requests.cache.enable"))]
                        + ([_pq(d)] if pq else []))
        out.append(head + ("<p class=\"note\">OpenSearch, read live at %s (before %s).</p>" % (
            escape(str(r.get("at"))), escape(str(r.get("before_step")))) if not concise else ""))
        if rows:
            out.append('<div style="overflow-x:auto">%s</div>' % table(
                ["index", "layout / kind", "index.queries.cache.enabled", "index.requests.cache.enable"]
                + (["Parquet compression"] if pq else []), rows))
        if r.get("os_error"):
            out.append('<p class="note bad">OpenSearch caches not read: %s</p>' % escape(r["os_error"]))
        ch = r.get("ch") or {}
        crow = []
        for key, label in (("settings", "system.settings"), ("server_settings", "system.server_settings")):
            for n, v in sorted((ch.get(key) or {}).items()):
                crow.append([escape(label), "<code>%s</code>" % escape(n), escape(str(v.get("value"))),
                             "changed" if v.get("changed") else "default"])
        if crow:
            out.append('<div style="overflow-x:auto">%s</div>' % table(
                ["ClickHouse table", "setting", "value", "changed from the default"], crow))
        if r.get("ch_error"):
            out.append('<p class="note bad">ClickHouse caches not read: %s</p>' % escape(r["ch_error"]))
        if "ch_query_settings" in r:              # D-323: the settings the run sent with every ClickHouse query
            q = r.get("ch_query_settings") or {}
            out.append('<p class="note">ClickHouse query settings of this run, sent with every query of its timed '
                       'units: %s.</p>' % (escape(", ".join("%s = %s" % kv for kv in sorted(q.items())))
                                           if q else "none (every setting at the value read above)"))
            if str(q.get("enable_filesystem_cache")) == "0":
                none = "disks" in ch and not any(d[3] for d in ch.get("disks") or [] if len(d) > 3) and \
                    not ch.get("filesystem_cache_entries")
                out.append('<p class="note">%s</p>' % escape(CH_FS + (" " + CH_FS_NONE if none else "")))
            if q:
                out.append('<p class="note">%s</p>' % escape(CH_KEPT))
        if "disks" in ch:
            drows = [[escape(str(x)) for x in d] for d in ch.get("disks") or []]
            out.append('<p class="note">ClickHouse disks (system.disks, read live); entries in system.filesystem_cache: '
                       '%s.</p><div style="overflow-x:auto">%s</div>' % (
                           escape(str(ch.get("filesystem_cache_entries"))),
                           table(["disk", "type", "path", "cache_path"], drows)))
        conv = (r.get("convert") or {}).get("conversions") or []
        if conv:                                  # D-322
            crows = [["<code>%s</code>" % escape(str(c.get("index"))), escape(str(c.get("status"))),
                      escape("%s s" % c.get("total_s") if c.get("total_s") is not None else ""),
                      escape(str(c.get("reason") or "; ".join("%s HTTP %s %.1f s" % (x["step"], x["http"], x["s"])
                                                              for x in c.get("steps") or [])))] for c in conv]
            out.append('<p class="note">Cache conversion of the reused indices without a reload (D-322): close, set '
                       'both caches, open, then docs, store, segments, sort, settings and mapping compared.</p>'
                       '<div style="overflow-x:auto">%s</div>' % table(["index", "status", "time", "steps"], crows))
        st = stats_rows(r.get("stats") or {})
        if st:
            out.append('<p class="note">%s</p><div style="overflow-x:auto">%s</div>' % (
                escape(STATS_NOTE), table(["unit", "cache counters, change during the unit"], st)))
    return "".join(out)
