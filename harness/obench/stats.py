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


def boot_medians(rounds, B: int = BOOT, rng=None) -> np.ndarray:
    """B hierarchical bootstrap replicates of the pooled median: draw len(rounds) rounds with replacement, then
    within each drawn round draw as many iterations as it has, with replacement."""
    rng = rng or np.random.default_rng(0)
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
    return np.nanmedian(np.concatenate(cols, axis=1), axis=1)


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
    error_rate, step}] (knee repeats appear as several entries of the same step; merge_samples: their median)."""
    by = {}
    for s in steps:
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
