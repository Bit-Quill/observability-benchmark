# SPDX-License-Identifier: Apache-2.0
"""Precomputed explanations for Mission Control, built from the code tree the engine runs (read-only): what each test
measures and under which conditions, the exact query texts of both engines, the executing code location, the index
and table schemas, and the request shape each engine receives. Nothing here contacts a system under test."""
from __future__ import annotations

import glob
import re
from pathlib import Path

import yaml

REQUEST = {
    "os": {"method": "POST", "path": "/_plugins/_ppl", "body": {"query": "<ppl text with literals bound>"},
           "auth": "SigV4 (stripped)", "note": "OpenSearch SQL variants go to POST /_plugins/_sql"},
    "ch": {"method": "POST", "path": "/?database=<load database>&default_format=JSONCompact",
           "body": "<clickhouse_sql text with literals bound>", "auth": "HTTP Basic over TLS (stripped)"},
}
RESPONSE_NOTE = ("Full response bodies are not captured by the harness. What exists per unit: the request records "
                 "(status, bytes, rows, latency) in requests.parquet and the answer-check result of TC-VAL-01.")


def _read(p: Path, limit=6000):
    try:
        t = p.read_text()
    except OSError:
        return None
    return t if len(t) <= limit else t[:limit] + "\n... (truncated)"


def code_locations(src: Path) -> dict:
    out = {}
    init = src / "harness" / "obench" / "drivers" / "__init__.py"
    text = _read(init, 100000) or ""
    for typ, mod, fn in re.findall(r'"([a-z_]+)":\s*"([a-z_.]+):([a-z_]+)"', text):
        path = Path(*mod.split(".")).with_suffix(".py")
        f = src / "harness" / path
        line = None
        for i, ln in enumerate((_read(f, 10 ** 7) or "").splitlines(), 1):
            if re.match(r"def %s\(" % re.escape(fn), ln):
                line = i
                break
        out[typ] = {"path": "harness/%s" % path, "line": line, "function": fn}
    return out


def queries(src: Path, plan_docs: list) -> dict:
    out = {}
    for f in sorted(glob.glob(str(src / "queries" / "catalog" / "*.yaml"))):
        d = yaml.safe_load(open(f)) or {}
        for q in d.get("queries") or []:
            if isinstance(q, dict) and q.get("id"):
                out[q["id"]] = {k: q.get(k) for k in ("id", "title", "intent", "window", "selectivity", "ppl",
                                                      "opensearch_sql", "clickhouse_sql", "equivalence",
                                                      "translation", "params")}
                out[q["id"]].update({"persona": d.get("persona"), "signal": d.get("signal"),
                                     "file": "queries/catalog/" + Path(f).name})
    for pd in plan_docs:
        for qid, q in (pd.get("extra_queries") or {}).items():
            out.setdefault(qid, dict(q, id=qid, file="plans/" + pd.get("_file", "")))
    return out


def plan_chain(src: Path, rel: str) -> list:
    docs, seen = [], set()
    p = src / rel
    while p and p.exists() and str(p) not in seen:
        seen.add(str(p))
        d = yaml.safe_load(open(p)) or {}
        d["_file"] = p.name
        docs.append(d)
        p = (p.parent / d["extends"]) if d.get("extends") else None
    return docs  # most specific first


def tests(src: Path, plans: list) -> dict:
    out = {}
    code = code_locations(src)
    for rel in plans:
        chain = plan_chain(src, rel)
        if not chain:
            continue
        base = chain[-1]
        over = {}
        defaults = {}
        drop = set()
        for d in reversed(chain):
            over.update(d.get("test_overrides") or {})
            defaults.update(d.get("defaults") or {})
            drop |= set(d.get("drop_tests") or [])
        for t in base.get("tests") or []:
            if t["id"] in drop:
                continue
            o = over.get(t["id"]) or {}
            params = dict(t.get("params") or {}, **(o.get("params") or {}))
            e = out.setdefault(t["id"], {"id": t["id"], "title": t.get("title"), "type": t.get("type"),
                                         "phase": t.get("phase"), "code": code.get(t.get("type")), "plans": {}})
            e["plans"][chain[0].get("name") or rel] = {
                "file": rel, "tier": chain[0].get("tier") or base.get("tier"),
                "systems": t.get("systems") or base.get("systems"), "rounds": o.get("rounds") or t.get("rounds"),
                "queries": o.get("queries") or t.get("queries"), "params": params,
                "defaults": defaults.get(t.get("type")) or defaults.get({"first_run": "serial", "aa": "serial",
                                                                         "cold": "serial"}.get(t.get("type"), "")),
                "query_sets": base.get("query_sets"), "halt": base.get("halt")}
    return out


def build(src: str, plans: list) -> dict:
    s = Path(src)
    pd = [d for rel in plans for d in plan_chain(s, rel)]
    schemas = {}
    for f in sorted(glob.glob(str(s / "schemas" / "*" / "*"))):
        schemas["schemas/%s/%s" % (Path(f).parent.name, Path(f).name)] = _read(Path(f))
    return {"tests": tests(s, plans), "queries": queries(s, pd), "schemas": schemas, "request": REQUEST,
            "response_note": RESPONSE_NOTE, "samples": {
                "note": "Sample rows are not precomputed yet; the dataset manifest and the generator spec describe "
                        "every field (docs/data-generation.md section 4)."}}
