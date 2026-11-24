# SPDX-License-Identifier: Apache-2.0
"""Connection identity of the load's failed requests, and the nodes' HTTP connection counts around a load stop
(D-279), for the reports.

The OS-OPT loader's request records (bulks-*.jsonl) carry `peer`, `lport`, `conn_reused`, `conn_requests` and
`conn_age_s` (obench.backends.conninfo). From them:

- `cell(row)`: the full report's text for one request (it may name the endpoint address, as the full report names
  instance ids);
- `spread(failed, every)` and `spread_text(...)`: how the failed requests spread over the endpoint addresses and over
  new and reused connections, as counts only (no address), for the concise report and the unit line;
- `http_around(ad, t)`: per data node of the 1-second `_nodes/stats` poll (telemetry/os_nodes_stats.parquet),
  `http.current_open` at the last poll before `t` and the change of `http.total_opened` from 5 s before to 5 s after
  (HTTP_NOTE: a managed domain answers that section empty).

Records written before D-279 carry none of the fields: every value is then "not recorded", and nothing else changes.
"""
from __future__ import annotations

import os

from .backends.conninfo import FIELDS

WINDOW_S = 5.0
NOT_RECORDED = "not recorded"
# Amazon OpenSearch Service answered `_nodes/stats/http` with an empty `http` object for every node (OpenSearch 3.9,
# 2026-11-24), so on a managed domain the counts stay unrecorded; a self-managed node reports them.
HTTP_NOTE = (": the poll holds no http.current_open (a run before D-279, or a domain whose _nodes/stats answers the "
             "http section empty, as Amazon OpenSearch Service does)")


def fields(r: dict) -> dict:
    """The D-279 fields a request record carries (none for an older record)."""
    return {k: r[k] for k in FIELDS if k in r}


def recorded(r: dict) -> bool:
    return any(k in r for k in FIELDS)


def cell(r: dict) -> str:
    """'192.0.2.10:443, local port 50432, reused: 12 requests before, 3.2 s old' / '..., new connection'."""
    if not recorded(r):
        return NOT_RECORDED
    p = [str(r["peer"]) if r.get("peer") else "address not read",
         "local port %s" % r["lport"] if r.get("lport") is not None else "local port not read"]
    if r.get("conn_reused"):
        p.append("reused: %s request%s before, %s s old" % (
            r.get("conn_requests"), "" if r.get("conn_requests") == 1 else "s",
            "%.1f" % r["conn_age_s"] if isinstance(r.get("conn_age_s"), (int, float)) else "?"))
    elif r.get("conn_reused") is False:
        p.append("new connection")
    return ", ".join(p)


def spread(failed: list, every: list) -> dict | None:
    """Counts of the failed requests' connections: {failed, recorded, peers: {address: n}, endpoints (addresses
    the target's requests used in all), reused, new, before_min, before_max}; None when no request failed."""
    if not failed:
        return None
    rec = [r for r in failed if recorded(r)]
    peers = {}
    for r in rec:
        if r.get("peer"):
            peers[r["peer"]] = peers.get(r["peer"], 0) + 1
    reused = [r for r in rec if r.get("conn_reused")]
    before = [int(r["conn_requests"]) for r in reused if isinstance(r.get("conn_requests"), int)]
    return {"failed": len(failed), "recorded": len(rec), "peers": dict(sorted(peers.items())),
            "endpoints": len({r["peer"] for r in every if r.get("peer")}),
            "reused": len(reused), "new": sum(1 for r in rec if r.get("conn_reused") is False),
            "before_min": min(before) if before else None, "before_max": max(before) if before else None}


def spread_text(sp: dict | None) -> str:
    """'connections of the 18 failed requests: all on 1 of 3 endpoint addresses, all on reused connections (3 to 41
    requests before each)'. Counts only, never an address."""
    if not sp:
        return ""
    n, k = sp["failed"], sp["recorded"]
    head = "connection%s of the %s failed request%s" % ("" if n == 1 else "s", "{:,}".format(n), "" if n == 1 else "s")
    if not k:
        return head + ": " + NOT_RECORDED
    parts = []
    pk = sorted(sp["peers"].values(), reverse=True)
    if pk:
        on = "all" if sum(pk) == n else "{:,}".format(sum(pk))
        parts.append("%s on %d of %d endpoint address%s%s" % (
            on, len(pk), sp["endpoints"], "" if sp["endpoints"] == 1 else "es",
            "" if len(pk) == 1 else " (%s)" % ", ".join("{:,}".format(x) for x in pk)))
    else:
        parts.append("endpoint address not read")
    rng = ""
    if sp["reused"] and sp["before_min"] is not None:
        rng = " (%d request%s before)" % (sp["before_min"], "" if sp["before_min"] == 1 else "s") \
            if sp["before_min"] == sp["before_max"] else " (%d to %d requests before each)" % (
                sp["before_min"], sp["before_max"])
    if sp["reused"] == n:
        parts.append("all on reused connections" + rng)
    elif sp["new"] == n:
        parts.append("all on new connections")
    else:
        parts.append("%s on reused connections%s, %s on new ones" % (
            "{:,}".format(sp["reused"]), rng, "{:,}".format(sp["new"])))
    if k < n:
        parts.append("%s %s" % ("{:,}".format(n - k), NOT_RECORDED))
    return head + ": " + ", ".join(parts)


def http_around(ad: str, t, window: float = WINDOW_S) -> dict | None:
    """Per data node (a node whose indices.docs.count is above 0 in the poll), `http.current_open` at the last poll
    at or before `t` and the change of `http.total_opened` from the last poll at or before t - window to the first
    at or after t + window. -> {at_t, window_s, nodes: [{node, current_open, opened, from, to}]} or {note} when the
    poll did not record the metrics; None without a poll file or a time."""
    p = os.path.join(ad, "telemetry", "os_nodes_stats.parquet")
    if t is None or not os.path.isfile(p):
        return None
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq
    try:
        tb = pq.read_table(p, columns=["t", "node_id", "node", "metric", "value"])
    except Exception:       # noqa: BLE001  a damaged poll file: nothing to show
        return None
    want = ("http.current_open", "http.total_opened", "indices.docs.count")
    tb = tb.filter(pc.is_in(tb["metric"], value_set=pa.array(want)))
    by = {}
    for r in tb.to_pylist():
        by.setdefault((r["node_id"], r["node"] or r["node_id"]), {}).setdefault(r["metric"], []).append(
            (r["t"], r["value"]))
    t = float(t)
    if not any("http.current_open" in m for m in by.values()):
        return {"at_t": t, "window_s": window, "note": NOT_RECORDED + HTTP_NOTE}
    nodes = []
    for (_nid, name), m in sorted(by.items(), key=lambda kv: kv[0][1]):
        if not any(v > 0 for _, v in m.get("indices.docs.count", [])):
            continue
        cur = [v for x, v in sorted(m.get("http.current_open", [])) if x <= t]
        tot = sorted(m.get("http.total_opened", []))
        a = [(x, v) for x, v in tot if x <= t - window]
        b = [(x, v) for x, v in tot if x >= t + window]
        nodes.append({"node": name, "current_open": int(cur[-1]) if cur else None,
                      "opened": int(b[0][1] - a[-1][1]) if a and b else None,
                      "from": a[-1][0] if a else None, "to": b[0][0] if b else None})
    return {"at_t": t, "window_s": window, "nodes": nodes}
