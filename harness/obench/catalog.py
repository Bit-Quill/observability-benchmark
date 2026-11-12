# SPDX-License-Identifier: Apache-2.0
"""Query catalog: loads queries/catalog/*.yaml, params.yaml and mixes.yaml into plain objects.

Nothing here knows which queries exist: every list comes from the catalog files, so adding or changing a query is a
catalog edit only.
"""
from __future__ import annotations

import glob
import hashlib
import os
from dataclasses import dataclass, field

import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DEFAULT_DIR = os.path.join(REPO_ROOT, "queries", "catalog")
# text key in the catalog -> (system, lang)
TEXT_KEYS = {"ppl": ("os", "ppl"), "opensearch_sql": ("os", "sql"), "clickhouse_sql": ("ch", "chsql")}


@dataclass
class Query:
    id: str
    suite: str                       # S | A | L | Q (first letter of the id)
    persona: str
    signal: str
    title: str
    window: str
    params: list
    texts: dict                      # (system, lang) -> template text
    equivalence: dict
    macros: dict = field(default_factory=dict)
    meta: dict = field(default_factory=dict)  # every other catalog field, kept for the report
    source_file: str = ""

    def text(self, system: str, lang: str) -> str | None:
        return self.texts.get((system, lang))

    @property
    def group(self) -> str:
        return self.meta.get("group", "")


@dataclass
class Catalog:
    queries: dict                    # id -> Query, in file order
    params: dict
    mixes: dict                      # mix name -> spec
    dashboards: dict
    alerts: dict
    sweep: dict
    hash: str
    files: list

    def ids(self, suite: str | None = None) -> list:
        # plan-local extra queries (suite X) are never part of "all"
        return [q for q, v in self.queries.items() if (v.suite != "X" if suite is None else v.suite == suite)]

    def get(self, qid: str) -> Query:
        try:
            return self.queries[qid]
        except KeyError:
            raise KeyError("query %r is not in the catalog" % qid) from None

    def resolve(self, spec, query_sets: dict | None = None, timed: bool = False) -> list:
        """Expand a query selector: 'all', a suite letter ('suite:Q'), a named set ('set:aa20'), a mix
        ('mix:M-SRE'), a group ('group:dashboard'), an id, or a list of any of these. Order is preserved, no duplicates.
        timed=True drops queries marked `unsupported` (TC-CAP-01) on either engine, so timed tests compare the same
        query set on both."""
        out = self._resolve(spec, query_sets)
        return [q for q in out if not self.unsupported(q)] if timed else out

    def unsupported(self, qid: str) -> dict:
        """{system: reason} for a query one engine cannot run as written (catalog field `unsupported`)."""
        return dict((self.queries[qid].meta.get("unsupported") or {})) if qid in self.queries else {}

    def drop_unsupported(self) -> None:
        """Remove unsupported queries from mixes, dashboards and alert templates (timed scenario inputs)."""
        bad = {q for q in self.queries if self.unsupported(q)}
        if not bad:
            return
        for m in self.mixes.values():
            if isinstance(m, dict) and isinstance(m.get("weights"), dict):
                m["weights"] = {k: v for k, v in m["weights"].items() if k not in bad}
        for k, v in list(self.dashboards.items()):
            if isinstance(v, list):
                self.dashboards[k] = [q for q in v if q not in bad]
        for k, v in list((self.alerts.get("templates") or {}).items()):
            if isinstance(v, list):
                self.alerts["templates"][k] = [q for q in v if q not in bad]

    def _resolve(self, spec, query_sets: dict | None = None) -> list:
        return resolve_selector(spec, self.ids(), self.ids, query_sets, self.mixes,
                                group_ids=lambda g: [q for q, v in self.queries.items() if v.group == g],
                                check=self.get)


def resolve_selector(spec, all_ids, suite_ids, query_sets, mixes, *, group_ids=None, check=None,
                     lenient: bool = False) -> list:
    """Expand a plan `queries` selector to query ids, in order and without repeats: 'all' (`all_ids`), 'suite:<s>'
    (suite_ids(s)), 'set:<name>' (query_sets[name], expanded the same way), 'mix:<name>' (the ids weighted in
    mixes[name]), 'group:<g>' (group_ids(g), when given; otherwise an id), an id (passed to `check` when given), or a
    list of these. A set or mix that is not defined raises KeyError, or gives no ids with `lenient` (which also reads
    an empty selector as none). The harness (Catalog.resolve), Mission Control explain and tools/workloads_appendix
    all expand selectors here."""
    if lenient:
        items = spec if isinstance(spec, list) else [spec] if spec else []
    elif spec is None:
        return []
    else:
        items = spec if isinstance(spec, list) else [spec]
    out = []
    for it in items:
        it = str(it)
        if it == "all":
            ids = list(all_ids)
        elif it.startswith("suite:"):
            ids = suite_ids(it.split(":", 1)[1])
        elif it.startswith("set:"):
            name = it.split(":", 1)[1]
            if not query_sets or name not in query_sets:
                if not lenient:
                    raise KeyError("query set %r is not defined in the plan" % name)
                ids = []
            else:
                ids = resolve_selector(query_sets[name], all_ids, suite_ids, query_sets, mixes, group_ids=group_ids,
                                       check=check, lenient=lenient)
        elif it.startswith("mix:"):
            name = it.split(":", 1)[1]
            ids = list(((mixes or {}).get(name) or {}).get("weights") or {}) if lenient else list(mixes[name]["weights"])
        elif group_ids is not None and it.startswith("group:"):
            ids = group_ids(it.split(":", 1)[1])
        else:
            if check is not None:
                check(it)
            ids = [it]
        for i in ids:
            if i not in out:
                out.append(i)
    return out


def _hash_files(paths):
    h = hashlib.sha256()
    for p in sorted(paths):
        h.update(os.path.basename(p).encode())
        with open(p, "rb") as f:
            h.update(f.read())
    return h.hexdigest()


def load(catalog_dir: str | None = None) -> Catalog:
    d = catalog_dir or DEFAULT_DIR
    files = sorted(glob.glob(os.path.join(d, "*.yaml")))
    if not files:
        raise FileNotFoundError("no catalog files in %s" % d)
    queries = {}
    params = mixes_doc = None
    for path in files:
        base = os.path.basename(path)
        with open(path, encoding="utf-8") as f:
            doc = yaml.safe_load(f)
        if base == "params.yaml":
            params = doc
            continue
        if base == "mixes.yaml":
            mixes_doc = doc
            continue
        macros = doc.get("macros") or {}
        for q in doc.get("queries") or []:
            qid = q["id"]
            if qid in queries:
                raise ValueError("duplicate query id %s in %s" % (qid, base))
            texts = {}
            for key, sl in TEXT_KEYS.items():
                if q.get(key):
                    texts[sl] = q[key]
            known = {"id", "title", "window", "params", "equivalence"} | set(TEXT_KEYS)
            queries[qid] = Query(
                id=qid, suite=qid[0], persona=doc.get("persona", ""), signal=doc.get("signal", ""),
                title=q.get("title", ""), window=str(q.get("window", "")), params=list(q.get("params") or []),
                texts=texts, equivalence=dict(q.get("equivalence") or {}), macros=dict(macros),
                meta={k: v for k, v in q.items() if k not in known} | ({"suite_file": base}),
                source_file=base)
    if params is None or mixes_doc is None:
        raise FileNotFoundError("params.yaml and mixes.yaml are required in %s" % d)
    cat = Catalog(queries=queries, params=params, mixes=mixes_doc.get("mixes") or {},
                  dashboards=mixes_doc.get("dashboards") or {}, alerts=mixes_doc.get("alerts") or {},
                  sweep=mixes_doc.get("sweep") or {}, hash=_hash_files(files), files=files)
    cat.drop_unsupported()
    return cat
