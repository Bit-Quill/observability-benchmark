# SPDX-License-Identifier: Apache-2.0
"""TC-CAL-01 driver floor: no-op round trips and a cross-check of the driver's timing against an independent HTTP
client on the same connection settings (optional backend method `independent_ms(text, timeout_s=, query_id=)`)."""
from __future__ import annotations

import statistics

from .. import render, stats
from .common import execute_one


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
    rc = ctx.rctx()
    tol_pct, tol_ms = float(p.get("agree_pct", 5)) / 100.0, float(p.get("agree_ms", 1))
    agree_all = True
    for qid in ctx.step.queries:
        q = ctx.cat.get(qid)
        drv, ind = [], []
        for i in range(int(p.get("cross_iters", 100))):
            lit = render.literals(q, ctx.round, i, "hot", rc)
            r = execute_one(ctx, be, q, lit, "cal", i, float(p.get("timeout_s", 10)))
            if r.ok:
                drv.append(r.latency_ms)
            if hasattr(be, "independent_ms"):
                text = render.render(q, be.system, be.lang, lit)
                ind.append(be.independent_ms(text, timeout_s=float(p.get("timeout_s", 10)),
                                             query_id=ctx.qid_for(qid, "cal-ind", render.literal_key(lit))))
        if not ind:
            out["cross"][qid] = {"driver": stats.summary(drv), "independent": None,
                                 "note": "backend has no independent client"}
            agree_all = False
            continue
        md, mi = statistics.median(drv), statistics.median(ind)
        ok = abs(md - mi) <= max(tol_pct * mi, tol_ms)
        agree_all &= ok
        out["cross"][qid] = {"driver": stats.summary(drv), "independent": stats.summary(ind),
                             "diff_ms": md - mi, "agree": ok}
    out["agree"] = agree_all
    out["status"] = "ok" if agree_all else "warn"
    return out
