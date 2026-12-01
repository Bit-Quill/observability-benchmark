# SPDX-License-Identifier: Apache-2.0
"""Statistics of test-plan section 10: per-query summaries, geometric means, hierarchical bootstrap confidence
intervals (resample rounds, then iterations within each drawn round), the A/A noise floor, the tie rule, the
extra-round rule and the rate-sweep reading."""
from __future__ import annotations

import math

import numpy as np

BOOT = 10_000
TIE_MIN = 0.05


def pct(values, p: float) -> float:
    """Percentile with linear interpolation (p in 0..100)."""
    v = np.asarray(list(values), dtype=float)
    return float(np.percentile(v, p)) if v.size else float("nan")


def summary(values) -> dict:
    v = np.asarray(list(values), dtype=float)
    if not v.size:
        return {"n": 0}
    return {"n": int(v.size), "median": float(np.median(v)), "p50": float(np.median(v)), "p90": pct(v, 90),
            "p99": pct(v, 99), "min": float(v.min()), "max": float(v.max()), "mean": float(v.mean())}


def geomean(values) -> float:
    v = [x for x in values if x and x > 0 and math.isfinite(x)]
    return math.exp(sum(math.log(x) for x in v) / len(v)) if v else float("nan")


def _round_matrix(rounds):
    rounds = [np.asarray(r, dtype=float) for r in rounds if len(r)]
    if not rounds:
        raise ValueError("no samples")
    L = max(len(r) for r in rounds)
    m = np.full((len(rounds), L), np.nan)
    for i, r in enumerate(rounds):
        m[i, :len(r)] = r
    return m, np.array([len(r) for r in rounds])


P95 = 95.0       # D-441: the percentile the reports show; linear interpolation (numpy's default, R type 7), as pct


def p95(values) -> float:
    """D-441: the P95 of one execution list by the rule of pct (k = (n - 1) * 0.95, linear between order
    statistics), computed exactly on the recorded decimal values and returned as a float, so that its rounding for
    display is defined (a binary sum could land on either side of a half step)."""
    from decimal import Decimal, localcontext
    a = sorted(Decimal(repr(float(x))) for x in values)
    if not a:
        return float("nan")
    with localcontext() as ctx:
        ctx.prec = 40
        pos = Decimal(len(a) - 1) * Decimal(95) / 100
        i = int(pos)
        return float(a[i] if i + 1 >= len(a) else a[i] + (a[i + 1] - a[i]) * (pos - i))


def boot_quantile(rounds, q: float, B: int = BOOT, rng=None) -> np.ndarray:
    """D-441: B hierarchical bootstrap replicates of the pooled q-th percentile (0..100, linear interpolation), drawn
    exactly as boot_medians draws them (the same generator calls in the same order), so a seed gives the same
    resamples for the median and for the percentile."""
    d = _boot_draws(rounds, B, rng or np.random.default_rng(0))
    # np.nanpercentile walks the rows one by one; with no gap (every drawn round as long as the longest) the
    # vectorised np.percentile gives the same values far faster
    return np.percentile(d, q, axis=1) if not np.isnan(d).any() else np.nanpercentile(d, q, axis=1)


def boot_medians(rounds, B: int = BOOT, rng=None) -> np.ndarray:
    """B hierarchical bootstrap replicates of the pooled median: draw len(rounds) rounds with replacement, then
    within each drawn round draw as many iterations as it has, with replacement."""
    return np.nanmedian(_boot_draws(rounds, B, rng or np.random.default_rng(0)), axis=1)


def _boot_draws(rounds, B, rng) -> np.ndarray:
    """The (B, total) matrix of resampled values of boot_medians (NaN where a drawn round is shorter)."""
    m, lens = _round_matrix(rounds)
    R, L = m.shape
    picks = rng.integers(0, R, size=(B, R))
    cols = []
    for k in range(R):
        rr = picks[:, k]
        ln = lens[rr]
        draw = np.floor(rng.random((B, L)) * ln[:, None]).astype(int)
        vals = m[rr[:, None], draw]
        vals[np.arange(L)[None, :] >= ln[:, None]] = np.nan
        cols.append(vals)
    return np.concatenate(cols, axis=1)


def round_spread(rounds) -> float:
    meds = [float(np.median(r)) for r in rounds if len(r)]
    return (max(meds) / min(meds) - 1.0) if len(meds) > 1 and min(meds) > 0 else 0.0


def compare_query(os_rounds, ch_rounds, B: int = BOOT, seed: int = 0, aa_p90: float = 0.0) -> dict:
    """Ratio OS/CH of pooled hot medians with a 95% CI and the tie rule reading."""
    rng = np.random.default_rng(seed)
    bo, bc = boot_medians(os_rounds, B, rng), boot_medians(ch_rounds, B, rng)
    ratios = bo / bc
    mo = float(np.median(np.concatenate([np.asarray(r, float) for r in os_rounds])))
    mc = float(np.median(np.concatenate([np.asarray(r, float) for r in ch_rounds])))
    ratio = mo / mc
    lo, hi = float(np.percentile(ratios, 2.5)), float(np.percentile(ratios, 97.5))
    thr = max(TIE_MIN, 2 * max(round_spread(os_rounds), round_spread(ch_rounds)), aa_p90)
    called = (lo > 1.0 or hi < 1.0) and abs(ratio - 1.0) > thr
    reading = ("lower latency: " + ("os" if ratio < 1 else "ch")) if called else "no measurable difference"
    return {"ratio": ratio, "lo": lo, "hi": hi, "threshold": thr, "called": called, "reading": reading,
            "os_median": mo, "ch_median": mc, "_boot": ratios}


def suite_score(per_query: dict, ids: list) -> dict | None:
    """Geometric mean of per-query ratios with a CI from the per-query bootstrap replicates (same replicate index)."""
    ids = [q for q in ids if q in per_query]
    if not ids:
        return None
    g = geomean([per_query[q]["ratio"] for q in ids])
    boots = np.vstack([np.log(per_query[q]["_boot"]) for q in ids])
    gb = np.exp(boots.mean(axis=0))
    return {"geomean": g, "lo": float(np.percentile(gb, 2.5)), "hi": float(np.percentile(gb, 97.5)), "n": len(ids)}


def aa_drift(pass1: dict, pass2: dict) -> dict:
    """TC-AA-01: per-query |median2 / median1 - 1| and its p90 (enters the tie rule)."""
    d = {}
    for q in pass1:
        if q in pass2 and len(pass1[q]) and len(pass2[q]):
            m1, m2 = float(np.median(pass1[q])), float(np.median(pass2[q]))
            if m1 > 0:
                d[q] = abs(m2 / m1 - 1.0)
    return {"per_query": d, "p90": pct(d.values(), 90) if d else 0.0}


def needs_extra_round(per_query_round_medians: dict, cv_limit: float = 0.10, share: float = 0.20) -> dict:
    cvs = {}
    for q, meds in per_query_round_medians.items():
        meds = [m for m in meds if m is not None]
        if len(meds) > 1 and np.mean(meds) > 0:
            cvs[q] = float(np.std(meds, ddof=1) / np.mean(meds))
    over = [q for q, c in cvs.items() if c > cv_limit]
    return {"cv": cvs, "over": over, "extra_round": bool(cvs) and len(over) > share * len(cvs)}


def _cap_full_sample(s: dict) -> bool:
    if "inflight_cap_full" in s:
        return bool(s["inflight_cap_full"])
    return bool(s.get("inflight_cap")) and (s.get("max_inflight") or 0) >= s["inflight_cap"]


def merge_samples(samples: list) -> dict:
    """One record for a step from all its samples (its first run and its knee repeats), the rule the sweep reading
    and the D-77 saturation verdict share (H-30): the median of every number (a missing p99 counts as unbounded:
    the step answered nothing), the in-flight cap counted full when it was full on most samples. `samples` and
    `sample_p99_ms` record what the median was taken over."""
    ss = list(samples)
    if not ss:
        return {}
    out = dict(ss[0])
    out.pop("repeat", None)
    keys = {k for s in ss for k, v in s.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
    if any("p99_ms" in s for s in ss):
        keys.add("p99_ms")
    for k in keys:
        if k == "p99_ms":
            vals = [float("inf") if s.get(k) is None else float(s[k]) for s in ss]
        else:
            vals = [float(s[k]) for s in ss if isinstance(s.get(k), (int, float)) and not isinstance(s.get(k), bool)]
        if vals:
            out[k] = float(np.median(vals))
    out["inflight_cap_full"] = sum(_cap_full_sample(s) for s in ss) * 2 > len(ss)
    out["samples"] = len(ss)
    out["sample_p99_ms"] = [s.get("p99_ms") for s in ss]
    return out


def sweep_reading(steps: list, slo_p99_ms: float, max_error_rate: float = 0.001) -> dict:
    """Max achieved rate whose p99 meets the SLO with errors below the limit. steps: [{achieved_rps, p99_ms,
    error_rate, step}] (knee repeats appear as several entries of the same step; merge_samples: their median). A
    first attempt replaced by its rerun (D-108, `superseded`) is left out."""
    by = {}
    for s in steps:
        if s.get("superseded"):
            continue
        by.setdefault(s["step"], []).append(s)
    best = None
    knee = None
    for name, ss in by.items():
        m = merge_samples(ss)
        rate, p99, err = float(m["achieved_rps"]), float(m["p99_ms"]), float(m["error_rate"])
        ok = p99 <= slo_p99_ms and err < max_error_rate
        if ok and (best is None or rate > best["rate"]):
            best = {"rate": rate, "step": name, "min": min(x["achieved_rps"] for x in ss),
                    "max": max(x["achieved_rps"] for x in ss), "repeats": len(ss)}
        if not ok and knee is None:
            knee = name
    return {"max_rate_at_slo": best["rate"] if best else 0.0, "best": best, "first_failing_step": knee}


# ------------------------------------------------------------------------------------- D-93 tool-limit rule
TOOL_LIMIT = "tool limit"
TOOL_LIMIT_HOLD = "cap full while within target: tool limit"
KNEE_TARGETS_MS = (1000.0, 2000.0, 5000.0, 10000.0)
GAP_RESOLUTION = 0.10          # a knee more than 10% below the next step run is "between X and the next step run"


def _meets(m: dict, target_ms: float, max_err: float) -> bool:
    p99 = m.get("p99_ms")
    return p99 is not None and math.isfinite(float(p99)) and float(p99) <= target_ms and \
        float(m.get("error_rate") or 0.0) < max_err


def tool_limited(m: dict, target_ms: float, max_err: float = 0.001) -> bool:
    """D-93 on one step (merged over its samples, merge_samples): the in-flight cap was full and either
    (a) the step met the target (p99 and error rate), so the full cap was not the system pushing back; or
    (b) the cap held fewer requests than a p99 at the target needs: cap < offered rate x target (Little's law),
        so requests waited for a slot before the system could show whether it meets the target.
    Such a step is not a saturation step; a reading it would set is a lower bound."""
    if not _cap_full_sample(m):
        return False
    if _meets(m, target_ms, max_err):
        return True
    cap = m.get("inflight_cap")
    rate = m.get("offered_rps") or m.get("achieved_rps")
    return bool(cap and rate) and float(cap) < float(rate) * target_ms / 1000.0


def knee_at(steps: list, target_ms: float, max_err: float = 0.001) -> dict:
    """The knee of one sweep (or of a mix's pooled sweeps) at one p99 target, read offline from its step records.
    Steps of the same name are merged over their samples (merge_samples). The knee is the highest achieved rate of
    a step that meets the target (sweep_reading). `kind`:
    - "none": no step met the target (the lowest step run was already above it);
    - "highest": every step run met it, the knee is at least the highest step run;
    - "tool limit" (D-93): the knee step or the next step above it was tool-limited (tool_limited), so the
      knee is at least the value;
    - "gap": the next step run above the knee is more than GAP_RESOLUTION above it: the knee lies between the value
      and that step;
    - "knee": otherwise.
    Returns {target_ms, kind, knee_rps, step, next_rps, next_step, lower_bound, tool_limited_steps}."""
    by = {}
    for s in steps:
        if s.get("invalid") or s.get("superseded") or (s.get("p99_ms") is None and s.get("achieved_rps") is None):
            continue
        by.setdefault(s["step"], []).append(s)
    merged = []
    for name, ss in by.items():
        m = merge_samples(ss)
        m["step"] = name
        merged.append(m)
    merged.sort(key=lambda m: (float(m.get("achieved_rps") or 0.0), float(m.get("offered_rps") or 0.0)))
    out = {"target_ms": target_ms, "kind": "none", "knee_rps": None, "step": None, "next_rps": None,
           "next_step": None, "lower_bound": False,
           "tool_limited_steps": [m["step"] for m in merged if tool_limited(m, target_ms, max_err)]}
    if not merged:
        out["kind"] = "no steps"
        return out
    ok = [m for m in merged if _meets(m, target_ms, max_err)]
    if not ok:
        return out
    best = ok[-1]
    out.update(knee_rps=float(best["achieved_rps"]), step=best["step"])
    above = [m for m in merged if float(m.get("achieved_rps") or 0) > float(best["achieved_rps"])
             and not _meets(m, target_ms, max_err)]
    nxt = above[0] if above else None
    if nxt is not None:
        out.update(next_rps=float(nxt["achieved_rps"]), next_step=nxt["step"])
    if tool_limited(best, target_ms, max_err) or (nxt is not None and tool_limited(nxt, target_ms, max_err)):
        out.update(kind=TOOL_LIMIT, lower_bound=True)
    elif nxt is None:
        out.update(kind="highest", lower_bound=True)
    elif out["next_rps"] > best["achieved_rps"] * (1.0 + GAP_RESOLUTION):
        out["kind"] = "gap"
    else:
        out["kind"] = "knee"
    return out


def knee_text(k: dict, nd: int = 1) -> str:
    """One knee_at reading as text: "553.7", "at least 553.7 (tool limit)", ">= 23.4 (highest step run)",
    "between 124.2 and 147.1 (next step run)", "no step met"."""
    if not k or k.get("knee_rps") is None:
        return "no step met"
    v = "%.*f" % (nd, k["knee_rps"])
    kind = k.get("kind")
    if kind == TOOL_LIMIT:
        return "at least %s (tool limit)" % v
    if kind == "highest":
        return ">= %s (highest step run)" % v
    if kind == "gap":
        return "between %s and %.*f (the next step run)" % (v, nd, k["next_rps"])
    return v


def hold_tool_limit(sat: dict, steps: list, target_ms: float, max_err: float = 0.001) -> dict | None:
    """D-93 for a hold, a peak or a sweep whose saturation record says the reading step itself had a full cap
    (D-76 "backpressure at the reading step"): when that step met the target, the full cap was the tool's limit,
    not the system pushing back. Returns the record relabelled (label TOOL_LIMIT_HOLD, the run-time label kept as
    engine_label, the D-76 evidence kept as `cap_full`), or None when D-93 does not apply. The verdict's other
    fields (saturated, the scored flag of its reading) are unchanged: only the reason is relabelled."""
    if not isinstance(sat, dict) or not sat.get("reading_inflight_cap_hit"):
        return None
    st = [s for s in steps or [] if s.get("step") == sat.get("reading_step")]
    if not st:
        return None
    m = merge_samples(st)
    if not (_cap_full_sample(m) and _meets(m, target_ms, max_err)):
        return None
    out = {k: v for k, v in sat.items() if k != "backpressure"}
    ev = dict(sat.get("backpressure") or {}, note="cap full while within target: tool limit")
    out.update(label=TOOL_LIMIT_HOLD, engine_label=sat.get("label"), rule="D-93", cap_full=ev)
    return out
