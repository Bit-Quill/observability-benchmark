# SPDX-License-Identifier: Apache-2.0
"""Gate evaluators G-01..G-23 (test-plan section 11). Each reads the files of one unit attempt (and, where the gate
is run-level, the run directory) and returns {"gate", "status": pass|fail|warn|n/a, "blocking", "detail",
"evidence"}. Evidence files are written by the conductor's unit hooks and by the executors; the evaluators never
talk to an engine."""
from __future__ import annotations

import glob
import os

import numpy as np

from . import answers
from .rundir import read_json, read_requests

# G-16 decides only whether the cold test (TC-SER-03) runs; G-20 leaves queries out of the scored set (D-98); G-21
# reports failed OS-OPT segment merges and never stops a round (D-179)
NON_BLOCKING = {"G-15", "G-16", "G-20", "G-21"}
OPEN_LOOP = {"sweep", "under_ingest", "dashboard", "alerts", "isolation", "soak", "saturation_probe", "sweep_ingest",
             "hold", "peak"}
SERIAL = {"serial", "aa", "first_run", "cold", "window", "scaling"}
RESTARTS = {"cold"}
G08_TOL_S = 5.0
TITLES = {"G-01": "Versions as pinned", "G-02": "Answers", "G-03": "Row check", "G-04": "Cluster health",
          "G-05": "Host parity (CH)", "G-06": "Client not saturated", "G-07": "Errors", "G-08": "No restart",
          "G-09": "Raw data archived", "G-10": "Telemetry present", "G-11": "GA only (CH)",
          "G-12": "Raw data outside git", "G-13": "Result size", "G-14": "OS-OPT settings",
          "G-15": "Template re-test", "G-16": "Cold state", "G-17": "Data invariants",
          "G-19": "Text index used (CH)", "G-20": "Empty answers", "G-21": "Segment merges (OS-OPT)",
          "G-22": "Attribute mapping (OS-OPT)", "G-23": "Shard placement (OS-OPT)"}


def g(gate, status, detail="", evidence=None, **kw):
    return {"gate": gate, "title": TITLES.get(gate, ""), "status": status, "blocking": gate not in NON_BLOCKING,
            "detail": detail, "evidence": evidence, **kw}


def _ev(ad, name):
    p = os.path.join(ad, name)
    return (read_json(p), name) if os.path.exists(p) else (None, None)


def _docs(ad, name):
    """The evidence file, or its per-system variants in a joint unit (name-os.json, name-ch.json)."""
    paths = [os.path.join(ad, name)] + sorted(glob.glob(os.path.join(ad, name.replace(".json", "-*.json"))))
    return [(read_json(p), os.path.relpath(p, ad)) for p in paths if os.path.exists(p)]


def _hook_gate(gate, ad, name):
    docs = _docs(ad, name)
    if not docs:
        return None
    sts = [d.get("status", "pass") for d, _ in docs]
    st = "fail" if any(x == "fail" for x in sts) else ("warn" if any(x == "warn" for x in sts) else (
        "n/a" if all(x == "skip" for x in sts) else "pass"))
    return g(gate, st, "; ".join(str(d.get("detail", "")) for d, _ in docs if d.get("detail")), [e for _, e in docs])


def g01(ad, man, run):
    return _hook_gate("G-01", ad, "compat/g01.json")


def g04(ad, man, run):
    out = []
    for ph in ("before", "after"):
        for doc, ev in _docs(ad, "health-%s.json" % ph):
            out.append((ph, doc.get("status", "pass"), ev))
    if not out:
        return None
    bad = [ph for ph, st, _ in out if st != "pass"]
    return g("G-04", "fail" if bad else "pass", ("health failed " + ",".join(bad)) if bad else "before and after",
             [e for _, _, e in out])


def g05(ad, man, run):
    return _hook_gate("G-05", ad, "env/g05.json")


def g08(ad, man, run):
    if man.get("type") in RESTARTS:
        return g("G-08", "n/a", "this test restarts nodes by design")
    a, b = _docs(ad, "g08-before.json"), _docs(ad, "g08-after.json")
    if not a or not b:
        return None
    def _same(x, y, tol=G08_TOL_S):
        # start time = now - uptime, read in whole seconds: two reads of one process differ by up to ~1 s
        if set(x) != set(y):
            return False
        return all(abs(float(x[k]) - float(y[k])) <= tol for k in x)
    sa = [x[0].get("start_times") or {} for x in a]
    sb = [x[0].get("start_times") or {} for x in b]
    same = len(sa) == len(sb) and all(_same(x, y) for x, y in zip(sa, sb))
    if same:
        return g("G-08", "pass", "", [e for _, e in a + b])
    changed = {}
    for x, y in zip(sa, sb):
        for k in sorted(set(x) | set(y)):
            if k not in x or k not in y or abs(float(x[k]) - float(y[k])) > G08_TOL_S:
                changed[k] = {"before": x.get(k), "after": y.get(k)}
    return g("G-08", "fail", "process start times changed: " + (", ".join(sorted(changed)) or
                                                                 "before and after evidence do not pair up"),
             [e for _, e in a + b], changed=changed)


def g14(ad, man, run):
    return _hook_gate("G-14", ad, "compat/g14.json")


def g03(ad, man, run):
    if man.get("type") not in ("ingest", "ingest_ndjson"):     # D-119: TC-ING-02 checks its scratch load
        return None
    doc, ev = _ev(ad, "load-check.json")
    if doc is None:
        stop = (read_json(os.path.join(ad, "load-errors.json"), {}) or {}).get("load_stop")
        if isinstance(stop, dict) and stop.get("text"):      # D-195: the load stopped before its row check
            return g("G-03", "fail", str(stop["text"])[:600], "load-errors.json")
        return g("G-03", "fail", "load-check.json missing")
    if not doc.get("targets"):                                   # D-149: a check of nothing is no evidence
        return g("G-03", "fail", "load-check.json checks no target", ev)
    bad = [t for t, c in (doc.get("targets") or {}).items() if c.get("equal") is not True]
    unread = {t: c["unreadable"] for t, c in (doc.get("targets") or {}).items()
              if c.get("equal") is not True and c.get("unreadable")}
    if unread:                    # D-178: a check the target did not answer says so, with what the client got
        differ = [t for t in bad if t not in unread]
        txt = "; ".join("row check not readable on %s: HTTP %s: %s" % (
            t, u.get("http_status") or "none", " ".join(str(u.get("error") or "").split())[:300])
            for t, u in sorted(unread.items()))
        return g("G-03", "fail", txt + ("; row check differs: " + ", ".join(differ) if differ else ""), ev)
    txt = ("row check differs: " + ", ".join(bad)) if bad else ""
    if bad:                       # D-278: name the re-sent bulks that got no response; they may have been applied twice
        from .loaderrors import _short, resent_names
        les = ((read_json(os.path.join(ad, "load-errors.json"), {}) or {}).get("targets") or {})
        rs = {t: v.get("resent_no_response") for t, v in les.items() if isinstance(v, dict) and
              v.get("resent_no_response") and _short(t) in bad}
        if rs:
            txt += "; bulks re-sent after no response may have been applied twice: " + "; ".join(
                "%s: %s" % (_short(t), resent_names(x)) for t, x in sorted(rs.items()))
    return g("G-03", "fail" if bad else "pass", txt, ev)


def _requests(ad, columns=None):
    return read_requests(os.path.join(ad, "requests.parquet"), columns)   # Only what a gate reads


def scored_steps(res: dict) -> set:
    """Open-loop steps whose client health decides validity: every step up to and including the best step that met
    the target; the first step alone when none met it. Steps beyond the knee overload the engine by design, and the
    queueing they cause in the client is part of the reading, not a fault of the run."""
    order = res.get("step_order") or []
    best = ((res.get("reading") or {}).get("best") or {}).get("step")
    # D-108: a first attempt replaced by its rerun is not part of the reading, so its client health decides nothing
    gone = {n for n, st in _step_records(res).items() if st.get("superseded")}
    if best in order:
        return set(order[: order.index(best) + 1]) - gone
    return set(order[:1]) - gone


def _step_records(res: dict) -> dict:
    """Every open-loop step of a result by name (top-level steps and those of levels, holds, peaks and probes)."""
    out = {}
    parts = [res] + [v for k in ("levels", "holds", "peaks", "probes")
                     for v in ((res.get(k) or {}).values() if isinstance(res.get(k), dict) else res.get(k) or [])]
    for p in parts:
        for st in (p.get("steps") or []) if isinstance(p, dict) else []:
            if isinstance(st, dict) and st.get("step") is not None:
                if st["step"] not in out:
                    out[st["step"]] = st
                elif cap_full(st) or cap_full(out[st["step"]]):
                    # knee repeats share their step's name and their requests: when any repeat had every in-flight
                    # slot taken, the step's request lag holds that slot wait, so the step is judged like a
                    # cap-full step, by the largest driver scheduling lag of its records (D-76)
                    a, b = out[st["step"]], st
                    lags = [x.get("lag_p99_ms") for x in (a, b) if x.get("lag_p99_ms") is not None]
                    out[st["step"]] = dict(a if cap_full(a) else b, inflight_cap_full=True,
                                           lag_p99_ms=max(lags) if lags else None)
    return out


def cap_full(st: dict) -> bool:
    """The step's in-flight cap was full (any driver process): D-76 system backpressure."""
    if "inflight_cap_full" in st:
        return bool(st["inflight_cap_full"])
    return bool(st.get("inflight_cap")) and (st.get("max_inflight") or 0) >= st["inflight_cap"]


HOST_CPU_LIMIT = 95.0       # D-89: a client host this busy delays every thread on it, whoever uses the CPU
VCPUS = {"c7g.8xlarge": 32, "c7g.4xlarge": 16, "c7g.2xlarge": 8, "c7g.xlarge": 4, "c7g.large": 2,
         "c8g.8xlarge": 32, "m7g.4xlarge": 16, "m7g.large": 2, "r8g.4xlarge": 16}


def _client_vcpus(ad, man, ing):
    """vCPUs of the unit's client: recorded by the stream (host_cpus), else from the run's env record."""
    if ing.get("host_cpus"):
        return int(ing["host_cpus"])
    env = read_json(os.path.join(os.path.dirname(os.path.dirname(ad.rstrip("/"))), "env.redacted.json"), {}) or {}
    for c in env.get("clients") or []:
        if isinstance(c, dict) and c.get("name") == man.get("client") and VCPUS.get(c.get("instance_type")):
            return VCPUS[c["instance_type"]]
    return VCPUS.get((env.get("client_spec") or {}).get("instance_type"))


def loader_cpu(ad, man, res) -> dict | None:
    """D-89: the CPU of a unit's concurrent ingest senders (TC-CON-05 levels, TC-MIX-01, a hold under ingest), as a
    share of its client host, per window: from the senders' own CPU log (cumulative CPU seconds over time) when
    recorded, else their measured CPU seconds over the stream's duration (getrusage of every sender process; the
    stream runs at a fixed rate, so its CPU is close to flat). None when the unit has no stream or its client's size
    is unknown."""
    parts = []
    lv = res.get("levels") if isinstance(res.get("levels"), dict) else {}
    for name, L in sorted(lv.items()):
        if isinstance(L, dict) and isinstance(L.get("ingest"), dict):
            parts.append((name, L, L["ingest"]))
    if not parts and isinstance(res.get("ingest"), dict) and res["ingest"].get("cpu_s"):
        parts.append(("ingest", res, res["ingest"]))
    wins = []
    for name, part, ing in parts:
        if not ing.get("cpu_s") or not ing.get("seconds"):
            continue
        n = _client_vcpus(ad, man, ing)
        if not n:
            return None
        ends = [s.get("t1_wall") for s in part.get("steps") or [] if isinstance(s, dict) and s.get("t1_wall")]
        t1 = float(ing.get("t1") or (max(ends) if ends else 0))
        if not t1:
            continue
        t0 = float(ing.get("t0") or t1 - float(ing["seconds"]))
        log = ing.get("cpu_log") if isinstance(ing.get("cpu_log"), list) else None
        wins.append({"name": str(name), "t0": t0, "t1": t1, "vcpus": n,
                     "pct": round(100.0 * float(ing["cpu_s"]) / float(ing["seconds"]) / n, 1),
                     "log": sorted((float(t), float(c)) for t, c in log) if log else None})
    if not wins:
        return None
    return {"client": man.get("client"), "windows": wins,
            "source": "senders' CPU log" if all(w["log"] for w in wins) else "senders' CPU seconds per level"}


def loader_at(loader, t) -> float:
    """The senders' share of the client's CPU at time t (0 outside every stream window)."""
    if t is None:
        return 0.0
    for w in loader["windows"]:
        if w["t0"] <= t <= w["t1"]:
            lg = w.get("log")
            if lg and len(lg) > 1:
                for (ta, ca), (tb, cb) in zip(lg, lg[1:]):
                    if ta <= t <= tb and tb > ta:
                        return 100.0 * (cb - ca) / (tb - ta) / w["vcpus"]
            return w["pct"]
    return 0.0


def g06(ad, man, run):
    """Client not saturated. Per step, the lag p99 of the requests (send minus scheduled time) against the lateness
    limit, and the client CPU p95 against 70%. D-76: on a step whose in-flight cap was full, the wait for a free slot
    is the system pushing back, not the client falling behind, so the driver's own scheduling lag (timer wake-up
    minus scheduled time) is judged there; the slot wait is kept as saturation evidence. Client CPU counts either way."""
    if man.get("type") not in OPEN_LOOP:
        return None
    res = read_json(os.path.join(ad, "result.json"), {}) or {}
    lim = float(res.get("lateness_limit_ms", 5.0))
    reqs = [r for r in _requests(ad, ["step", "purpose", "stream", "t_sched_ns", "t_start_ns"])
            if r["t_sched_ns"] is not None and r["purpose"] != "warmup"]
    upto = scored_steps(res)
    # H-35: requests that one stream schedules at the same time (all panels of a dashboard refresh) are one burst;
    # one driver process sends them one after another, so the burst's later sends trail its first by the process's
    # own dispatch time even on an idle client. The client is late when the burst's first send is late: each burst
    # counts once, by its first send; the spread inside bursts is recorded as evidence.
    burst = {}
    by, spread = {}, {}
    for r in reqs:
        lag_ms = (r["t_start_ns"] - r["t_sched_ns"]) / 1e6
        if not r.get("stream"):           # not part of a stream: judged on its own
            by.setdefault(r["step"], []).append(lag_ms)
            continue
        k = (r["step"], r["stream"], r["t_sched_ns"])
        b = burst.setdefault(k, [lag_ms, lag_ms, 0])
        b[0], b[1], b[2] = min(b[0], lag_ms), max(b[1], lag_ms), b[2] + 1
    for (step, _stream, _t), (first, last, n) in burst.items():
        by.setdefault(step, []).append(first)
        if n > 1:
            spread.setdefault(step, []).append(last - first)
    lag = {s: float(np.percentile(v, 99)) for s, v in by.items() if v}
    steps = _step_records(res)
    backpressure = {}
    for nm, st in steps.items():
        if nm in lag and cap_full(st) and st.get("lag_p99_ms") is not None:
            backpressure[nm] = {"note": "cap full: system backpressure", "inflight_cap": st.get("inflight_cap"),
                                "max_inflight": st.get("max_inflight"), "request_lag_p99_ms": lag[nm],
                                "driver_lag_p99_ms": float(st["lag_p99_ms"]),
                                **{k: st.get(k) for k in ("slot_wait_p50_ms", "slot_wait_p95_ms", "slot_wait_p99_ms",
                                                          "slot_waited_pct") if st.get(k) is not None}}
            lag[nm] = float(st["lag_p99_ms"])
    bad_scored = sorted(s for s, v in lag.items() if v >= lim and s in upto)
    bad_other = sorted(s for s, v in lag.items() if v >= lim and s not in bad_scored)
    cpu = None
    # H-34: the CPU of the clients this unit used (its own client, and the clients its driver processes ran on);
    # another unit's client running at the same time is not this unit's client
    mine = {man.get("client")} | set(res.get("clients") or []) | {
        c for st in steps.values() for c in (st.get("clients") or [])}
    mine.discard(None)
    files = sorted(glob.glob(os.path.join(ad, "telemetry", "client*.parquet")))
    own = [p for p in files if os.path.basename(p)[len("client-"):-len(".parquet")] in mine]
    loader = loader_cpu(ad, man, res)
    host_p95 = {}
    for p in own or files:
        import pyarrow.parquet as pq
        name = os.path.basename(p)[len("client-"):-len(".parquet")]
        tab = pq.read_table(p).to_pylist()
        vals = [r.get("cpu_pct") for r in tab if r.get("cpu_pct") is not None]
        if not vals:
            continue
        if loader and name == loader["client"]:
            # D-89: the ingest senders of this unit run on this client; their measured CPU is not the query driver's
            host_p95[name] = float(np.percentile(vals, 95))
            vals = [max(0.0, r["cpu_pct"] - loader_at(loader, r.get("t"))) for r in tab if r.get("cpu_pct") is not None]
        cpu = max(cpu or 0.0, float(np.percentile(vals, 95)))
    detail = {"lag_p99_ms": lag, "client_cpu_p95": cpu,
              "cpu_clients": sorted(os.path.basename(p)[len("client-"):-len(".parquet")] for p in (own or files))}
    host_hot = None
    if loader:
        detail.update(cpu_judged="query driver: client CPU minus the ingest senders' measured CPU (D-89)",
                      host_cpu_p95=host_p95, loader_cpu_pct={w["name"]: w["pct"] for w in loader["windows"]},
                      loader_source=loader["source"])
        host_hot = max(host_p95.values(), default=0.0) >= HOST_CPU_LIMIT
    if spread:
        detail["burst_spread_p99_ms"] = {s: float(np.percentile(v, 99)) for s, v in spread.items() if v}
        detail["lag_judged"] = "first send of each burst (H-35)"
    if backpressure:
        detail["backpressure"] = backpressure
    bp = ("; cap full: system backpressure in %s (driver lag judged)" % sorted(backpressure)) if backpressure else ""
    if host_hot:
        return g("G-06", "fail", "client host CPU p95 %s >= %.0f%% with the ingest senders on it" % (
            {k: round(v, 1) for k, v in host_p95.items()}, HOST_CPU_LIMIT) + bp, "requests.parquet", values=detail)
    if bad_scored or (cpu is not None and cpu >= 70.0):
        return g("G-06", "fail", "scheduler lag >= %.0f ms in %s or client CPU p95 %s" % (lim, bad_scored, cpu) + bp,
                 "requests.parquet", values=detail)
    if bad_other or cpu is None:
        return g("G-06", "warn", (("lag over the limit only above the SLO step: %s" % bad_other if bad_other else "")
                                  + ("; no client telemetry" if cpu is None else "") + bp).lstrip("; "),
                 "requests.parquet", values=detail)
    return g("G-06", "pass", bp.lstrip("; "), "requests.parquet", values=detail)


def _failed_values(ad, reqs, failing) -> dict:
    """D-173: the failed executions G-07 counts, as the client recorded them (obench.failedexec)."""
    if not failing:
        return {}
    from . import failedexec
    starts = [r["t_start_ns"] for r in reqs if r.get("t_start_ns") is not None]
    recs = failedexec.records(failing, failedexec.read_anchor(os.path.join(ad, "requests.parquet")),
                              min(starts) if starts else None)
    return failedexec.summary(recs, len(failing))


def g07(ad, man, run):
    typ = man.get("type")
    from .failedexec import COLUMNS
    try:
        import pyarrow.parquet as pq
        have = set(pq.read_schema(os.path.join(ad, "requests.parquet")).names)
    except (OSError, ValueError):
        have = set()
    reqs = _requests(ad, [c for c in dict.fromkeys(["step", "purpose", "status"] + COLUMNS) if c in have]) \
        if have else []
    if not reqs:
        return None
    rej = sum(1 for r in reqs if r["status"] == "rejected")
    if typ in SERIAL:
        scored = [r for r in reqs if r["purpose"] in ("hot", "first_run", "cold")]
        failing = [r for r in scored if r["status"] != "ok"]
        err = len(failing)
        vals = dict({"errors": err, "rejected": rej}, **_failed_values(ad, reqs, failing))
        from . import serialfail
        if err and typ in serialfail.G07_RESULT_TYPES:
            # D-184: an engine-side failure (timeout, refusal, HTTP 5xx) of a serial latency unit is a result: the
            # query is listed and left out of scoring; only a failure the engine is not known to cause fails the unit.
            # D-439: the same for a time-range scaling unit, whose failed cells are named in its section
            sf = serialfail.g07_values(ad, scored, float(((man.get("params") or {}).get("timeout_s")) or 60))
        if err and typ in serialfail.G07_RESULT_TYPES and sf["engine_side"]:
            vals.update(sf)
            how = ("listed in the time-range section with its window, D-439" if typ == "window" else
                   "listed in the A/A section; the drift reads the answered executions, D-451" if typ == "aa" else
                   "listed and the query left out of scoring, D-184")
            return g("G-07", "fail" if sf["not_engine"] else "warn",
                     "%d failed scored executions (%d engine-side: %s; %d not attributable to the engine), "
                     "%d rejected (429/breaker)" % (err, sf["engine_side"], how, sf["not_engine"], rej),
                     "requests.parquet", values=vals)
        return g("G-07", "fail" if err else ("warn" if rej else "pass"),
                 "%d failed scored executions, %d rejected (429/breaker)" % (err, rej), "requests.parquet",
                 values=vals)
    if typ in OPEN_LOOP:
        res = read_json(os.path.join(ad, "result.json"), {}) or {}
        best = ((res.get("reading") or {}).get("best") or {}).get("step")
        order = res.get("step_order") or []
        upto = scored_steps(res)
        by = {}
        for r in reqs:
            if r["purpose"] != "warmup":
                by.setdefault(r["step"], []).append(r["status"])
        # a timeout counts as an error (test plan, Timeouts); a rejection is counted apart (G-07). A hold or peak keeps
        # counting errors only: the plan calls its limit breach a result, not a gate failure, and that is undecided
        failed = ("error",) if typ in ("hold", "peak") else ("error", "timeout")
        bad = {s: sum(1 for x in v if x in failed) / len(v) for s, v in by.items() if s in upto and v}
        bad = {s: e for s, e in bad.items() if e >= 0.001}
        failing = [r for r in reqs if r["purpose"] != "warmup" and r["step"] in bad and r["status"] in failed]
        # rejections (CH TOO_MANY_SIMULTANEOUS_QUERIES, OS-OPT 429 or breaker) in the steps beyond the scored ones are
        # the engine pushing back above its knee, which those steps exist to find: counted and reported, no warning
        rej_scored = sum(1 for r in reqs if r["status"] == "rejected" and r["purpose"] != "warmup" and r["step"] in upto)
        detail = ("error rate >= 0.1%% at %s" % sorted(bad)) if bad else \
            "%d rejected (429/breaker) counted, %d in the scored steps" % (rej, rej_scored)
        return g("G-07", "fail" if bad else ("warn" if rej_scored else "pass"), detail, "requests.parquet",
                 values=dict({"rejected": rej, "rejected_scored": rej_scored}, **_failed_values(ad, reqs, failing)))
    err = sum(1 for r in reqs if r["status"] not in ("ok",))
    return g("G-07", "warn" if err else "pass", "%d non-ok requests (listed, not timed)" % err, "requests.parquet")


def g09(ad, man, run):
    st = (run.get("archive") or {}).get(man.get("step", ""))
    if run.get("archive_enabled") is False or st is None:
        return g("G-09", "n/a", "archive not configured" if run.get("archive_enabled") is False else "not archived yet")
    return g("G-09", "pass" if st.get("ok") else "fail", st.get("detail", ""), "ARCHIVE-CHECK.json")


# time series judged by G-10: file prefix -> (time column, unit, group column, tail allowance in s)
G10_SERIES = {"hostmon": ("t", "s", "host", 22.0), "client": ("t", "s", "host", 22.0), "os_poll": ("t", "s", None, 3.0),
              "ch_metric_log": ("event_time", "ts", "node", 15.0)}
G10_MIN_SPAN_S = 30.0


def _epoch_s(vals, unit):
    out = []
    for v in vals:
        if v is None:
            continue
        if unit == "ts":
            out.append(v.timestamp() if hasattr(v, "timestamp") else float(v))
        elif unit == "ns":
            out.append(v / 1e9)
        else:
            out.append(float(v))
    return out


def g10(ad, man, run):
    """Telemetry present: every time series covers the unit's wall-clock window in 1 s samples with < 1% missing
    seconds (the last seconds before the unit end may still be in flight: CH log flush, 10 s sampler chunks), and the
    host monitor, when it ran, returned samples. Snapshot tables (parts, merges, query_log) have no cadence and are
    not judged."""
    files = glob.glob(os.path.join(ad, "telemetry", "*.parquet"))
    if not files:
        return None
    import pyarrow.parquet as pq
    t0, t1 = man.get("wall_start_ns"), man.get("wall_end_ns")   # epoch (wall) ns
    if not t0 or not t1 or t1 <= t0:
        return g("G-10", "n/a", "unit has no wall-clock window")
    t0, t1 = t0 / 1e9, t1 / 1e9
    cov = read_json(os.path.join(ad, "telemetry", "coverage.json")) or {}
    if cov.get("t0") and cov.get("t1"):     # the collectors' own window (hooks run outside it)
        t0, t1 = float(cov["t0"]), float(cov["t1"])
    if t1 - t0 < G10_MIN_SPAN_S:
        return g("G-10", "n/a", "unit shorter than %.0f s" % G10_MIN_SPAN_S, "telemetry/")
    worst, judged, per = 0.0, 0, {}
    for p in files:
        base = os.path.basename(p)
        names = pq.read_schema(p).names
        spec = next((v for k, v in G10_SERIES.items() if base.startswith(k)), None)
        if spec is None and "ts_ns" in names:
            spec = ("ts_ns", "ns", None, 2.0)
        if spec is None:
            continue
        col, unit, grp, tail = spec
        if col not in names:
            continue
        cols = [col] + ([grp] if grp and grp in names else [])
        tbl = pq.read_table(p, columns=cols)
        ts = _epoch_s(tbl.column(col).to_pylist(), unit)
        groups = tbl.column(grp).to_pylist() if len(cols) > 1 else [None] * len(ts)
        by = {}
        for x, k in zip(ts, groups):
            by.setdefault(k, []).append(x)
        lo, hi = int(t0) + 3, int(t1 - tail)
        expected = max(1, hi - lo)
        for k, xs in by.items():
            # samples per second of the window (a 1 s sampler drifts, so distinct seconds would under-count)
            covered = min(expected, len([x for x in xs if lo <= x < hi]))
            gap = max(0.0, 1.0 - covered / expected)
            per["%s%s" % (base, ":" + str(k) if k else "")] = round(gap, 4)
            worst = max(worst, gap)
            judged += 1
    if not judged:
        return g("G-10", "fail", "no telemetry time series in telemetry/", "telemetry/")
    hostmon = cov.get("hostmon")
    if isinstance(hostmon, dict) and not hostmon.get("samples"):
        return g("G-10", "fail", "no host monitor samples: %s" % (hostmon.get("error") or "none in the window"),
                 "telemetry/coverage.json", gaps=per)
    if worst >= 0.01 and man.get("type") in RESTARTS:   # hosts and nodes are rebooted by design: gaps expected
        return g("G-10", "warn", "largest gap share %.2f%% (nodes restarted by this test)" % (100 * worst),
                 "telemetry/", gaps=per)
    return g("G-10", "pass" if worst < 0.01 else "fail",
             "largest gap share %.2f%% over %d series" % (100 * worst, judged), "telemetry/", gaps=per)


def g12(ad, man, run):
    d = os.path.abspath(ad)
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            return g("G-12", "fail", "run directory is inside a git work tree: %s" % d)
        nd = os.path.dirname(d)
        if nd == d:
            return g("G-12", "pass", "")
        d = nd


def _validation(ad):
    return read_json(os.path.join(ad, "validation.json"))


def g02(ad, man, run):
    v = _validation(ad)
    if v is None:
        return None
    s = v.get("summary") or {}
    bad = sorted(q for q, p in s.items() if p["outcome"] not in ("match", "approx"))
    return g("G-02", "warn" if bad else "pass",
             ("excluded from scoring: " + ", ".join(bad)) if bad else "every query matched", "validation.json",
             excluded=bad)


def g13(ad, man, run):
    v = _validation(ad)
    if v is None:
        return None
    bad = sorted(q for q, p in (v.get("summary") or {}).items() if p.get("g13") == "fail")
    return g("G-13", "warn" if bad else "pass", ("excluded: " + ", ".join(bad)) if bad else "", "validation.json",
             excluded=bad)


def g20(ad, man, run):
    """D-98: in a validation unit that applies G-20 (TC-VAL-02 with `g20_max_empty`), the queries empty on both
    systems in more than that share of their literal sets. Not blocking: the unit stays valid, and the reports leave
    these queries out of the round's scored set."""
    v = _validation(ad)
    if v is None or not any("g20" in p for p in (v.get("summary") or {}).values()):
        return None
    bad = sorted(answers.g20_failed(v))
    return g("G-20", "fail" if bad else "pass", ("not scored: " + ", ".join(bad)) if bad else "", "validation.json",
             excluded=bad)


def g17(ad, man, run):
    """D-149: a validation unit that ran the invariants (`invariants`, default true) and recorded none fails."""
    v = _validation(ad)
    if v is None:
        return None
    if not v.get("invariants"):
        if (man.get("params") or {}).get("invariants", True) is False:
            return None
        return g("G-17", "fail", "no invariants recorded in validation.json", "validation.json")
    inv = v["invariants"]
    return g("G-17", "pass" if inv.get("status") == "pass" else "fail", "", "validation.json")


def compat_gate(gate, fname):
    return lambda ad, man, run: _hook_gate(gate, ad, "compat/" + fname) if man.get("type") == "compat" else None


EVALUATORS = [
    ("G-01", g01), ("G-02", g02), ("G-03", g03), ("G-04", g04), ("G-05", g05), ("G-06", g06), ("G-07", g07),
    ("G-08", g08), ("G-09", g09), ("G-10", g10), ("G-11", compat_gate("G-11", "g11.json")), ("G-12", g12),
    ("G-13", g13), ("G-14", g14), ("G-15", compat_gate("G-15", "template-retest.json")),
    ("G-16", compat_gate("G-16", "g16-cold.json")), ("G-17", g17),
    ("G-19", lambda ad, man, run: _hook_gate("G-19", ad, "compat/g19-text-index.json")),   # D-88, written by textidx
    ("G-20", g20),
    # D-146, D-179: the segment merges of an OS-OPT load, reported (warn on failed merges), never blocking (written by
    # drivers/ingest.py)
    ("G-21", lambda ad, man, run: _hook_gate("G-21", ad, "merge-check.json")
     if man.get("type") in ("ingest", "scaling") else None),
    # an OS-OPT index whose live mapping breaks its schema file's rules (a field of another type, a field no rule
    # gives, too many fields) holds other data than the file describes (written by drivers/ingest.py)
    ("G-22", lambda ad, man, run: _hook_gate("G-22", ad, "mapping-check.json")
     if man.get("type") in ("ingest", "scaling") else None),
    # D-274: the round's OS-OPT shards balanced over the data nodes, after TC-ING-01 created the indexes (written by
    # obench.shardplace.check; an index still uneven failed the load before any bulk) and at the start of the timed
    # pass (written by obench.setupcap)
    ("G-23", lambda ad, man, run: _hook_gate("G-23", ad, "shard-placement.json")
     or _hook_gate("G-23", ad, "timed-placement-start.json")),
]


def evaluate(ad: str, man: dict, run: dict | None = None) -> list:
    out = []
    for gate, fn in EVALUATORS:
        r = fn(ad, man, run or {})
        if r is not None:
            out.append(r)
    return out


def blocking_failures(results: list) -> list:
    return [r["gate"] for r in results if r["status"] == "fail" and r["blocking"]]
