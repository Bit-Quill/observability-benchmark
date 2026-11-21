# SPDX-License-Identifier: Apache-2.0
"""TC-CAL-02 query-path floor in the reports (D-181): one table per report, the same in the round report, the merged
report, the concise view's one-line reading and Mission Control's unit line. The test is unscored."""
from __future__ import annotations

import statistics
from html import escape

from .html import fmt, table

KINDS = (("frontend", "1. front-end no-op"), ("engine", "2. query-engine no-op"),
         ("pull_same", "3a. 100 timestamps, one window, the same text"),
         ("pull_unique", "3b. 100 timestamps, a window of its own per execution"))
DIFFS = (("engine_minus_frontend_p50_ms", "2 - 1: entering the query engine"),
         ("pull_unique_minus_engine_p50_ms", "3b - 2: reading 100 rows (windows of their own)"),
         ("pull_same_minus_engine_p50_ms", "3a - 2: reading 100 rows (the same text)"))
NOTE = ('<p class="note">Unscored: never in a geomean, a score or the tie rule. Sequential requests on the kept '
        'connection of the client that drives each system. Kind 1 is the front-end no-op of TC-CAL-01 (OpenSearch '
        '<code>GET /</code>, ClickHouse <code>SELECT 1</code>); kind 2 enters the query engine (OpenSearch '
        '<code>POST /_plugins/_sql</code> with <code>SELECT 1</code>; on ClickHouse it is the same <code>SELECT 1</code>, '
        'since its HTTP interface hands every request to the query engine); kind 3 is query Q0, 100 timestamps of a '
        '10-hour window with no sort, on the round\'s own logs index and table. Each difference isolates one step: '
        '2 - 1 is the cost of entering the query engine, 3 - 2 the cost of reading 100 rows. Everything on the way '
        'to the endpoint (network, the managed front end, authentication) is inside every kind, so it cancels out of '
        'both differences. Values are p50 / p90 / p99 ms (n, errors).</p>')


def _cell(k: dict | None) -> str:
    if not k:
        return "-"
    if k.get("skipped"):
        return "skipped: " + escape(str(k["skipped"]))
    s = "%s / %s / %s (n=%s, errors %s)" % (fmt(k.get("p50"), 2), fmt(k.get("p90"), 2), fmt(k.get("p99"), 2),
                                            k.get("n"), k.get("errors", 0))
    fe = k.get("first_error")
    if fe:
        s += "; first error: HTTP %s %s" % (escape(str(fe.get("http_status"))), escape(str(fe.get("error"))[:160]))
    return s


def _diff(v) -> str:
    return "-" if v is None else "%+.2f ms" % v


def _check(c: dict | None) -> str:
    if not c:
        return "-"
    s = "%d of %d answers passed" % (int(c.get("checked") or 0) - int(c.get("failed") or 0), int(c.get("checked") or 0))
    if c.get("failed"):
        f = (c.get("failures") or [{}])[0]
        s += "; first failure: %s (window %s .. %s)" % (escape(str(f.get("reason"))), escape(str(f.get("t0"))),
                                                         escape(str(f.get("t1"))))
    return s


def section(results: dict, names: dict) -> str:
    """results: {(system, round): result.json of a TC-CAL-02 unit}; names: system -> label. -> the note and table."""
    cols = sorted(results, key=lambda k: (k[1], k[0] != "os", k[0]))
    head = ["kind"] + ["%s, round %s" % (names.get(s, s), r) for s, r in cols]
    rows = []
    for k, lab in KINDS:
        rows.append([escape(lab)] + [_cell((results[c].get("kinds") or {}).get(k)) for c in cols])
    for k, lab in DIFFS:
        rows.append([escape(lab) + ", p50"] + [_diff((results[c].get("differences") or {}).get(k)) for c in cols])
    for k, lab in (("pull_same", "answer check 3a"), ("pull_unique", "answer check 3b")):
        rows.append([lab] + [_check((results[c].get("checks") or {}).get(k)) for c in cols])
    return NOTE + table(head, rows)


def summary(results: dict) -> dict:
    """{system: {"rounds": {round: {kind: {p50, p90, p99, n, errors}, "differences": {...}, "checks": {...}}},
    "p50": {kind: median over rounds}, "differences": {name: median over rounds}}} (campaign-report.json)."""
    js = {}
    for (s, r), res in sorted(results.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        d = js.setdefault(s, {"rounds": {}})
        d["rounds"][str(r)] = {k: {x: ((res.get("kinds") or {}).get(k) or {}).get(x) for x in
                                   ("p50", "p90", "p99", "n", "errors", "skipped")} for k, _ in KINDS}
        d["rounds"][str(r)]["differences"] = dict(res.get("differences") or {})
        d["rounds"][str(r)]["checks"] = {k: {x: v.get(x) for x in ("checked", "failed")}
                                         for k, v in (res.get("checks") or {}).items()}
    for s, d in js.items():
        rr = d["rounds"].values()
        d["p50"] = {k: _med([x[k]["p50"] for x in rr]) for k, _ in KINDS}
        d["differences"] = {k: _med([x["differences"].get(k) for x in rr]) for k, _ in DIFFS}
    return js


def _med(v):
    v = [x for x in v if isinstance(x, (int, float))]
    return statistics.median(v) if v else None


def line(res: dict) -> str | None:
    """One line of one unit's result (Mission Control) or of a system's merged figures."""
    k = res.get("kinds") or {}
    if not k:
        return None
    p = {x: (k.get(x) or {}).get("p50") for x, _ in KINDS}
    d = res.get("differences") or {}
    parts = ["p50 no-op %s ms" % fmt(p["frontend"], 2), "engine %s ms (%s)" % (
        fmt(p["engine"], 2), _diff(d.get("engine_minus_frontend_p50_ms")))]
    if p["pull_unique"] is not None:
        parts.append("100 rows %s ms (%s)" % (fmt(p["pull_unique"], 2), _diff(d.get("pull_unique_minus_engine_p50_ms"))))
    if p["pull_same"] is not None:
        parts.append("same text %s ms" % fmt(p["pull_same"], 2))
    bad = sum(int((c or {}).get("failed") or 0) for c in (res.get("checks") or {}).values())
    err = sum(int((k.get(x) or {}).get("errors") or 0) for x, _ in KINDS)
    if bad or err:
        parts.append("%d errors, %d answer checks failed" % (err, bad))
    return ", ".join(parts) + " (unscored)"
