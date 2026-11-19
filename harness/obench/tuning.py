# SPDX-License-Identifier: Apache-2.0
"""T1 tuning by a fixed rule (docs/test-plan.md section 6, D-62).

The candidates and the selection rule live in `plans/T1-candidates.yaml` and are fixed before any candidate runs.
The campaign `tune` job runs one trial per candidate slot (slot k runs OS-OPT candidate k and ClickHouse candidate k
side by side, slot 0 is each system's T0 baseline), reads each trial's measurements with `metrics`, and applies
`select`. A tuned round loads with the selected settings through env `tuning` (applied here and by the loaders).

Settings a candidate may carry (anything else is refused when the file is read):
    os layout: index_settings {"*"|logs|spans|qlogs: {setting: value}}        create-time index settings
    os load:   load_settings {setting: value}, after_load_settings {...}      at creation, then after the load
    ch layout: ddl {logs|spans: {order_by: "...", add_indexes: [...], table_settings: {...}}}
    ch load:   insert_settings {setting: value}                                per INSERT
A load candidate leaves the stored layout and every query-time setting as T0 (its settings end with the load), so
the selected layout candidate and the selected load candidate are applied together.

CLI (on a client host): `python -m obench.tuning preflight|metrics ...`.
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import os
import re
import sys

import yaml

SCHEMA = "obench-tuning/1"
SYSTEMS = ("os", "ch")
KINDS = ("baseline", "layout", "load")
ALLOWED = {("os", "layout"): {"index_settings"}, ("os", "load"): {"load_settings", "after_load_settings"},
           ("ch", "layout"): {"ddl"}, ("ch", "load"): {"insert_settings"}}
CH_DDL_KEYS = {"order_by", "add_indexes", "table_settings"}
OS_TARGETS = ("*", "logs", "spans", "qlogs")
CH_TARGETS = ("logs", "spans")
RULE_KEYS = {"min_gain": float, "tie_band": float, "ingest_margin": float, "storage_margin": float,
             "load_query_margin": float, "min_hot": int}
DEFAULT_CANDIDATES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "plans",
                                  "T1-candidates.yaml")


# ------------------------------------------------------------------ candidates file
def load_candidates(path: str = DEFAULT_CANDIDATES) -> dict:
    raw = open(path, "rb").read()
    doc = yaml.safe_load(raw) or {}
    if doc.get("schema") != SCHEMA:
        raise ValueError("%s: schema must be %s" % (path, SCHEMA))
    rule = doc.get("rule") or {}
    for k, typ in RULE_KEYS.items():
        if k not in rule:
            raise ValueError("rule: missing %s" % k)
        rule[k] = typ(rule[k])
    counts = {}
    seen = set()
    for s in SYSTEMS:
        cs = (doc.get("systems") or {}).get(s) or []
        counts[s] = len(cs)
        if not cs or cs[0].get("kind") != "baseline":
            raise ValueError("%s: the first candidate must be the baseline" % s)
        for i, c in enumerate(cs):
            cid, kind, st = c.get("id"), c.get("kind"), c.get("settings") or {}
            if not cid or cid in seen:
                raise ValueError("candidate id %r missing or repeated" % cid)
            seen.add(cid)
            if kind not in KINDS:
                raise ValueError("%s: kind %r not in %s" % (cid, kind, KINDS))
            if not c.get("reason") or not c.get("doc"):
                raise ValueError("%s: needs a reason and a documentation reference" % cid)
            if kind == "baseline":
                if i:
                    raise ValueError("%s: only the first candidate is the baseline" % cid)
                if st:
                    raise ValueError("%s: the baseline carries no settings" % cid)
                continue
            bad = set(st) - ALLOWED[(s, kind)]
            if bad or not st:
                raise ValueError("%s: %s candidates may set only %s (got %s)" % (cid, kind,
                                                                              sorted(ALLOWED[(s, kind)]), sorted(st)))
            if s == "os" and "index_settings" in st and set(st["index_settings"]) - set(OS_TARGETS):
                raise ValueError("%s: index_settings targets must be in %s" % (cid, OS_TARGETS))
            if s == "ch" and "ddl" in st:
                for t, d in st["ddl"].items():
                    if t not in CH_TARGETS or set(d) - CH_DDL_KEYS:
                        raise ValueError("%s: ddl %s may set only %s" % (cid, t, sorted(CH_DDL_KEYS)))
    if counts["os"] != counts["ch"]:
        raise ValueError("equal effort: %d OS-OPT candidates, %d ClickHouse candidates" % (counts["os"], counts["ch"]))
    import hashlib
    return {"path": path, "sha256": hashlib.sha256(raw).hexdigest(), "rule": rule, "plan": doc.get("trial_plan"),
            "systems": {s: doc["systems"][s] for s in SYSTEMS}, "slots": counts["os"]}


def slot(cands: dict, k: int) -> dict:
    """Settings of trial slot k: {"os": {...}, "ch": {...}, "ids": {"os": id, "ch": id}}."""
    out = {"ids": {}}
    for s in SYSTEMS:
        c = cands["systems"][s][k]
        out[s] = copy.deepcopy(c.get("settings") or {})
        out["ids"][s] = c["id"]
    return out


# ------------------------------------------------------------------ applying env `tuning`
def of(env: dict, system: str) -> dict:
    return ((env or {}).get("tuning") or {}).get(system) or {}


def os_create_settings(env: dict, target: str) -> dict:
    tu = of(env, "os")
    out = {}
    for k in ("*", target):
        out.update((tu.get("index_settings") or {}).get(k) or {})
    out.update(tu.get("load_settings") or {})
    return out


def os_after_load(env: dict, index: str, http=None) -> dict | None:
    """Apply `after_load_settings` (e.g. reset refresh_interval) once the load of `index` has ended."""
    st = of(env, "os").get("after_load_settings")
    if not st:
        return None
    if http is None:
        from .backends.ppl import os_http
        http = os_http(env)
    code, j = http.json("PUT", "/%s/_settings" % index, st)
    if code >= 300:
        raise RuntimeError("after-load settings on %s: HTTP %s %s" % (index, code, json.dumps(j)[:800]))
    return {"index": index, "settings": st, "status": code}


def ch_apply_ddl(sql: str, env: dict, target: str) -> str:
    d = (of(env, "ch").get("ddl") or {}).get(target) or {}
    if d.get("order_by"):
        sql, n = re.subn(r"(?m)^ORDER BY .*$", "ORDER BY (%s)" % d["order_by"], sql)
        if n != 1:
            raise ValueError("ch ddl %s: ORDER BY not found once" % target)
    if d.get("add_indexes"):
        add = ",\n    ".join(d["add_indexes"])
        # the exporter's templates close the column list on the ENGINE line (`) ENGINE = MergeTree()`)
        sql, n = re.subn(r"\n\)\s*ENGINE", ",\n    %s\n)\nENGINE" % add, sql, count=1)
        if n != 1:
            raise ValueError("ch ddl %s: column list end not found" % target)
    if d.get("table_settings"):
        kv = ", ".join("%s = %s" % (k, v) for k, v in d["table_settings"].items())
        if re.search(r"(?m)^SETTINGS ", sql):
            sql = re.sub(r"(?m)^(SETTINGS .*?)\s*;?\s*$", r"\1, " + kv.replace("\\", "\\\\"), sql, count=1)
        else:
            sql = sql.rstrip().rstrip(";") + "\nSETTINGS " + kv
    return sql


def ch_insert_settings(env: dict) -> dict:
    return dict(of(env, "ch").get("insert_settings") or {})


# ------------------------------------------------------------------ preflight: are the settings accepted?
def preflight(env: dict, cands: dict) -> dict:
    """Create every non-baseline candidate's indexes / tables empty under scratch names and drop them again. A
    refusal is recorded verbatim; that candidate is excluded before any trial (its slot runs the baseline)."""
    from .loaders.ch_insert import TABLES, local_ddl
    from .loaders.os_bulk import TARGETS, index_body
    out = {}
    for s in SYSTEMS:
        for i, c in enumerate(cands["systems"][s]):
            if c["kind"] == "baseline":
                continue
            e = dict(env, tuning={s: c["settings"]})
            res = {"system": s, "ok": True, "checked": []}
            try:
                if s == "os":
                    from .backends.ppl import os_http
                    http = os_http(e)
                    for t in TARGETS:
                        idx = "obench-tunepf-%d-%s" % (i, t)
                        http.json("DELETE", "/" + idx)
                        code, j = http.json("PUT", "/" + idx, index_body(e, t))
                        res["checked"].append(idx)
                        http.json("DELETE", "/" + idx)
                        if code >= 300:
                            res.update(ok=False, error="create %s: HTTP %s %s" % (idx, code, json.dumps(j)[:1500]))
                            break
                    if res["ok"] and c["settings"].get("after_load_settings"):
                        idx = "obench-tunepf-%d-logs" % i
                        http.json("PUT", "/" + idx, index_body(e, "logs"))
                        try:
                            os_after_load(e, idx, http)
                        except RuntimeError as ex:
                            res.update(ok=False, error=str(ex))
                        http.json("DELETE", "/" + idx)
                else:
                    from .backends.chhttp import ChHttp
                    h = ChHttp(e)
                    host = h.hosts[0]
                    db = "obench_tunepf_%d" % i
                    h.command("CREATE DATABASE IF NOT EXISTS %s" % db, host=host)
                    try:
                        for t in TABLES:
                            h.command(local_ddl(db, t, e), host=host)
                            res["checked"].append("%s.%s_local" % (db, TABLES[t][0]))
                        ins = ch_insert_settings(e)
                        if ins:
                            h.query("SELECT 1", host=host, settings=ins)
                    finally:
                        h.command("DROP DATABASE IF EXISTS %s SYNC" % db, host=host)
            except Exception as ex:  # noqa: BLE001  a refusal is data, recorded verbatim
                res.update(ok=False, error="%s: %s" % (type(ex).__name__, str(ex)[:1500]))
            out[c["id"]] = res
    return out


# ------------------------------------------------------------------ metrics of one trial run
def _unit(run_dir: str, unit: str):
    try:
        um = json.load(open(os.path.join(run_dir, unit, "manifest.json")))
    except (OSError, ValueError):
        return None, None
    if not um.get("attempts"):
        return None, None
    k = um.get("current") or len(um["attempts"])
    att = um["attempts"][k - 1]
    try:
        res = json.load(open(os.path.join(run_dir, unit, "a%d" % k, "result.json")))
    except (OSError, ValueError):
        res = None
    return att.get("status"), res


def metrics(run_dir: str, system: str, round_no: int = 1) -> dict:
    units = {"TC-ING-01": "r%d-TC-ING-01-%s" % (round_no, system), "TC-STO-01": "r%d-TC-STO-01-%s" % (round_no, system),
             "TC-VAL-01": "r%d-TC-VAL-01-both" % round_no, "TC-SER-01": "r%d-TC-SER-01-%s" % (round_no, system)}
    st, res = {}, {}
    for t, u in units.items():
        st[t], res[t] = _unit(run_dir, u)
    m = {"system": system, "units": st, "valid": all(v == "done" for v in st.values())}
    ing = res.get("TC-ING-01") or {}
    m["ingest_rows_per_s"] = ing.get("rows_per_s")
    sto = (res.get("TC-STO-01") or {}).get("targets") or {}
    m["storage_bytes"] = sum(int(v.get("bytes") or 0) for v in sto.values()) if sto else None
    m["scored"] = sorted((res.get("TC-VAL-01") or {}).get("scored") or [])
    hot = {}
    for q, v in ((res.get("TC-SER-01") or {}).get("queries") or {}).items():
        s = v.get("summary") or {}
        hot[q] = {"p50": s.get("p50"), "n": int(s.get("n") or 0), "errors": int(v.get("errors") or 0)}
    m["hot"] = hot
    return m


# ------------------------------------------------------------------ the selection rule (D-62)
def geomean(vals) -> float | None:
    v = [x for x in vals if x and x > 0 and math.isfinite(x)]
    return math.exp(sum(math.log(x) for x in v) / len(v)) if v else None


def evaluate(rule: dict, cand: dict, base: dict, m: dict | None, preflight_res: dict | None = None) -> dict:
    """Constraints and objective of one candidate against its system's baseline trial."""
    ev = {"id": cand["id"], "kind": cand["kind"], "eligible": False, "reasons": []}
    if preflight_res and not preflight_res.get("ok", True):
        ev["reasons"].append("refused at preflight: %s" % preflight_res.get("error"))
        return ev
    if m is None:
        ev["reasons"].append("trial did not run")
        return ev
    if not m.get("valid"):
        ev["reasons"].append("trial units not all valid: %s" % m.get("units"))
        return ev
    qset = base["scored"]
    missing = [q for q in qset if q not in m["scored"]]
    if missing:
        ev["reasons"].append("answer checks no longer pass for %s" % missing)
    short = [q for q in qset if (m["hot"].get(q) or {}).get("n", 0) < rule["min_hot"] or
             (m["hot"].get(q) or {}).get("errors", 1) > 0]
    if short:
        ev["reasons"].append("hot samples < %d or errors for %s" % (rule["min_hot"], short))
    ev["query_geomean_ms"] = geomean((m["hot"].get(q) or {}).get("p50") for q in qset)
    ev["ingest_rows_per_s"] = m.get("ingest_rows_per_s")
    ev["storage_bytes"] = m.get("storage_bytes")
    if ev["reasons"] or ev["query_geomean_ms"] is None or not ev["ingest_rows_per_s"] or not ev["storage_bytes"]:
        if not ev["reasons"]:
            ev["reasons"].append("objective or constraint not measurable")
        return ev
    bq, bi, bs = base["query_geomean_ms"], base["ingest_rows_per_s"], base["storage_bytes"]
    if ev["storage_bytes"] > (1 + rule["storage_margin"]) * bs:
        ev["reasons"].append("storage above the baseline by more than %.0f%%" % (100 * rule["storage_margin"]))
    if cand["kind"] == "layout":
        if ev["ingest_rows_per_s"] < (1 - rule["ingest_margin"]) * bi:
            ev["reasons"].append("ingest below the baseline by more than %.0f%%" % (100 * rule["ingest_margin"]))
        ev["objective"] = ev["query_geomean_ms"]
        ev["gain"] = 1 - ev["objective"] / bq
    else:
        if ev["query_geomean_ms"] > (1 + rule["load_query_margin"]) * bq:
            ev["reasons"].append("query geomean above the baseline by more than %.0f%%" %
                                 (100 * rule["load_query_margin"]))
        ev["objective"] = ev["ingest_rows_per_s"]
        ev["gain"] = ev["objective"] / bi - 1
    if not ev["reasons"] and ev["gain"] < rule["min_gain"]:
        ev["reasons"].append("gain %.1f%% below the %.0f%% minimum" % (100 * ev["gain"], 100 * rule["min_gain"]))
    ev["eligible"] = not ev["reasons"]
    return ev


def _pick(rule, evs, order):
    """Best eligible candidate: the largest gain; candidates within `tie_band` of the best gain are ordered by lower
    storage, then by their position in the candidates file."""
    ok = [e for e in evs if e["eligible"]]
    if not ok:
        return None
    best = max(e["gain"] for e in ok)
    band = [e for e in ok if e["gain"] >= best - rule["tie_band"]]
    band.sort(key=lambda e: (e["storage_bytes"], order[e["id"]]))
    return band[0]


def merge(a: dict, b: dict) -> dict:
    out = copy.deepcopy(a)
    for k, v in (b or {}).items():
        out[k] = merge(out.get(k) or {}, v) if isinstance(v, dict) and isinstance(out.get(k), dict) else \
            copy.deepcopy(v)
    return out


def select(cands: dict, trials: list, preflight_res: dict | None = None) -> dict:
    """Apply the rule per system. trials[k] = {"os": metrics|None, "ch": metrics|None, "ids": {...}} for slot k;
    a slot whose candidate was refused ran the baseline instead (ids name what actually ran)."""
    rule = cands["rule"]
    out = {"rule": rule, "candidates_sha256": cands["sha256"], "systems": {}}
    pre = preflight_res or {}
    for s in SYSTEMS:
        cs = cands["systems"][s]
        order = {c["id"]: i for i, c in enumerate(cs)}
        bm = (trials[0] or {}).get(s) if trials else None
        res = {"baseline": cs[0]["id"], "evaluations": [], "layout": None, "load": None, "settings": {}}
        if not bm or not bm.get("valid") or not bm.get("scored"):
            res["note"] = "baseline trial not valid; the T0 settings are kept (no candidate can be compared)"
            res["baseline_units"] = (bm or {}).get("units")
            out["systems"][s] = res
            continue
        base = {"scored": bm["scored"], "ingest_rows_per_s": bm.get("ingest_rows_per_s"),
                "storage_bytes": bm.get("storage_bytes"),
                "query_geomean_ms": geomean((bm["hot"].get(q) or {}).get("p50") for q in bm["scored"])}
        res["baseline_measured"] = base
        for k, c in enumerate(cs):
            if k == 0:
                continue
            t = trials[k] if k < len(trials) else None
            m = t.get(s) if t and (t.get("ids") or {}).get(s) == c["id"] else None
            res["evaluations"].append(evaluate(rule, c, base, m, pre.get(c["id"])))
        for track in ("layout", "load"):
            p = _pick(rule, [e for e in res["evaluations"] if e["kind"] == track], order)
            if p:
                res[track] = p["id"]
                res["settings"] = merge(res["settings"], cs[order[p["id"]]]["settings"])
        if not res["layout"] and not res["load"]:
            res["note"] = "no candidate beat the baseline under the rule; the T0 settings are kept"
        out["systems"][s] = res
    out["tuning"] = {s: out["systems"][s]["settings"] for s in SYSTEMS}
    return out


# ------------------------------------------------------------------ CLI
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="obench-tuning")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("preflight")
    p.add_argument("--env", required=True)
    p.add_argument("--candidates", default=DEFAULT_CANDIDATES)
    p.add_argument("--out", required=True)
    m = sub.add_parser("metrics")
    m.add_argument("--run-dir", required=True)
    m.add_argument("--out", required=True)
    m.add_argument("--round", type=int, default=1)
    c = sub.add_parser("check")
    c.add_argument("--candidates", default=DEFAULT_CANDIDATES)
    a = ap.parse_args(argv)
    if a.cmd == "check":
        cd = load_candidates(a.candidates)
        print("ok: %d slots per system, sha256 %s" % (cd["slots"], cd["sha256"]))
        return 0
    if a.cmd == "preflight":
        env = json.load(open(a.env))
        res = preflight(env, load_candidates(a.candidates))
    else:
        res = {s: metrics(a.run_dir, s, a.round) for s in SYSTEMS}
    tmp = a.out + ".tmp"
    with open(tmp, "w") as f:
        json.dump(res, f, indent=1, sort_keys=True, default=str)
    os.replace(tmp, a.out)
    print(json.dumps({k: v.get("ok", v.get("valid")) for k, v in res.items()}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
