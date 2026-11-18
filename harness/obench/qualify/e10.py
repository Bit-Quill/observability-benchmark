# SPDX-License-Identifier: Apache-2.0
"""Experiment E10: every catalog query once on both engines (explain, then execute), answers saved, ClickHouse
translations compared with the OS-OPT answers under each query's equivalence rule.

Literals come from the load's pools (pools.json) with rotation index 0: window offset 0 (the window ends at the
fixed dataset end) and the first element of every pool. Outputs in OUT_DIR: answers-os.jsonl, answers-ch.jsonl,
compare.json, status.json. Latencies in these files are diagnostic only.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import time
from pathlib import Path

import yaml

from ..env import REPO, names
from .compare import compare, degenerate

CATALOG = REPO / "queries" / "catalog"
SPECIAL = ("params.yaml", "mixes.yaml")


def catalog_files(catalog_dir=CATALOG) -> list:
    # D-124: an overlay of other texts (clickstack.yaml) is not a catalog file
    return [p.name for p in sorted(Path(catalog_dir).glob("*.yaml")) if p.name not in SPECIAL
            and "\nschema: obench-catalog-overlay/1" not in "\n" + p.read_text(encoding="utf-8")]
UNSUPPORTED_MARKERS = ("unsupported", "not supported", "syntaxcheckexception", "is not allowed",
                       "unsupportedoperation")


def parse_len(s: str) -> dt.timedelta:
    n, u = int(s[:-1]), s[-1]
    return {"m": dt.timedelta(minutes=n), "h": dt.timedelta(hours=n), "d": dt.timedelta(days=n)}[u]


def load_catalog(catalog_dir=CATALOG):
    params = yaml.safe_load((Path(catalog_dir) / "params.yaml").read_text())
    out = []
    for f in catalog_files(catalog_dir):
        d = yaml.safe_load((Path(catalog_dir) / f).read_text())
        for q in d["queries"]:
            out.append({**q, "file": f, "macros": d.get("macros") or {}})
    return params, out


def literals(params: dict, pools: dict, q: dict, i: int = 0) -> dict:
    end = dt.datetime.fromisoformat(params["dataset_end"].replace("Z", "+00:00"))
    w = params["windows"][q["window"]]
    t1 = end - parse_len(w["offsets"][i % len(w["offsets"])])
    t0 = t1 - parse_len(w["length"])
    f = "%Y-%m-%d %H:%M:%S"
    vals = {"t0": t0.strftime(f), "t1": t1.strftime(f), "t0_m5": (t0 - dt.timedelta(minutes=5)).strftime(f),
            "os_size_limit": 10000}
    for p in q.get("params") or []:
        spec = (params.get("pools") or {}).get(p)
        if not spec:
            continue
        if "values" in spec:
            vals[p] = spec["values"][i % len(spec["values"])]
        else:
            pool = pools.get(spec["source"].split("#", 1)[1]) or []
            if isinstance(pool, dict):          # D-98 pool by window offset: the window at offset 0 here
                pool = pool.get("0d") or next(iter(pool.values()), [])
            pool = [x["value"] if isinstance(x, dict) and "value" in x else x for x in pool]
            vals[p] = pool[i % len(pool)] if pool else None
        if p == "phrase" and vals.get(p):         # its two words, as obench.render.literals derives them (Q44)
            parts = str(vals[p]).split(" ")
            vals["phrase_t1"], vals["phrase_t2"] = parts[0], parts[-1]
    return vals


def render(text: str, macros: dict, vals: dict) -> str:
    for _ in range(3):
        for k, v in macros.items():
            text = text.replace("${" + k + "}", " ".join(str(v).split()))
    for k, v in vals.items():
        if v is not None:
            text = text.replace("${" + k + "}", str(v))
    left = re.findall(r"\$\{(\w+)\}", text)
    if left:
        raise KeyError(f"unrendered placeholders {sorted(set(left))}")
    return text.strip()


def render_eq(eq: dict, vals: dict) -> dict:
    out = {}
    for k, v in (eq or {}).items():
        out[k] = render(v, {}, vals) if isinstance(v, str) and "${" in v else v
    return out


def needs_ref(eq: dict) -> bool:
    return eq.get("rule") in ("distinct", "topn_by_approx_metric") or \
        any(v in ("percentile", "distinct") for v in (eq.get("metrics") or {}).values())


def exactify(sql: str) -> str:
    sql = re.sub(r"\bquantiles\(", "quantilesExact(", sql)
    sql = re.sub(r"\bquantile\(", "quantileExact(", sql)
    return re.sub(r"\buniq\(", "uniqExact(", sql)


def os_status(r) -> str:
    if r.status == "ok":
        return "ok"
    low = (r.error or "").lower()
    return "unsupported" if any(m in low for m in UNSUPPORTED_MARKERS) else r.status


def _rec(q, system, lang, text, ex, r):
    return {"id": q["id"], "data": q.get("data"), "system": system, "lang": lang, "text": text,
            "explain": {"status": ex.status, "error": (ex.error or "")[:3000] or None},
            "status": os_status(r) if system == "os" else r.status, "error": (r.error or "")[:4000] or None,
            "http_status": r.http_status, "columns": r.columns, "rows": r.rows, "n_rows": r.n_rows,
            "n_bytes": r.n_bytes, "elapsed_ms_diagnostic": round((r.t_end_ns - r.t_start_ns) / 1e6, 3)}


def run_e10(env: dict, pools: dict, out_dir: str, *, only=None, timeout_s: float = 120.0, backends=None) -> dict:
    from ..backends.chhttp import ChBackend
    from ..backends.osql import SqlBackend
    from ..backends.ppl import PplBackend
    params, queries = load_catalog()
    nm = names(env)
    if backends is None:
        backends = {"ppl": PplBackend(env), "sql": SqlBackend(env), "ch": ChBackend(env)}
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    fos, fch = open(out / "answers-os.jsonl", "w"), open(out / "answers-ch.jsonl", "w")
    results = []
    try:
        for q in queries:
            if only and q["id"] not in only:
                continue
            # literal set 0, or the first of sets 0..2 whose ClickHouse answer is informative (a parameterised query
            # whose first literals select nothing would only show that both engines return nothing)
            n_sets = 3 if [p for p in (q.get("params") or []) if p != "window"] else 1
            for i in range(n_sets):
                vals = {**literals(params, pools, q, i), **{k: v for k, v in nm.items() if k != "load"}}
                ch_text = render(q["clickhouse_sql"], q["macros"], vals)
                ch_r = backends["ch"].execute(ch_text, timeout_s=timeout_s,
                                              query_id=f"e10-{q['id']}-{i}-{int(time.time())}")
                if ch_r.status != "ok" or not degenerate(ch_r.rows):
                    break
            eq = render_eq(q.get("equivalence") or {}, vals)
            item = {"id": q["id"], "data": q.get("data"), "rule": eq.get("rule"), "literal_set": i,
                    "literals": {k: vals[k] for k in vals if k in (q.get("params") or []) or k in ("t0", "t1")}}
            ch_ex = backends["ch"].explain(ch_text)
            fch.write(json.dumps(_rec(q, "ch", "chsql", ch_text, ch_ex, ch_r), default=str) + "\n")
            item["ch"] = {"status": ch_r.status, "n_rows": ch_r.n_rows, "error": (ch_r.error or "")[:500] or None,
                          "explain": ch_ex.status}
            ref = None
            if ch_r.status == "ok" and needs_ref(eq):
                ref = backends["ch"].execute(exactify(ch_text), timeout_s=timeout_s * 5,
                                             query_id=f"e10-{q['id']}-ref-{int(time.time())}")
                item["ref"] = {"status": ref.status, "error": (ref.error or "")[:500] or None}
                fch.write(json.dumps(_rec(q, "ch", "chsql-exact-ref", exactify(ch_text), ch_ex, ref),
                                     default=str) + "\n")
                if ref.status != "ok":
                    ref = None
            for lang, key in (("ppl", "ppl"), ("sql", "opensearch_sql")):
                if not q.get(key):
                    continue
                text = render(q[key], q["macros"], vals)
                b = backends[lang]
                ex = b.explain(text)
                r = b.execute(text, timeout_s=timeout_s, query_id=f"e10-{q['id']}-{lang}")
                rec = _rec(q, "os", lang, text, ex, r)
                fos.write(json.dumps(rec, default=str) + "\n")
                li = {"status": rec["status"], "explain": ex.status, "n_rows": r.n_rows,
                      "error": (r.error or "")[:800] or None}
                if r.status == "ok" and ch_r.status == "ok":
                    v, d = compare(eq, r.columns, r.rows, ch_r.columns, ch_r.rows,
                                   ref_cols=ref.columns if ref else None, ref_rows=ref.rows if ref else None,
                                   ch_exec=lambda s: backends["ch"].execute(s, timeout_s=timeout_s, query_id=""),
                                   ch_sql=ch_text, ms=q.get("data") == "qlogs")
                    li.update({"verdict": v, "detail": d[:1500],
                               "degenerate": degenerate(r.rows) and degenerate(ch_r.rows)})
                item[lang] = li
            p = item.get("ppl", {})
            item["verified"] = p.get("verdict") in ("match", "approx") and not p.get("degenerate")
            results.append(item)
            print(json.dumps({"id": q["id"], "ch": item["ch"]["status"], "ppl": p.get("status"),
                              "verdict": p.get("verdict"), "degenerate": p.get("degenerate"),
                              "sql": (item.get("sql") or {}).get("verdict")}), flush=True)
    finally:
        fos.close()
        fch.close()
    summ = {"queries": len(results), "ch_ok": sum(r["ch"]["status"] == "ok" for r in results)}
    for k in ("ok", "unsupported", "error", "timeout", "rejected"):
        summ[f"ppl_{k}"] = sum((r.get("ppl") or {}).get("status") == k for r in results)
    for k in ("match", "approx", "mismatch", "unchecked"):
        summ[f"verdict_{k}"] = sum((r.get("ppl") or {}).get("verdict") == k for r in results)
    summ["degenerate_matches"] = sum(bool((r.get("ppl") or {}).get("degenerate")) and
                                     (r.get("ppl") or {}).get("verdict") in ("match", "approx") for r in results)
    summ["verified"] = sum(r["verified"] for r in results)
    (out / "compare.json").write_text(json.dumps(results, indent=1, default=str))
    (out / "status.json").write_text(json.dumps(summ, indent=1))
    return summ


def mark_catalog(compare_json: str, catalog_dir=CATALOG) -> dict:
    """Set `translation: verified|provisional` on every catalog query from an E10 compare.json."""
    res = {r["id"]: r for r in json.loads(Path(compare_json).read_text())}
    changed = {}
    for f in catalog_files(catalog_dir):
        p = Path(catalog_dir) / f
        lines = p.read_text().splitlines(keepends=True)
        out, cur, has_tr = [], None, False
        for i, line in enumerate(lines):
            m = re.match(r"^  - id: (\S+)", line)
            if m:
                cur, has_tr = m.group(1), False
            if cur in res and re.match(r"^    translation: ", line):
                val = "verified" if res[cur]["verified"] else "provisional"
                out.append(f"    translation: {val}\n")
                changed[cur] = val
                has_tr = True
                continue
            out.append(line)
            if cur in res and not has_tr and re.match(r"^    params: ", line):
                nxt = lines[i + 1] if i + 1 < len(lines) else ""
                if not re.match(r"^    translation: ", nxt):
                    val = "verified" if res[cur]["verified"] else "provisional"
                    out.append(f"    translation: {val}\n")
                    changed[cur] = val
                    has_tr = True
        p.write_text("".join(out))
    return changed
