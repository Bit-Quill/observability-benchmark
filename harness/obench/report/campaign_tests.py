# SPDX-License-Identifier: Apache-2.0
"""Every test of a merged campaign report (obench.report.campaign): per round and merged across rounds.

Input: the main conductor run of each round (`--campaign`), its post-plan runs (`--post`, later replaces earlier) and
validation runs (`--val`), all read-only. Output: HTML sections and a JSON-safe dict.
- one block per test that ran, with each round's values and, where a merge makes sense, the geometric mean (latency,
  rates) or the mean (sizes, ingest) and the spread (largest / smallest round value);
- an explanation panel per test (what, why, pass from docs/test-purpose.md, the method, the parameters it ran with,
  every unit with its status and gates), opened by clicking the test name;
- each round's own report, copied next to the merged report (round-<run>.html) and linked;
- the tests of the full plan that did not run at this tier, with the reason;
- the superseded attempts of the throughput tests and every rerun, the validity gates per unit, the cost per round.
Numbers come from each unit's current attempt (`result.json`). Values that could identify hosts or accounts (host
names, instance ids, addresses, AMIs) are not read into the report; sizes are given in GB.
"""
from __future__ import annotations

import functools
import json
import math
import os
import re
import shutil
import time
from html import escape

from . import viz
from .. import conndiag, failedexec, loaderrors, mergefail, oscomposite
from .html import fmt, status_span, table

SYS = ("os", "ch")
NAME = {"os": "OS-OPT", "ch": "CH", "both": "both"}
SMALL_N = 100
# where a not-run test's reason is not in the plan file: one line per test (D-78)
LOGS_SPANS = ("mix:M-SRE", "mix:M-APM", "mix:M-MIX")
NOT_RUN_SPECIFIC = {
    "TC-CON-05": "three ingest levels on mix M-Q take about 2.5 h a round with the ramp, over the 1 h allowed (D-78)",
    "TC-SCL-02": "optional: tier L only",
}
ROLE = {"main": "main plan", "tp": "post-plan (D-79, 2 s target)", "tp2": "post-plan (D-80 rerun)",
        "peak2": "TC-PEAK-01 rerun (D-82)", "val12": "TC-VAL-02 (D-81)",
        "mm10": "secondary post-plan (D-84, M-MIX at p99 <= 10 s, not scored)"}


# ---------------------------------------------------------------------------------------------- reading
def _rj(p, default=None):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def read_run(path: str, built_dir: str | None = None) -> dict:
    """read_run in the run's primary comparison when no comparison context is active (model.run_context)."""
    from .model import run_context
    with run_context(path):
        return _read_run(path, built_dir)


FX_STATUSES = ("invalid", "failed")
FX_HEAD = ["query", "phase", "iteration", "client", "started (UTC)", "elapsed ms", "status", "HTTP", "error class",
           "error as the client recorded it", "connection"]


def fx_anchor(u) -> str:
    return "r%s-%s-%s-%s" % (u["round"], u["test"], u["system"], u["run"])


def fx_rows(fx: dict) -> list:
    return [[escape(str(r.get("query") or "-")), escape(str(r.get("phase") or "-")) + (
        " (step %s)" % escape(str(r["step"])) if r.get("step") else ""),
        escape(str(r.get("iteration", "-"))), escape(str(r.get("client") or "-")), escape(failedexec.when(r)),
        fmt(r["elapsed_ms"]) if r.get("elapsed_ms") is not None else "-", escape(str(r.get("status") or "-")),
        escape(str(r.get("http_status") or "none")), escape(str(r.get("error_class") or "-")),
        "<code>%s</code>" % escape(r["error"]) if r.get("error") else "-", escape(str(r.get("connection") or "-"))]
        for r in fx["failed"]]


def fx_html(units) -> str:
    """D-173: per invalid or failed unit, the executions its client recorded as failed (requests.parquet)."""
    if not units:
        return ""
    out = ['<h3 id="failed-executions">Failed executions</h3><p class="note">Each failed execution that a gate '
           'counted (G-07), as the client recorded it in the unit\'s requests.parquet: the query, its phase and '
           'iteration, the client, the start (UTC, from the clock pair the client wrote with its records), the '
           'elapsed time, the status, the HTTP status, the error class and text, and whether the request reused an '
           'open connection. Nothing here is read from the target\'s own logs or metrics.</p>']
    for u in sorted(units, key=lambda x: (x["round"], x["test"], x["system"])):
        fx = u["failed_executions"]
        more = fx["failed_total"] - len(fx["failed"])
        out.append('<h4 id="fx-%s">Round %s, %s, %s, run %s: %d failed execution%s (gates failed: %s)</h4>%s%s' % (
            escape(fx_anchor(u)), u["round"], escape(u["test"]), NAME.get(u["system"], u["system"]), escape(u["run"]),
            fx["failed_total"], "" if fx["failed_total"] == 1 else "s", escape(", ".join(u["gates_failed"]) or "-"),
            table(FX_HEAD, fx_rows(fx)),
            '<p class="note">%d more not listed (the first %d are).</p>' % (more, len(fx["failed"])) if more > 0
            else ""))
    return "".join(out)


def fl_rows(fl: dict) -> list:
    """D-174: the rows of a unit's failed load requests (failedexec.load_failures)."""
    return [[escape(str(r.get("client") or "-")), escape(failedexec.when(r)),
             fmt(r["elapsed_ms"]) if r.get("elapsed_ms") is not None else "-",
             escape(str(r.get("http_status") or "none")), escape(str(r.get("target") or "-")),
             escape(str(r.get("file") or "not recorded")), escape(str(r.get("request") or "-")),
             fmt(r["count"]) if r.get("count") is not None else "-", escape(str(r.get("outcome") or "-")),
             "<code>%s</code>" % escape(r["error"]) if r.get("error") else "-"] for r in fl["failed"]]


def fl_html(units) -> str:
    """D-174: per failed or invalid load unit, the load requests its clients recorded as not accepted."""
    if not units:
        return ""
    out = ['<h3 id="failed-loads">Failed load requests</h3><p class="note">Each load request that a client '
           'recorded as not accepted, from the unit\'s per-client request records (load/client-*/): the client, '
           'the start (UTC, the client\'s wall clock), the elapsed time, the HTTP status, the target, the file and '
           'the bulk or slice, the documents or rows it carried, the outcome and the error text. A bulk answered '
           'with no response or a gateway error (502, 503, 504) may have been applied in part; the indexes have no '
           'document id to read that back, so the load stops there and nothing is sent again (D-174). Nothing here '
           'is read from the target\'s own logs or metrics.</p>']
    for u in sorted(units, key=lambda x: (x["round"], x["test"], x["system"])):
        fl = u["failed_loads"]
        more = fl["failed_total"] - len(fl["failed"])
        out.append('<h4 id="fl-%s">Round %s, %s, %s, run %s: %d failed load request%s (gates failed: %s)</h4>%s%s' % (
            escape(fx_anchor(u)), u["round"], escape(u["test"]), NAME.get(u["system"], u["system"]), escape(u["run"]),
            fl["failed_total"], "" if fl["failed_total"] == 1 else "s", escape(", ".join(u["gates_failed"]) or "-"),
            table(failedexec.LOAD_HEAD, fl_rows(fl)),
            '<p class="note">%d more not listed (the first %d are).</p>' % (more, len(fl["failed"])) if more > 0
            else ""))
    return "".join(out)


def rc_rows(rc: dict) -> list:
    """D-178: the rows of a unit's row check queries the target did not answer (failedexec.row_check_failures)."""
    return [[escape(str(r.get("target") or "-")), escape(str(r.get("http_status") or "none")),
             "<code>%s</code>" % escape(r["error"]) if r.get("error") else "-",
             "<code>%s</code>" % escape(r["query"]) if r.get("query") else "-"] for r in rc["failed"]]


def rc_html(units) -> str:
    """D-178: per failed or invalid load unit, each row check (G-03) query the target did not answer."""
    if not units:
        return ""
    out = ['<h3 id="row-checks-unread">Row checks not answered</h3><p class="note">Each row check (G-03) query '
           'that the target did not answer, as the client sent it and got the answer: the target, the HTTP status, '
           'the error text and the query. Without the answer the row check has no reading, so G-03 fails. Nothing '
           'here is read from the target\'s own logs or metrics.</p>']
    for u in sorted(units, key=lambda x: (x["round"], x["test"], x["system"])):
        out.append('<h4 id="rc-%s">Round %s, %s, %s, run %s (gates failed: %s)</h4>%s' % (
            escape(fx_anchor(u)), u["round"], escape(u["test"]), NAME.get(u["system"], u["system"]), escape(u["run"]),
            escape(", ".join(u["gates_failed"]) or "-"), table(failedexec.ROWCHECK_HEAD, rc_rows(u["row_checks_unread"]))))
    return "".join(out)


MA_NOTE = ('G-22 passes these load units with the differences below accepted (D-357): an index of the composite '
           'data format (Parquet primary, Lucene secondary) sets <code>store: true</code> on every text field by '
           'itself, while the schema file does not set it. Every other mapping difference still fails G-22.')


def ma_html(units) -> str:
    """D-357: per load unit, the mapping differences G-22 accepted (oscomposite.accepted_of)."""
    if not units:
        return ""
    out = ['<h3 id="mapping-accepted">Mapping differences accepted (G-22)</h3><p class="note">%s</p>' % MA_NOTE]
    for u in sorted(units, key=lambda x: (x["round"], x["test"], x["system"])):
        out.append('<h4 id="ma-%s">Round %s, %s, %s, run %s: G-22 %s</h4><ul>%s</ul>' % (
            escape(fx_anchor(u)), u["round"], escape(u["test"]), NAME.get(u["system"], u["system"]), escape(u["run"]),
            "fail" if "G-22" in (u.get("gates_failed") or []) else "pass",
            "".join("<li>%s</li>" % escape(x) for x in u["mapping_accepted"])))
    return "".join(out)


def _read_run(path: str, built_dir: str | None = None) -> dict:
    """{id, path, units: {unit: {...}}, lock, prices, clients, superseded, report, report_mtime} of one run folder.
    `built_dir`: where the campaign report built the round reports of run folders without one (<dir>/<run id>/).
    In the OS-OPT / ClickStack comparison (model.ch_schema("cs")) the ClickStack units stand as the ClickHouse side,
    under the names of the exporter's units, as in model.RunModel."""
    from .model import ch_system, drop_other_schema, report_dir, shared_units
    cs = ch_system() == "cs"
    rid = os.path.basename(path.rstrip("/"))
    units = {}
    names = sorted(os.listdir(path)) if os.path.isdir(path) else []
    keep = set(drop_other_schema(names, ch_system(), shared_units(_rj(os.path.join(path, "state.json"), {}))))
    from ..serialfail import after_hot_pass
    hot_after = after_hot_pass(path) if os.path.isdir(path) else set()
    for u0 in names:
        top = _rj(os.path.join(path, u0, "manifest.json"))
        if not isinstance(top, dict) or not re.match(r"^r\d+-", u0) or u0 not in keep:
            continue
        u = u0[:-3] + "-ch" if cs and u0.endswith("-cs") else u0
        atts = top.get("attempts") or []
        cur = top.get("current") or (atts[-1].get("attempt") if atts else None)
        att = next((a for a in atts if a.get("attempt") == cur), atts[-1] if atts else {})
        ad = os.path.join(path, u0, "a%s" % cur)
        am = _rj(os.path.join(ad, "manifest.json"), {}) or {}
        parts = u.split("-")
        units[u] = {"unit": u, "name": u0, "round": int(parts[0][1:]),
                    "after_hot_pass": (int(parts[0][1:]), u0.rsplit("-", 1)[1]) in hot_after,
                    "test": att.get("test") or am.get("test") or
                    "-".join(parts[1:-1]), "system": parts[-1], "type": am.get("type"),
                    "params": am.get("params") or {}, "status": att.get("status"), "attempts": atts,
                    "current": cur, "gates_failed": att.get("gates_failed") or [],
                    "result": _rj(os.path.join(ad, "result.json"), {}) or {}, "dir": ad}
    env = _rj(os.path.join(path, "env.redacted.json"), {}) or {}
    rep = os.path.join(report_dir(os.path.join(path, "report")), "index.html")
    if not os.path.exists(rep) and built_dir:
        rep = os.path.join(report_dir(os.path.join(built_dir, rid)), "index.html")
    return {"id": rid, "path": path, "units": units, "lock": _rj(os.path.join(path, "versions.lock.json"), {}) or {},
            "prices": env.get("prices") or (_rj(os.path.join(path, "run.json"), {}) or {}).get("prices") or {},
            "clients": len(env.get("clients") or []) or 2,
            # D-200: an external OpenSearch domain is not billed to the benchmark (its owner pays for it)
            "os_external": bool((env.get("os") or {}).get("external")),
            "superseded": _rj(os.path.join(path, "SUPERSEDED.json")),
            "report": rep if os.path.exists(rep) else None,
            "report_mtime": os.path.getmtime(rep) if os.path.exists(rep) else None}


def role_of(main_id: str, rid: str) -> str:
    if rid == main_id:
        return "main"
    return rid[len(main_id) + 1:] if rid.startswith(main_id + "-") else rid


# ---------------------------------------------------------------------------------------------- helpers
def _num(x):
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) else None


def geo(v):
    v = [x for x in (_num(y) for y in v) if x and x > 0]
    return math.exp(sum(math.log(x) for x in v) / len(v)) if v else None


def mean(v):
    v = [x for x in (_num(y) for y in v) if x is not None]
    return sum(v) / len(v) if v else None


def spread(v):
    v = [x for x in (_num(y) for y in v) if x and x > 0]
    return (max(v) / min(v)) if len(v) > 1 else None


def _f(x, nd=1):
    return fmt(x, nd) if _num(x) is not None else "-"


P90_N = 10          # D-201: a p90 of fewer executions is the largest one or close to it


def tail_text(s) -> str:
    """D-201: a query's tail as the executions support it: "p99 X" from 100 executions, "p90 X" from 10, else
    "max of n X" (the recorded max), with the count n."""
    n = int(s.get("n") or 0) if _num(s.get("n")) is not None else 0
    if n >= SMALL_N and _num(s.get("p99")) is not None:
        return "p99 %s (n=%d)" % (_f(s["p99"]), n)
    if n >= P90_N and _num(s.get("p90")) is not None:
        return "p90 %s (n=%d)" % (_f(s["p90"]), n)
    if n and _num(s.get("max")) is not None:
        return "max of %d %s" % (n, _f(s["max"]))
    return "-"


def _gb(b):
    return round(b / 1e9, 3) if _num(b) is not None else None


def _tlink(tid):
    return '<a href="#t-%s">%s</a>' % (escape(tid), escape(tid))


def purpose_rows(root: str) -> dict:
    """docs/test-purpose.md section 1: {id: {what, why, pass}}."""
    out = {}
    try:
        with open(os.path.join(root, "docs", "test-purpose.md"), encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return out
    sec = None
    for ln in text.splitlines():
        if ln.startswith("## "):
            sec = ln[3:5]
            continue
        if sec != "1." or not ln.startswith("| ") or ln.startswith("| ID") or ln.startswith("|---"):
            continue
        # the rule of tools/workloads_appendix.test_purpose_rows: cells split on unescaped pipes, every row of
        # section 1 (ids with a letter suffix too, e.g. TC-CON-03S); an escaped pipe is shown as a pipe
        c = [x.strip().replace("\\|", "|") for x in re.split(r"(?<!\\)\|", ln.strip().strip("|"))]
        if len(c) >= 4:
            out[c[0]] = {"what": c[1], "why": c[2], "pass": c[3]}
    return out


def plan_tests(root: str, name: str) -> tuple:
    """(tests of the campaign's plan {id: doc}, tests of the full plan in order {id: doc}, keep_tests or None)."""
    from ..plan import read_doc
    full = {}
    for f in ("headline-T0.yaml", "throughput.yaml"):
        try:
            for t in read_doc(os.path.join(root, "plans", f)).get("tests") or []:
                full.setdefault(t["id"], t)
        except Exception:  # noqa: BLE001  the report still builds without titles
            pass
    mine, keep = {}, None
    p = os.path.join(root, "plans", "%s.yaml" % name)
    if name and os.path.exists(p):
        try:
            import yaml
            keep = (yaml.safe_load(open(p)) or {}).get("keep_tests")
            mine = {t["id"]: t for t in read_doc(p).get("tests") or []}
        except Exception:  # noqa: BLE001
            mine = {}
    return mine, full, keep


# ---------------------------------------------------------------------------------------------- per test
def _rounds(units):
    return sorted({u["round"] for u in units})


def _by(units, test):
    return [u for u in units if u["test"] == test]


def _scored_rounds(us, system) -> set:
    """The rounds whose unit of this system enters the merged values and the cost: it ended as done, after any
    offline re-derivation of its verdict. Invalid, failed and skipped units are shown per round, not merged."""
    return {u["round"] for u in us if u["system"] == system and u["status"] == "done"}


def _round_cols(rounds):
    return ["round %d" % r for r in rounds]


def merge_failures_of(current) -> dict:
    """D-179: {round: obench.mergefail.of_unit record} of the OS-OPT load units whose indexes had failed merges."""
    out = {}
    for u in current:
        if u.get("test") == "TC-ING-01" and u.get("system") == "os" and u.get("dir"):
            rec = mergefail.of_unit(u["dir"], mergefail.first_query_unit(u, current))
            if rec:
                rec["os_query_units"] = sum(1 for x in current if x.get("system") == "os" and x.get("round") ==
                                            u.get("round") and mergefail.marks_test(x.get("test")))
                out[int(u["round"])] = rec
    return out


def _mk(mf, s, r) -> str:
    """D-179: the "[merges failed]" marker of an OS-OPT figure of round r, else nothing."""
    return mergefail.mark_html([r], short=True) if mf and s == "os" and int(r) in mf else ""


def _mk_merged(mf, s, rounds) -> str:
    """D-179: the marker of an OS-OPT figure merged over rounds, naming the rounds with failed merges."""
    return mergefail.mark_html([r for r in rounds if int(r) in mf]) if mf and s == "os" else ""


def mf_lead(rounds) -> str:
    """D-179: the note above OS-OPT figures that include rounds with failed segment merges; "" without rounds."""
    rs = sorted({int(r) for r in rounds or []})
    if not rs:
        return ""
    return ('<p class="note">%s The OS-OPT figures of round%s %s were measured on indexes whose segment merges failed '
            '(<a href="#%s">%s</a>).</p>' % (mergefail.mark_html(rs).strip(), "s" if len(rs) > 1 else "",
                                             ", ".join(str(r) for r in rs), mergefail.ANCHOR,
                                             escape(mergefail.TITLE)))


BOOT_RESAMPLES, BOOT_SEED = 2000, 199      # D-199: the per-query bootstrap of the median of the timed executions


def p50_log_sd(hot) -> float | None:
    """D-199: the standard deviation of log(median) over a deterministic bootstrap (seed BOOT_SEED, BOOT_RESAMPLES
    resamples with replacement, each as many executions as the unit timed) of one query's timed executions: the
    within-round sampling spread of its hot median on one system, rounded here to 1e-6 and stored in
    campaign-report.json to 4 decimals, as every number of tests.per_test (rounded(), D-223). None with fewer than
    2."""
    import numpy as np
    v = np.asarray([float(x) for x in (hot or []) if _num(x) is not None and x > 0], dtype=float)
    if v.size < 2:
        return None
    rng = np.random.default_rng(BOOT_SEED)
    med = np.median(v[rng.integers(0, v.size, size=(BOOT_RESAMPLES, v.size))], axis=1)
    return round(float(np.std(np.log(med), ddof=1)), 6)


def exec_ms(hot) -> list | None:
    """D-197: a TC-SER-01 unit's timed executions of one query (its result.json `hot` list: the successful timed
    executions in the order they ran, the samples p50 / p90 / p99 are taken from; each is the latency the client
    recorded in requests.parquet), in ms rounded to 0.01. None when the unit recorded none."""
    if not isinstance(hot, list):
        return None
    out = [round(float(x), 2) for x in hot if _num(x) is not None]
    return out or None


def sec_serial(us, rounds, data, mf=None):
    """TC-SER-01: per query and system, p50 / p90 / p99 per round; geomean of the round p50s and their spread."""
    per = {}
    for u in us:
        for q, v in ((u["result"] or {}).get("queries") or {}).items():
            s = (v or {}).get("summary") or {}
            if s:
                per.setdefault((q, u["system"]), {})[u["round"]] = {k: s.get(k) for k in ("p50", "p90", "p99", "n",
                                                                                            "max")}
                per[(q, u["system"])][u["round"]]["errors"] = (v or {}).get("errors", 0)
                ms = exec_ms((v or {}).get("hot"))
                if ms is not None:      # D-197: the timed executions themselves, in order, for the comparison view
                    per[(q, u["system"])][u["round"]]["ms"] = ms
                    sd = p50_log_sd((v or {}).get("hot"))     # D-199: the median's sampling spread
                    if sd is not None:
                        per[(q, u["system"])][u["round"]]["p50_log_sd"] = sd
    rows, js = [], {}
    for (q, s) in sorted(per, key=lambda k: (_qkey(k[0]), k[1])):
        d = per[(q, s)]
        ok = _scored_rounds(us, s)
        p50 = [d[r]["p50"] for r in rounds if r in d and r in ok]
        js.setdefault(q, {})[s] = {"rounds": {str(r): d[r] for r in d}, "geomean_p50": geo(p50),
                                   "spread_p50": spread(p50)}
        rows.append([q, NAME.get(s, s)] + ["%s / %s%s" % (_f(d[r]["p50"]), tail_text(d[r]), _mk(mf, s, r))
                                           if r in d else "-" for r in rounds]
                    + [_f(geo(p50)) + _mk_merged(mf, s, [r for r in rounds if r in d and r in ok]),
                       _f(spread(p50), 2), sum(int(d[r].get("errors") or 0) for r in d)])
    data["TC-SER-01"] = js
    return ('<p class="note">Hot latency per query: the p50 and the tail in ms of each round (one stack each), with the '
            'number of timed executions n (D-201): the p99 from %d executions, the p90 from %d, else the largest of '
            'the n executions ("max of n"), since a percentile of fewer samples is the largest one or close to it. '
            'The JSON keeps every percentile. The OS-OPT/CH ratio per query and its merge are in <a href="#queries">'
            'Latency per query</a>.</p>%s' % (SMALL_N, P90_N, QLAYOUT_NOTE)
            + viz.serial(js, rounds, _qkey) + table(["query", "system"] + ["%s p50 / tail ms" % c for c in _round_cols(rounds)]
                    + ["geomean p50 ms", "spread p50", "errors"], rows))


QLAYOUT_NOTE = ('<p class="note">The qlogs queries read the same logs index and tables as every logs query '
                '(<!--x:layout:Q=the layouts-->).</p><!--qscope-->')


def _qkey(q):
    m = re.match(r"^([A-Z]+)(\d+)$", q)
    return (m.group(1), int(m.group(2))) if m else (q, 0)


def sec_first(us, rounds, data, mf=None):
    per = {}
    for u in us:
        for q, v in ((u["result"] or {}).get("queries") or {}).items():
            per.setdefault((q, u["system"]), {})[u["round"]] = v or {}
    rows, js = [], {}
    for (q, s) in sorted(per, key=lambda k: (_qkey(k[0]), k[1])):
        d = per[(q, s)]
        ok = _scored_rounds(us, s)
        ms = [d[r].get("ms") for r in rounds if r in d and r in ok]
        js.setdefault(q, {})[s] = {"rounds": {str(r): d[r].get("ms") for r in d}, "geomean_ms": geo(ms),
                                   "spread": spread(ms)}
        rows.append([q, NAME.get(s, s)] + [((_f(d[r].get("ms")) + _mk(mf, s, r)) if d[r].get("status", "ok") == "ok"
                                            else status_span(d[r].get("status"))) if r in d else "-" for r in rounds]
                    + [_f(geo(ms)) + _mk_merged(mf, s, [r for r in rounds if r in d and r in ok]), _f(spread(ms), 2)])
    data["TC-SER-02"] = js
    from .build import after_hot_note
    from ..serialfail import AFTER_HOT
    ah = {(u["round"], u["system"]) for u in us if u.get("after_hot_pass")}
    def col(c, r):
        ss = [s for s in SYS if (r, s) in ah]
        return "%s ms%s" % (c, "" if not ss else ", " + AFTER_HOT if len(ss) == len(SYS) else
                            ", %s %s" % (" and ".join(NAME[s] for s in ss), AFTER_HOT))
    cols = [col(c, r) for c, r in zip(_round_cols(rounds), rounds)]
    return ('<p class="note">One execution per query with a literal set not used before on that load (ms).</p>'
            + after_hot_note(ah)
            + viz.first_run(js, rounds, _qkey) + table(["query", "system"] + cols + ["geomean ms", "spread"],
                    rows))


def load_errors_of(us) -> dict:
    """D-176: {(system, round): {target: loaderrors summary}} of the load units, from their clients' records."""
    out = {}
    for u in us:
        if u.get("dir") and os.path.isdir(os.path.join(u["dir"], "load")):
            le = loaderrors.for_unit(u["dir"])
            if le:
                out[(u["system"], u["round"])] = {"targets": le, "run": u.get("run"),
                                                   "evidence": loaderrors.evidence_name(u["round"], u["system"],
                                                                                        u.get("run")),
                                                   "status": u.get("status"), "dir": u["dir"], "unit": u.get("unit"),
                                                   # D-289: the re-send rule the load's own loader followed
                                                   "resend_rule": loaderrors.resend_rule(os.path.join(u["dir"], "load"))
                                                   if u["system"] == "os" else None}
                ls_ = loaderrors.load_stop(u["dir"])            # D-279: the nodes' HTTP connections at a stop
                hs = conndiag.http_around(u["dir"], ls_.get("at_t")) if ls_ else None
                if hs:
                    out[(u["system"], u["round"])]["http_at_stop"] = hs
    return out

def reruns_of(us) -> list:
    """D-462: every earlier attempt of a unit rerun in place, as the full report's attempts table lists it:
    [{round, unit, test, system, run, attempt, current, status, started, ended, gates_failed, why}], so the concise
    view can name each one with why it was not scored. Empty when no unit has more than one attempt."""
    out = []
    for u in sorted(us, key=lambda x: (x["round"], x["unit"])):
        if len(u.get("attempts") or []) < 2:
            continue
        for a in u["attempts"]:
            if a.get("attempt") == u.get("current"):
                continue
            sup = a.get("superseded") or {}
            out.append({"round": u["round"], "unit": u["unit"], "test": u.get("test"), "system": u.get("system"),
                        "run": u.get("run"), "attempt": a.get("attempt"), "current": u.get("current"),
                        "status": a.get("status"), "started": a.get("started"), "ended": a.get("ended"),
                        "gates_failed": list(a.get("gates_failed") or []),
                        "why": str(sup.get("reason") or sup.get("label") or "earlier attempt")})
    return out



def earlier_load_errors_of(us) -> dict:
    """D-427: {(system, round): [load errors of each earlier attempt of the load unit]}: a load unit rerun in place
    (a new attempt folder) keeps the earlier attempts' records, and every load error of every attempt is reported.
    Each entry: the attempt number, its status, failed gates, start and end, and the loaderrors summary."""
    out = {}
    for u in us:
        if not u.get("dir") or len(u.get("attempts") or []) < 2:
            continue
        for a in u["attempts"]:
            if a.get("attempt") == u.get("current"):
                continue
            ad = os.path.join(os.path.dirname(u["dir"]), "a%s" % a.get("attempt"))
            if not os.path.isdir(os.path.join(ad, "load")):
                continue
            le = loaderrors.for_unit(ad)
            if not le:
                continue
            ev = loaderrors.evidence_name(u["round"], u["system"], u.get("run"))[:-5] + "-a%s.json" % a.get("attempt")
            x = {"targets": le, "run": u.get("run"), "evidence": ev, "status": a.get("status"), "dir": ad,
                 "unit": u.get("unit"), "attempt": a.get("attempt"), "gates_failed": a.get("gates_failed") or [],
                 "started": a.get("started"), "ended": a.get("ended"),
                 "resend_rule": loaderrors.resend_rule(os.path.join(ad, "load")) if u["system"] == "os" else None}
            ls_ = loaderrors.load_stop(ad)
            hs = conndiag.http_around(ad, ls_.get("at_t")) if ls_ else None
            if hs:
                x["http_at_stop"] = hs
            out.setdefault((u["system"], u["round"]), []).append(x)
    return out


def loader_override(res) -> dict:
    """D-437: the load-setting override a rerun's load ran with (the keys of conductor.LOADER_OVERRIDE in its
    loader_setting), {} when none."""
    from ..conductor import LOADER_OVERRIDE
    ls = (res or {}).get("loader_setting") or {}
    return {k: ls[k] for k in sorted(LOADER_OVERRIDE) if k in ls}


OVERRIDE_TEXT = {"os_bulk_resend_cap": "OpenSearch bulk re-send cap per client %s (instead of D-176's min(50, "
                                       "max(10, bulks sent / 100)))",
                 # D-446
                 "os_bulk_mb": "OpenSearch bulk size %s MB (instead of the job's)",
                 "os_index_settings": "index settings added to every index the load created: %s"}
# D-458: a job's own override (D-455) is the job's setting, so its bulk size is named against the frozen loader setting
OVERRIDE_TEXT_JOB = dict(OVERRIDE_TEXT, os_bulk_mb="OpenSearch bulk size %s MB (instead of the frozen loader setting's)")


def _ov_value(k, v) -> str:
    if k == "os_index_settings" and isinstance(v, dict):
        return ", ".join("%s = %s" % (x, v[x]) for x in sorted(v))
    if k == "os_bulk_mb" and isinstance(v, float) and v.is_integer():
        return "%d" % v
    return str(v)


def override_text(ov: dict, source: str | None = None) -> str:
    """The settings of an override in plain words; `source` "job" (D-458): a job's own override (D-455)."""
    tx = OVERRIDE_TEXT_JOB if source == "job" else OVERRIDE_TEXT
    return "; ".join(tx.get(k, k + " %s") % _ov_value(k, v) for k, v in sorted(ov.items()))


_STATE = {}


def override_state(u) -> dict | None:
    """D-448: {requested, applied, not_applied, reason, clients} of a load unit's current attempt: what its rerun
    asked for, checked against the attempt's own load records (obench.loadapplied); None without a request.
    D-458: an OpenSearch load unit only (every override key is an OpenSearch loader setting), and `source` "job"
    added for a job's own override (D-455; obench.loadapplied.source), so a rerun's state is as before."""
    from .. import loadapplied
    att = next((a for a in u.get("attempts") or [] if a.get("attempt") == u.get("current")), {}) or {}
    req = loadapplied.requested_for(u.get("system"), u.get("result"), att)
    if not req:
        return None
    key = (u.get("dir") or "", json.dumps(req, sort_keys=True))
    if key not in _STATE:
        st = loadapplied.status(u.get("dir") or "", req)
        if loadapplied.source(os.path.dirname(os.path.dirname(u.get("dir") or "")), att) == "job":
            st["source"] = "job"
        _STATE[key] = st
    return _STATE[key]


def override_source(u) -> str | None:
    """D-458: "job" for a load unit whose override is its job's own (D-455), else None (a rerun's, or none)."""
    return (override_state(u) or {}).get("source")


def job_overrides(us) -> set:
    """D-458: {(system, round)} of the load units whose override is their job's own."""
    return {(u["system"], u["round"]) for u in us if override_source(u) == "job"}


def applied_override(u) -> dict:
    """D-448: the override keys the load's own records show applied ({} when none)."""
    return dict((override_state(u) or {}).get("applied") or {})


def not_applied_of(us) -> dict:
    """D-448: {(system, round): state} of the load units whose rerun asked for settings the load did not run with."""
    return {(u["system"], u["round"]): override_state(u) for u in us
            if (override_state(u) or {}).get("not_applied")}


def _na_json(st: dict) -> dict:
    return {k: st[k] for k in ("requested", "applied", "not_applied", "reason", "clients") if k in st}


def not_applied_html(na: dict, label=None, cls="note") -> str:
    """D-448: the requests that did not reach the load, in plain words (both views). D-458: a job's own override
    (state `source` "job") is named apart, after a rerun's."""
    if not na:
        return ""
    from ..loadapplied import not_applied_text
    label = label or (lambda s, r: "round %s, %s" % (r, NAME.get(s, s)))
    out = []
    for job, head in ((False, "Load settings requested for a rerun but not applied (D-448):"),
                      (True, "Load settings set for the job but not applied (D-448):")):
        part = {k: st for k, st in na.items() if (st.get("source") == "job") == job}
        if part:
            out.append('<p class="%s"><b>%s</b> %s</p>' % (
                cls, head, " ".join(escape(not_applied_text(st, override_text, label(s, r)))
                                    for (s, r), st in sorted(part.items(), key=lambda kv: (kv[0][1], kv[0][0])))))
    return "".join(out)


def append_only_loads(us) -> list:
    """D-446: [(system, round)] of the current load units whose rerun made their indices append-only."""
    from ..loadoverride import append_only
    return sorted({(u["system"], int(u["round"])) for u in us if u.get("test") == "TC-ING-01"
                   and append_only(applied_override(u))}, key=lambda x: (x[1], x[0]))


def append_only_html(loads, cls="note", job=()) -> str:
    """D-446: the storage note of the loads whose indices were append-only (both views). D-458: `job`, the loads
    of them whose setting is the job's own (D-455), are named as such."""
    if not loads:
        return ""
    job = {(s, int(r)) for s, r in job or ()}
    name = lambda s, r: "round %s, %s" % (r, NAME.get(s, s))      # noqa: E731
    if not job & {(s, int(r)) for s, r in loads}:
        return ('<p class="%s"><b>Append-only indices (D-446):</b> %s ran with <code>index.append_only.enabled</code> '
                'true (a rerun\'s load-setting override): such an index takes no update, delete or custom document '
                'id, and keeps no soft deletes or version tracking, so its stored bytes are not those of an index '
                'loaded with the job\'s own settings.</p>' % (cls, "; ".join(name(s, r) for s, r in loads)))
    return ('<p class="%s"><b>Append-only indices (D-446):</b> %s ran with <code>index.append_only.enabled</code> '
            'true: such an index takes no update, delete or custom document id, and keeps no soft deletes or version '
            'tracking, so its stored bytes are not those of an index loaded without that setting.</p>' % (
                cls, "; ".join("%s (%s)" % (name(s, r), "the job's own load settings, D-455" if (s, int(r)) in job
                                            else "a rerun's load-setting override") for s, r in loads)))


def overrides_html(ovs: dict, job=()) -> str:
    """D-437: the loads that ran with a rerun's load-setting override, named in both views. D-458: `job`, the
    {(system, round)} whose override is the job's own (D-455), named apart, after a rerun's."""
    if not ovs:
        return ""
    job = set(job or ())
    srt = lambda d: sorted(d.items(), key=lambda kv: (kv[0][1], kv[0][0]))     # noqa: E731
    rr = {k: v for k, v in ovs.items() if k not in job}
    jb = {k: v for k, v in ovs.items() if k in job}
    out = ""
    if rr:
        out += ('<p class="note"><b>Load settings changed for a rerun (D-437):</b> %s. Every other load setting is the '
                'job\'s own; the row check (G-03) still decides whether a re-sent bulk was stored twice.</p>' %
                "; ".join("round %s, %s: %s" % (r, NAME.get(s, s), escape(override_text(ov))) for (s, r), ov in srt(rr)))
    if jb:
        out += ('<p class="note"><b>Load settings set for the job (D-455):</b> %s. Every load of the job ran with them '
                'from its first attempt; every other load setting is the frozen loader setting; the row check (G-03) '
                'still decides whether a re-sent bulk was stored twice.</p>' %
                "; ".join("round %s, %s: %s" % (r, NAME.get(s, s), escape(override_text(ov, "job")))
                          for (s, r), ov in srt(jb)))
    return out


def earlier_html(earlier: dict, one) -> str:
    """D-427: the load errors of the earlier attempts, after the current ones (`one(s, r, le, label)` renders one
    load's errors)."""
    if not earlier:
        return ""
    out = ['<h5 id="load-errors-earlier">Earlier attempts of the same load</h5><p class="note">A load unit rerun in '
           'place keeps its earlier attempts: each one\'s load errors, as its clients recorded them, with the '
           'attempt\'s status and failed gates. Only the current attempt is scored.</p>']
    for (s, r), lst in sorted(earlier.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        for le in sorted(lst, key=lambda x: int(x.get("attempt") or 0)):
            out.append(one(s, r, le, "attempt a%s, %s to %s, failed gates %s" % (
                le.get("attempt"), le.get("started") or "?", le.get("ended") or "?",
                ", ".join(le.get("gates_failed") or []) or "none")))
    return "".join(out)


def _le_flag(le) -> dict | None:
    """The "with retries" flag of a unit's load (D-176): the targets' flags summed."""
    fls = [v.get("flag") for v in (le or {}).get("targets", {}).values() if v.get("flag")]
    if not fls:
        return None
    by = {}
    for f in fls:
        for k, v in (f.get("items_resent") or {}).items():
            by[k] = by.get(k, 0) + v
    rs = [f.get("retry_s") for f in fls]
    return {"items_resent": dict(sorted(by.items())), "items_resent_total": sum(by.values()),
            "bulks_resent": sum(int(f.get("bulks_resent") or 0) for f in fls),
            "retry_s": round(sum(rs), 3) if all(x is not None for x in rs) else None}


def le_group_rows(s, r, tgt, v) -> list:
    out = []
    for e in v.get("groups") or []:
        acc = e.get("accepted_after_resend")
        out.append([NAME.get(s, s), r, escape(tgt), escape(e["kind"]), escape(e["status"]), escape(e["type"]),
                    fmt(e["count"]), escape(e.get("first") or "-"), escape(e.get("last") or "-"), fmt(e["resent"]),
                    (fmt(acc) if acc is not None else "not recorded") + (
                        ' <span class="note">%s</span>' % escape(e["note"]) if e.get("note") else ""),
                    fmt(e["unresolved"]), fmt(e["not_stored"]),
                    "<code>%s</code>" % escape(e["example"]) if e.get("example") else "-"])
    return out


def le_req_rows(s, r, tgt, v, conn: bool = False) -> list:
    """`conn` (D-279, the full report only): a last cell with the request's connection (address, local port, reused
    or new); the concise report names no address."""
    return [[NAME.get(s, s), r, escape(tgt), escape(str(x.get("client") or "-")), escape(x.get("started_utc") or "-"),
             fmt(x["elapsed_ms"]) if x.get("elapsed_ms") is not None else "-", escape(str(x.get("http_status"))),
             escape(str(x.get("file") or "-")), escape(str(x.get("bulk") if x.get("bulk") is not None else "-")),
             escape(str(x.get("attempt") if x.get("attempt") is not None else "-")),
             fmt(x["count"]) if x.get("count") is not None else "-", escape(x.get("outcome") or "-"),
             "<code>%s</code>" % escape(x["error"]) if x.get("error") else "-"] + (
                 [escape(conndiag.cell(x))] if conn else []) for x in v.get("requests") or []]


def _nores_note(v) -> str:
    """D-278: the re-sent bulks without a response of a target whose row check differs; they may have been applied
    twice (HTML, escaped; empty when there are none)."""
    lst = v.get("resent_no_response")
    if not lst:
        return ""
    return escape("; bulks re-sent after no response may have been applied twice: " + loaderrors.resent_names(lst))


NEW_RULE = ("per D-278 also bulks whose connection the domain closed without a response, or that were never sent "
            "because the connection could not be opened, as a 502; an engine_exception or any other 5xx item, and a "
            "bulk that timed out waiting for its answer, stop the load")
OLD_RULE = ("an engine_exception or any other 5xx item, and a bulk without a response, stop the load (D-174; from "
            "D-278 on, a bulk whose connection the domain closed without a response, or that was never sent, is re-sent "
            "as a 502)")


def _resend_rule_text(les: dict) -> str:
    """D-289: the re-send rule of the OpenSearch loads on this page as each load's own loader followed it
    (loaderrors.resend_rule, from its clients' per-file records); where a load does not record it, the rule of the
    code that built the report, named as such."""
    by = {}
    for (s, r), le in sorted(les.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        if s == "os":
            by.setdefault(le.get("resend_rule"), []).append(r)
    rnd = lambda rs: "round%s %s" % ("s" if len(rs) > 1 else "", ", ".join(str(x) for x in rs))
    if not by or set(by) == {loaderrors.RULE_D278}:
        return NEW_RULE + "."
    if set(by) == {loaderrors.RULE_D176}:
        return OLD_RULE + ", the rule this page's OpenSearch loads followed: their clients' per-file records " \
            "(worker.json) count no re-sent bulk without a response, a count D-278 added."
    if set(by) == {None}:
        return NEW_RULE + " (the rule of the code that built this report: the loads' records do not show which rule " \
            "their loader followed)."
    parts = []
    if by.get(loaderrors.RULE_D278):
        parts.append("%s (OpenSearch): %s" % (rnd(by[loaderrors.RULE_D278]), NEW_RULE))
    if by.get(loaderrors.RULE_D176):
        parts.append("%s (OpenSearch, a loader before D-278, as its clients' per-file records show): %s" % (
            rnd(by[loaderrors.RULE_D176]), OLD_RULE))
    if by.get(None):
        parts.append("%s (OpenSearch, the rule not recorded by the load): %s, the rule of the code that built this "
                     "report" % (rnd(by[None]), NEW_RULE))
    return "; ".join(parts) + "."


def le_html(les: dict, href_prefix: str = "", earlier: dict | None = None, overrides: dict | None = None,
            not_applied: dict | None = None, job=()) -> str:
    """D-176: every item and request error of the load units, per round, system and target; D-427: then those of
    the earlier attempts of the same load units; D-437: the loads that ran with an override (D-458: `job`, those
    whose override is the job's own)."""
    if not les and not earlier and not overrides and not not_applied:
        return ""
    out = ['<h4 id="load-errors">Load errors</h4><p class="note">Every item error and every request error of each '
           'load, as its clients recorded them (load/client-*/), grouped by kind, status and error type: the count, '
           'the first and last time (UTC), how many were re-sent, accepted after a re-send, left unresolved (the load '
           'stopped) or not stored, and one example. Re-sent per D-176: items answered 429 or out_of_memory_exception '
           '(nothing stored), whole bulks answered 429, and bulks answered 502 (at most 3 times, within a cap); '
           + escape(_resend_rule_text(les)) + ' The row check (G-03) decides whether a re-send '
           'stored anything twice. Each failed request and each attempt is one row below; the full per-item list is '
           'the file linked per load. Nothing here is read from the target.</p>', overrides_html(overrides or {}, job),
           not_applied_html(not_applied or {})]
    def one(s, r, le, label=None):
        out = []
        fl = _le_flag(le)
        out.append('<h5 id="le-r%s-%s%s">Round %s, %s (%s)%s%s: <a href="%s%s">per-item list</a></h5>' % (
            r, escape(s), "-a%s" % le.get("attempt") if label else "", r, NAME.get(s, s),
            escape(str(le.get("status"))), (", " + escape(label)) if label else "",
            (" &mdash; <b>%s</b>" % escape(loaderrors.flag_text(fl))) if fl else "", href_prefix,
            escape(le["evidence"])))
        g, q = [], []
        for tgt, v in sorted(le["targets"].items()):
            g += le_group_rows(s, r, tgt, v)
            q += le_req_rows(s, r, tgt, v, conn=True)
            if v.get("conn_spread"):
                out.append('<p class="note">%s: %s.</p>' % (escape(tgt), escape(conndiag.spread_text(v["conn_spread"]))))
            rc = v.get("rowcheck")
            if rc:
                out.append('<p class="note"><span class="fail">Row check (G-03) of %s differs</span>: %s rows '
                           'expected, %s stored (%+d); %s groups differ%s.</p>' % (
                               escape(tgt), fmt(rc.get("rows_expected")), fmt(rc.get("rows_got")),
                               rc.get("rows_more") or 0, fmt(rc.get("groups_differ")),
                               ("; first: " + escape(", ".join("%s %s -> %s" % (x.get("group"), x.get("expected"),
                                                                                x.get("got"))
                                                               for x in rc.get("first_groups") or [])))
                               if rc.get("first_groups") else "") + _nores_note(v))
            more = int(v.get("requests_total") or 0) - len(v.get("requests") or [])
            if more > 0:
                out.append('<p class="note">%s: %d more failed requests not listed here (in the per-item list).</p>'
                           % (escape(tgt), more))
        if g:
            out.append(table(loaderrors.GROUP_HEAD, g))
        if q:
            out.append(table(loaderrors.REQ_HEAD + [CONN_HEAD], q))
        out.append(http_stop_html(le.get("http_at_stop")))
        return "".join(out)
    for (s, r), le in sorted(les.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        out.append(one(s, r, le))
    out.append(earlier_html(earlier or {}, one))
    return "".join(out)


CONN_HEAD = "connection (endpoint address, local port, new or reused)"


def http_stop_html(hs: dict | None) -> str:
    """D-279: per data node, the open HTTP connections at the last 1 s poll before the load stopped and the
    connections it opened in the seconds around the stop (telemetry/os_nodes_stats.parquet)."""
    if not hs:
        return ""
    head = ('<p class="note">HTTP connections of the data nodes around the load stop (%s UTC), from the 1 s '
            '<code>_nodes/stats</code> poll: <code>http.current_open</code> at the last poll before the stop, and '
            'the change of <code>http.total_opened</code> from %g s before to %g s after it.%s</p>' % (
                escape(loaderrors._utc(hs.get("at_t")) or "?"), hs.get("window_s") or 0, hs.get("window_s") or 0,
                " " + escape(hs["note"][:1].upper() + hs["note"][1:]) + "." if hs.get("note") else ""))
    if not hs.get("nodes"):
        return head
    rows = [[escape(str(n.get("node"))), fmt(n["current_open"]) if n.get("current_open") is not None else "-",
             fmt(n["opened"]) if n.get("opened") is not None else "-",
             escape("%s to %s" % (loaderrors._hms(n.get("from")) or "?", loaderrors._hms(n.get("to")) or "?"))]
            for n in hs["nodes"]]
    return head + table(["data node", "http.current_open before the stop", "connections opened around the stop",
                         "poll window (UTC)"], rows)


def mf_html(mf: dict, href_prefix: str = "") -> str:
    """D-179: the failed OS-OPT segment merges of each round, per index, with the plain-words explanation; empty when
    no index had a failed merge."""
    if not mf:
        return ""
    out = ['<h4 id="%s">%s</h4><p class="note">G-21 reads the merge and segment stats of every loaded OS-OPT index '
           '(the primaries; one <code>merges.unreferenced_file_cleanups_performed</code> per failed merge) and never '
           'stops a round (D-179). Read %s. Nothing waits for OS-OPT merges before a query unit (G-04 checks the '
           'cluster health); the last column says whether the settle watch saw the merges finish before the round\'s first OS-OPT '
           'query unit started, both times counted from the index\'s last acknowledged write. The OS-OPT latency, '
           'throughput and storage figures of these rounds carry the marker <span class="warn">[merges failed]'
           '</span>, which links here.</p>' % (mergefail.ANCHOR, escape(mergefail.TITLE), escape(", ".join(
               sorted({"%s (%s, round %s)" % (v["reading"], v["evidence"], r) for r, v in mf.items()}))))]
    rws = []
    for r, rec in sorted(mf.items()):
        out.append('<p class="note"><b>Round %s.</b> %s</p>' % (r, escape(mergefail.explanation(r, rec))))
        rws += [[escape(c) for c in row] for row in mergefail.rows(r, rec)]
    out.append(table(mergefail.HEAD, rws))
    return "".join(out)


def sec_ingest(us, rounds, data, mf=None):
    rows, js, tr, itf = [], {}, [], []
    les = load_errors_of(us)
    earlier = earlier_load_errors_of(us)
    for s in SYS:
        d = {u["round"]: u["result"] for u in us if u["system"] == s}
        if not d:
            continue
        ur = {u["round"]: u for u in us if u["system"] == s}
        ok = _scored_rounds(us, s)
        rates = [d[r].get("rows_per_s") for r in rounds if r in d and r in ok]
        js[s] = {"rounds": {str(r): {**{k: d[r].get(k) for k in ("rows", "seconds", "rows_per_s",
                                                                 "all_targets_rows_per_s")},
                                     **({"groups": d[r]["groups"]} if d[r].get("groups") else {}),
                                     # D-437, D-448: only what the load's own records show applied; a request
                                     # that did not reach the load is kept apart
                                     **({"loader_override": applied_override(ur[r])} if applied_override(ur[r])
                                        else {}),
                                     **({"loader_override_not_applied": _na_json(override_state(ur[r]))}
                                        if (override_state(ur[r]) or {}).get("not_applied") else {}),
                                     # D-458: only for a job's own override (D-455); a rerun's has no such key
                                     **({"loader_override_source": "job"} if override_source(ur[r]) == "job"
                                        else {})}
                            for r in d},
                 "mean_rows_per_s": mean(rates), "spread": spread(rates)}
        rows.append([NAME[s]] + ["%s rows/s (%s rows in %s s; identity %s)%s" % (
            _f(d[r].get("rows_per_s"), 0), _f(d[r].get("rows"), 0), _f(d[r].get("seconds"), 0),
            "pass" if d[r].get("identity") and all(bool(x) for x in (d[r].get("identity") or {}).values())
            else "fail", (' <span class="warn">[%s]</span>' % escape(loaderrors.flag_text(_le_flag(les[(s, r)]))))
            if _le_flag(les.get((s, r))) else "") if r in d else "-" for r in rounds]
            + [_f(mean(rates), 0), _f(spread(rates), 2)])
        for r, lst in sorted(earlier.items()):          # D-427
            if r[0] == s:
                js[s].setdefault("load_errors_earlier", {})[str(r[1])] = [
                    {k: x[k] for k in ("targets", "evidence", "status", "attempt", "gates_failed", "started", "ended",
                                       "http_at_stop") if x.get(k) is not None} for x in lst]
        for r in sorted(d):
            le = les.get((s, r))
            if le:
                js[s].setdefault("load_errors", {})[str(r)] = {
                    "targets": le["targets"], "evidence": le["evidence"], "status": le["status"],
                    **({"http_at_stop": le["http_at_stop"]} if le.get("http_at_stop") else {}),
                    **({"with_retries": _le_flag(le)} if _le_flag(le) else {})}
        tim = {}
        udir = {u["round"]: u.get("dir") for u in us if u["system"] == s}
        for r in sorted(d):
            sj = (_rj(os.path.join(udir[r], "settle.json"), {}) or {}) if udir.get(r) else {}
            um = (_rj(os.path.join(udir[r], "manifest.json"), {}) or {}) if udir.get(r) else {}
            w_end = um.get("wall_end_ns") / 1e9 if _num(um.get("wall_end_ns")) else None
            for t, v in sorted((d[r].get("targets") or {}).items()):
                if v.get("item_failures") or v.get("item_retries"):           # D-169: OS-OPT bulk item failures
                    itf.append([NAME[s], r, escape(t), escape(", ".join("%s: %d" % kv for kv in
                                                                        sorted(v.get("item_failures").items()))),
                                _f(v.get("item_retries"), 0), _f(v.get("items_failed"), 0),
                                escape(v.get("item_failure_reason") or "")])
                    js[s].setdefault("item_failures", {}).setdefault(str(r), {})[t] = {
                        k: v.get(k) for k in ("item_failures", "item_retries", "items_failed",
                                              "item_failure_reason")}
                tq, ts = _timing(v, "time_to_queryable_s", "note"), _timing(v, "time_to_settled_s", "settled_note")
                # D-226: what each time is: the settle watch starts at the load unit's end, so a target settled at its
                # first two polls has as its time the gap from its last write to the watch's start; the queryable
                # poll that found the full count at once gives only an upper bound
                began = round(w_end - v["last_ack_wall"], 3) if w_end and _num(v.get("last_ack_wall")) else None
                pol = _num(sj.get("poll_s")) or 5.0
                st_v = _num(v.get("time_to_settled_s"))
                measured = None if began is None or st_v is None else bool(st_v > began + pol / 2)
                if measured is False:
                    ts = "settled before the watch began (it began at the load unit's end, %s s after the last write)" % _f(
                        began, 0)   # D-265: derived from the unit's end and the last write, both recorded
                if v.get("queryable_polls") == 1 and _num(v.get("time_to_queryable_s")) is not None:
                    tq = "queryable by the first poll, %s s after the last write (upper bound)" % _f(
                        v["time_to_queryable_s"])
                if ts.startswith("not settled after") and _num(sj.get("max_s")):   # D-221: where N comes from
                    # D-247: N is the engine's own note in settle.json, not a sum the report makes
                    ts += " (settle.json, the engine's record, counted from its last acknowledged write; the settle " \
                          "watch stopped at its %s s limit)" % (
                        _f(sj["max_s"], 0))
                if "time_to_queryable_s" in v or "time_to_settled_s" in v:
                    tim.setdefault(str(r), {})[t] = {"time_to_queryable_s": v.get("time_to_queryable_s"),
                                                     "time_to_settled_s": v.get("time_to_settled_s"),
                                                     "note": v.get("settled_note") or v.get("note")}
                    # D-221: a target the settle watch left unsettled: the watch's limit (settle.json), since its
                    # "not settled after N s" counts from the target's last acknowledged write, not the watch start
                    if str(tim[str(r)][t]["note"] or "").startswith("not settled") and _num(sj.get("max_s")):
                        tim[str(r)][t].update(watch_max_s=sj["max_s"], watch_poll_s=sj.get("poll_s"))
                    if began is not None:                # D-226
                        tim[str(r)][t].update(watch_began_s=began, settled_measured=measured)
                    if v.get("queryable_polls") is not None:
                        tim[str(r)][t]["queryable_polls"] = v.get("queryable_polls")
                tfl = next((x.get("flag") for k, x in ((les.get((s, r)) or {}).get("targets") or {}).items()
                            if loaderrors._short(k) == t and x.get("flag")), None)
                tr.append([NAME[s], r, escape(t), _f(v.get("rows"), 0), _f(v.get("rows_per_s"), 0) + (
                    ' <span class="warn">[with retries]</span>' if tfl else ""),
                           _f(v.get("mb_per_s")), escape(tq), escape(ts), _f(v.get("errors"), 0),
                           _f(v.get("rejected"), 0)])
        js[s]["timings"] = tim or NOT_MEASURED
    data["TC-ING-01"] = js
    return (viz.ingest(js) + table(["system"] + _round_cols(rounds) + ["mean rows/s", "spread"], rows) + "<h4>Per target</h4>"
            + '<p class="note">Time to queryable: from the last acknowledged write until the row count equals the '
              'manifest (OS-OPT before the forced refresh), polled every second once the unit\'s whole load has ended, '
              'so a target that already had its full count at the first poll shows an upper bound (D-226). Time to '
              'settled: until no merge runs on the target and its segment (OS-OPT) or part (CH) count is stable over '
              'two polls 5 s apart; the watch starts when the load unit ends, so a target already settled then shows '
              '"settled before the watch began" with how long after its last write the watch began.</p>'
            + table(["system", "round", "target", "rows", "rows/s", "MB/s", "time to queryable s", "time to settled s",
                     "errors", "429"], tr)
            + (("<h4>Bulk item failures</h4>" + '<p class="note">Failed bulk items by status and error type (every '
                'failure, re-sent or not), the items re-sent after a transient failure, the items that still failed '
                '(errors above) and the first reason, without values (D-169).</p>'
                + table(["system", "round", "target", "failed items by status and type", "re-sent", "still failed",
                         "first reason"], itf)) if itf and not les else "")
            + le_html(les, earlier=earlier, overrides={(u["system"], u["round"]): applied_override(u) for u in us
                                                       if applied_override(u)}, not_applied=not_applied_of(us),
                      job=job_overrides(us))
            + mf_html(merge_failures_of(us) if mf is None else mf))


NOT_MEASURED = "not measured in this campaign"
MF_SECS = {"TC-SER-01", "TC-SER-02", "TC-STO-01"}          # sections that mark their OS-OPT figures (D-179)


def _timing(v: dict, key: str, note_key: str) -> str:
    """A TC-ING-01 time of one target: the seconds, the reason it has none, or "not measured" (older records)."""
    if key not in v:
        return NOT_MEASURED
    if v.get(key) is None:
        return str(v.get(note_key) or "not measured")
    return _f(v.get(key))


def sec_storage(us, rounds, data, mf=None):
    from ..loaders.sizes import os_counted
    per = {}
    for u in us:
        for t, v in ((u["result"] or {}).get("targets") or {}).items():
            # D-467: an OS-OPT size is its live segments (the record's own `bytes` is the store)
            per.setdefault((u["system"], t), {})[u["round"]] = os_counted(v) if u["system"] == "os" else (v or {})
    rows, js = [], {}
    for (s, t), d in sorted(per.items()):
        ok = _scored_rounds(us, s)
        bpr = [d[r].get("bytes_per_row") for r in rounds if r in d and r in ok]
        js["%s/%s" % (s, t)] = {"rounds": {str(r): {"gb": _gb(d[r].get("bytes")), "bytes_per_row":
                                                    d[r].get("bytes_per_row"), "ratio_vs_parquet":
                                                    d[r].get("ratio_vs_parquet")} for r in d},
                                "mean_bytes_per_row": mean(bpr), "spread": spread(bpr)}
        rows.append([NAME.get(s, s), escape(t)] + ["%s GB, %s B/row, %s x Parquet%s" % (
            _f(_gb(d[r].get("bytes")), 2), _f(d[r].get("bytes_per_row")), _f(d[r].get("ratio_vs_parquet"), 2),
            _mk(mf, s, r)) if r in d else "-" for r in rounds]
            + [_f(mean(bpr)) + _mk_merged(mf, s, [r for r in rounds if r in d and r in ok]), _f(spread(bpr), 2)])
    from . import storage as sto
    sm = sto.summarize(us)
    if sm:
        js["summary"] = sm
    data["TC-STO-01"] = js
    head = ""
    if sm:
        head = ('<p class="note">Read-only, after every target settled (or at the settle limit, said per target): '
                'the engine\'s own statistics in exact bytes (OS-OPT <code>_cat/indices</code>, <code>_stats</code>, '
                '<code>_cat/segments</code>, <code>_cat/allocation</code>; CH <code>system.parts</code> and '
                '<code>system.tables</code> on every node), the row counts the queries see, and the Parquet files '
                'of the dataset. GB is decimal (10^9 bytes); the exact bytes are in campaign-report.json '
                '(<code>tests.per_test["TC-STO-01"].summary</code>).</p>'
                + sto.html(sm, table, mark=lambda r: _mk(mf, "os", r)))
    return head + viz.storage(js) + table(["system", "target"] + _round_cols(rounds) + ["mean bytes/row", "spread"],
                                          rows)


def sec_probe(us, rounds, data):
    rows, js = [], {}
    for s in SYS:
        d = {u["round"]: u for u in us if u["system"] == s}
        if not d:
            continue
        ok = _scored_rounds(us, s)
        rate = [((d[r]["result"] or {}).get("reading") or {}).get("max_rate_at_slo") for r in rounds
                if r in d and r in ok]
        js[s] = {"rounds": {str(r): {"max_rate_at_slo": ((d[r]["result"] or {}).get("reading") or {}).get(
            "max_rate_at_slo"), "stop_reason": (d[r]["result"] or {}).get("stop_reason"), "status": d[r]["status"],
            "slo_p99_ms": (d[r]["result"] or {}).get("slo_p99_ms"), "steps": viz.sweep_points(d[r]["result"])}
            for r in d}, "geomean": geo(rate), "spread": spread(rate)}
        rows.append([NAME[s]] + ["%s req/s at p99 <= %s ms; stopped by %s (%s)" % (
            _f(((d[r]["result"] or {}).get("reading") or {}).get("max_rate_at_slo")),
            _f((d[r]["result"] or {}).get("slo_p99_ms"), 0), escape(str((d[r]["result"] or {}).get("stop_reason"))),
            status_span(d[r]["status"])) if r in d else "-" for r in rounds] + [_f(geo(rate)), _f(spread(rate), 2)])
    q = next((((u["result"] or {}).get("query")) for u in us if (u["result"] or {}).get("query")), None)
    data["SAT-PROBE"] = js
    sj = {s: {r: {"knee_rps": v["max_rate_at_slo"], "slo_p99_ms": v["slo_p99_ms"], "steps": v["steps"],
                  "status": v["status"]} for r, v in js[s]["rounds"].items()} for s in js}
    return ('<p class="note">One light query (%s), open-loop, the rate doubled every short step until the system '
            'saturates: the highest rate that met the probe\'s p99 target, and what stopped it.</p>' % escape(str(q))
            + viz.sweep("SAT-PROBE", sj, rounds) + table(["system"] + _round_cols(rounds) + ["geomean req/s", "spread"], rows))


def sec_cal(us, rounds, data):
    rows, js = [], {}
    for s in SYS:
        d = {u["round"]: u["result"] for u in us if u["system"] == s}
        if not d:
            continue
        ok = _scored_rounds(us, s)
        p50 = [(d[r].get("noop") or {}).get("p50") for r in rounds if r in d and r in ok]
        js[s] = {"rounds": {str(r): {k: (d[r].get("noop") or {}).get(k) for k in ("p50", "p90", "p99", "n")} | {
            "agree": d[r].get("agree")} for r in d}, "geomean_p50": geo(p50), "spread": spread(p50)}
        for r in d:
            if d[r].get("noop_fresh"):
                js[s]["rounds"][str(r)]["fresh"] = {k: (d[r]["noop_fresh"] or {}).get(k) for k in ("p50", "p99", "n")}
                js[s]["rounds"][str(r)]["fresh_connect_p50"] = (d[r].get("noop_fresh_connect") or {}).get("p50")
        rows.append([NAME[s]] + ["%s / %s ms (n=%s); %s; cross-check %s" % (
            _f((d[r].get("noop") or {}).get("p50"), 2), _f((d[r].get("noop") or {}).get("p99"), 2),
            (d[r].get("noop") or {}).get("n"), ("new connection %s / %s ms (n=%s, connect p50 %s ms)" % (
                _f(d[r]["noop_fresh"].get("p50"), 2), _f(d[r]["noop_fresh"].get("p99"), 2), d[r]["noop_fresh"].get("n"),
                _f((d[r].get("noop_fresh_connect") or {}).get("p50"), 2)) if d[r].get("noop_fresh")
                else "new connection: " + NOT_MEASURED), "agrees" if d[r].get("agree") else "differs")
            if r in d else "-" for r in rounds] + [_f(geo(p50), 2), _f(spread(p50), 2)])
    data["TC-CAL-01"] = js
    return ('<p class="note">No-op round trip (p50 / p99) on a pooled connection, the same no-op on a new connection '
            '(TCP connect and TLS handshake: the cost a request pays when it opens a connection) and the cross-check '
            'of driver timing against an independent client: the floor under every latency in this report.</p>'
            + table(["system"] + _round_cols(rounds) + ["geomean p50 ms", "spread"], rows))


def sec_floor(us, rounds, data):
    """TC-CAL-02 (D-181, unscored): every kind per system and round, and the differences between kinds."""
    from . import floor
    res = {(u["system"], u["round"]): u["result"] for u in us if u.get("result") and u["system"] in SYS}
    data["TC-CAL-02"] = floor.summary(res)
    return floor.section(res, NAME)


def _env_summary(tid, res):
    """Key readings of a qualification unit, without host names, instance ids or images."""
    ev = (res or {}).get("evidence") or {}
    if tid == "TC-ENV-01":
        a = ev.get("audits") or {}
        cpu = sorted({str((x or {}).get("cpu_model")) for x in a.values()})
        ty = sorted({str((x or {}).get("instance_type")) for x in a.values()})
        azs = sorted({str((x or {}).get("az_id")) for x in a.values()})
        return "%d hosts (ClickHouse nodes and clients); types %s; CPU %s; AZ %s" % (len(a), "/".join(ty), "/".join(cpu), "/".join(azs)), None
    if tid == "TC-ENV-02":
        n = ev.get("nodes") or {}
        sr = [((x or {}).get("seqread") or {}).get("mib_s") for x in n.values()]
        rr = [((x or {}).get("randread") or {}).get("iops") for x in n.values()]
        ok = all((ev.get("checks") or {}).values()) if ev.get("checks") else None
        return "min seq read %s MiB/s, min rand read %s IOPS over %d nodes; checks %s" % (
            _f(min([x for x in sr if _num(x) is not None], default=None), 0),
            _f(min([x for x in rr if _num(x) is not None], default=None), 0), len(n),
            "all pass" if ok else "see the round report"), min([x for x in sr if _num(x) is not None], default=None)
    if tid == "TC-ENV-03":
        n = ev.get("nodes") or {}
        g = [min(_num((x or {}).get("sent_gbps")) or 0, _num((x or {}).get("received_gbps")) or 0) for x in n.values()]
        rt = sum(int((x or {}).get("retransmits") or 0) for x in n.values())
        return "min %s Gbit/s per node, %d retransmits, %d nodes" % (_f(min(g, default=None), 2), rt, len(n)), \
            min(g, default=None)
    if tid == "TC-ENV-04":
        n = ev.get("nodes") or {}
        tn = [(x or {}).get("tn") for x in n.values()]
        return "multi-thread score mean %s over %d nodes; %d move candidates" % (
            _f(mean(tn), 0), len(n), len(ev.get("move_candidates") or [])), mean(tn)
    return str((res or {}).get("status")), None


def sec_env(tid, us, rounds, data):
    rows, vals = [], {}
    for u in sorted(us, key=lambda x: (x["system"], x["round"])):
        txt, v = _env_summary(tid, u["result"])
        q = (u["result"] or {}).get("qualified", (u["result"] or {}).get("pass"))
        vals[u["round"]] = v
        rows.append([u["round"], NAME.get(u["system"], u["system"]), status_span(u["status"]),
                     "qualified" if q else status_span("fail") if q is not None else "-", escape(txt)])
    v = [vals[r] for r in rounds if r in vals]
    data[tid] = {"rounds": {str(r): vals[r] for r in vals}, "spread": spread(v)}
    return table(["round", "system", "status", "outcome", "reading"], rows) + (
        '<p class="note">Between-stack spread of the reading above: %s.</p>' % _f(spread(v), 3) if spread(v) else "")


def sec_compat(us, rounds, data):
    rows, js = [], {}
    for u in sorted(us, key=lambda x: (x["system"], x["round"])):
        r = u["result"] or {}
        g = r.get("gates") or {}
        gs = ", ".join("%s %s" % (k, (v.get("status") if isinstance(v, dict) else v)) for k, v in sorted(g.items()))
        js.setdefault(u["system"], {})[str(u["round"])] = {"status": r.get("status"), "parsed": r.get("parsed"),
                                                           "deferred": len(r.get("deferred") or []),
                                                           "blocked_by": len(r.get("blocked_by") or []),
                                                           "parse_failures": len(r.get("parse_failures") or [])}
        rows.append([u["round"], NAME.get(u["system"], u["system"]), status_span(u["status"]), _f(r.get("parsed"), 0),
                     len(r.get("parse_failures") or []), len(r.get("blocked_by") or []),
                     len(r.get("deferred") or []), escape(gs[:300])])
    data["COMPAT"] = js
    return table(["round", "system", "status", "queries parsed", "parse failures", "blocked", "deferred to the run",
                  "gates"], rows)


def sec_val(tid, us, rounds, data):
    rows, js = [], {}
    for u in sorted(us, key=lambda x: x["round"]):
        r = u["result"] or {}
        c = r.get("counts") or {}
        js[str(u["round"])] = {"counts": c, "scored": len(r.get("scored") or []), "attempt": u["current"],
                               "run": u["run"]}
        # D-209: how many queries the unit checked, and which query had which outcome (its validation.json)
        if _num(r.get("queries")) is not None:
            js[str(u["round"])]["checked"] = int(r["queries"])
        vs = ((_rj(os.path.join(u["dir"], "validation.json"), {}) or {}).get("summary") or {}) if u.get("dir") else {}
        if vs:
            js[str(u["round"])]["by_outcome"] = {o: sorted((q for q, p in vs.items() if (p or {}).get("outcome") == o),
                                                         key=_qkey) for o in ("mismatch", "error", "approx")}
        rows.append([u["round"], escape(u["run"]), "a%s" % u["current"], status_span(u["status"]),
                     escape(", ".join("%s %s" % (k, v) for k, v in sorted(c.items()))), len(r.get("scored") or []),
                     len(r.get("excluded") or [])])
    data[tid] = js
    return ('<p class="note">Outcome counts per round; per query and literal set in <a href="#validity">Validity: '
            'answer checks</a>.</p>' + table(["round", "run", "attempt", "status", "outcomes", "scored", "excluded"],
                                              rows))


def sec_cap(us, rounds, data):
    rows, js = [], {}
    for u in us:
        cnt = {}
        for x in (u["result"] or {}).get("rows") or []:
            k = "%s/%s" % (x.get("kind"), x.get("status"))
            cnt[k] = cnt.get(k, 0) + 1
        js[str(u["round"])] = cnt
        rows.append([u["round"], status_span(u["status"]), escape(", ".join("%s %d" % kv for kv in sorted(cnt.items())))])
    data["TC-CAP-01"] = js
    return ('<p class="note">Listed, not timed; the rows are in the round\'s own report.</p>'
            + table(["round", "status", "rows by kind/status"], rows))


def aa_failures(us) -> list:
    """D-451: TC-AA-01's failed timed executions, one line per round, system and query, from each unit's G-07 values
    (obench.serialfail.by_query: count, kinds, HTTP statuses, the engine's reason)."""
    out = []
    for u in sorted(us, key=lambda x: (x["round"], x["system"])):
        gl = _rj(os.path.join(u["dir"], "gates.json"), []) if u.get("dir") else []
        gl = gl if isinstance(gl, list) else (gl or {}).get("gates") or []
        g7 = next((g for g in gl if isinstance(g, dict) and g.get("gate") == "G-07"), None) or {}
        bq = (g7.get("values") or {}).get("by_query") or {}
        for q in sorted(bq, key=lambda x: (len(x), x)):
            e = bq[q] or {}
            if not e.get("failed"):
                continue
            out.append("round %s %s %s: %d of %d timed executions failed (%s)%s%s" % (
                u["round"], NAME.get(u["system"], u["system"]), q, e["failed"], e.get("total") or 0,
                ", ".join("%s %d" % kv for kv in sorted((e.get("kinds") or {}).items())),
                ("; HTTP " + ", ".join(str(h) for h in e.get("http") or [])) if e.get("http") else "",
                ("; " + "; ".join(e.get("reasons") or [])) if e.get("reasons") else ""))
    return out


def sec_generic(tid, us, rounds, data):
    rows = []
    for u in sorted(us, key=lambda x: (x["system"], x["round"])):
        r = u["result"] or {}
        sc = ", ".join("%s %s" % (k, _f(v) if _num(v) is not None else escape(str(v))[:40])
                       for k, v in sorted(r.items()) if not isinstance(v, (dict, list)) and k != "traceback")[:300]
        rows.append([u["round"], NAME.get(u["system"], u["system"]), _ust(u), sc])
    data[tid] = {"units": len(us)}
    fails = ""
    if tid == "TC-AA-01":
        fl = aa_failures(us)
        if fl:
            data[tid]["failed"] = fl
            fails = ('<div class="warn"><b>Failed timed executions (D-451)</b>: a result of the engine; the drift '
                     'reads only the answered executions.<ul>%s</ul></div>' % "".join("<li>%s</li>" % escape(x)
                                                                                    for x in fl))
    return fails + chart_generic(tid, us, data) + table(["round", "system", "status", "values"], rows)


STEP_CHARTS = {   # test: (points from a result, x label, y label, log x, target key, caption)
    "TC-DSH-01": (viz.pts_dsh, "concurrent dashboard users", "p99 ms", True, "target_p99_ms",
                  "Panel-refresh p99 against concurrent users (ms, log scale); outline: a later round."),
    "TC-ALR-01": (viz.pts_alr, "alert rules", "p99 ms", True, "target_p99_ms",
                  "Rule evaluation p99 against the number of rules (ms, log scale); outline: a later round."),
    "TC-ISO-01": (viz.pts_iso, "concurrent heavy streams", "p99 ms", False, None,
                  "Light-query p99 at the same rate with 0, 1 and 4 heavy query streams beside it (ms, log scale)."),
}


def _pts_json(pts_by):
    out = {}
    for (s, r), pts in pts_by.items():
        out.setdefault(s, {})[r] = [[p["x"], p["y"]] for p in pts]
    return out


def _verdicts(us) -> str:
    """The verdict of every unit a chart draws, a re-derived one with its rule and the run-time verdict."""
    out = []
    for u in sorted(us, key=lambda x: (x["round"], x["system"] != "os")):
        rd = u.get("rederived")
        out.append("%s round %s %s%s" % (NAME.get(u["system"], u["system"]), u["round"], u["status"], (
            " (%s; run time: %s)" % (rd.get("tag") or "re-derived", u.get("engine_status"))) if rd else ""))
    return '<p class="cap">Verdicts: %s.</p>' % escape("; ".join(out)) if out else ""


def chart_generic(tid, us, data) -> str:
    """The chart of a test without its own table block (and the verdict of each unit it draws); the plotted points
    go into the test's JSON."""
    h = _chart_generic(tid, us, data)
    return h + _verdicts(us) if h else ""


def _chart_generic(tid, us, data) -> str:
    if tid in STEP_CHARTS:
        fn, xl, yl, lx, tk, cap = STEP_CHARTS[tid]
        pts_by = viz.rows_from(us, fn)
        if not pts_by:
            return ""
        tgt = next((_num((u["result"] or {}).get(tk)) for u in us if tk and _num((u["result"] or {}).get(tk))), None)
        data[tid]["points"] = _pts_json(pts_by)
        return viz.steps_xy(tid, pts_by, xl, yl, target=tgt, logx=lx, caption=cap)
    if tid == "TC-WIN-01":
        pq = viz.win_points(us)
        data[tid]["points"] = {q: _pts_json(v) for q, v in pq.items()}
        if not any("windows" in (u["result"] or {}) for u in us):    # a record before D-297: the charts only
            return viz.window(pq)
        cells = win_cells(us)
        data[tid]["cells"] = cells
        return viz.window(pq) + win_html(cells)
    fn = {"TC-FRS-01": viz.freshness, "TC-MIX-01": viz.mix, "TC-CON-05": viz.con05}.get(tid) or (
        viz.hold if tid.startswith("TC-HOLD-01") else viz.peak if tid.startswith("TC-PEAK-01") else None)
    if fn is None:
        return ""
    html, js = fn(us)
    if js:
        data.setdefault(tid, {})["points"] = js
    return html


def win_cells(us) -> dict:
    """TC-WIN-01: {windows, warmup, iters, rounds: {round: {query: {window: {os, ch, os_vs_ch, problems}}}},
    problems}: per system the median of the timed executions (ms), their count, the failed executions and the skip
    reason, and the ratio to the shortest window; OS-OPT / CH only where both cells are complete. Every failed or
    skipped cell is named in `problems` (shown in both views)."""
    out = {"windows": [], "warmup": None, "iters": None, "rounds": {}, "problems": []}
    for u in sorted(us, key=lambda x: (x["round"], x["system"])):
        r = u["result"] or {}
        k = "os" if u["system"] == "os" else "ch"
        wins = r.get("windows") or list(viz.WINDOWS)
        out["windows"] = out["windows"] or wins
        out["warmup"] = r.get("warmup", out["warmup"])
        out["iters"] = r.get("iters", out["iters"])
        if u.get("status") not in ("done", "ok", None):
            out["problems"].append("round %s %s: unit %s" % (u["round"], NAME.get(k, k), u.get("status")))
        for q, d in (r.get("queries") or {}).items():
            for w, c in (d or {}).items():
                sm = c.get("summary") or {}
                fl = c.get("failed") or []
                complete = c.get("complete", not c.get("skipped") and bool(sm.get("n")))
                e = out["rounds"].setdefault(str(u["round"]), {}).setdefault(q, {}).setdefault(w, {"problems": []})
                e[k] = {"median_ms": sm.get("median"), "n": sm.get("n", 0), "complete": complete,
                        "ratio_to_first": c.get("ratio_to_first"), "skipped": c.get("skipped"),
                        "failed": len(fl), "timeouts": c.get("timeouts", 0)}
                if c.get("skipped"):
                    e["problems"].append("%s skipped: %s" % (NAME.get(k, k), c["skipped"]))
                if fl:
                    st = sorted({f.get("status") for f in fl})
                    e["problems"].append("%s %d failed execution%s (%s)" % (NAME.get(k, k), len(fl),
                                                                           "" if len(fl) == 1 else "s", ", ".join(st)))
                elif not complete and not c.get("skipped"):
                    e["problems"].append("%s incomplete (%s timed executions)" % (NAME.get(k, k), sm.get("n", 0)))
    for rnd, qs in out["rounds"].items():
        for q, ws in qs.items():
            for w, e in ws.items():
                o, h = e.get("os") or {}, e.get("ch") or {}
                e["os_vs_ch"] = (o["median_ms"] / h["median_ms"]) if (o.get("complete") and h.get("complete")
                                                                      and o.get("median_ms") and h.get("median_ms")) else None
                for k in ("os", "ch"):
                    if k not in e:
                        e["problems"].append("%s not run" % NAME[k])
                out["problems"] += ["round %s %s %s: %s" % (rnd, q, w, x) for x in e["problems"]]
    return out


def win_html(cells: dict) -> str:
    if not cells.get("rounds"):
        return ""
    out = []
    if cells.get("problems"):
        out.append('<div class="warn"><b>Failed or skipped cells</b><ul>%s</ul></div>'
                   % "".join("<li>%s</li>" % escape(x) for x in cells["problems"]))
    for rnd, qs in sorted(cells["rounds"].items()):
        rows = []
        for q in sorted(qs, key=lambda x: (len(x), x)):
            for w in cells["windows"]:
                e = qs[q].get(w) or {}
                o, h = e.get("os") or {}, e.get("ch") or {}
                rows.append([escape(q), escape(w), _f(o.get("median_ms")), _f(h.get("median_ms")),
                             _f(e.get("os_vs_ch"), 2), _f(o.get("ratio_to_first"), 2), _f(h.get("ratio_to_first"), 2),
                             "%s / %s" % (o.get("n", "-"), h.get("n", "-")), escape("; ".join(e.get("problems") or []))])
        out.append("<h4>Round %s</h4>" % escape(str(rnd)) + table(
            ["query", "window", "OS-OPT median ms", "CH median ms", "OS-OPT / CH", "OS-OPT x shortest",
             "CH x shortest", "timed executions OS-OPT / CH", "failed or skipped"], rows))
    return ('<p class="note">Median of the timed executions per cell (%s warm-up and %s timed, each on a window of '
            'its own, D-94); a ratio only where both cells are complete; a cell whose warm-up answer reaches the '
            'result cap is skipped.</p>' % (cells.get("warmup"), cells.get("iters")) + "".join(out))


THROUGHPUT = ("TC-CON-04", "TC-HOLD-01", "TC-PEAK-01", "TC-CON-05")


# ---------------------------------------------------------------------------------------------- the whole
def _ust(u) -> str:
    """A unit's status; a D-77 verdict re-derived offline (H-30) is shown with the engine's beside it."""
    rd = u.get("rederived")
    if not rd:
        return status_span(u["status"])
    return '%s <span class="note">%s; engine: %s</span>' % (status_span(rd["status"]),
                                                            escape(str(rd.get("tag") or "re-derived (H-30)")),
                                                            escape(str(u.get("engine_status"))))


def sec_sweep(us, rounds, data, mf=None):
    """TC-CON-01..03 (and other sweeps without their own block): per round and system the knee at the target, the
    step above it with every sample's p99, the saturation verdict (re-derived when H-30 changed it), the status."""
    rows, js, floors = [], {}, []
    drain = any("drain_s" in x for u in us for x in (u["result"] or {}).get("steps") or [])
    for u in sorted(us, key=lambda x: (x["system"], x["round"])):
        r = u["result"] or {}
        rd = u.get("rederived") or {}
        k93 = (u.get("d93") or {}).get("knee")
        sat = r.get("saturation") or {}
        rate = k93["knee_rps"] if k93 else (r.get("reading") or {}).get("max_rate_at_slo")
        knee_txt = escape(k93["text"]) if k93 else _f(rate)
        if _num(rate) is None or rate <= 0:      # no step met the target: no knee (never a rate of 0)
            knee_txt = "no knee"
            floors.append(_floor_note(u, r))
        above = rd.get("step_above") or sat.get("step_above")
        samples = rd.get("step_above_sample_p99_ms") or [x.get("p99_ms") for x in r.get("steps") or []
                                                          if x.get("step") == above]
        js.setdefault(u["system"], {})[str(u["round"])] = {
            "knee_rps": rate, "slo_p99_ms": r.get("slo_p99_ms"), "step_above": above, "step_above_p99_ms": samples,
            "label": k93["label"] if k93 else (rd.get("label") or sat.get("label")), "engine_label": sat.get("label"),
            "status": rd.get("status") or u["status"], "engine_status": u.get("engine_status") or u["status"],
            "tag": rd.get("tag") or (("re-derived (D-93)" if k93 else "re-derived (H-30)") if rd or k93 else None),
            "first_saturated": (r.get("search") or {}).get("first_saturated_step"),
            "mix_p99_ms": (r.get("knee_target") or {}).get("mix_p99_ms"), "steps": viz.sweep_points(r)}
        if k93:
            js[u["system"]][str(u["round"])].update(knee_lower_bound=True, engine_knee_rps=k93.get("engine_knee_rps"))
        if drain:
            js[u["system"]][str(u["round"])]["drain"] = [{"step": x.get("step"), "drain_s": x.get("drain_s"),
                                                          "drain_capped": bool(x.get("drain_capped"))}
                                                         for x in r.get("steps") or [] if "drain_s" in x]
        lab = escape(str(k93["label"] if k93 else (rd.get("label") or sat.get("label") or "-")))
        if k93:
            lab += ' <span class="note">re-derived (D-93, tool limit); engine: knee %s req/s, %s</span>' % (
                _f(k93.get("engine_knee_rps")), escape(str(sat.get("label"))))
        elif rd and rd.get("label") is not None:
            lab += ' <span class="note">%s; engine: %s</span>' % (escape(str(rd.get("tag") or "re-derived (H-30)")),
                                                                 escape(str(sat.get("label"))))
        row = [u["round"], NAME.get(u["system"], u["system"]), _ust(u), knee_txt + _mk(mf, u["system"], u["round"]),
               _f(r.get("slo_p99_ms"), 0),
               escape(str(above or "-")), ", ".join(_f(x, 0) for x in samples) or "-", lab]
        if drain:
            ds = [x for x in r.get("steps") or [] if "drain_s" in x]
            row.append("%s s max, %d capped" % (_f(max(float(x.get("drain_s") or 0) for x in ds)), sum(
                1 for x in ds if x.get("drain_capped"))) if ds else "-")
        rows.append(row)
    for s_ in SYS:
        ok = _scored_rounds(us, s_)
        v = [js.get(s_, {}).get(str(r), {}).get("knee_rps") for r in rounds if r in ok]
        if any(x for x in v):
            js.setdefault(s_, {})["merged"] = {"geomean_knee_rps": geo(v), "spread": spread(v)}
            if any(js[s_].get(str(r), {}).get("knee_lower_bound") for r in rounds):
                js[s_]["merged"]["lower_bound"] = True
            rows.append([u_ for u_ in ["merged", NAME[s_], "", "%s%s (geomean)%s" % (
                "at least " if js[s_]["merged"].get("lower_bound") else "", _f(geo(v)),
                _mk_merged(mf, s_, [r for r in rounds if r in ok])), "", "", "",
                "spread %s" % _f(spread(v), 2)]] + ([""] if drain else []))
    data.setdefault("sweeps", {})[us[0]["test"] if us else "?"] = js
    return (viz.sweep(us[0]["test"] if us else "?", js, rounds) + '<p class="note">Knee: the highest rate whose p99 met the target with errors under the limit; step above: '
            'the next step up, with the p99 of each of its samples (first run and knee repeats). D-77 judges the step '
            'above from all its samples, the median rule of the reading (H-30). "At least X (tool limit)": D-93, the '
            'knee step or the step above it had a full in-flight cap while it met the target or while the cap held '
            'fewer requests than rate x target, so the knee is a lower bound.%s</p>' % (
                " Drain: the wait before each step until neither system ran a query of the previous step (at most "
                "300 s; capped: the wait reached 300 s)." if drain else "")
            + table(["round", "system", "status", "knee req/s", "target p99 ms", "step above", "its p99 ms per sample",
                     "saturation"] + (["drain wait"] if drain else []), rows)
            + ('<p class="note">No knee: %s.</p>' % "; ".join(floors) if floors else ""))


def _floor_note(u, r) -> str:
    """Why a sweep has no knee: no step met the target; when one query alone is slower than the target at the
    lowest step, that query is the floor (its median and maximum from the request records)."""
    from .mmix import query_floor
    slo = _num(r.get("slo_p99_ms"))
    fl = query_floor(u.get("dir"), r, float(slo or 0)) if slo else None
    head = "%s round %s: no rate met p99 &lt;= %s ms" % (NAME.get(u["system"], u["system"]), u["round"], _f(slo, 0))
    if fl and fl.get("over"):
        q = fl["slowest"][0]
        return head + (", the floor is query %s alone (p50 %s ms, max %s ms at the lowest step, %s req/s)" % (
            escape(q["qid"]), _f(q["p50_ms"], 0), _f(q["max_ms"], 0), _f(fl["offered_rps"])))
    if fl:
        return head + " (lowest step %s: p99 %s ms)" % (escape(str(fl["step"])), _f(fl.get("step_p99_ms"), 0))
    return head


def build(run_paths, post_paths=(), val_paths=(), out_dir=None, root=None, method=None, overlay=None,
          rerender=False, built_dir=None) -> dict:
    """{sections: [(anchor, title, html)], panels: html, data: {...}}; copies the round reports into out_dir.
    rerender: render each round report again from its run folder with this code (rerender_round) instead of
    copying the archived one. built_dir: see read_run."""
    from .. import catalog
    root = root or catalog.REPO_ROOT
    mains = [read_run(p, built_dir) for p in run_paths]
    posts = [read_run(p) for p in post_paths or []]
    vals = [read_run(p) for p in val_paths or []]
    by_main = {}
    for m in mains:
        by_main[m["id"]] = m
    def owner(r):
        return next((m["id"] for m in mains if r["id"].startswith(m["id"] + "-")), None)
    # superseded post-plan runs next to a main run (read-only): e.g. <main>-tp with SUPERSEDED.json
    sibs = []
    for m in mains:
        parent = os.path.dirname(m["path"].rstrip("/"))
        known = {x["id"] for x in posts + vals}
        for d in sorted(os.listdir(parent)) if os.path.isdir(parent) else []:
            if d.startswith(m["id"] + "-") and d not in known and os.path.exists(os.path.join(parent, d,
                                                                                              "SUPERSEDED.json")):
                sibs.append(read_run(os.path.join(parent, d)))
    name = str(((mains[0]["lock"].get("plan") or {}).get("name")) if mains else "")
    mine, full, keep = plan_tests(root, name)
    purpose = purpose_rows(root)
    # current unit per (main run, test, system): main < superseded siblings < posts (given order) < vals
    order = mains + sibs + posts + vals
    seq = {}
    for r in order:
        mid = r["id"] if r in mains else owner(r)
        for u in r["units"].values():
            seq.setdefault((mid, u["test"], u["system"]), []).append(dict(u, run=r["id"], main=mid,
                                                                          role=role_of(mid or "", r["id"])))
    rnd = {m["id"]: (min([u["round"] for u in m["units"].values()]) if m["units"] else i + 1)
           for i, m in enumerate(mains)}
    sib_ids = {x["id"] for x in sibs}
    current, superseded = [], []
    for k, lst in seq.items():
        cur = next((x for x in reversed(lst) if x["run"] not in sib_ids), None)   # a superseded run is never current
        if cur is None:
            continue
        current.append(dict(cur, round=rnd.get(k[0], cur["round"])))
        for x in lst:
            if x is cur:
                continue
            sib = next((y for y in sibs if y["id"] == x["run"]), None)
            superseded.append(dict(x, round=rnd.get(k[0], x["round"]), by=cur["run"], by_role=cur["role"],
                                   why=(sib["superseded"] or {}).get("reason") if sib else None))
    # H-30: a D-77 verdict re-derived offline (obench.rederive_d77) replaces the engine's status in this report; the
    # engine's status stays beside it
    from .. import rederive_d77
    ovi = rederive_d77.overlay_index(overlay)
    from . import toollimit
    d93 = toollimit.index(overlay)
    for u in current:
        rd = ovi.get((u["run"], u["unit"]))
        if rd:
            u.update(engine_status=u["status"], status=rd["status"], rederived=rd)
        if d93.get((u["run"], u["unit"])):
            u["d93"] = d93[(u["run"], u["unit"])]
    rounds = sorted(set(rnd.values()))
    ran = list(dict.fromkeys([t for t in (list(full) + list(mine)) if any(u["test"] == t for u in current)]
                             + [u["test"] for u in current]))
    data = {}
    mf = merge_failures_of(current)          # D-179: rounds whose OS-OPT indexes had failed segment merges
    blocks, panels, titles, methods = [], [], {}, {}
    secs = {"TC-SER-01": sec_serial, "TC-SER-02": sec_first, "TC-ING-01": sec_ingest, "TC-STO-01": sec_storage,
            "SAT-PROBE": sec_probe, "TC-CAL-01": sec_cal, "TC-CAL-02": sec_floor, "COMPAT": sec_compat,
            "TC-CAP-01": sec_cap}
    for tid in ran:
        us = [u for u in current if u["test"] == tid]
        title = (mine.get(tid) or full.get(tid) or {}).get("title") or other_titles(root).get(tid) or tid
        rr = sorted({u["round"] for u in us})
        if tid in THROUGHPUT:
            body = ('<p class="note">Current attempts (runs: %s); the superseded attempts are listed in '
                    '<a href="#attempts">Reruns, attempts and superseded runs</a>.</p>' % escape(", ".join(
                        sorted({u["run"] for u in us}))))
            if us and all(u.get("type") == "sweep" for u in us):
                body += sec_sweep(us, rr, data, mf=mf)
            else:
                data.setdefault(tid, {})
                body += chart_generic(tid, us, data)
        elif tid in secs:
            body = secs[tid](us, rr, data, mf=mf) if tid in MF_SECS or tid == "TC-ING-01" else secs[tid](us, rr, data)
            if tid == "TC-STO-01" and append_only_loads(current):      # D-446: what an append-only index stores
                data.setdefault(tid, {})["append_only"] = [[s, r] for s, r in append_only_loads(current)]
                jao = [[s, r] for s, r in append_only_loads(current) if (s, r) in job_overrides(current)]
                if jao:                                 # D-458: only when the setting is a job's own (D-455)
                    data[tid]["append_only_job"] = jao
                body = append_only_html(append_only_loads(current), job=[tuple(x) for x in jao]) + body
        elif us and all(u.get("type") == "sweep" for u in us):
            body = sec_sweep(us, rr, data, mf=mf)
        elif tid.startswith("TC-ENV-"):
            body = sec_env(tid, us, rr, data)
        elif tid in ("TC-VAL-01", "TC-VAL-02"):
            body = sec_val(tid, us, rr, data)
        else:
            body = sec_generic(tid, us, rr, data)
        if tid != "TC-SER-01" and any("M-Q" in json.dumps(u.get("params") or {}, default=str) or "TC-CON-04" in (
                (u.get("params") or {}).get("of") or []) for u in us):
            body = QLAYOUT_NOTE.replace("The qlogs queries", "The qlogs queries of the M-Q mix" if all(
                (u.get("params") or {}).get("mix") == "M-Q" for u in us) else "The qlogs queries of its M-Q part") + body
        mfr = sorted({int(u["round"]) for u in us if u["system"] == "os" and int(u["round"]) in mf}) \
            if mf and mergefail.marks_test(tid) else []
        if mfr:                 # D-179: the OS-OPT figures of these rounds were read from indexes with failed merges
            body = mf_lead(mfr) + body
        miss = [r for r in rounds if r not in rr]
        blocks.append((tid, '<h4 class="tst" id="test-%s">%s: %s</h4><!--xb:%s-->%s%s' % (
            escape(tid), _tlink(tid), escape(title), escape(tid), ('<p class="note">Not run in round %s (plan: %s).</p>' % (
                ", ".join(str(x) for x in miss), escape(str((mine.get(tid) or {}).get("rounds") or "per plan")))
                if miss else ""), body)))
        titles[tid] = title
        methods[tid] = (method or {}).get(us[0]["type"] if us else "")
        panels.append(_panel(tid, title, us, purpose.get(tid), (method or {}).get(us[0]["type"] if us else ""),
                             mains))
    # round reports
    rrows, reports, rerendered = [], [], {}
    for r in mains + posts + vals:
        if not r["report"]:
            continue
        f = "round-%s.html" % r["id"]
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
            if not (rerender and rerender_round(r, os.path.join(out_dir, f), rerendered)):
                shutil.copyfile(r["report"], os.path.join(out_dir, f))
        mid = r["id"] if r in mains else owner(r)
        built = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r["report_mtime"]))
        reports.append({"run": r["id"], "round": rnd.get(mid), "role": role_of(mid or "", r["id"]), "file": f,
                        "built": built})
        rrows.append([rnd.get(mid), '<a href="%s" target="_blank" rel="noopener">%s</a>' % (f, escape(r["id"])),
                      escape(ROLE.get(role_of(mid or "", r["id"]), role_of(mid or "", r["id"]))), built,
                      len(r["units"])])
    # not run at this tier
    nr = []
    for tid, t in full.items():
        if tid in ran:
            continue
        nr.append({"test": tid, "title": t.get("title") or tid, "reason": not_run_reason(tid, t, name, keep)})
    # gates per unit; an invalid or failed unit lists the executions the client recorded as failed (D-173)
    fx_units, fl_units, rc_units, ma_units = [], [], [], []
    for u in current:
        ma = oscomposite.accepted_of(u["dir"]) if u.get("dir") else []
        if ma:                                  # D-357: what G-22 accepted, shown for a unit of any status
            u["mapping_accepted"] = ma
            ma_units.append(u)
        if u["status"] in FX_STATUSES and u.get("dir"):
            fx = failedexec.for_unit(u["dir"])
            if fx:
                u["failed_executions"] = fx
                fx_units.append(u)
            fl = failedexec.load_failures(u["dir"])
            if fl:
                u["failed_loads"] = fl
                fl_units.append(u)
            rc = failedexec.row_check_failures(u["dir"])
            if rc:
                u["row_checks_unread"] = rc
                rc_units.append(u)
    grows = []
    for u in sorted(current, key=lambda x: (ran.index(x["test"]) if x["test"] in ran else 99, x["system"],
                                            x["round"])):
        fx = u.get("failed_executions")
        grows.append([u["round"], _tlink(u["test"]), NAME.get(u["system"], u["system"]), escape(u["run"]),
                      "a%s of %d" % (u["current"], len(u["attempts"])), _ust(u),
                      (('<span class="fail">%s</span>' % escape(", ".join(u["gates_failed"])) + (
                          ' (<a href="#fx-%s">%d failed execution%s</a>)' % (
                              escape(fx_anchor(u)), fx["failed_total"], "" if fx["failed_total"] == 1 else "s")
                          if fx else "") + (
                          ' (<a href="#fl-%s">%d failed load request%s</a>)' % (
                              escape(fx_anchor(u)), u["failed_loads"]["failed_total"],
                              "" if u["failed_loads"]["failed_total"] == 1 else "s")
                          if u.get("failed_loads") else "")) if u["gates_failed"] else "-") + (
                          ' (<a href="#ma-%s">G-22: %d mapping difference%s accepted</a>)' % (
                              escape(fx_anchor(u)), len(u["mapping_accepted"]),
                              "" if len(u["mapping_accepted"]) == 1 else "s") if u.get("mapping_accepted") else "")])
    counts = {}
    for u in current:
        counts[u["status"]] = counts.get(u["status"], 0) + 1
    # attempts: every unit with more than one attempt, and every superseded unit
    arows = []
    for u in sorted(current, key=lambda x: (x["round"], x["unit"])):
        if len(u["attempts"]) > 1:
            for a in u["attempts"]:
                arows.append([u["round"], escape(u.get("name") or u["unit"]), escape(u["run"]), "a%s" % a.get("attempt"),
                              status_span(a.get("status")), a.get("started"), a.get("ended"),
                              escape(", ".join(a.get("gates_failed") or [])) or "-",
                              "current" if a.get("attempt") == u["current"] else
                              escape(str((a.get("superseded") or {}).get("reason") or (a.get("superseded") or {})
                                         .get("label") or "earlier attempt"))])
    for x in sorted(superseded, key=lambda x: (x["round"], x["unit"], x["run"])):
        arows.append([x["round"], escape(x.get("name") or x["unit"]), escape(x["run"]), "a%s" % x["current"],
                      status_span(x["status"]),
                      (x["attempts"][0] if x["attempts"] else {}).get("started"),
                      (x["attempts"][-1] if x["attempts"] else {}).get("ended"),
                      escape(", ".join(x["gates_failed"])) or "-",
                      "superseded by %s (%s)%s" % (escape(x["by"]), escape(ROLE.get(x["by_role"], x["by_role"])),
                                                   (": " + escape(x["why"])) if x.get("why") else "")])
    # cost per round
    crows, cost = [], {}
    tput = {}
    for x in current:
        if x["test"] == "TC-CON-04" and x["status"] == "done":
            tput[(x["round"], x["system"])] = ((x["result"] or {}).get("reading") or {}).get("max_rate_at_slo")
    for m in mains:
        p = m["prices"] or {}
        rr = rnd[m["id"]]
        runs = [m] + [r for r in posts + vals if owner(r) == m["id"]]
        st = [a.get("started") for r in runs for u in r["units"].values() for a in u["attempts"] if a.get("started")]
        en = [a.get("ended") for r in runs for u in r["units"].values() for a in u["attempts"] if a.get("ended")]
        h = (_ts(max(en)) - _ts(min(st))) / 3600 if st and en else None
        rate = sum(_num(p.get(k)) or 0 for k in ("os", "ch")) + (_num(p.get("client")) or 0) * m["clients"]
        ing = {s: (next((u["result"].get("rows_per_s") for u in current if u["test"] == "TC-ING-01" and
                         u["system"] == s and u["main"] == m["id"] and u["status"] == "done"), None)) for s in SYS}
        c = {"hours": h, "usd_per_h": rate, "usd": h * rate if h else None,
             "sut_usd_per_h": {s: p.get(s) for s in SYS},
             # D-200: list-price estimates; with an external OpenSearch domain (not in the stack, its owner pays for
             # it) the round's own cost leaves the domain out, and the domain at list price is shown apart
             "list_price": True, "os_external": bool(m.get("os_external")),
             "own_usd_per_h": rate - (_num(p.get("os")) or 0) if m.get("os_external") else rate,
             "own_usd": h * (rate - (_num(p.get("os")) or 0) if m.get("os_external") else rate) if h else None,
             "external_os_usd_per_h": _num(p.get("os")) if m.get("os_external") else None,
             "external_os_usd": h * (_num(p.get("os")) or 0) if h and m.get("os_external") else None,
             "ingest_usd_per_1b_rows": {s: (p[s] / 3600 * 1e9 / ing[s]) if _num(p.get(s)) and _num(ing[s]) else None
                                        for s in SYS},
             "queries_per_usd_at_knee": {s: (tput[(rr, s)] * 3600 / p[s]) if _num(tput.get((rr, s))) and
                                         _num(p.get(s)) else None for s in SYS}}
        cost[str(rr)] = c
        crows.append([rr, escape(m["id"]), _f(h, 2), "$%s" % _f(c["own_usd_per_h"], 2), "$%s" % _f(c["own_usd"], 0) + (
                          " (+ external OpenSearch $%s, not ours)" % _f(c["external_os_usd"], 0)
                          if m.get("os_external") else "")]
                     + ["$%s" % _f(p.get(s), 3) for s in SYS]
                     + ["$%s" % _f(c["ingest_usd_per_1b_rows"][s], 2) for s in SYS]
                     + [_f(c["queries_per_usd_at_knee"][s], 0) for s in SYS])
    if cost:
        crows.append(["merged", "mean over rounds", _f(mean([c["hours"] for c in cost.values()]), 2), "",
                      "$%s" % _f(sum(c["own_usd"] or 0 for c in cost.values()), 0) + " total"]
                     + ["" for _ in SYS]
                     + ["$%s" % _f(mean([c["ingest_usd_per_1b_rows"][s] for c in cost.values()]), 2) for s in SYS]
                     + [_f(mean([c["queries_per_usd_at_knee"][s] for c in cost.values()]), 0) for s in SYS])
    secs_out = [
        ("round-reports", "Round reports", '<p class="note">Each round\'s own report, built from its run folder when '
         'that run ended; a main-plan report does not include the post-plan reruns, which have their own reports. '
         'Test names there open the same explanations. They show the engine\'s own verdicts; a D-77 verdict '
         're-derived offline (H-30) is shown in this report only.</p>' + (
             '<p class="note">%s%s</p>' % ((
                 'Re-rendered with this report\'s page code from the run folders: %s. Each one\'s numbers (every '
                 'number, list and query id of its report.json) are those of the report built when the run ended; '
                 'its texts follow this code; "built" is that date.'
                 % escape(", ".join(k for k, v in rerendered.items() if v))) if any(rerendered.values()) else "", (
                     # D-262: a round none of whose pages could be re-rendered says only that
                     "%sKept as built, because the re-rendered numbers differ: %s." % (
                         " " if any(rerendered.values()) else "", escape(", ".join(
                             k for k, v in rerendered.items() if not v)))) if not all(rerendered.values()) else "")
             if rerendered else "") + table(["round", "run", "role", "built", "units"], rrows)),
        ("tests", "Every test, per round and merged", '<p class="note">Every test this campaign ran, from the current '
         'attempt of each unit, under its test group. Each block: what the test does, the verdict per round and '
         'system, the key numbers, the chart and the table; the test id or "Details" opens what it does, why, its '
         'pass rule, how it ran, its readings and its queries. Merged, over the rounds whose unit ended as done: '
         'geometric mean for latencies and rates, mean for sizes and ingest; spread = largest / smallest round value '
         '(1.00 = identical rounds).</p>'
         + grouped(blocks)),
    ]
    conns = connections(current)
    tail = [
        ("gates", "Validity gates per unit", '<p class="note">The current attempt of every unit: %s. A unit that '
         'failed a blocking gate is invalid and is not scored; the gates it failed are named.</p>' % escape(
             ", ".join("%s %d" % kv for kv in sorted(counts.items())))
         + ('<p class="note">Re-derived offline: %s. Rules: %s. The engine\'s status is kept beside it; the run '
            'folders are unchanged.</p>' % (escape(", ".join("%s %s -> %s (%s)" % (
                u["unit"], u["engine_status"], u["status"], ", ".join(u["rederived"].get("rules") or ["H-30"]))
                for u in current if u.get("rederived"))), escape(rederive_d77.RULE + "; " + (
                    (overlay or {}).get("rule") if (overlay or {}).get("rule") != rederive_d77.RULE else "")))
            if any(u.get("rederived") for u in current) else "")
         + '<h3 id="validity-matrix">Verdict per test, round and system</h3><p class="note">The current attempt of '
           'each unit; green: done, red: invalid or failed, yellow: other (skipped, partial). An outlined cell was '
           're-derived offline, with its rule and the verdict recorded at run time beside it.</p>'
         + viz.validity(current, ran, _tlink)
         + table(["round", "test", "system", "run", "attempt", "status", "gates failed"], grows)
         + fx_html(fx_units) + fl_html(fl_units) + rc_html(rc_units) + ma_html(ma_units)
         + conn_html(conns)),
        ("cost", "Cost and price-performance", '<p class="note">List-price estimates (D-200): on-demand list prices '
         'from each stack\'s environment file (the repository\'s constants in infra/deploy/topologies.yaml, copied '
         'there at deploy), not a bill; instance hours only: storage (gp3), data transfer, S3 and the stack\'s time '
         'outside the units (deploy, preparation, idle) are not in it (D-222); hours from the first unit start to the last unit end of '
         'the round, its post-plans and validation run included; $/h = OS-OPT domain + ClickHouse nodes + clients. '
         'A round on an external OpenSearch domain (not in the stack) costs ClickHouse nodes + clients; the '
         'domain at list price is shown beside it, labelled not ours (its owner pays for it). Ingest $ per 1B rows = system $/h / 3,600 '
         'x 1e9 / ingest rows/s; queries per $ = the TC-CON-04 knee (req/s) x 3,600 / system $/h; both only from units '
         'that ended as done.</p>'
         + viz.cost(rounded(cost)) + table(["round", "run", "hours", "$/h (list-price estimate)", "$ (list-price estimate)"]
                 + ["%s $/h" % NAME[s] for s in SYS]
                 + ["%s ingest $/1B rows" % NAME[s] for s in SYS] + ["%s queries per $ at knee" % NAME[s] for s in SYS],
                 crows)),
        ("attempts", "Reruns, attempts and superseded runs", '<p class="note">Every attempt is kept. The numbers '
         'above use the current attempt; superseded runs and attempts are listed here and not scored.</p>'
         + (table(["round", "unit", "run", "attempt", "status", "started", "ended", "gates failed", ""], arows)
            if arows else '<p class="note">No unit was rerun.</p>')),
        ("not-run", "Tests of the full plan not run at this tier", '<p class="note">The full plan (headline-T0 and '
         'throughput) stays defined; this campaign ran plan %s.</p>' % escape(name)
         + table(["test", "title", "reason"], [[escape(x["test"]), escape(x["title"]), escape(x["reason"])]
                                               for x in nr])),
    ]
    sp = next(({k: u["params"][k] for k in ("warmup", "min_iter", "max_iter", "max_s", "timeout_s")
                if k in u["params"]} for u in current if u.get("test") == "TC-SER-01" and u.get("params")), None)
    fah = sorted("r%d-%s" % (u["round"], u["system"]) for u in current
                 if u.get("test") == "TC-SER-02" and u.get("after_hot_pass"))
    data_out = {"tests_ran": ran, "per_test": data, "round_reports": reports, "not_run": nr, "connections": conns,
                **({"first_run_after_hot_pass": fah} if fah else {}),
                # D-210: the serial pass's limits (TC-SER-01's parameters), so a reader knows n can be below max_iter
                **({"serial_params": sp} if sp else {}),
                "gates": {"counts": counts, "units": [dict({k: u[k] for k in ("round", "test", "system", "run",
                                                                            "status", "current", "gates_failed")},
                                                            **({"failed_executions": u["failed_executions"]}
                                                               if u.get("failed_executions") else {}),
                                                            **({"failed_loads": u["failed_loads"]}
                                                               if u.get("failed_loads") else {}),
                                                            **({"row_checks_unread": u["row_checks_unread"]}
                                                               if u.get("row_checks_unread") else {}),
                                                            **({"mapping_accepted": u["mapping_accepted"]}
                                                               if u.get("mapping_accepted") else {}),
                                                            **({"engine_status": u["engine_status"],
                                                                "rederived": ", ".join(u["rederived"].get("rules") or
                                                                                       ["H-30"])}
                                                               if u.get("rederived") else {}))
                                                       for u in current]},
                "rederived_h30": [{k: u["rederived"].get(k) for k in ("run", "unit", "engine_status", "status",
                                                                     "engine_label", "label", "step_above",
                                                                     "step_above_sample_p99_ms", "rules", "g06",
                                                                     "engine_g06")}
                                  for u in current if u.get("rederived")],
                "cost": cost, "superseded": [{k: x.get(k) for k in ("round", "unit", "run", "status", "by", "why")}
                                             for x in superseded]}
    rr = reruns_of(current)
    if rr:                      # D-462: only when a unit was rerun, so other reports are unchanged
        data_out["reruns"] = rr
    if mf:                      # D-179: only when an index had a failed merge, so other reports are unchanged
        data_out["merge_failures"] = {str(r): v for r, v in sorted(mf.items())}
    plans = {r["id"]: str((r["lock"].get("plan") or {}).get("name") or "") for r in mains + sibs + posts + vals}
    roles = {r["id"]: ROLE.get(role_of(owner(r) or r["id"], r["id"]), role_of(owner(r) or r["id"], r["id"]))
             for r in mains + sibs + posts + vals}
    if out_dir:                 # D-176: the full per-item list of each load with errors, beside the report
        for (s, r), le in load_errors_of([u for u in current if u["test"] == "TC-ING-01"]).items():
            os.makedirs(out_dir, exist_ok=True)
            with open(os.path.join(out_dir, le["evidence"]), "w", encoding="utf-8") as f:
                json.dump(loaderrors.evidence(le["dir"], le.get("unit") or "", le.get("run") or ""), f, indent=0,
                          sort_keys=True)
        for (s, r), lst in earlier_load_errors_of([u for u in current if u["test"] == "TC-ING-01"]).items():
            for le in lst:                                                       # D-427
                os.makedirs(out_dir, exist_ok=True)
                with open(os.path.join(out_dir, le["evidence"]), "w", encoding="utf-8") as f:
                    json.dump(loaderrors.evidence(le["dir"], le.get("unit") or "", le.get("run") or ""), f, indent=0,
                              sort_keys=True)
    return {"head": secs_out, "tail": tail, "panels": "".join(panels), "data": rounded(data_out), "superseded": superseded,
            "superseded_html": superseded_tput(superseded),
            "groups": groups_of(blocks),
            "context": {"current": current, "plans": plans, "roles": roles, "titles": titles, "methods": methods,
                        "superseded": superseded}}


def connections(current: list) -> dict:
    """New connections inside the timed window over the current open-loop units (obench.connstats): measured where
    the records carry the connection telemetry, else the pool-rule model, labelled."""
    from .. import connstats
    from ..gates import OPEN_LOOP
    units = []
    for u in current:
        if u.get("type") not in OPEN_LOOP or u.get("system") not in SYS or not u.get("dir"):
            continue
        env = _rj(os.path.join(os.path.dirname(os.path.dirname(u["dir"])), "env.redacted.json"), {}) or {}
        units.append({"run": u["run"], "unit": u["unit"], "test": u["test"], "system": u["system"], "dir": u["dir"],
                      "hosts": len((env.get("ch") or {}).get("hosts") or []) or 3})
    out = connstats.summarize(units)
    model = any("model" in (v.get("source") or "") for v in out["systems"].values())
    if model:
        out["model"] = ("pool-rule model over the recorded request start and end times: 10 pooled connections per "
                        "host per driver process (OS-OPT 1 endpoint, CH one pool per node); server-side idle closes "
                        "not modelled; the handshake cost was not measured in this campaign")
    return out


CONN_TEXT = ("A driver process keeps a pool of connections per host; a request that finds no idle pooled connection "
             "opens a new one (TCP connect and TLS handshake) inside its timed window. Shown beside the G-06 client "
             "check, not a gate: the share of measured requests (warm-up excluded) that opened a connection.")


def conn_html(c: dict) -> str:
    if not (c or {}).get("systems"):
        return ""
    head = ('<h3 id="connections">New connections in the timed window (beside G-06, not a gate)</h3><p class="note">%s'
            '%s</p>' % (escape(CONN_TEXT), (" <b>Model, not measured:</b> these records carry no connection "
                                             "telemetry; the shares are a %s." % escape(c["model"]))
                        if c.get("model") else " Measured per request (connection telemetry)."))
    rows = []
    for s in SYS:
        v = c["systems"].get(s)
        if not v:
            continue
        rows.append([NAME[s], "<b>all open-loop tests</b>", v["requests"], v["new"], _f(v["new_pct"], 2),
                     escape(v["source"])])
        for t, x in v["tests"].items():
            rows.append([NAME[s], _tlink(t), x["requests"], x["new"], _f(x["new_pct"], 2), ""])
    worst = [[NAME[s], escape(w["unit"]), escape(w["run"]), escape(w["step"]), w["requests"], _f(w["new_pct"], 2),
              _f(w.get("connect_p50_ms"), 2), _f(w.get("connect_p99_ms"), 2)]
             for s in SYS for w in (c["systems"].get(s) or {}).get("worst_steps") or []]
    return (head + table(["system", "test", "measured requests", "opened a connection", "% opened", "source"], rows)
            + "<h4>Steps with the largest share</h4>" + table(
                ["system", "unit", "run", "step", "measured requests", "% opened", "connect p50 ms", "connect p99 ms"],
                worst))


def grouped(blocks) -> str:
    """The test blocks under their test group's heading (obench.report.explain.GROUPS), groups in that order and
    tests in run order inside a group; the heading opens the group's explanation (<!--x:...--> markers, replaced
    by the explainer)."""
    from .explain import GROUPS, group_of
    order = [g[0] for g in GROUPS] + ["other"]
    titles = dict((g[0], g[1]) for g in GROUPS)
    out = []
    for g in order:
        mine = [h for t, h in blocks if group_of(t) == g]
        if mine:
            out.append('<h3 class="grp" id="grp-%s"><!--x:grp:%s=%s--></h3>' % (g, g, escape(titles.get(g, "Other tests")))
                       + "".join(mine))
    from . import categories as CATS
    return ('<p class="note xgroups">Groups: %s; query levels: %s; use cases: %s; %s.</p>' % (
        ", ".join("<!--x:grp:%s=%s-->" % (g, escape(titles[g])) for g in order if g in titles and g != "mixes"),
        ", ".join("<!--x:cat:%s=%s-->" % (s, s[3:]) for s in CATS.levels()),
        ", ".join("<!--x:cat:%s=%s-->" % (s, escape(CATS.label(s))) for s in CATS.use_cases()),
        "<!--x:grp:mixes=query mixes-->") + "".join(out))


TEXT_KEYS = ("label", "values")     # D-262: report.json texts in words (the sensitivity label and its values)


def same_values(a, b, text=False) -> bool:
    """D-262: whether a re-rendered report.json value equals the archived one: every key of the archived value is
    there, lists have the same length, numbers, booleans and ids are equal; a text under a TEXT_KEYS key may read
    differently (the page code words it)."""
    if isinstance(a, dict):
        return isinstance(b, dict) and all(k in b and same_values(v, b[k], text or k in TEXT_KEYS) for k, v in a.items())
    if isinstance(a, list):
        return isinstance(b, list) and len(a) == len(b) and all(same_values(x, y, text) for x, y in zip(a, b))
    if text and isinstance(a, str) and isinstance(b, str):
        return True
    return a == b


def rerender_round(r, dest, done) -> bool:
    """Render a round report again from its run folder (read-only) into a scratch directory, with the gate
    verdicts each attempt recorded at run time (a round report shows the run's own verdicts; gates evaluated by later
    code may differ); use it when every value of the archived report.json is unchanged (same numbers), else keep
    the archived report. done[run] = used."""
    import tempfile
    from .build import build as build_round
    from .model import report_dir
    with tempfile.TemporaryDirectory() as td:
        d = report_dir(os.path.join(td, "r"))
        try:
            build_round(r["path"], out_dir=os.path.join(td, "r"), recorded_gates=True)  # the run's own gate verdicts
            new = _rj(os.path.join(d, "report.json")) or {}
            old = _rj(os.path.join(os.path.dirname(r["report"]), "report.json")) or {}
            # every key of the archived report.json is unchanged (later code may add keys, e.g. ch_layout); D-262:
            # its texts in words (TEXT_KEYS) follow the page code, every number, list and query id must be equal
            same = bool(old) and all(k in new and same_values(v, new[k]) for k, v in old.items())
        except Exception:  # noqa: BLE001  an archived report that cannot be rendered again is kept as built
            same = False
        done[r["id"]] = same
        if same:
            shutil.copyfile(os.path.join(d, "index.html"), dest)
        return same


def groups_of(blocks) -> list:
    """The test groups that have a block, in page order (the table of contents lists them)."""
    from .explain import GROUPS, group_of
    have = {group_of(t) for t, _ in blocks}
    return [g for g in [x[0] for x in GROUPS] + ["other"] if g in have]


@functools.lru_cache(maxsize=4)
def other_titles(root: str) -> dict:
    """Titles of tests defined by any plan file (e.g. the secondary sweeps of a post-plan), {id: title}."""
    from ..plan import read_doc
    out = {}
    d = os.path.join(root, "plans")
    for f in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        if f.endswith(".yaml"):
            try:
                for t in read_doc(os.path.join(d, f)).get("tests") or []:
                    if t.get("title"):
                        out.setdefault(t["id"], t["title"])
            except Exception:  # noqa: BLE001  a plan that does not parse adds no title
                pass
    return out


def rounded(x):
    """Floats to 4 decimals: enough for a report, and no long digit runs that read like account ids."""
    if isinstance(x, float):
        return round(x, 4) if math.isfinite(x) else None
    if isinstance(x, dict):
        return {k: rounded(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [rounded(v) for v in x]
    return x


def _ts(s):
    import datetime as dt
    try:
        return dt.datetime.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc).timestamp()
    except ValueError:
        return 0.0


def superseded_tput(superseded) -> str:
    """The superseded attempts of TC-CON-04, TC-HOLD-01 and TC-PEAK-01 (the 2 s target and earlier peaks)."""
    rows = []
    for x in sorted((x for x in superseded if x["test"] in THROUGHPUT), key=lambda x: (x["round"], x["test"],
                                                                                         x["system"], x["run"])):
        r = x["result"] or {}
        kt = (r.get("knee_target") or {}).get("knee_p99_ms") or r.get("slo_p99_ms")
        h = ((r.get("holds") or {}).get("TC-CON-04") or {})
        p = ((r.get("peaks") or {}).get("TC-CON-04") or {})
        val = ((r.get("reading") or {}).get("max_rate_at_slo") if x["test"].startswith("TC-CON") else
               h.get("label") or h.get("skipped") if x["test"] == "TC-HOLD-01" else (p.get("peak") or {}).get(
                   "achieved_rps"))
        why = r.get("error") or "; ".join(((r.get("d77") or {}).get("reasons") or [])) or ""
        rows.append([x["round"], x["test"], NAME.get(x["system"], x["system"]), escape(x["run"]),
                     status_span(x["status"]), _f(kt, 0), (_f(val) if _num(val) is not None else
                                                           escape(str(val if val is not None else "-"))[:120]),
                     escape(str(why))[:160], "superseded by %s (%s)%s" % (
                         escape(x["by"]), escape(ROLE.get(x["by_role"], x["by_role"])),
                         (": " + escape(x["why"])) if x.get("why") else "")])
    if not rows:
        return ""
    return ('<h3 id="superseded">Superseded attempts (not scored)</h3><p class="note">The round\'s first attempts at '
            'the mix\'s 2 s target (main plan, and the D-79 post-plan where it ran) and earlier peaks, kept and '
            'replaced by the D-80 and D-82 reruns above.</p>' + table(
                ["round", "test", "system", "run", "status", "target p99 ms", "knee / hold / peak", "error or D-77",
                 ""], rows))


def not_run_reason(tid, t, name, keep) -> str:
    if tid in NOT_RUN_SPECIFIC:
        return NOT_RUN_SPECIFIC[tid]
    q = t.get("queries")
    qs = q if isinstance(q, list) else [q] if q else []
    base = "not in plan %s (D-78, reduced tier M scope: the environment's time is limited)" % name if keep else \
        "not in plan %s" % name
    if any(str(x) in LOGS_SPANS or re.match(r"^[SAL]\d+$", str(x)) for x in qs):
        return base + "; it reads the logs and spans targets (%s), which this plan does not load" % ", ".join(
            str(x) for x in qs if str(x) in LOGS_SPANS or re.match(r"^[SAL]\d+$", str(x)))[:200]
    return base


def _panel(tid, title, us, purpose, method_text, mains) -> str:
    p = purpose or {}
    params = next((u["params"] for u in us if u["params"]), {})
    rows = [[u["round"], NAME.get(u["system"], u["system"]), escape(u["run"]), _ust(u),
             "a%s of %d" % (u["current"], len(u["attempts"])), escape(", ".join(u["gates_failed"])) or "-",
             '<a href="round-%s.html#t-%s" target="_blank" rel="noopener">round report</a>' % (
                 escape(u["main"] or u["run"]), escape(tid))]
            for u in sorted(us, key=lambda x: (x["round"], x["system"]))]
    return ('<section class="qp" id="t-%s"><a class="close" href="#test-%s">close &#x2715;</a><h3>%s: %s</h3><dl>'
            '<dt>What it does</dt><dd>%s</dd><dt>Why it\'s needed</dt><dd>%s</dd><dt>Pass</dt><dd>%s</dd>'
            '<dt>Method</dt><dd>%s</dd></dl><h4>Parameters it ran with</h4><pre>%s</pre><h4>Units</h4>%s</section>' % (
                escape(tid), escape(tid), escape(tid), escape(title), escape(p.get("what") or "-"),
                escape(p.get("why") or "-"), escape(p.get("pass") or "-"), escape(method_text or "-"),
                escape(json.dumps(params, sort_keys=True, default=str)[:4000]),
                table(["round", "system", "run", "status", "attempt", "gates failed", ""], rows)))
