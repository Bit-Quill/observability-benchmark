# SPDX-License-Identifier: Apache-2.0
"""Saturation evidence for open-loop readings (D-75).

A knee, a held rate or a peak is a property of the system only if the system, not the client, stopped it. After the
unit's telemetry is collected, `annotate` adds to every step of every sweep in the result:
- `sys_cpu_pct`: the busiest node's mean CPU over the step's measured period (ClickHouse: hostmon of the ch-* hosts;
  OS-OPT: `os.cpu.percent` of `_nodes/stats`);
- `client_cpu_pct`: the busiest client's mean CPU (hostmon);
- OS-OPT search thread pool: rejections during the step and the largest queue; disk utilisation of the busiest
  ClickHouse data device;
and to every sweep a `saturation` record:
- the step above the reading (the knee for a sweep and a probe, the last held rate for a hold, the peak) must break
  the SLO, exceed the error limit, or reach a system resource limit (CPU >= 90%, search thread pool rejections or
  a full queue, disk utilisation >= 90%, or backpressure: every in-flight slot taken), with the client healthy at
  that step (scheduler lag p99 under the lateness limit, client CPU < 70%); D-107: a client whose lag passed the
  limit only after the system had broken the SLO or the error limit in that step is healthy (obench.overload_first);
- D-76: a reading step whose own in-flight cap was full, with a healthy client, is `saturated: backpressure`;
- D-108: a step above in which a driver process stalled (obench.driver_pause.process_stalls) is
  `not measured: driver stall`, never a client limit or saturated, unless D-107 shows that the system broke the
  limit before the first stall began; a first attempt replaced by its rerun (`superseded`) is not judged;
- otherwise the reading is `not saturated: <reason>` (`client limit`, `no step above the reading`,
  `the step above met every limit`) and `scored` is false.
The stop reason of the sweep is recorded either way (`stop_reason`)."""
from __future__ import annotations

import math
import os

CPU_LIMIT = 90.0                # D-77 (85% in D-75)
CLIENT_LIMIT_LABEL = "not saturated: client limit"
CLIENT_CPU_LIMIT = 70.0
DISK_UTIL_LIMIT = 90.0
SEARCH_QUEUE_LIMIT = 100        # OS-OPT search thread pool queue: requests waiting for a search thread


def _mean(v):
    v = [x for x in v if x is not None and not (isinstance(x, float) and math.isnan(x))]
    return sum(v) / len(v) if v else None


class Telemetry:
    def __init__(self, ad: str):
        import pyarrow.parquet as pq
        self.host = {}
        p = os.path.join(ad, "telemetry", "hostmon.parquet")
        if os.path.exists(p):
            t = pq.read_table(p).to_pylist()
            for r in t:
                self.host.setdefault(r.get("host"), []).append(r)
        self.osn = {}
        p = os.path.join(ad, "telemetry", "os_nodes_stats.parquet")
        if os.path.exists(p):
            # The file has one row per node, metric and second (40.6M rows for a 5 h hold, about 16 GB as Python
            # rows); only os.cpu.percent and thread_pool.search.* (about 1.5%) are read, so rows are filtered in Arrow,
            # batch by batch, before any Python row is built
            import pyarrow.compute as pc
            try:
                pf = pq.ParquetFile(p)
                for b in pf.iter_batches(batch_size=500_000, columns=["t", "node", "metric", "value"]):
                    m = b.column(b.schema.get_field_index("metric"))
                    keep = pc.or_(pc.equal(m, "os.cpu.percent"), pc.starts_with(m, "thread_pool.search."))
                    for r in b.filter(pc.fill_null(keep, False)).to_pylist():
                        self.osn.setdefault((r["node"], r["metric"]), []).append((r["t"], r["value"]))
            except Exception:  # noqa: BLE001  a damaged file is no evidence
                self.osn = {}

    def window(self, system: str, t0: float, t1: float) -> dict:
        out = {"sys_cpu_pct": None, "client_cpu_pct": None, "os_search_rejected": None, "os_search_queue_max": None,
               "disk_util_max_pct": None}
        cl, ch = [], []
        disk = []
        for h, rows in self.host.items():
            w = [r for r in rows if t0 <= (r.get("t") or 0) <= t1]
            m = _mean([r.get("cpu_pct") for r in w])
            if m is None:
                continue
            if str(h).startswith("cli"):
                cl.append(m)
            elif str(h).startswith("ch"):
                ch.append(m)
                for r in w:
                    disk += [v for k, v in r.items() if k.startswith("disk_") and k.endswith("_util_pct") and v]
        out["client_cpu_pct"] = round(max(cl), 1) if cl else None
        if system in ("ch", "cs"):
            out["sys_cpu_pct"] = round(max(ch), 1) if ch else None
            out["disk_util_max_pct"] = round(max(disk), 1) if disk else None
        elif system == "os":
            cpus, rej, q = [], 0.0, None
            seen = False
            for (node, m), vals in self.osn.items():
                w = sorted(v for v in vals if t0 <= v[0] <= t1)
                if not w:
                    continue
                if m == "os.cpu.percent":
                    cpus.append(_mean([x[1] for x in w]))
                elif m == "thread_pool.search.rejected":
                    rej += max(0.0, w[-1][1] - w[0][1])
                    seen = True
                elif m == "thread_pool.search.queue":
                    q = max(q or 0.0, max(x[1] for x in w))
            cpus = [c for c in cpus if c is not None]
            out["sys_cpu_pct"] = round(max(cpus), 1) if cpus else None
            out["os_search_rejected"] = int(rej) if seen else None
            out["os_search_queue_max"] = q
        return out


def _cap_full(st: dict) -> bool:
    if "inflight_cap_full" in st:
        return bool(st["inflight_cap_full"])
    return bool(st.get("inflight_cap")) and (st.get("max_inflight") or 0) >= st["inflight_cap"]


def _bp(st: dict) -> dict:
    """Backpressure evidence of one step (D-76)."""
    return {"note": "cap full: system backpressure", "step": st.get("step"),
            **{k: st.get(k) for k in ("inflight_cap", "max_inflight", "lag_p99_ms", "queue_lag_p99_ms",
                                      "slot_wait_p50_ms", "slot_wait_p95_ms", "slot_wait_p99_ms", "slot_waited_pct",
                                      "client_cpu_pct") if st.get(k) is not None}}


def _client_bad(s: dict, lateness_ms: float) -> bool:
    return ((s.get("lag_p99_ms") or 0) >= lateness_ms and not _cap_full(s)) or \
        (s.get("client_cpu_pct") or 0) >= CLIENT_CPU_LIMIT


def _limits_broken(st: dict, slo_ms: float, max_err: float) -> list:
    """The system limits a step broke, in stop-reason order."""
    why = []
    p99 = st.get("p99_ms")
    if p99 is None or (isinstance(p99, float) and math.isnan(p99)) or p99 > slo_ms:
        why.append("slo")
    if (st.get("error_rate") or 0) >= max_err:
        why.append("errors")
    if (st.get("sys_cpu_pct") or 0) >= CPU_LIMIT:
        why.append("cpu")
    if (st.get("os_search_rejected") or 0) > 0 or (st.get("os_search_queue_max") or 0) >= SEARCH_QUEUE_LIMIT:
        why.append("thread_pool")
    if (st.get("disk_util_max_pct") or 0) >= DISK_UTIL_LIMIT:
        why.append("disk")
    if st.get("offered_rps") and (st.get("achieved_rps") or 0) < 0.9 * st["offered_rps"]:
        why.append("throughput")
    # every in-flight slot taken: requests waited for a slot (and timers for a thread) because answers were slow, so
    # the lag is the system's backpressure, not a client limit (a slow system with a full search queue and an idle
    # client looks like this)
    if _cap_full(st):
        why.append("backpressure")
    return why


def _invalid_but_saturated(st: dict, slo_ms: float, max_err: float, lateness_ms: float) -> bool:
    """D-111: an invalid step that still shows the system saturated. Its ingest was short, a sender was down or writes
    failed, so the system carried no more than its planned write load; a limit it broke anyway, with a healthy query
    client, is the system's. A step whose ingest ran above its target is left out: the extra writes may be what broke
    the limit. So is a step that was not measured (no ingest reading for its window): its missing latency would read
    as a broken SLO."""
    ing = st.get("ingest") or {}
    if "target_rows_s" not in ing:
        return False        # no ingest reading for the window (`no step window`): nothing was measured
    over_target = (ing.get("rows_per_s") or 0) > ing["target_rows_s"]
    client_healthy = not _client_bad(st, lateness_ms) and not st.get("driver_stall")
    return client_healthy and not over_target and bool(_limits_broken(st, slo_ms, max_err))


def verdict(steps: list, reading_step: str | None, slo_ms: float, max_err: float, lateness_ms: float) -> dict:
    """Saturation record for one sweep (steps with telemetry), relative to the step named `reading_step`.
    A step is judged from all its samples (first run and knee repeats) with stats.merge_samples, the rule the
    sweep reading uses (H-30: judging the first sample alone of a step whose repeats broke the SLO called a
    saturated system not saturated). The client is the limit when it was on most samples."""
    from .driver_pause import STALL_LABEL, describe
    from .stats import merge_samples
    # D-108: a first attempt replaced by its rerun. D-111: an invalid step, which the reading also leaves out, unless
    # it still shows the system saturated
    steps = [s for s in steps if not s.get("superseded") and
             (not s.get("invalid") or _invalid_but_saturated(s, slo_ms, max_err, lateness_ms))]
    base = sorted((s for s in steps if not s.get("repeat")), key=lambda s: s.get("offered_rps") or 0)
    if not base:
        return {"saturated": False, "label": "not saturated: no steps", "stop_reason": None}

    def merged(name):
        ss = [s for s in steps if s.get("step") == name]
        m = merge_samples(ss)
        m["_client_bad"] = sum(_client_bad(s, lateness_ms) for s in ss) * 2 > len(ss)
        m["_client_healthy"] = sum((s.get("lag_p99_ms") or 0) < lateness_ms and
                                   (s.get("client_cpu_pct") or 0) < CLIENT_CPU_LIMIT for s in ss) * 2 > len(ss)
        m["_stall"] = next((s["driver_stall"] for s in ss if s.get("driver_stall")), None) \
            if sum(bool(s.get("driver_stall")) for s in ss) * 2 > len(ss) else None
        return m
    cur = next((s for s in base if s["step"] == reading_step), None) if reading_step else None
    if cur is None:                      # no step met the target: the lowest step itself must show the limit
        above = base[0]
    else:
        higher = [s for s in base if (s.get("offered_rps") or 0) > (cur.get("offered_rps") or 0)]
        above = higher[0] if higher else None
    cur = merged(cur["step"]) if cur is not None else None
    above = merged(above["step"]) if above is not None else None
    if above is None:
        # D-76: the reading step itself had every in-flight slot taken with a healthy client: the system pushed back
        if cur is not None and _cap_full(cur) and cur["_client_healthy"]:
            return {"saturated": True, "label": "saturated: backpressure (cap full at the reading step)",
                    "stop_reason": "backpressure", "reading_step": reading_step, "step_above": None,
                    "reading_inflight_cap_hit": True, "backpressure": _bp(cur)}
        return {"saturated": False, "label": "not saturated: no step above the reading", "stop_reason": "sweep ended",
                "reading_step": reading_step, "step_above": None}
    why = _limits_broken(above, slo_ms, max_err)
    cap_hit = _cap_full(above)
    client_bad = above["_client_bad"]
    rec = {"reading_step": reading_step, "step_above": above["step"], "stop_reason": ",".join(why) or "none",
           "step_above_lag_p99_ms": above.get("lag_p99_ms"), "step_above_sys_cpu_pct": above.get("sys_cpu_pct"),
           "step_above_client_cpu_pct": above.get("client_cpu_pct"), "step_above_inflight_cap_hit": cap_hit,
           "step_above_samples": above.get("samples"), "step_above_p99_ms": above.get("p99_ms"),
           "step_above_sample_p99_ms": above.get("sample_p99_ms"), "rule": "median of all samples (H-30)"}
    if cap_hit:
        rec["backpressure"] = _bp(above)
    if above.get("rerun_of"):
        rec["rerun_of"] = above["rerun_of"]
    if above["_stall"]:
        # D-108: a driver process stalled in the step above: what it measured is not the system's reading
        rec.update(saturated=False, label="%s (D-108: %s)" % (STALL_LABEL, describe(above["_stall"])),
                   driver_stall=above["_stall"], rule="D-108")
    elif client_bad:
        rec.update(saturated=False, label=CLIENT_LIMIT_LABEL)
    elif why:
        rec.update(saturated=True, label="saturated: " + ",".join(why))
        if above.get("invalid"):
            rec["step_above_invalid"] = above["invalid"]
            rec["label"] += " (D-111: the step above is invalid, %s, and still broke the limit)" % above["invalid"]
    else:
        rec.update(saturated=False, label="not saturated: the step above met every limit")
    return rec


def peak_verdict(sw: dict, reading_step: str | None, lateness_ms: float) -> dict | None:
    """An SLO-free peak reads the highest achieved rate, which is usually the step the ramp stopped on, so there is no
    step above it. The ramp stopped on a system criterion at that step (errors, p99 > 10x the target, achieved < 90%
    of offered, every in-flight slot taken), and that step is the saturation evidence, with a healthy client: scheduler
    lag p99 under the lateness limit unless every slot was taken (D-76), client CPU under the limit."""
    rp = sw.get("ramp") or {}
    if rp.get("stop") != "saturated":
        return None
    st = next((s for s in sw.get("steps") or [] if s.get("step") == reading_step), None)
    last = (sw.get("steps") or [None])[-1]
    if st is None or last is None or st.get("step") != last.get("step"):
        return None
    cap = _cap_full(st)
    reason = ", ".join(rp.get("reasons") or []) or str(sw.get("stop"))
    rec = {"reading_step": reading_step, "step_above": None, "stop_reason": reason, "peak_stop_step": st["step"],
           "step_above_inflight_cap_hit": cap}
    if cap:
        rec["backpressure"] = _bp(st)
    if ((st.get("lag_p99_ms") or 0) >= lateness_ms and not cap) or \
            (st.get("client_cpu_pct") or 0) >= CLIENT_CPU_LIMIT:
        rec.update(saturated=False, label="not saturated: client limit")
    else:
        rec.update(saturated=True, label="saturated: %s (at the peak step)" % reason)
    return rec


def _sweeps(result: dict):
    """(container, slo, max_err) for every sweep-shaped part of a result."""
    if result.get("steps") and isinstance(result.get("steps"), list):
        yield result
    for k in ("levels", "holds", "peaks", "probes"):
        for v in (result.get(k) or {}).values() if isinstance(result.get(k), dict) else result.get(k) or []:
            if isinstance(v, dict) and v.get("steps"):
                yield v


def annotate(ad: str, system: str, result: dict) -> dict:
    if not isinstance(result, dict) or system not in ("os", "ch", "cs"):
        return result
    parts = list(_sweeps(result))
    if not parts:
        return result
    tel = Telemetry(ad)
    lim = float(result.get("lateness_limit_ms", 5.0))
    for sw in parts:
        for s in sw["steps"]:
            if s.get("t0_wall") and s.get("t1_wall"):
                s.update(tel.window(system, s["t0_wall"], s["t1_wall"]))
        slo = float(sw.get("slo_p99_ms") or result.get("slo_p99_ms") or 1000)
        me = float(sw.get("max_error_rate") or result.get("max_error_rate") or 0.001)
        rs = sw.get("saturation_reading_step") or ((sw.get("reading") or {}).get("best") or {}).get("step")
        sat = verdict(sw["steps"], rs, slo, me, lim)
        inh = sw.get("saturation_inherit")
        if not sat["saturated"] and sat.get("step_above") is None and isinstance(inh, dict) and inh.get("saturated") \
                and held_at_knee(sw, rs):
            # a hold sustained at the knee itself: the knee's own evidence (the sweep's step above it) applies
            sat = dict(inh, label=inh.get("label", "") + " (from the source sweep)", inherited=True)
        if not sat["saturated"] and sat.get("step_above") is None and isinstance(sw.get("peak"), dict):
            sat = peak_verdict(sw, rs, lim) or sat
        sat = hold_window_verdict(sw, sat, lim)
        from . import overload_first
        sat = overload_first.apply(ad, sw, sat, slo, me, lim, CLIENT_CPU_LIMIT)      # D-107
        sw["saturation"] = sat
        sw.setdefault("reading", {})["scored"] = bool(sat["saturated"])
        sw["stop_reason"] = sat.get("stop_reason")
    return result


HOLD_NA = "not applicable (no knee in the source sweep)"


def held_at_knee(sw: dict, reading_step: str | None) -> bool:
    """Whether a hold was sustained at its first level, the knee rate. A level held below an invalid one also has no
    valid step above it, but the source sweep's evidence lies above the knee, not above the held rate (D-90)."""
    steps = sw.get("steps") or []
    return bool(reading_step) and bool(steps) and steps[0].get("step") == reading_step


def hold_na(h: dict) -> bool:
    """D-90: a hold whose source sweep has no knee (no step met its target) has nothing to hold; the source's own
    "no knee" is the result. Older results carry only the skip text."""
    return bool(h.get("na")) or str(h.get("skipped") or "").endswith("has no knee")


def hold_window_verdict(sw: dict, sat: dict, lateness_ms: float = 5.0) -> dict:
    """D-90: a hold held below its knee is judged by the step above it (the higher rate it did not sustain). That step
    failed the hold's own rule: a fixed window broke the target or the error limit. Its whole-step p99 can still meet
    the target, so the sweep verdict alone calls the held rate "not saturated". A window of the step above that broke
    the target is the saturation evidence (with a healthy client at that step)."""
    if sat.get("saturated") or not sat.get("step_above") or sat.get("driver_stall"):
        return sat
    st = next((s for s in sw.get("steps") or [] if s.get("step") == sat["step_above"] and s.get("windows")), None)
    if st is None or _client_bad(st, lateness_ms):
        return sat
    slo = float(sw.get("slo_p99_ms") or 0) or None
    me = float(sw.get("max_error_rate") or 0.001)
    bad = [w for w in st["windows"] if w.get("requests") and (
        (slo and (w.get("p99_ms") is None or w["p99_ms"] > slo)) or (w.get("error_rate") or 0) >= me)]
    if not bad or slo is None:
        return sat
    w = max(bad, key=lambda x: x.get("p99_ms") or 0)
    why = "slo" if w.get("p99_ms") is None or w["p99_ms"] > slo else "errors"
    return dict(sat, saturated=True, stop_reason=why, rule="hold window (D-90)",
                label="saturated: %s (window %s of the step above: p99 %.0f ms, target %.0f ms)" % (
                    why, w.get("window"), w.get("p99_ms") or float("nan"), slo),
                windows_broken=[x.get("window") for x in bad], engine_label=sat.get("label"))


SAT_TYPES = {"sweep", "sweep_ingest", "hold", "peak", "saturation_probe"}


def _parts(result: dict) -> list:
    """(name, part) of every sweep-shaped part: the result itself, or its levels, holds, peaks."""
    out = []
    if isinstance(result.get("steps"), list) and result.get("steps"):
        out.append(("", result))
    for k in ("levels", "holds", "peaks"):
        v = result.get(k)
        if isinstance(v, dict):
            out += [("%s %s" % (k[:-1], n), x) for n, x in v.items() if isinstance(x, dict)]
    return out


def d77_failures(test_type: str, result: dict) -> list:
    """D-77: every throughput test ramps until each system saturates; a part that did not saturate the system fails
    the unit. Returns the failure reasons (empty: the unit passes this rule).
    - sweep, saturation_probe, sweep_ingest (each level): the saturation verdict must be `saturated`;
    - peak: the ramp must have ended on a system criterion (and the client was not the limit); a peak whose ramp
      stopped on a driver pause (D-91, obench.driver_pause) is not measured and does not fail the unit;
    - hold: holds at a knee and inherits it: the source sweep's verdict must be `saturated`; a hold whose source
      sweep has no knee is not applicable and does not fail the unit (D-90)."""
    if test_type not in SAT_TYPES or not isinstance(result, dict):
        return []
    out = []
    parts = _parts(result)
    if not parts:
        return ["no sweep in the result"]
    for name, v in parts:
        tag = (name + ": ") if name else ""
        if test_type == "hold":
            if hold_na(v):
                continue
            if v.get("skipped"):
                out.append(tag + "no knee to hold (%s)" % v["skipped"])
                continue
            inh = v.get("saturation_inherit") or {}
            if not inh.get("saturated"):
                out.append(tag + "the source knee did not saturate the system (%s)" % (inh.get("label") or "no verdict"))
            continue
        if v.get("skipped"):
            out.append(tag + str(v["skipped"]))
            continue
        rp = v.get("ramp") or {}
        sat = v.get("saturation") or {}
        if test_type == "peak":
            if v.get("driver_pause"):               # D-91: the ramp stopped on a driver pause, not measured
                continue
            if rp.get("stop") != "saturated":
                out.append(tag + "not saturated: %s" % (v.get("stop") or rp.get("stop")))
            elif "client limit" in str(sat.get("label")):
                out.append(tag + sat["label"])
            continue
        if not sat.get("saturated"):
            why = sat.get("label") or "no saturation verdict"
            if rp.get("stop") and rp.get("stop") != "saturated":
                why += "; ramp stopped: %s" % rp["stop"]
            out.append(tag + why)
    return out
