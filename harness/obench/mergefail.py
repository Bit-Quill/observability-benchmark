# SPDX-License-Identifier: Apache-2.0
"""D-179: failed OS-OPT segment merges, reported and never blocking.

G-21 reads the primaries' merge and segment stats of every loaded index, and the segment count of each primary shard,
right after an OS-OPT load (loaders.os_bulk.merge_check -> merge-check.json). The conductor's settle watch reads them
again when no merge runs any more or its limit passed (merge-final.json); that later reading is the final one when it
exists. A failed merge keeps the segments it was merging: no document is lost (G-03 checks the stored rows exactly)
and query answers do not change. The index can keep more segments than a fully merged one, which can make OpenSearch
query timings and storage slightly higher; that effect is reported here, not measured.

Every helper returns nothing (None, "" or an empty list) when no index had a failed merge, so a round without one
renders exactly as before.
"""
from __future__ import annotations

import os
import re


def read_json(path: str, default=None):
    """obench.rundir.read_json, imported where a run folder is read: rundir loads pyarrow, which the Mission Control
    publisher (it formats mc_line only, under a memory cap) does not need (D-192)."""
    from .rundir import read_json as rj
    return rj(path, default)


FINAL = "merge-final.json"
CHECK = "merge-check.json"
ANCHOR = "merge-failures"
TITLE = "Failed segment merges (OS-OPT)"
HEAD = ["round", "index", "failed merges", "merges", "share failed", "segments", "segments per primary shard",
        "merges settled before the first OS-OPT query unit"]
# tests whose OS-OPT figures are query timings, throughput or storage, read from the loaded indexes
NOT_MARKED = ("TC-ING-01", "COMPAT", "TC-CAP-01", "TC-CAL-01")
NOT_MARKED_PREFIX = ("TC-ENV-", "TC-VAL-")


def marks_test(tid: str) -> bool:
    """A test whose OS-OPT latency, throughput or storage figures of a round with failed merges carry the marker."""
    return tid not in NOT_MARKED and not str(tid).startswith(NOT_MARKED_PREFIX)


def _target(index: str) -> str:
    m = re.match(r"^obench-(logs|spans)-", str(index))
    return m.group(1) if m else str(index)


def _n(x) -> str:
    return "{:,}".format(x) if isinstance(x, int) else str(x)


def share(failed, total) -> float | None:
    return round(100.0 * failed / total, 4) if isinstance(failed, int) and isinstance(total, int) and total else None


def share_text(pct) -> str:
    if pct is None:
        return "-"
    return "<0.01%" if 0 < pct < 0.005 else "%.2f%%" % pct


def indices_of(doc) -> dict:
    """{index: record} of the indexes of one merge reading that had at least one failed merge."""
    out = {}
    for idx, v in ((doc or {}).get("indices") or {}).items() if isinstance(doc, dict) else []:
        if not isinstance(v, dict):
            continue
        n = v.get("failed_merge_cleanups")
        if not isinstance(n, int) or n <= 0:
            continue
        per = v.get("segments_per_shard") if isinstance(v.get("segments_per_shard"), list) else None
        out[idx] = {"failed": n, "total": v.get("merges_total"), "share_pct": share(n, v.get("merges_total")),
                    "segments": v.get("segments"),
                    "segments_per_shard": {"min": min(per), "max": max(per), "shards": len(per)} if per else None}
    return out


def wall_start(ad: str):
    """Wall time (s) an attempt started: its manifest's wall_start_ns, else None."""
    m = read_json(os.path.join(ad, "manifest.json"), {}) or {}
    return m["wall_start_ns"] / 1e9 if isinstance(m.get("wall_start_ns"), (int, float)) else None


def first_query_unit(load: dict, units: list) -> dict | None:
    """The first OS-OPT unit of the load unit's round and run whose figures are read from the loaded indexes
    (marks_test), started after the load began: {test, unit, wall_start_s}; None when none ran."""
    run = os.path.dirname(os.path.dirname(load.get("dir") or ""))
    t0 = wall_start(load["dir"]) if load.get("dir") else None
    best = None
    for u in units:
        if (u.get("system") != "os" or u.get("round") != load.get("round") or not u.get("dir")
                or os.path.dirname(os.path.dirname(u["dir"])) != run or not marks_test(u.get("test"))):
            continue
        ws = wall_start(u["dir"])
        if ws is None or (t0 is not None and ws < t0):
            continue
        if best is None or ws < best["wall_start_s"]:
            best = {"test": u.get("test"), "unit": u.get("unit"), "wall_start_s": ws}
    return best


def of_unit(ad: str, first_query: dict | None = None) -> dict | None:
    """The failed merges of an OS-OPT load unit's attempt directory, or None when no index had one:
    {indices: {index: {failed, total, share_pct, segments, segments_per_shard, settled, time_to_settled_s,
    settle_note, settled_before_first_query, first_query_after_s}}, first_query, reading, evidence, row_check}.
    The final reading (merge-final.json) is used when it exists. `first_query` (first_query_unit) is the round's
    first OS-OPT query unit; nothing waits for OS-OPT merges before it (G-04 checks the cluster health only), so
    whether the settle watch saw the merges finish before it started is reported per index."""
    if not ad:
        return None
    name = next((n for n in (FINAL, CHECK) if os.path.isfile(os.path.join(ad, n))), None)
    if not name:
        return None
    ix = indices_of(read_json(os.path.join(ad, name), {}))
    if not ix:
        return None
    st = (read_json(os.path.join(ad, "settle.json"), {}) or {}).get("targets") or {}
    res = read_json(os.path.join(ad, "result.json"), {}) or {}
    idn = res.get("identity") if isinstance(res.get("identity"), dict) else {}
    tg = res.get("targets") if isinstance(res.get("targets"), dict) else {}
    fq = first_query if isinstance(first_query, dict) and first_query.get("wall_start_s") is not None else None
    for idx, v in ix.items():
        s = st.get(_target(idx))
        if isinstance(s, dict):
            v["settled"] = bool(s.get("settled"))
            if s.get("settled") and s.get("time_to_settled_s") is not None:
                v["time_to_settled_s"] = s.get("time_to_settled_s")
            if not s.get("settled"):
                v["settle_note"] = s.get("note") or "not settled"
        ack = (tg.get(_target(idx)) or {}).get("last_ack_wall") if isinstance(tg.get(_target(idx)), dict) else None
        if fq and isinstance(ack, (int, float)):
            v["first_query_after_s"] = round(fq["wall_start_s"] - ack, 3)
            if v.get("time_to_settled_s") is not None:
                v["settled_before_first_query"] = v["time_to_settled_s"] <= v["first_query_after_s"]
            elif v.get("settled") is False:
                lim = re.match(r"^not settled after (\d+) s", str(v.get("settle_note") or ""))
                v["settled_before_first_query"] = False if lim and v["first_query_after_s"] <= int(lim.group(1)) \
                    else None
    rc = [idn.get(_target(i)) for i in ix]
    return {"indices": ix, "evidence": name,
            "first_query": {"test": fq["test"], "unit": fq["unit"]} if fq else None,
            "reading": "after merges stopped" if name == FINAL else "right after the load",
            "row_check": "pass" if rc and all(x is True for x in rc) else ("fail" if any(x is False for x in rc)
                                                                          else "not recorded")}


def _s(t) -> str:
    return "{:,.0f} s".format(t) if isinstance(t, (int, float)) else "? s"


def after_load_text(v: dict, first_query: dict | None = None, ran: bool = True) -> str:
    """Whether the settle watch saw an index's merges finish before the round's first OS-OPT query unit started:
    "yes"/"no"/"not known" with the time to settled (or "not settled after N s") and when that unit started, both
    counted from the index's last acknowledged write. `ran`: the record knows which units ran."""
    if v.get("settled") is True:
        watch = "settled %s after the last write" % _s(v.get("time_to_settled_s"))
    elif v.get("settled") is False:
        note = str(v.get("settle_note") or "not settled")
        watch = note if note.startswith("not measured") else "%s (a merge was still running)" % note
    else:
        return "not recorded"
    if not first_query:
        return "%s; no OS-OPT query unit ran in this round" % watch if ran else watch
    q = "%s started %s after it" % (first_query.get("test"), _s(v.get("first_query_after_s")))
    b = v.get("settled_before_first_query")
    return "%s: %s; %s" % ("yes" if b is True else "no" if b is False else "not known", watch, q)


def shards_text(v: dict) -> str:
    p = v.get("segments_per_shard")
    if not p:
        return "not recorded"
    return "%d-%d (%d shards)" % (p["min"], p["max"], p["shards"]) if p["min"] != p["max"] else "%d (%d shards)" % (
        p["min"], p["shards"])


def rows(rnd, rec: dict) -> list:
    """Table rows (plain text) of one round's failed merges, one per index."""
    return [[str(rnd), idx, _n(v["failed"]), _n(v["total"]), share_text(v.get("share_pct")), _n(v["segments"]),
             shards_text(v), after_load_text(v, rec.get("first_query"))] for idx, v in sorted(rec["indices"].items())]


def _times(n: int) -> str:
    return "once" if n == 1 else "%s times" % _n(n)


def explanation(rnd, rec: dict) -> str:
    """The plain-words explanation of one round's failed merges (plain text)."""
    parts = ["%s out of %s on %s" % (_times(v["failed"]), _n(v["total"]), idx)
             for idx, v in sorted(rec["indices"].items())]
    out = ["OpenSearch's background segment merge failed %s in round %s." % (" and ".join(parts), rnd)]
    if rec.get("row_check") == "pass":
        out.append("No data was lost: stored row counts match the dataset exactly (G-03), and query answers are "
                   "unaffected.")
    elif rec.get("row_check") == "fail":
        out.append("The row check (G-03) of this load did not pass, so the stored rows are not shown to match the "
                   "dataset; a failed merge does not remove documents, and the row check's own result is in the "
                   "gates.")
    else:
        out.append("A failed merge keeps the segments it was merging, so it removes no documents; the row check "
                   "(G-03) of this load is not recorded here.")
    if rec.get("os_query_units") == 0:
        out.append("A failed merge can leave extra segments, which can make OpenSearch query timings and storage "
                   "slightly higher than on a fully merged index; no OS-OPT query or storage unit ran in round %s, so "
                   "no figure of this report was read from these indexes." % rnd)
        return " ".join(out)
    out.append("A failed merge can leave extra segments, so OpenSearch query timings and storage in this round may be "
               "slightly higher than on a fully merged index. The size of that effect has not been measured.")
    return " ".join(out)


def marked_rounds(mf: dict) -> list:
    """The rounds of {round: record} whose OS-OPT figures exist (a query unit ran on OS-OPT in that round): the ones a
    marker beside a report-wide OS-OPT figure names."""
    return [r for r, v in (mf or {}).items() if isinstance(v, dict) and v.get("os_query_units")]


def mark_text(rounds) -> str:
    """The marker beside an OS-OPT figure: "merges failed: OS-OPT round 1" (plain text); "" without rounds."""
    rs = sorted({int(r) for r in rounds or []})
    if not rs:
        return ""
    return "merges failed: OS-OPT round%s %s" % ("s" if len(rs) > 1 else "", ", ".join(str(r) for r in rs))


def mark_html(rounds, href: str = "#" + ANCHOR, short: bool = False, wrap: str = '<span class="warn">%s</span>') -> str:
    """The marker as a link to the explanation; short: "[merges failed]" (a per-round cell)."""
    t = mark_text(rounds)
    if not t:
        return ""
    return ' <a href="%s">%s</a>' % (href, wrap % ("[%s]" % ("merges failed" if short else t)))


def mc_line(indices: dict) -> str:
    """One line for Mission Control: the failed merges per index."""
    if not indices:
        return ""
    return "merges failed (G-21, reported): " + "; ".join(
        "%s %s of %s (%s), %s segments" % (idx, _n(v["failed"]), _n(v["total"]), share_text(v.get("share_pct")),
                                           _n(v["segments"])) for idx, v in sorted(indices.items()))
