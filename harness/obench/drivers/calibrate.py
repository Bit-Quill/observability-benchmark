# SPDX-License-Identifier: Apache-2.0
"""TC-CAL-01 driver floor: no-op round trips on the pooled connection, no-op round trips that each open a new
connection (a new session per request: TCP connect plus TLS handshake, `fresh_noops`, at least 20), and a cross-check
of the driver's timing against an independent HTTP client on the same connection settings (optional backend method
`independent_ms(text, timeout_s=, query_id=)`).

The cross-check rule is one-sided (qualify/cal.py): the driver agrees unless its median is slower than the independent
client's by more than max(`agree_pct`, `agree_ms`); a faster driver agrees and the difference is recorded. On real
engines every driver request of the cross-check is written to requests.parquet (purpose `cal`), and a failed request of
the cross-check (driver or curl) ends the unit with status `error`."""
from __future__ import annotations

import statistics

from .. import render, stats
from .common import execute_one, ublock


def run(ctx) -> dict:
    p = ctx.params
    be = ctx.backend()
    lat = []
    for i in range(int(p.get("noops", 1000))):
        r = be.noop()
        ctx.rq.add(r, qid="noop", query_id="noop:%d" % i, purpose="noop", i=i)
        if r.ok:
            lat.append(r.latency_ms)
    out = {"noop": stats.summary(lat), "noop_errors": int(p.get("noops", 1000)) - len(lat), "cross": {}}
    fresh = getattr(be, "fresh_noop", None)
    if fresh is not None:
        n_fresh = max(20, int(p.get("fresh_noops", 50)))
        fl, conn, opened = [], [], 0
        for i in range(n_fresh):
            r = fresh()
            ctx.rq.add(r, qid="noop", query_id="noop-fresh:%d" % i, purpose="noop-fresh", i=i)
            if r.ok:
                fl.append(r.latency_ms)
            if r.new_conn:
                opened += 1
                if r.connect_ms is not None:
                    conn.append(r.connect_ms)
        # the handshake cost per system: a request on a new connection minus one on a pooled connection
        out["noop_fresh"] = stats.summary(fl)
        out["noop_fresh_errors"] = n_fresh - len(fl)
        out["noop_fresh_connect"] = stats.summary(conn)
        out["noop_fresh_opened"] = opened
        if fl and lat:
            out["fresh_minus_pooled_p50_ms"] = statistics.median(fl) - statistics.median(lat)
    rc = ctx.rctx()
    tol_pct, tol_ms = float(p.get("agree_pct", 5)) / 100.0, float(p.get("agree_ms", 1))
    agree_all = True
    if not hasattr(be, "independent_ms") and ctx.env.get("kind") != "fake":
        # real engines: curl before, the driver, curl after on the same endpoint (qualify/cal.py, A/B/A), so a
        # server drift between the passes is not blamed on the driver
        from ..qualify import cal
        texts = []
        n = int(p.get("cross_iters", 100))
        ub = ublock(ctx)
        for qid in ctx.step.queries:
            q = ctx.cat.get(qid)
            if q.text(be.system, be.lang) is not None:
                if ub is None:
                    texts.append((qid, render.render(q, be.system, be.lang,
                                                     render.literals(q, ctx.round, 0, "hot", rc))))
                else:   # D-94: curl before, the driver and curl after each run n texts of their own
                    texts.append((qid, [render.render(q, be.system, be.lang,
                                                      render.literals(q, ctx.round, j, "hot", rc, block=ub))
                                        for j in range(3 * n)]))

        def record(qid, i, res):
            ctx.rq.add(res, qid=qid, query_id="cal-%s-%d" % (qid, i), purpose="cal", i=i)
        r = cal.cal01(ctx.env, ctx.ad, n_noop=0, n_cross=n, cross={be.system: texts},
                      agree_pct=float(p.get("agree_pct", 5)), agree_ms=tol_ms, record=record)
        for c in r["cross"]:
            out["cross"][c["query"]] = c
            agree_all &= bool(c["agree"])
        out["agree"] = agree_all and bool(r["cross"])
        out["cross_request_errors"] = r["request_errors"]
        out["rule"] = r["rule"]
        if r["request_errors"]:
            # a cross-check whose requests failed compared nothing: the unit is not a driver-floor result
            out["status"] = "error"
            out["error"] = "%d cross-check requests failed (%s)" % (r["request_errors"], ", ".join(
                "%s: driver %d, curl %d" % (c["query"], c["errors"], c["curl_errors"])
                for c in r["cross"] if c["request_errors"]))
        else:
            out["status"] = "ok" if out["agree"] else "warn"
        out["method"] = "A/B/A: curl, driver, curl"
        return out
    for qid in ctx.step.queries:
        q = ctx.cat.get(qid)
        drv, ind = [], []
        for i in range(int(p.get("cross_iters", 100))):
            lit = render.literals(q, ctx.round, i, "hot", rc, block=ublock(ctx))
            r = execute_one(ctx, be, q, lit, "cal", i, float(p.get("timeout_s", 10)))
            if r.ok:
                drv.append(r.latency_ms)
            if hasattr(be, "independent_ms"):
                ub = ublock(ctx)        # D-94: the independent client runs texts of its own
                lit2 = render.literals(q, ctx.round, int(p.get("cross_iters", 100)) + i, "hot", rc, block=ub) \
                    if ub else lit
                text = render.render(q, be.system, be.lang, lit2)
                ind.append(be.independent_ms(text, timeout_s=float(p.get("timeout_s", 10)),
                                             query_id=ctx.qid_for(qid, "cal-ind", render.literal_key(lit))))
        if not ind:
            out["cross"][qid] = {"driver": stats.summary(drv), "independent": None,
                                 "note": "backend has no independent client"}
            agree_all = False
            continue
        md, mi = statistics.median(drv), statistics.median(ind)
        ok = md - mi <= max(tol_pct * mi, tol_ms)          # one-sided: a faster driver agrees
        agree_all &= ok
        out["cross"][qid] = {"driver": stats.summary(drv), "independent": stats.summary(ind),
                             "diff_ms": md - mi, "agree": ok}
    out["agree"] = agree_all
    out["status"] = "ok" if agree_all else "warn"
    return out
