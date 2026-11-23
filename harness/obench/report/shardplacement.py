# SPDX-License-Identifier: Apache-2.0
"""D-274: the shard placement of a round's OS-OPT indexes, for the reports.

`run_record(run_path)` reads the round's records: `shard-placement.json` of its OS-OPT TC-ING-01 unit (the shards per
data node when the index was created, the setting if it was applied, the placement after it), `shard-samples.jsonl`
of that unit (the fewest and most shards and documents a data node held during the load) and the `placement` of
`setup-capture-start.json` / `setup-capture-end.json` (the start and end of the timed pass). A run before D-274 has
none of them: its record is None and the reports say "not recorded" (the setup appendix adds the primaries per data
node the run's own records give, D-269's capture or the derived count).

`line(rec)` is the one-line form the concise view and the comparison show: "logs 2/2/2, spans 2/2/2, balanced;
total_shards_per_node not set". Data nodes are numbered; no node name or address is kept.
"""
from __future__ import annotations

import glob
import json
import os
import re
from html import escape

from .. import shardplace
from .html import table

NR = "not recorded"
SHORT = "total_shards_per_node"


def _rj(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _latest(run_path, pattern):
    """The newest attempt folder of the unit directories matching `pattern` (r*-TC-ING-01-os ...)."""
    for d in sorted(glob.glob(os.path.join(run_path, pattern)), reverse=True):
        a = sorted(glob.glob(os.path.join(d, "a*")), key=lambda p: int(re.sub(r"\D", "", os.path.basename(p)) or 0))
        if a:
            return a[-1]
    return None


def target_of(index: str) -> str:
    return "logs" if "-logs" in str(index) else "spans" if "-spans" in str(index) else str(index)


def run_record(run_path) -> dict | None:
    ing = _latest(run_path, "r*-TC-ING-01-os")
    pl = _rj(os.path.join(ing, shardplace.FILE)) if ing else None
    if not isinstance(pl, dict):
        return None
    load = shardplace.load_summary(os.path.join(ing, shardplace.SAMPLES))
    caps = {}
    for point, test in (("start", "TC-SER-02"), ("end", "TC-SER-01")):
        ad = _latest(run_path, "r*-%s-os" % test)
        r = _rj(os.path.join(ad, "setup-capture-%s.json" % point)) if ad else None
        caps[point] = (((r or {}).get("os") or {}).get("placement") or {}).get("indices") if r else None
    out = {"data_nodes": pl.get("data_nodes"), "status": pl.get("status"), "indices": {}}
    for ix, v in sorted((pl.get("indices") or {}).items()):
        b, a = v.get("before") or {}, v.get("after") or None
        ld = ((load or {}).get("indices") or {}).get(ix)
        out["indices"][ix] = {
            "target": target_of(ix), "creation": b.get("text"), "creation_balanced": b.get("balanced"),
            "setting": (v.get("applied") or {}).get("value"), "after": (a or {}).get("text"),
            "balanced": v.get("balanced"),
            "load": dict(ld, samples=load["samples"]) if ld else None,
            **{p: ((caps[p] or {}).get(ix) or {}).get("text") if caps[p] is not None else None for p in caps},
            **{p + "_balanced": ((caps[p] or {}).get(ix) or {}).get("balanced") if caps[p] is not None else None
               for p in caps}}
    out["line"] = line(out)
    return out


def _now(v: dict) -> tuple:
    """The latest reading of one index: (text, balanced), the timed pass's start first, then after the setting, then
    at creation."""
    for t, b in (("start", "start_balanced"), ("after", "balanced"), ("creation", "creation_balanced")):
        if v.get(t):
            return v[t], v.get(b)
    return None, None


def line(rec) -> str:
    """"logs 2/2/2, spans 2/2/2, balanced; total_shards_per_node not set" (shards per data node at the start of the
    timed pass, else after the load's check)."""
    if not rec or not rec.get("indices"):
        return NR
    ixs = sorted(rec["indices"].values(), key=lambda v: v["target"])
    parts = ["%s %s" % (v["target"], _now(v)[0] or "n/a") for v in ixs]
    bal = all(_now(v)[1] for v in ixs)
    sets = ["%s on %s" % (v["setting"], v["target"]) for v in ixs if v.get("setting")]
    return "%s, %s; %s %s" % (", ".join(parts), "balanced" if bal else "NOT balanced", SHORT,
                              ("set to " + ", ".join(sets)) if sets else "not set")


def _load_text(ld) -> str:
    if not ld:
        return NR
    n = ld.get("samples") or 0
    return "%s to %s shards and %s to %s documents per data node over %d sample%s%s" % (
        ld.get("shards_min"), ld.get("shards_max"), "{:,}".format(ld["docs_min"]) if ld.get("docs_min") is not None
        else "n/a", "{:,}".format(ld["docs_max"]) if ld.get("docs_max") is not None else "n/a", n,
        "" if n == 1 else "s", (", %d uneven" % ld["uneven_samples"]) if ld.get("uneven_samples") else "")


def rows(rec, derived: str | None = None) -> list:
    """[[index, reading, value]] of one round: per index its placement at creation, the setting, during the load and
    at the start and end of the timed pass (three columns, so the table fits a phone as the other setup tables do)."""
    if not rec or not rec.get("indices"):
        return [["(every index)", "every reading", NR + (("; " + derived) if derived else "")]]
    out = []
    for ix, v in sorted(rec["indices"].items(), key=lambda kv: kv[1]["target"]):
        out += [[v["target"], "shards per data node at creation", "%s%s" % (
                    v.get("creation") or "n/a", "" if v.get("creation_balanced") else " (uneven)")],
                [v["target"], SHORT, ("set to %s; after it %s" % (v["setting"], v.get("after") or "n/a"))
                 if v.get("setting") else "not set (balanced at creation)"],
                [v["target"], "during the load", _load_text(v.get("load"))],
                [v["target"], "start of the timed pass", v.get("start") or NR],
                [v["target"], "end of the timed pass", v.get("end") or NR]]
    return out


HEAD = ["index", "reading", "shards per data node"]
NOTE = ('<p class="note">Shards of each OS-OPT index per data node (data node 1, 2, 3 ...; numbered, no node names), '
        'checked when TC-ING-01 created the index and before its first bulk: a data node may hold at most ceil(shards '
        '/ data nodes); when one held more, <code>index.routing.allocation.total_shards_per_node</code> was set to that '
        'ceiling on the index and the placement read again, and an index still uneven failed the load (D-274). During '
        'the load <code>_cat/shards</code> and <code>_cat/allocation</code> were read every 60 s; at the start and end '
        'of the timed pass the setup readings give the placement again (an uneven placement at the start fails G-23). '
        'Records: <code>shard-placement.json</code> and <code>shard-samples.jsonl</code> of the load unit, '
        '<code>setup-capture-start.json</code> and <code>setup-capture-end.json</code>. ClickHouse: 3 shards x 1 '
        'replica on 3 nodes by its DDL.</p>')


def html(recs: dict, title: str = '<h3 id="setup-shard-placement">Shard placement</h3>',
         derived: dict | None = None) -> str:
    """The block of the setup appendix: one table per round run (`recs`: {run: run_record or None}); `derived`
    ({run: text}) is what a run before D-274 recorded instead."""
    out = [title, NOTE]
    for rid, rec in recs.items():
        out.append("<h4>%s</h4>" % escape(str(rid)) + table(HEAD, [[escape(str(c)) for c in r] for r in rows(
            rec, (derived or {}).get(rid))]))
    return "".join(out)


def concise_html(recs: dict) -> str:
    """The concise view's lines: one per round run."""
    if not recs:
        return ""
    items = "".join("<tr><th>%s</th><td>%s</td></tr>" % (escape(str(rid)), escape(line(rec)))
                    for rid, rec in recs.items())
    return ('<h3>Shard placement (OS-OPT)</h3><table class="kv">%s</table><p class="mut sm">Shards per data node at '
            'the start of the timed pass (D-274); the setup appendix of the full report has every reading.</p>' % items)
