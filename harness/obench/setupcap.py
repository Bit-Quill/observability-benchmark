# SPDX-License-Identifier: Apache-2.0
"""Setup readings at the edges of the timed pass (D-269): read-only, recorded in the unit's attempt folder as
`setup-capture-<point>.json`, never raised and never inside a timed execution.

Two points: `start`, just before the first timed unit (TC-SER-02, before its first execution) and `end`, right after
TC-SER-01 (after its last execution). On OS-OPT:

- `/<index>/_settings?include_defaults=true&flat_settings=true` of the round's logs and spans indexes, and
  `/_cluster/settings?include_defaults=true&flat_settings=true`, each kept only for the keys naming `auto_force_merge`
  or `merge` (the effective auto force merge and merge policy settings); of the cluster's answer also, D-271, the
  effective value and source of every key of obench.qualify.hooks.G14_TRACKED (`tracked`) and the entries it lacks
  (`absent`), as G-14 records them before every unit;
- `/_cat/shards/<indexes>?format=json&h=index,shard,prirep,state,docs,node,segments.count` (shard placement);
- `/_nodes/stats/thread_pool` cut to each node's force_merge pool counters;
- D-274: the data nodes (`/_cat/nodes`, names only to number them) and from the shard rows the shards each data node
  holds per index (`placement`, obench.shardplace.placement). At the start of the timed pass the reading also writes
  `timed-placement-start.json` (G-23): an index whose placement is uneven fails the gate.

On ClickHouse (ch, cs): the active parts per table and partition of the round's database on every node (node 1, 2, 3
in the environment's host order; host names are not recorded). A refused or failed request is recorded with its status
or error and the next one is still made.
"""
from __future__ import annotations

import json
import os
import time

from .systems import is_ch

FILE = "setup-capture-%s.json"
START_TEST, END_TEST = "TC-SER-02", "TC-SER-01"
SHARD_COLS = "index,shard,prirep,state,docs,node,segments.count"


def _keep(flat: dict) -> dict:
    return {k: v for k, v in sorted((flat or {}).items()) if "auto_force_merge" in k or "merge" in k}


def _flat_groups(body) -> dict:
    """{"settings": {...}, "defaults": {...}} of a flat_settings response (an index's, or the cluster's)."""
    out = {}
    for grp in ("persistent", "transient", "settings", "defaults"):
        if isinstance((body or {}).get(grp), dict):
            out[grp] = _keep(body[grp])
    return out


def capture_os(http, indexes: list) -> dict:
    """The OS-OPT readings through `http` (backends.ppl.OsHttp or a fake with .json(method, path, timeout_s=))."""
    out = {"indices": {}, "cluster": None, "shards": None, "force_merge": None}

    def get(path):
        try:
            st, body = http.json("GET", path, timeout_s=30)
        except Exception as e:  # noqa: BLE001  recorded, never raised
            return {"path": path, "status": None, "error": "%s: %s" % (type(e).__name__, str(e)[:300])}, None
        rec = {"path": path, "status": st}
        if st != 200:
            rec["error"] = json.dumps(body, default=str)[:500]
            return rec, None
        return rec, body
    for ix in indexes:
        rec, body = get("/%s/_settings?include_defaults=true&flat_settings=true" % ix)
        if body is not None:
            rec.update(_flat_groups((body or {}).get(ix) or next(iter((body or {}).values()), {})))
        out["indices"][ix] = rec
    rec, body = get("/_cluster/settings?include_defaults=true&flat_settings=true")
    if body is not None:
        rec.update(_flat_groups(body))
        from .qualify.hooks import tracked_settings
        rec.update(tracked_settings(body))           # D-271: the tracked settings, value and source
    out["cluster"] = rec
    rec, body = get("/_cat/shards/%s?format=json&h=%s" % (",".join(indexes), SHARD_COLS))
    if body is not None:
        rec["rows"] = [{k: r.get(k) for k in SHARD_COLS.split(",")} for r in body if isinstance(r, dict)] \
            if isinstance(body, list) else []
    out["shards"] = rec
    rec, body = get("/_cat/nodes?format=json&h=name,node.role")
    if body is not None and isinstance(body, list) and out["shards"].get("rows") is not None:
        from .shardplace import placement
        names = sorted(str(n.get("name")) for n in body if isinstance(n, dict) and "d" in str(n.get("node.role") or ""))
        rec = {"path": rec["path"], "status": rec["status"], "data_nodes": len(names),
               "indices": placement(out["shards"]["rows"], names)}            # D-274: no node name kept here
    out["placement"] = rec
    rec, body = get("/_nodes/stats/thread_pool")
    if body is not None:
        rec["nodes"] = {nid: {"name": n.get("name"),
                              "force_merge": ((n.get("thread_pool") or {}).get("force_merge") or {})}
                        for nid, n in sorted(((body or {}).get("nodes") or {}).items())}
    out["force_merge"] = rec
    return out


PARTS_SQL = ("SELECT table, partition, count() AS active_parts, sum(rows) AS rows FROM system.parts WHERE active AND "
             "database = '%s' GROUP BY table, partition ORDER BY table, partition")


def capture_ch(ch, hosts: list, database: str) -> dict:
    """Active parts per table and partition on every node, through `ch` (backends.chhttp.ChHttp or a fake .query)."""
    nodes = []
    for i, h in enumerate(hosts, 1):
        try:
            r = ch.query(PARTS_SQL % database.replace("'", ""), host=h, timeout_s=60)
            nodes.append({"node": i, "rows": [dict(zip(r["columns"], x)) for x in r["rows"]]})
        except Exception as e:  # noqa: BLE001  recorded, never raised
            nodes.append({"node": i, "error": "%s: %s" % (type(e).__name__, str(e).replace(h, "node %d" % i)[:300])})
    return {"database": database, "nodes": nodes}


def point_of(test_id: str, phase: str) -> str | None:
    """`start` before a TC-SER-02 unit, `end` after a TC-SER-01 unit; None otherwise."""
    if test_id == START_TEST and phase == "before":
        return "start"
    if test_id == END_TEST and phase == "after":
        return "end"
    return None


def take(env: dict, system: str, ad: str, point: str, os_client=None, ch_client=None) -> str | None:
    """Write <ad>/setup-capture-<point>.json for `system` (os, ch or cs); -> its path, or None when nothing applies.
    Never raises: an error is written into the record."""
    if env.get("kind") == "fake" and os_client is None and ch_client is None:
        return None                       # the in-process fake backend has no engine to read
    t = env.get("targets") or {}
    rec = {"point": point, "system": system, "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    try:
        if system == "os":
            if os_client is None:
                from .backends.ppl import os_http
                os_client = os_http(env)
            from . import oslayout
            ixs = [x for x in (t.get("os_logs"), t.get("os_spans")) if x]
            try:
                ixs = oslayout.expand(env, ixs, os_client)      # D-299: each index behind the daily logs alias
            except Exception as e:  # noqa: BLE001  recorded, never raised
                rec["expand_error"] = "%s: %s" % (type(e).__name__, str(e)[:300])
            rec["os"] = capture_os(os_client, ixs)
        elif is_ch(system):
            if ch_client is None:
                from .backends.chhttp import ChHttp
                ch_client = ChHttp(env)
            db = t.get("clickstack_database" if system == "cs" else "clickhouse_database")
            hosts = [h["private_dns"] for h in (env.get("ch") or {}).get("hosts") or []]
            rec["ch"] = capture_ch(ch_client, hosts, db or "")
        else:
            return None
    except Exception as e:  # noqa: BLE001  the unit never fails on this record
        rec["error"] = "%s: %s" % (type(e).__name__, str(e)[:300])
    p = os.path.join(ad, FILE % point)
    try:
        with open(p, "w") as f:
            json.dump(rec, f, indent=1, default=str)
        if system == "os" and point == "start":
            with open(os.path.join(ad, "timed-placement-start.json"), "w") as f:
                json.dump(start_gate(rec), f, indent=1)
    except OSError:
        return None
    return p


def start_gate(rec: dict) -> dict:
    """D-274, G-23's record at the start of the timed pass: fail when an index's shards are not balanced over the data
    nodes (a node holds more than ceil(shards / data nodes)), warn when the placement could not be read."""
    pl = (rec.get("os") or {}).get("placement") or {}
    ixs = pl.get("indices")
    if not isinstance(ixs, dict) or not ixs:
        return {"status": "warn", "detail": "shard placement not readable at the start of the timed pass (%s)" % (
            pl.get("error") or "HTTP %s" % pl.get("status") if pl else rec.get("error") or "no reading"),
                "indices": {}}
    bad = ["%s %s shards per data node (at most %d each)" % (ix, v["text"], v["ceiling"]) for ix, v in ixs.items()
           if not v.get("balanced")]
    return {"status": "fail" if bad else "pass",
            "detail": ("uneven shard placement at the start of the timed pass: " + "; ".join(bad)) if bad else
            "balanced at the start of the timed pass: " + ", ".join("%s %s" % (ix, v["text"]) for ix, v in ixs.items()),
            "indices": ixs, "captured_at": rec.get("captured_at")}
