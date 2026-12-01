# SPDX-License-Identifier: Apache-2.0
"""D-442: the P95 figures the two-system merged report shows (concise and full view), from campaign-report.json alone.

The stored scores stay on medians (merged.*); this module derives the display numbers only and stores nothing.

Per query and system, each round's P95 of the timed executions TC-SER-01 recorded for it (obench.stats.p95), in the
rounds the merge compared the query on (merged.queries[q].per_stack_<s>_ms not None); the shown value is the geometric
mean of those per-round P95s, as the median shown is the geometric mean of the per-round medians. The count shown
beside it is the fewest timed executions of any of those rounds. The per-query ratio is the geometric mean over the
rounds of each round's OS-OPT P95 / CH P95. Its 95% interval: per round B = 10,000 bootstrap replicates of each
side's P95 (obench.stats.boot_quantile, OS-OPT first, one generator seeded p95_seed(run_id, q)), their ratio, the
replicate-index geometric mean over the rounds, the 2.5th and 97.5th percentiles. Summaries (overall, per round,
per category) are the geometric mean of those per-query ratios over the merge's common, scored queries (the set of
the median headline), the overall interval from the replicate-index geometric mean (as obench.stats.suite_score).
"""
from __future__ import annotations

import math
import zlib

import numpy as np

from .. import stats
from . import categories as CATS

B = 10_000
SYS = ("os", "ch")


def p95_seed(run_id: str, q: str) -> int:
    return zlib.crc32(("p95two:%s:%s" % (run_id, q)).encode())


def _geo(v):
    v = [x for x in v if x and x > 0]
    return math.exp(sum(math.log(x) for x in v) / len(v)) if v else None


def executions(doc: dict) -> tuple[list, dict]:
    """(run ids, {q: {s: [ms list or None per round]}}) for the rounds the merge compared each query on."""
    runs = [r for r in doc.get("runs") or [] if isinstance(r, dict)]
    rr = [str((r.get("rounds") or [None])[0]) for r in runs]
    ser = ((doc.get("tests") or {}).get("per_test") or {}).get("TC-SER-01") or {}
    out = {}
    for q, v in ((doc.get("merged") or {}).get("queries") or {}).items():
        e = ser.get(q) if isinstance(ser.get(q), dict) else {}
        out[q] = {}
        for s in SYS:
            med = v.get("per_stack_%s_ms" % s) or []
            out[q][s] = [list(((((e.get(s) or {}).get("rounds") or {}).get(k)) or {}).get("ms") or []) or None
                         if i < len(med) and med[i] is not None else None for i, k in enumerate(rr)]
    return [r.get("run_id") for r in runs], out


def block(doc: dict) -> dict:
    """{"q": {q: {os, ch, n_os, n_ch, per_os, per_ch, ratio, lo, hi, per}}, "overall": {...}, "cats": {k: geo}}."""
    run_ids, ex = executions(doc)
    mg = doc.get("merged") or {}
    Q, boots = {}, {}
    for q, by in ex.items():
        per = {s: [stats.p95(x) if x else None for x in by[s]] for s in SYS}
        ns = {s: [len(x) for x in by[s] if x] for s in SYS}
        x = {"os": _geo(per["os"]), "ch": _geo(per["ch"]), "per_os": per["os"], "per_ch": per["ch"],
             "n_os": min(ns["os"]) if ns["os"] else None, "n_ch": min(ns["ch"]) if ns["ch"] else None,
             "ratio": None, "lo": None, "hi": None, "per": []}
        logs = []
        for i, (a, b) in enumerate(zip(by["os"], by["ch"])):
            if not (a and b):
                x["per"].append(None)
                continue
            x["per"].append(per["os"][i] / per["ch"][i])
            rng = np.random.default_rng(p95_seed(run_ids[i], q))
            r = stats.boot_quantile([a], 95, B, rng) / stats.boot_quantile([b], 95, B, rng)
            logs.append(np.log(r))
        if logs:
            x["ratio"] = _geo(x["per"])
            g = np.exp(np.vstack(logs).mean(axis=0))
            x["lo"], x["hi"] = float(np.percentile(g, 2.5)), float(np.percentile(g, 97.5))
            boots[q] = np.log(g)
        Q[q] = x
    common = [q for q in (mg.get("common") or {}).get("ids") or [] if q in boots and not CATS.unscored(q)]
    ov = {"geo": None, "lo": None, "hi": None, "n": len(common), "per_stack": [], "ids": common}
    if common:
        ov["geo"] = _geo([Q[q]["ratio"] for q in common])
        g = np.exp(np.vstack([boots[q] for q in common]).mean(axis=0))
        ov["lo"], ov["hi"] = float(np.percentile(g, 2.5)), float(np.percentile(g, 97.5))
        ov["per_stack"] = [_geo([Q[q]["per"][i] for q in common]) for i in range(len(run_ids))]
    cats = CATS.scores(lambda ids: _geo([Q[q]["ratio"] for q in ids if q in common]), common)
    gm = {s: _geo([Q[q][s] for q in common]) for s in SYS}
    return {"q": Q, "overall": ov, "cats": cats, "gm": gm, "runs": run_ids, "_logs": boots}


def suite(P: dict, ids: list) -> dict | None:
    """D-443: the geometric mean of the P95 ratios over `ids` with its 95% interval (the replicate-index geometric
    mean, as block's overall), or None when one of them has no P95 ratio (a report without execution lists)."""
    lg = P.get("_logs") or {}
    if not ids or any(q not in lg for q in ids):
        return None
    g = np.exp(np.vstack([lg[q] for q in ids]).mean(axis=0))
    return {"geo": _geo([P["q"][q]["ratio"] for q in ids]), "lo": float(np.percentile(g, 2.5)),
            "hi": float(np.percentile(g, 97.5)), "n": len(ids)}


def tip(doc: dict, q: str, s: str, i: int) -> str:
    """The tooltip of one round's cell: median, p90, p95, p99, max and n of the round's timed executions."""
    runs = [r for r in doc.get("runs") or [] if isinstance(r, dict)]
    k = str((runs[i].get("rounds") or [None])[0]) if i < len(runs) else None
    rd = (((((doc.get("tests") or {}).get("per_test") or {}).get("TC-SER-01") or {}).get(q) or {}).get(s) or {})
    ms = ((rd.get("rounds") or {}).get(k) or {}).get("ms") or []
    if not ms:
        return ""
    v = np.asarray(ms, float)
    return "round %d: median %.1f, p90 %.1f, p95 %.1f, p99 %.1f, max %.1f ms, n %d" % (
        i + 1, float(np.median(v)), stats.pct(v, 90), stats.p95(ms), stats.pct(v, 99), float(v.max()), len(ms))
