# SPDX-License-Identifier: Apache-2.0
"""Failed executions of the serial latency units, by who the failure is attributable to (D-184).

A serial latency unit (types `serial`: TC-SER-01, TC-SER-04; `first_run`: TC-SER-02) times each query on its own.
A scored execution (`hot`, `first_run`) that did not end `ok` is one of:

- engine-side, a result of the system under test: `timeout` (no answer within the unit's time limit: the client's
  read timeout, or ClickHouse's own TIMEOUT_EXCEEDED), `rejected` (HTTP 429, or a circuit breaker named in the
  answer: the engine refused the query) and `error` with an HTTP status of 500 or more (the engine, or the service's
  front end, answered with an error);
- not attributable to the engine: `error` with no HTTP status (a client exception: connection refused, reset or
  closed without an answer, a TLS failure), `error` with an HTTP status under 500 other than 429 (a request the
  engine refused as malformed: the harness sent something wrong), and any other status.

G-07 fails a serial latency unit only for the second kind. A query with an engine-side failed execution keeps its
executions in the unit's records, is listed in the reports and is left out of every score of the run (the round's
scored set, like a query the answer gate excluded), and a sensitivity reading adds it back with each failed
execution counted at the time limit (or at the over-limit probe's median, D-185). Everything here is read from the
unit's requests.parquet alone, as the client recorded it (D-173).
"""
from __future__ import annotations

import json
import math
import os
import re
import statistics

SERFAIL_TYPES = ("serial", "first_run")          # the serial latency units D-184 applies to
# D-193: G-07 of a volume scaling unit (TC-SCL-01/02) reads its failures the same way, so an engine-side failure
# (such as an OS-OPT out-of-memory answer on Q42) warns instead of invalidating the unit and halting the round. Its
# failures do not change the round's scored set: a scaling unit is a reading of its own, not a score.
GATE_TYPES = SERFAIL_TYPES + ("scaling",)
SCORED_PURPOSES = ("hot", "first_run")
KINDS = {"timeout": "no answer within the time limit", "rejected": "refused (HTTP 429 or a circuit breaker)",
         "engine_error": "engine error (HTTP 5xx)"}
PROBE_TEST = "TC-SER-06"
_REASON = re.compile(r'"reason"\s*:\s*"((?:[^"\\]|\\.){1,400})')
_TYPE = re.compile(r'"type"\s*:\s*"([A-Za-z_.]{1,80})"')
_LIMIT = re.compile(r"read timeout=([0-9.]+)")
_CH = re.compile(r"^HTTP \d+ code (\d+): (?:Code: \d+\. )?(?:DB::Exception: )?(.*)$", re.S)


def kind(row: dict) -> str | None:
    """The engine-side kind of a failed execution (a requests.parquet row), or None when the failure is not
    attributable to the engine. An `ok` row has no kind."""
    st = row.get("status")
    if st == "timeout":
        return "timeout"
    if st == "rejected":
        return "rejected"
    if st == "error" and (row.get("http_status") or 0) >= 500:
        return "engine_error"
    return None


def reason(row: dict, limit_s: float | None = None) -> str:
    """The engine's error reason as the client recorded it: the `reason` (and `type`) of an OpenSearch error body,
    the message after ClickHouse's error code, or for a timeout the limit the client waited. Host names, addresses and
    account ids are replaced (obench.redact)."""
    from .failedexec import _clean
    err = str(row.get("error") or "")
    if row.get("status") == "timeout":
        m = _LIMIT.search(err)
        lim = float(m.group(1)) if m else limit_s
        how = "TIMEOUT_EXCEEDED from the engine" if row.get("http_status") else "client read timeout"
        return "no answer within %s s (%s)" % (("%g" % lim) if lim else "the limit", how)
    m = _REASON.search(err)
    if m:
        txt = m.group(1).encode().decode("unicode_escape", "replace") if "\\" in m.group(1) else m.group(1)
        t = _TYPE.search(err)
        return (_clean(txt) or "")[:240] + (" (%s)" % t.group(1) if t else "")
    m = _CH.match(err)
    if m:
        return ("code %s: %s" % (m.group(1), (_clean(m.group(2)) or "").strip()))[:240]
    return (_clean(err) or row.get("status") or "failed")[:240]


def _rows(ad: str) -> list:
    p = os.path.join(ad, "requests.parquet")
    if not os.path.exists(p):
        return []
    import pyarrow.parquet as pq
    have = set(pq.read_schema(p).names)
    cols = [c for c in ("qid", "purpose", "iter", "status", "http_status", "error", "latency_ms", "t_start_ns")
            if c in have]
    return pq.read_table(p, columns=cols).to_pylist()


def tolerated(row: dict, strict: bool = False) -> bool:
    """A failed execution that does not fail the unit (D-184): any engine-side kind; with query retries on (D-194,
    `strict`) only a timeout or an answer queryretry retries (still refused after the last retry)."""
    k = kind(row)
    if k is None:
        return False
    if not strict:
        return True
    from . import queryretry
    return k == "timeout" or queryretry.of_row(row) is not None


def by_query(rows: list, limit_s: float | None = None, purposes=SCORED_PURPOSES, strict: bool = False) -> dict:
    """{qid: {failed, total, kinds {kind: n}, http [statuses], reasons [<= 2 distinct], engine (all tolerated)}}
    over the scored executions of one serial unit (or the given purposes); only queries with a failed one.
    `strict`: D-194."""
    total, out = {}, {}
    for r in rows:
        if r.get("purpose") not in purposes:
            continue
        q = r.get("qid")
        total[q] = total.get(q, 0) + 1
        if r.get("status") == "ok":
            continue
        k = kind(r)
        e = out.setdefault(q, {"failed": 0, "kinds": {}, "http": [], "reasons": [], "engine": True, "other": 0})
        e["failed"] += 1
        e["kinds"][k or "other"] = e["kinds"].get(k or "other", 0) + 1
        if not tolerated(r, strict):
            e["engine"] = False
            e["other"] += 1
        h = r.get("http_status")
        if h and h not in e["http"]:
            e["http"].append(int(h))
        why = reason(r, limit_s)
        if why not in e["reasons"] and len(e["reasons"]) < 2:
            e["reasons"].append(why)
    for q, e in out.items():
        e["total"] = total.get(q, 0)
        e["http"].sort()
    return out


def unit_failures(ad: str, limit_s: float | None = None, strict: bool = False) -> dict:
    """The failed scored executions of one serial unit attempt, by query (by_query), from its requests.parquet."""
    return by_query(_rows(ad), limit_s, strict=strict)


def g07_values(ad: str, reqs: list, limit_s: float | None, strict: bool = False) -> dict:
    """The values G-07 adds for a serial latency unit with failed scored executions (D-184): `by_query` and the
    counts of tolerated and other failed executions (`strict`: D-194, see tolerated)."""
    bq = by_query(reqs, limit_s, strict=strict)
    eng = sum(e["failed"] - e["other"] for e in bq.values())
    oth = sum(e["other"] for e in bq.values())
    return {"by_query": bq, "engine_side": eng, "not_engine": oth}


def strict_of(man: dict) -> bool:
    """D-194: the unit ran with query retries on (its manifest records the limit; a manifest before D-194 has none)."""
    return int((man or {}).get("query_retries") or 0) > 0


def _limit_of(man: dict) -> float:
    return float(((man or {}).get("params") or {}).get("timeout_s") or 60)


def unit_record(u: dict, gates: list) -> dict | None:
    """The D-184 failures of one serial latency unit of a RunModel (an entry of model.units) that ended done: from
    its G-07 values (`by_query`), else derived from its requests.parquet when G-07 did not pass (a gate recorded
    before D-184). None when nothing failed or the unit is not a serial latency unit that ended done."""
    man = u.get("manifest") or {}
    if man.get("type") not in SERFAIL_TYPES or u.get("status") != "done" or not u.get("dir"):
        return None
    g7 = next((g for g in gates or [] if isinstance(g, dict) and g.get("gate") == "G-07"), None)
    if not g7 or g7.get("status") == "pass":
        return None
    bq = (g7.get("values") or {}).get("by_query")
    if bq is None:
        bq = unit_failures(u["dir"], _limit_of(man), strict_of(man))
    bq = {q: e for q, e in (bq or {}).items() if e.get("failed")}
    if not bq:
        return None
    return {"unit": u.get("real_unit") or u["unit"], "test": man.get("test"), "system": man.get("system") or
            u["unit"].rsplit("-", 1)[1], "round": int(man.get("round") or 0), "limit_s": _limit_of(man),
            "queries": bq}


def run_failures(m, rounds=None) -> list:
    """Every D-184 record (unit_record) of a RunModel's serial latency units, in unit order; `rounds` limits it."""
    out = []
    for name in sorted(m.units):
        u = m.units[name]
        man = u.get("manifest") or {}
        if man.get("type") not in SERFAIL_TYPES or u.get("status") != "done":
            continue
        if rounds is not None and int(man.get("round") or 0) not in set(rounds):
            continue
        rec = unit_record(u, m.gates(name))
        if rec:
            out.append(rec)
    return out


def warmup_failures(m) -> dict:
    """D-233: the failed warm-up executions of a RunModel's TC-SER-01 units that ended done (recorded, not scored):
    {qid: [{system, test, round, failed, total, kinds, http}]}, from each unit's requests.parquet (purpose
    `warmup`); a unit without one counts the failed entries (null) of its result.json warm-up lists, kind and HTTP
    status unknown."""
    out = {}
    for name in sorted(m.units):
        u = m.units[name]
        man = u.get("manifest") or {}
        if man.get("test") != "TC-SER-01" or u.get("status") != "done" or not u.get("dir"):
            continue
        sysn = man.get("system") or u["unit"].rsplit("-", 1)[1]
        if os.path.exists(os.path.join(u["dir"], "requests.parquet")):
            bq = by_query(_rows(u["dir"]), _limit_of(man), purposes=("warmup",))
        else:
            bq = {}
            for q, v in ((u.get("result") or {}).get("queries") or {}).items():
                w = (v or {}).get("warmup") if isinstance(v, dict) else None
                k = sum(1 for x in w or [] if x is None)
                if k:
                    bq[q] = {"failed": k, "total": len(w), "kinds": {}, "http": []}
        for q, e in bq.items():
            if e.get("failed"):
                out.setdefault(q, []).append({"system": sysn, "test": "TC-SER-01", "round": int(man.get("round") or 0),
                                              **{k: e.get(k) for k in ("failed", "total", "kinds", "http")}})
    return out


def excluded(records: list) -> dict:
    """{qid: [{system, test, round, failed, total, kinds, http, reasons}]} of the queries D-184 leaves out of
    scoring, from run_failures."""
    out = {}
    for r in records:
        for q, e in r["queries"].items():
            out.setdefault(q, []).append({"system": r["system"], "test": r["test"], "round": r["round"],
                                          "unit": r["unit"], "limit_s": r["limit_s"],
                                          **{k: e.get(k) for k in ("failed", "total", "kinds", "http", "reasons")}})
    return out


def describe(e: dict) -> str:
    """One entry of excluded() in words: 'TC-SER-01 round 1: 5 of 5 failed (timeout 5); no HTTP status; no answer
    within 60 s (client read timeout)'."""
    ks = ", ".join("%s %d" % (k.replace("_", " "), n) for k, n in sorted((e.get("kinds") or {}).items()))
    http = ("HTTP " + ", ".join(str(h) for h in e["http"])) if e.get("http") else "no HTTP status"
    return "%s round %s: %d of %d failed (%s); %s; %s" % (e.get("test"), e.get("round"), e.get("failed") or 0,
                                                         e.get("total") or 0, ks, http,
                                                         " | ".join(e.get("reasons") or []) or "-")


# ------------------------------------------------------------------ over-limit probe (D-185)
def timed_out(ad: str) -> set:
    """The queries with a timed-out scored execution in one serial unit attempt (requests.parquet)."""
    return {r.get("qid") for r in _rows(ad) if r.get("purpose") in SCORED_PURPOSES and r.get("status") == "timeout"}


def probe_reading(vals: list, limit_s: float) -> dict:
    """The probe's reading of one query on one system from its timed executions (ms, None for an execution over
    the limit, "error" for another failure): the median, with an execution over the limit ranked above every
    measured one; `over` when the median itself is over the limit."""
    ok = [v for v in vals if isinstance(v, (int, float))]
    over = sum(1 for v in vals if v is None)
    err = sum(1 for v in vals if v == "error")
    ranked = sorted(ok) + [math.inf] * over
    med = statistics.median(ranked) if ranked else None
    out = {"n": len(vals), "over_limit": over, "errors": err, "limit_s": limit_s}
    if med is None:
        out.update(median_ms=None, label="no timed execution")
    elif math.isinf(med):
        out.update(median_ms=None, over=True, label=">%g s" % limit_s)
    else:
        out.update(median_ms=round(float(med), 1), label="%s ms" % format(round(float(med)), ","))
    return out


def probe_results(m) -> dict:
    """{(round, system): {qid: reading}} of the TC-SER-06 units of a RunModel that ended (any status), plus
    {(round, system): "none"} for a unit that found no timed-out query."""
    out = {}
    for name, u in m.units.items():
        man = u.get("manifest") or {}
        if man.get("test") != PROBE_TEST:
            continue
        res = u.get("result") or {}
        key = (int(man.get("round") or 0), man.get("system") or name.rsplit("-", 1)[1])
        out[key] = (res.get("queries") or {}) if res.get("queries") else "none"
    return out


def probe_results_with_post(m) -> dict:
    """probe_results of a RunModel, plus the TC-SER-06 units of its post-plan run `<run>-tp` beside it (the P0 plans
    run the probe as the post-plan, D-185) for each round and system the run itself did not probe."""
    out = dict(probe_results(m))
    path = getattr(m, "path", None)
    post = (path.rstrip("/") + "-tp") if path else None
    if post and os.path.isdir(post):
        try:
            from .report.model import RunModel
            pm = RunModel(post, load_catalog=False, recorded_gates=True)
        except Exception:  # noqa: BLE001  a post-plan folder that cannot be read adds no probe
            return out
        for k, v in probe_results(pm).items():
            out.setdefault(k, v)
    return out


def _t(x):
    return str(x or "")


def after_hot_pass(run_path: str) -> set:
    """{(round, system)} of the TC-SER-02 units of a run folder whose current attempt started after a TC-SER-01
    attempt of the same round and system on the same load (no TC-ING-01 attempt of that system started between
    them, nor a LOAD unit): a `campaign rerun` of the first-run test after the hot pass (D-184 recovery). Its executions are still
    one per query on a literal set not used before, but the load has served the hot pass, so the figure is labelled
    "after the hot pass" wherever a first-run figure is shown. system: the unit folder's suffix (os, ch, cs)."""
    def atts(name):
        try:
            with open(os.path.join(run_path, name, "manifest.json"), encoding="utf-8") as f:
                top = json.load(f)
        except (OSError, ValueError):
            return None, []
        a = top.get("attempts") or [] if isinstance(top, dict) else []
        return (top.get("current") if isinstance(top, dict) else None), [x for x in a if isinstance(x, dict)]
    out = set()
    try:
        names = os.listdir(run_path)
    except OSError:
        return out
    for n in names:
        m = re.match(r"^r(\d+)-TC-SER-02-(os|ch|cs)$", n)
        if not m:
            continue
        cur, a2 = atts(n)
        att = next((x for x in a2 if x.get("attempt") == cur), a2[-1] if a2 else None)
        start = _t((att or {}).get("started"))
        if not start:
            continue
        hot = [_t(x.get("started")) for x in atts("r%s-TC-SER-01-%s" % m.groups())[1] if x.get("started")]
        hot = [h for h in hot if h < start]
        if not hot:
            continue
        loads = [_t(x.get("started")) for lu in ("TC-ING-01", "LOAD")
                 for x in atts("r%s-%s-%s" % (m.group(1), lu, m.group(2)))[1] if x.get("started")]
        if not any(max(hot) < ld < start for ld in loads):
            out.add((int(m.group(1)), m.group(2)))
    return out


AFTER_HOT = "after the hot pass"


def probe_value_ms(probe: dict, rnd: int, system: str, qid: str) -> tuple:
    """(value ms, label) the sensitivity reading uses for a failed execution of `qid` from the probe of that round
    and system: its median, or the probe's limit for a median over it (a lower bound); (None, None) without one."""
    p = probe.get((rnd, system))
    r = p.get(qid) if isinstance(p, dict) else None
    if not r:
        return None, None
    if r.get("median_ms") is not None:
        return float(r["median_ms"]), "probe median %s" % r.get("label")
    if r.get("over"):
        return float(r.get("limit_s") or 300) * 1000.0, "probe %s, counted at %g s (a lower bound)" % (
            r.get("label"), float(r.get("limit_s") or 300))
    return None, None


def to_json(x) -> str:
    return json.dumps(x, sort_keys=True, default=str)
