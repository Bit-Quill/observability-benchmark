# SPDX-License-Identifier: Apache-2.0
"""Qualification and compatibility: host parity (TC-ENV-01..04), driver floor (TC-CAL-01), version/settings gates
(G-01, G-11, G-14), template re-test (G-15), cold-state check (G-16), the all-queries check (E10) and the
engine-side end-to-end run (`python -m obench.qualify`).

run(env, test_id, system, params, out_dir) is the hook the run core calls; it returns
{"status": "pass"|"fail"|"skip", ...evidence}.
"""
from __future__ import annotations


def _status(ok):
    return "pass" if ok else "fail"


def _g01_baseline(out_dir: str, r: dict | None = None):
    """Versions seen by the first G-01 of the run; every later G-01 compares with them (a change halts the run)."""
    import json
    from pathlib import Path
    p = Path(out_dir).resolve().parent.parent / "compat" / "g01-baseline.json"
    if r is None:
        return json.loads(p.read_text()) if p.exists() else None
    if not p.exists() and r.get("pass"):
        p.parent.mkdir(parents=True, exist_ok=True)
        cur = r["current"]
        p.write_text(json.dumps({k: cur[k] for k in ("os_engine_version", "os_service_software", "ch_versions",
                                                     "ch_git_hashes")}, indent=1))
    return None


def run(env: dict, test_id: str, system: str, params: dict, out_dir: str) -> dict:
    params = params or {}
    if test_id in ("TC-ENV-01", "TC-ENV-02", "TC-ENV-03", "TC-ENV-04"):
        from . import hosts
        fn = {"TC-ENV-01": lambda: hosts.env01(env),
              "TC-ENV-02": lambda: hosts.env02(env, int(params.get("seconds", 60))),
              "TC-ENV-03": lambda: hosts.env03(env, int(params.get("seconds", 30))),
              "TC-ENV-04": lambda: hosts.env04(env, int(params.get("seconds", 10)))}[test_id]
        r = fn()
        return {"status": _status(r.get("pass")), **r}
    if test_id == "TC-CAL-01":
        from .cal import cal01
        r = cal01(env, out_dir, n_noop=int(params.get("requests", 1000)), n_cross=int(params.get("cross", 100)),
                  cross=params.get("cross_queries"))
        return {"status": _status(r["pass"]), **r}
    if test_id in ("G-04", "G-05", "G-08", "G-14"):
        from .hooks import run_hook
        return run_hook(env, test_id, system, params, out_dir)
    from . import compat
    if test_id == "G-01":
        r = compat.g01(env, out_dir, params.get("lock") or _g01_baseline(out_dir), system=system)
        _g01_baseline(out_dir, r)
    elif test_id == "G-11":
        r = compat.g11(env, out_dir)
    elif test_id == "G-15":
        from .template_retest import retest
        r = retest(env, out_dir, params.get("dataset") or "samples/v3/XS-sortbug-repro")
        return {"status": "pass", "reported_not_blocking": True, **r}
    elif test_id == "G-17":
        from .invariants import run as g17
        tier = params.get("tier") or "S"
        r = g17(env, out_dir, ((env.get("datasets") or {}).get(tier) or {}).get("pools"),
                system=system if system in ("ch", "cs") else "cs")
    elif test_id == "G-16":
        from ..cold import EngColdCycler
        c = EngColdCycler()
        from ..systems import engine
        res = {s: c.cycle(env, s, out_dir) for s in ((engine(system),) if engine(system) in ("os", "ch")
                                                    else ("ch", "os"))}
        r = {"gate": "G-16", "pass": all(x["g16_pass"] for x in res.values()), "cycles": res}
    else:
        return {"status": "skip", "reason": f"{test_id} is not an engine-side check"}
    return {"status": _status(r["pass"]), **r}
