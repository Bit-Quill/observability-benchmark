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
"""
from __future__ import annotations

import time

FILE = "caches.json"
OS_KEYS = ("index.queries.cache.enabled", "index.requests.cache.enable")
CH_SETTINGS = ("use_query_cache", "enable_reads_from_query_cache", "enable_writes_to_query_cache", "query_cache_ttl",
               "use_query_condition_cache", "use_uncompressed_cache", "use_page_cache_for_local_disks",
               "use_text_index_tokens_cache", "use_text_index_postings_cache", "use_text_index_header_cache")
CH_SERVER = ("mark_cache_size", "index_mark_cache_size", "uncompressed_cache_size", "index_uncompressed_cache_size",
             "primary_index_cache_size", "query_cache.max_size_in_bytes", "query_cache.max_entries",
             "query_condition_cache_size", "page_cache_max_size", "text_index_tokens_cache_size",
             "text_index_postings_cache_size", "text_index_header_cache_size")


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
            out.append((nm["os_logs"], "single logs"))
        out.append((nm["os_spans"], "spans (both layouts)"))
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
    return out


def capture(env_os: dict | None, env_ch: dict | None) -> dict:
    rec = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    for side, fn, e in (("os", os_capture, env_os), ("ch", ch_capture, env_ch)):
        if e is None:
            continue
        try:
            rec[side] = fn(e)
        except Exception as ex:  # noqa: BLE001  recorded; the report says it could not be read
            rec[side + "_error"] = "%s: %s" % (type(ex).__name__, str(ex)[:300])
    return rec


def os_problems(rec: dict) -> list:
    """The indices of a capture with a cache that is not on (D-317)."""
    out = []
    for ix, r in sorted(((rec or {}).get("os") or {}).items()):
        for k in OS_KEYS:
            v = (r.get(k) or {}).get("value")
            if r.get("readable") is False or str(v).lower() != "true":
                out.append("%s %s=%s" % (ix, k, v))
    return out
