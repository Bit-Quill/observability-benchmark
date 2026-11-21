# SPDX-License-Identifier: Apache-2.0
"""TC-CAL-02 query-path floor (D-181), unscored: on the kept connection of the client that drives the system,
sequential executions of three kinds of request:

  frontend  the front-end no-op of TC-CAL-01: OS `GET /`, ClickHouse `SELECT 1`
  engine    the query-engine no-op: OS `POST /_plugins/_sql` with `SELECT 1`, ClickHouse `SELECT 1`
  pull      a light data pull, the catalog's Q0 (100 timestamps of a 10-hour window, no sort) on the round's own
            logs index and table, in two variants:
              same    one fixed window (`same_window`), the identical text `same_text` times
              unique  `unique_windows` executions, each with a window of its own inside the tier's data range, so no
                      answer can come from a cache

The differences engine - frontend (the cost of entering the query engine) and pull - engine (the cost of reading 100
rows) are reported per system; the request path to the endpoint (network, front end, authentication) is inside
every kind, so it cancels out of both differences. Nothing here enters a score or a gate: a refused request is
recorded with its status and error text, and a failed answer check is listed as a result.

Answer check of a pull: exactly min(100, rows in the window) rows, every @timestamp inside the window. An answer of
100 rows has min(100, rows) rows by construction; an answer with fewer rows is checked with a count of its window on
the same system (purpose `floor-check`, not timed).
"""
from __future__ import annotations

from .. import answers, render, rules, stats

KINDS = ("frontend", "engine", "pull_same", "pull_unique")


def _summary(lat: list, n: int) -> dict:
    s = stats.summary(lat)
    return {k: s.get(k) for k in ("n", "p50", "p90", "p99", "min", "max")} | {"planned": n, "errors": n - len(lat)}


def _note_error(d: dict, r) -> None:
    if not r.ok and "first_error" not in d:
        d["first_error"] = {"status": r.status, "http_status": r.http_status, "error": str(r.error or "")[:400]}


def windows(ctx_r, q, n: int) -> list:
    """n windows of q's length inside the data range, each its own [t0, t1) in epoch s, spread evenly; a window whose
    end lies on or up to `shift_max_s` below a point of the window grid (dataset end minus a multiple of the length,
    where the D-94 windows of the serial and validation tests end) is skipped, so no text repeats one of theirs."""
    wspec = (ctx_r.params.get("windows") or {})[q.window]
    length = render.parse_duration(wspec["length"])
    band = int(wspec.get("shift_max_s", 899)) + 1
    start, end = ctx_r.dataset_start, ctx_r.dataset_end
    span = end - start - length
    if n <= 0:
        return []
    step = max(1, span // (n + n // 10 + 1))
    out, j = [], 0
    while len(out) < n:
        t0 = start + j * step
        t1 = t0 + length
        if t1 > end:
            raise ValueError("TC-CAL-02: only %d of %d distinct %s windows fit the data range" % (len(out), n, q.window))
        if (end - t1) % length >= band:
            out.append((t0, t1))
        j += 1
    return out


def _count_text(text: str, lang: str) -> str:
    if lang == "ppl":
        return text.split("| head", 1)[0].rstrip() + " | stats count() as n"
    return answers.count_text(text)


def run(ctx) -> dict:
    p = ctx.params
    be = ctx.backend()
    tmo = float(p.get("timeout_s", 10))
    q = ctx.cat.get(str(p.get("query", "Q0")))
    eq = q.equivalence or {}
    want_n = int(eq.get("n", 100))
    rc = ctx.rctx()
    out = {"test": ctx.test_id, "system": be.system, "query": q.id, "kinds": {}, "checks": {}}
    req = {"frontend": "GET /" if be.system == "os" else "SELECT 1",
           "engine": "POST /_plugins/_sql SELECT 1" if be.system == "os" else "SELECT 1"}

    def timed(kind, fn, n, qid):
        lat, d = [], {}
        for i in range(n):
            r = fn()
            ctx.rq.add(r, qid=qid, query_id="%s:%d" % (kind, i), purpose="floor-" + kind, i=i)
            if r.ok:
                lat.append(r.latency_ms)
            _note_error(d, r)
        out["kinds"][kind] = dict(_summary(lat, n), request=req[kind], **d)

    timed("frontend", be.noop, int(p.get("frontend_noops", 1000)), "noop")
    timed("engine", getattr(be, "engine_noop", be.noop), int(p.get("engine_noops", 1000)), "engine-noop")

    def pull(kind, wins, n_exec):
        lat, d, fails, checked = [], {}, [], 0
        for i in range(n_exec):
            t0, t1 = wins[i % len(wins)]
            lit = render.literals(q, ctx.round, i, "hot", rc, extra={"t0": render.fmt_ts(t0), "t1": render.fmt_ts(t1)})
            text = render.render(q, be.system, be.lang, lit)
            lk = render.literal_key(lit)
            r = be.execute(text, timeout_s=tmo, query_id=ctx.qid_for(q.id, "floor-" + kind, lk, i), capture=True)
            ctx.rq.add(r, qid=q.id, query_id="%s:%s:%d" % (q.id, kind, i), purpose="floor-" + kind, i=i,
                       literal_key=lk)
            _note_error(d, r)
            if not r.ok:
                continue
            lat.append(r.latency_ms)
            checked += 1
            cols, rows = list(r.columns or []), list(r.rows or [])
            why = rules.window_check({"window_column": eq.get("window_column", "@timestamp"),
                                      "window_start": lit["t0"], "window_end": lit["t1"]}, cols, [(be.system, rows)])
            if not why and len(rows) != want_n:
                if len(rows) > want_n:
                    why = "%d rows, more than %d" % (len(rows), want_n)
                else:
                    cr = be.execute(_count_text(text, be.lang), timeout_s=max(tmo, 60.0),
                                    query_id=ctx.qid_for(q.id, "floor-check", lk, i), capture=True)
                    ctx.rq.add(cr, qid=q.id, query_id="%s:check:%d" % (q.id, i), purpose="floor-check", i=i,
                               literal_key=lk)
                    try:
                        total = int(rules.norm(cr.rows[0][0])) if cr.ok and cr.rows else None
                    except (TypeError, ValueError):
                        total = None
                    if total is None:
                        why = "%d rows and the window count failed (%s)" % (len(rows), cr.error or cr.status)
                    elif len(rows) != min(want_n, total):
                        why = "%d rows, expected min(%d, %d rows in the window)" % (len(rows), want_n, total)
            if why:
                fails.append({"i": i, "t0": lit["t0"], "t1": lit["t1"], "rows": len(rows), "reason": why})
        s = _summary(lat, n_exec)
        out["kinds"][kind] = dict(s, request="%s (%s)" % (q.id, "one window, the same text" if kind == "pull_same"
                                                        else "a window of its own per execution"), **d)
        out["checks"][kind] = {"checked": checked, "failed": len(fails), "failures": fails[:10],
                               "rule": "exactly min(%d, rows in the window) rows, every %s inside the window"
                                       % (want_n, eq.get("window_column", "@timestamp"))}

    same = p.get("same_window")
    n_same = int(p.get("same_text", 100))
    if same and n_same > 0:
        t0, t1 = render.parse_ts(str(same[0])), render.parse_ts(str(same[1]))
        if not rc.dataset_start <= t0 < t1 <= rc.dataset_end:
            out["kinds"]["pull_same"] = {"skipped": "the window %s .. %s is outside the tier's data range %s .. %s" % (
                same[0], same[1], render.fmt_ts(rc.dataset_start), render.fmt_ts(rc.dataset_end))}
        else:
            pull("pull_same", [(t0, t1)], n_same)
            out["kinds"]["pull_same"]["window"] = [render.fmt_ts(t0), render.fmt_ts(t1)]
    else:
        out["kinds"]["pull_same"] = {"skipped": str(p.get("same_window_skip") or "not planned for this tier")}
    n_uni = int(p.get("unique_windows", 1000))
    if n_uni > 0:
        pull("pull_unique", windows(rc, q, n_uni), n_uni)
    k = out["kinds"]

    def d50(a, b):
        x, y = (k.get(a) or {}).get("p50"), (k.get(b) or {}).get("p50")
        return round(x - y, 3) if x is not None and y is not None else None
    out["differences"] = {"engine_minus_frontend_p50_ms": d50("engine", "frontend"),
                          "pull_unique_minus_engine_p50_ms": d50("pull_unique", "engine"),
                          "pull_same_minus_engine_p50_ms": d50("pull_same", "engine")}
    errs = sum(int((k.get(x) or {}).get("errors") or 0) for x in KINDS)
    bad = sum(int(c.get("failed") or 0) for c in out["checks"].values())
    out["status"] = "warn" if errs or bad else "ok"
    out["unscored"] = True
    return out
