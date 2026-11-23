# SPDX-License-Identifier: Apache-2.0
"""D-274: even shard placement of the round's OS-OPT indexes, checked after TC-ING-01 creates them, monitored during
the load and read again at the edges of the timed pass.

- `check` (TC-ING-01, right after the round's indexes are created and before the first bulk): waits until each index
  is green with nothing initializing or relocating, reads `_cat/shards` for it and the data node count
  (`_cat/nodes`). When a data node holds more than ceil(shards / data nodes) of the index's shards, it sets the
  dynamic index setting `index.routing.allocation.total_shards_per_node` to that ceiling, waits again and reads
  `_cat/shards` once more; an index still uneven then fails the unit before anything is loaded, its placement in the
  reason. Balanced at the first reading: nothing is set. The record is `shard-placement.json` of the load unit.
- `Sampler` (the load unit's own process, read-only): every 60 s `_cat/shards` (index, shard, prirep, node, docs,
  store, state) of the round's indexes and `_cat/allocation`, one JSON line each into `shard-samples.jsonl`.
- `placement` (obench.setupcap, at the start and end of the timed pass): the same per-node counts from the shards
  the setup reading takes; an uneven placement at the start is G-23's failure (obench.gates).

Node identities are never recorded: data nodes are numbered in the order of their names (`data node 1` ..), so no
host name or address reaches a record or a report. ClickHouse needs none of this (3 shards x 1 replica on 3 nodes,
fixed by its DDL).
"""
from __future__ import annotations

import json
import os
import threading
import time

SETTING = "index.routing.allocation.total_shards_per_node"
FILE = "shard-placement.json"
SAMPLES = "shard-samples.jsonl"
START_FILE = "timed-placement-start.json"
SAMPLE_S = 60.0
WAIT_S = 900
SHARD_COLS = "index,shard,prirep,state,node"
SAMPLE_COLS = "index,shard,prirep,node,docs,store,state"
ALLOC_KEEP = ("shards", "disk.indices", "disk.used", "disk.avail", "disk.total", "disk.percent")


def ceiling(shards: int, nodes: int) -> int:
    return -(-int(shards) // int(nodes)) if nodes else 0


def _get(http, path, timeout_s=60):
    try:
        return http.json("GET", path, timeout_s=timeout_s)
    except Exception as e:  # noqa: BLE001  an unreadable answer is recorded by the caller
        return 0, {"error": "%s: %s" % (type(e).__name__, str(e)[:300])}


def data_nodes(http) -> list:
    """The names of the domain's data nodes (node.role holds `d`), sorted; [] when unreadable."""
    st, body = _get(http, "/_cat/nodes?format=json&h=name,node.role")
    if st != 200 or not isinstance(body, list):
        return []
    return sorted(str(n.get("name")) for n in body if isinstance(n, dict) and "d" in str(n.get("node.role") or ""))


def labels(names: list) -> dict:
    return {n: "data node %d" % i for i, n in enumerate(sorted(names), 1)}


def _label(lab: dict, node) -> str | None:
    if node in (None, ""):
        return None                                   # an unassigned shard has no node
    return lab.get(node) or "another node"            # a shard on a node that is not a data node of the reading


def rows_of(body, lab: dict, cols: str = SHARD_COLS) -> list:
    keep = cols.split(",")
    out = []
    for r in body if isinstance(body, list) else []:
        if not isinstance(r, dict):
            continue
        x = {k: r.get(k) for k in keep}
        x["node"] = _label(lab, r.get("node"))
        out.append(x)
    return sorted(out, key=lambda x: (str(x.get("index")), int(x.get("shard") or 0), str(x.get("prirep"))))


def per_node(rows: list, lab: dict, index: str | None = None) -> dict:
    """{data node label: shards of `index` (every index when None)}, every data node listed (0 when it holds none);
    `unassigned` and `another node` only when a shard is there."""
    out = {v: 0 for v in sorted(lab.values(), key=lambda s: int(s.rsplit(" ", 1)[1]))}
    for r in rows:
        if index is not None and r.get("index") != index:
            continue
        k = r.get("node") or "unassigned"
        out[k] = out.get(k, 0) + 1
    return out


def assess(counts: dict, nodes: int) -> dict:
    """{shards, ceiling, balanced, text} of one index's per-node counts."""
    n = sum(counts.values())
    c = ceiling(n, nodes)
    on_data = [v for k, v in counts.items() if k.startswith("data node ")]
    bal = bool(nodes) and n > 0 and not any(k in ("unassigned", "another node") for k in counts) and \
        max(on_data or [0]) <= c
    return {"shards": n, "ceiling": c, "balanced": bal, "text": counts_text(counts)}


def counts_text(counts: dict) -> str:
    """"2/2/2" over the data nodes in order, then any unassigned or other-node shards."""
    data = [str(v) for k, v in counts.items() if k.startswith("data node ")]
    extra = ["%d %s" % (v, k) for k, v in counts.items() if not k.startswith("data node ") and v]
    return "/".join(data) + ("".join(", " + e for e in extra) if extra else "")


def reading(http, index: str, lab: dict) -> dict:
    t = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    st, body = _get(http, "/_cat/shards/%s?format=json&h=%s" % (index, SHARD_COLS))
    if st != 200 or not isinstance(body, list):
        return {"read_at": t, "status": st, "error": json.dumps(body, default=str)[:300]}
    rows = rows_of(body, lab)
    counts = per_node(rows, lab, index)
    return {"read_at": t, "status": st, "rows": rows, "per_node": counts, **assess(counts, len(lab))}


def wait_settled(http, index: str, wait_s: float = WAIT_S) -> dict:
    """Green, nothing initializing or relocating (GET _cluster/health/<index> with the wait parameters)."""
    t0 = time.monotonic()
    st, body = _get(http, "/_cluster/health/%s?wait_for_status=green&wait_for_no_relocating_shards=true"
                    "&wait_for_no_initializing_shards=true&timeout=%ds" % (index, int(wait_s)), timeout_s=wait_s + 60)
    b = body if isinstance(body, dict) else {}
    return {"status": st, "health": b.get("status"), "timed_out": b.get("timed_out"),
            "relocating": b.get("relocating_shards"), "initializing": b.get("initializing_shards"),
            "unassigned": b.get("unassigned_shards"), "waited_s": round(time.monotonic() - t0, 1),
            "ok": st == 200 and b.get("status") == "green" and not b.get("timed_out")}


class PlacementError(RuntimeError):
    pass


def check(http, indexes: list, out_dir: str | None = None, wait_s: float = WAIT_S) -> dict:
    """The TC-ING-01 check (see the module text) of `indexes`; writes `shard-placement.json` into `out_dir` and raises
    PlacementError, the placement in the reason, when an index is still uneven or its placement cannot be read."""
    names = data_nodes(http)
    lab = labels(names)
    rec = {"rule": "a data node may hold at most ceil(shards / data nodes) of an index's shards (D-274)",
           "setting": SETTING, "data_nodes": len(names), "indices": {}, "status": "pass"}
    bad = []
    for ix in indexes:
        r = {"wait_before": wait_settled(http, ix, wait_s)}
        r["before"] = reading(http, ix, lab)
        b = r["before"]
        if not names:
            r["reason"] = "the data nodes could not be read (GET _cat/nodes)"
        elif b.get("error") is not None:
            r["reason"] = "_cat/shards unreadable: HTTP %s %s" % (b.get("status"), b.get("error"))
        elif not b["balanced"]:
            c = b["ceiling"]
            st, body = http.json("PUT", "/%s/_settings" % ix, {SETTING: c}, timeout_s=120)
            r["applied"] = {"value": c, "status": st, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                            **({"error": json.dumps(body, default=str)[:300]} if st >= 300 or st == 0 else {})}
            r["wait_after"] = wait_settled(http, ix, wait_s)
            r["after"] = reading(http, ix, lab)
            a = r["after"]
            if st >= 300 or st == 0:
                r["reason"] = "setting %s to %d refused: HTTP %s" % (SETTING, c, st)
            elif a.get("error") is not None or not a.get("balanced"):
                r["reason"] = "still uneven after setting %s to %d: %s shards per data node" % (
                    SETTING, c, a.get("text") or "unreadable")
        r["balanced"] = bool((r.get("after") or r["before"]).get("balanced")) and not r.get("reason")
        if r.get("reason"):
            bad.append("%s: %s (at creation %s)" % (ix, r["reason"], b.get("text") or "unreadable"))
        rec["indices"][ix] = r
    if bad:
        rec["status"] = "fail"
        rec["detail"] = "uneven shard placement, nothing loaded: " + "; ".join(bad)
    else:
        rec["detail"] = "; ".join("%s %s%s" % (ix, (r.get("after") or r["before"])["text"],
                                               ", %s set to %d" % (SETTING, r["applied"]["value"])
                                               if r.get("applied") else "") for ix, r in rec["indices"].items())
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
        with open(os.path.join(out_dir, FILE), "w") as f:
            json.dump(rec, f, indent=1)
    if bad:
        raise PlacementError(rec["detail"][:1500])
    return rec


def placement(shard_rows: list, names: list) -> dict:
    """{index: {per_node, shards, ceiling, balanced, text}} of setup-capture shard rows (node names raw, as
    _cat/shards gives them) over the data nodes `names`."""
    lab = labels(names)
    rows = [dict(r, node=_label(lab, r.get("node"))) for r in shard_rows or []]
    out = {}
    for ix in sorted({r.get("index") for r in rows if r.get("index")}):
        c = per_node(rows, lab, ix)
        out[ix] = {"per_node": c, **assess(c, len(lab))}
    return out


class Sampler:
    """Every `every_s` seconds, `_cat/shards` of `indexes` and `_cat/allocation`, one JSON line per reading into
    `<out_dir>/shard-samples.jsonl`; read-only, in a daemon thread of the load unit's process. Errors are written as
    lines; `stop()` ends it."""

    def __init__(self, http, indexes: list, out_dir: str, every_s: float = SAMPLE_S, clock=time.time):
        self.http, self.indexes, self.every_s, self.clock = http, list(indexes), every_s, clock
        self.path = os.path.join(out_dir, SAMPLES)
        os.makedirs(out_dir, exist_ok=True)
        self._stop = threading.Event()
        self._t = None
        self.lab = labels(data_nodes(http))

    def sample(self) -> dict:
        t = self.clock()
        st, body = _get(self.http, "/_cat/shards/%s?format=json&bytes=b&h=%s" % (",".join(self.indexes), SAMPLE_COLS))
        rec = {"t": round(t, 3), "data_nodes": len(self.lab), "shards_status": st}
        if st == 200 and isinstance(body, list):
            rec["shards"] = rows_of(body, self.lab, SAMPLE_COLS)
        else:
            rec["shards_error"] = json.dumps(body, default=str)[:300]
        st, body = _get(self.http, "/_cat/allocation?format=json&bytes=b")
        rec["allocation_status"] = st
        if st == 200 and isinstance(body, list):
            rec["allocation"] = sorted(({"node": _label(self.lab, a.get("node")) or "unassigned",
                                         **{k: a.get(k) for k in ALLOC_KEEP}} for a in body if isinstance(a, dict)),
                                       key=lambda a: str(a["node"]))
        with open(self.path, "a") as f:
            f.write(json.dumps(rec) + "\n")
        return rec

    def _run(self):
        while not self._stop.is_set():
            try:
                self.sample()
            except Exception as e:  # noqa: BLE001  the sampler never stops the load
                try:
                    with open(self.path, "a") as f:
                        f.write(json.dumps({"t": round(self.clock(), 3), "error": str(e)[:300]}) + "\n")
                except OSError:
                    pass
            self._stop.wait(self.every_s)

    def start(self):
        self._t = threading.Thread(target=self._run, name="shard-sampler", daemon=True)
        self._t.start()
        return self

    def stop(self):
        self._stop.set()
        if self._t:
            self._t.join(timeout=120)
        try:
            self.sample()                         # the placement at the end of the load
        except Exception:  # noqa: BLE001
            pass


def load_summary(path: str) -> dict | None:
    """{samples, first, last, indices: {index: {shards_min, shards_max, docs_min, docs_max}}} of a load unit's
    shard-samples.jsonl: per index, the smallest and largest number of shards and documents a data node held over
    the samples; None without the file."""
    if not os.path.exists(path):
        return None
    out, n, t = {}, 0, []
    with open(path) as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if not r.get("shards"):
                continue
            n += 1
            t.append(r.get("t"))
            per = {}
            for s in r["shards"]:
                k = (s.get("index"), s.get("node") or "unassigned")
                c = per.setdefault(k, [0, 0])
                c[0] += 1
                try:
                    c[1] += int(s.get("docs") or 0)
                except (TypeError, ValueError):
                    pass
            nd = int(r.get("data_nodes") or 0)
            for ix in sorted({k[0] for k in per}):
                for i in range(1, nd + 1):                   # a data node without a shard of the index holds 0
                    per.setdefault((ix, "data node %d" % i), [0, 0])
                v = [c for k, c in per.items() if k[0] == ix and k[1].startswith("data node ")]
                o = out.setdefault(ix, {"shards_min": None, "shards_max": None, "docs_min": None, "docs_max": None,
                                        "uneven_samples": 0})
                sh, dc = [c[0] for c in v], [c[1] for c in v]
                if sh:
                    o["shards_min"] = min(sh) if o["shards_min"] is None else min(o["shards_min"], min(sh))
                    o["shards_max"] = max(sh) if o["shards_max"] is None else max(o["shards_max"], max(sh))
                    o["docs_min"] = min(dc) if o["docs_min"] is None else min(o["docs_min"], min(dc))
                    o["docs_max"] = max(dc) if o["docs_max"] is None else max(o["docs_max"], max(dc))
                    if max(sh) > ceiling(sum(sh), nd or len(sh)) or \
                            any(k[0] == ix and not k[1].startswith("data node ") for k in per):
                        o["uneven_samples"] += 1
    return {"samples": n, "first": min(t) if t else None, "last": max(t) if t else None, "indices": out}
