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
           "body": "<clickhouse_sql text (the ClickStack text) with literals bound>",
           "auth": "HTTP Basic over TLS (stripped)"},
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
                                                      "translation", "params", "level", "use_cases", "data",
                                                      "source", "covers")}
                out[q["id"]].update({"file": "queries/catalog/" + Path(f).name})
    # D-158: the ClickHouse text that runs is the ClickStack one (queries/catalog/clickstack.yaml); the catalog's
    # clickhouse_sql is its source, kept beside it
    ov = src / "queries" / "catalog" / "clickstack.yaml"
    for ent in ((yaml.safe_load(open(ov)) or {}).get("texts") or []) if ov.exists() else []:
        if ent.get("id") in out and ent.get("cs"):
            q = out[ent["id"]]
            q["clickhouse_source_sql"], q["clickhouse_sql"] = q.get("clickhouse_sql"), ent["cs"]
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
            "response_note": RESPONSE_NOTE, "campaign_plans": campaign_plans(s, plans), "samples": {
                "note": "Sample rows are not precomputed yet; the dataset manifest and the generator spec describe "
                        "every field (docs/data-generation.md section 4)."}}


SERIAL_LIKE = {"first_run": "serial", "aa": "serial", "cold": "serial", "window": "serial", "limits": "serial",
               "scaling": "serial"}
D47 = "unsupported on OS-OPT as written (D-47): kept in TC-VAL-01 and listed in TC-CAP-01, not timed on either engine"


def catalog_ids(src: Path) -> tuple:
    """(ids in catalog order: files sorted by name, queries in file order, as a dict id -> {data, level, use_cases};
    {id: {system: reason}} unsupported)."""
    ids, uns = {}, {}
    for f in sorted(glob.glob(str(src / "queries" / "catalog" / "*.yaml"))):
        if Path(f).name in ("params.yaml", "mixes.yaml"):
            continue
        d = yaml.safe_load(open(f)) or {}
        for q in d.get("queries") or []:
            if isinstance(q, dict) and q.get("id"):
                ids[q["id"]] = {"data": q.get("data"), "level": q.get("level"), "use_cases": q.get("use_cases") or []}
                if q.get("unsupported"):
                    uns[q["id"]] = q["unsupported"]
    return ids, uns


def resolve(spec, ids, plan_doc, mixes) -> list:
    """A plan `queries` selector as catalog ids (all, data:<layout>, cat:<lvlN|use case>, set:<name>, mix:<name>,
    explicit ids). ids: catalog_ids()[0]."""
    out = []
    for it in (spec if isinstance(spec, list) else [spec] if spec else []):
        it = str(it)
        if it == "all":
            got = list(ids)
        elif it.startswith("data:"):
            got = [k for k in ids if (ids[k] or {}).get("data") == it.split(":", 1)[1]]
        elif it.startswith("cat:"):
            c = it.split(":", 1)[1]
            got = [k for k in ids if c == "lvl%s" % (ids[k] or {}).get("level") or c in (ids[k] or {}).get("use_cases", [])]
        elif it.startswith("set:"):
            got = resolve((plan_doc.get("query_sets") or {}).get(it.split(":", 1)[1]), ids, plan_doc, mixes)
        elif it.startswith("mix:"):
            got = list(((mixes.get("mixes") or {}).get(it.split(":", 1)[1]) or {}).get("weights") or {})
        else:
            got = [it]
        out += [x for x in got if x not in out]
    return out


def campaign_plans(src: Path, plans: list) -> list:
    """The selected campaign's plans as the engine resolves them (the engine's own plan reader when it is
    importable, else this module's chain): per test the merged parameters, the plan defaults of its type, rounds,
    systems, and its queries before and after the exclusion of queries one engine cannot run as written."""
    try:
        from obench.plan import read_doc        # the engine's code tree (read-only)
    except Exception:  # noqa: BLE001
        read_doc = None
    ids, uns = catalog_ids(src)
    try:
        mixes = yaml.safe_load(open(src / "queries" / "catalog" / "mixes.yaml")) or {}
    except OSError:
        mixes = {}
    out = []
    for rel in plans:
        p = src / rel
        if not p.exists():
            continue
        try:
            doc = read_doc(str(p)) if read_doc else None
        except Exception:  # noqa: BLE001
            doc = None
        if doc is None:
            chain = plan_chain(src, rel)
            if not chain:
                continue
            doc = dict(chain[-1])
            for d in reversed(chain[:-1]):
                doc.update({k: v for k, v in d.items() if k not in ("tests", "test_overrides", "extends")})
            over = {}
            for d in reversed(chain):
                for tid, ov in (d.get("test_overrides") or {}).items():
                    o = over.setdefault(tid, {})
                    o.update({k: v for k, v in ov.items() if k != "params"})
                    o.setdefault("params", {}).update(ov.get("params") or {})
            drop = set().union(*[set(d.get("drop_tests") or []) for d in chain])
            tl = []
            for t in chain[-1].get("tests") or []:
                if t["id"] in drop:
                    continue
                t = dict(t)
                o = over.get(t["id"]) or {}
                t.update({k: v for k, v in o.items() if k != "params"})
                t["params"] = dict(t.get("params") or {}, **(o.get("params") or {}))
                tl.append(t)
            doc["tests"] = tl
        defaults = doc.get("defaults") or {}
        tests_out = {}
        for t in doc.get("tests") or []:
            typ = t.get("type")
            planned = resolve(t.get("queries"), ids, doc, mixes)
            timed = typ not in ("validate", "capability")
            excl = {q: D47 for q in planned if q in uns} if timed else {}
            tests_out[t["id"]] = {
                "title": t.get("title"), "type": typ, "phase": t.get("phase"), "rounds": t.get("rounds"),
                "systems": t.get("systems") or doc.get("systems"), "selector": t.get("queries"),
                "params": t.get("params") or {}, "defaults": defaults.get(typ) or defaults.get(SERIAL_LIKE.get(typ, "")),
                "queries_planned": planned, "queries_run": [q for q in planned if q not in excl], "excluded": excl,
                "quick_na": (doc.get("quick_na") or {}).get(t["id"])}
        out.append({"name": doc.get("name"), "file": rel, "tier": doc.get("tier"), "tuning": doc.get("tuning"),
                    "rounds": doc.get("rounds"), "budget_factor": doc.get("budget_factor"),
                    "quick_na": doc.get("quick_na"), "tests": tests_out,
                    "source": "engine plan reader" if read_doc else "explain chain"})
    return out
