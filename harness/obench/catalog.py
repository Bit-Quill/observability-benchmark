# SPDX-License-Identifier: Apache-2.0
"""Query catalog: loads queries/catalog/*.yaml, params.yaml and mixes.yaml into plain objects.

Nothing here knows which queries exist: every list comes from the catalog files, so adding or changing a query is a
catalog edit only.

Categories (D-104): every query has one complexity level (1-9) and one or more use cases. Reports score each level
(levels partition the queries) and each use case (use cases overlap: a query counts in every use case it serves).
Category keys are `lvl<n>` and the use-case keys of the catalog (`sre`, `apm`, ...).

Unscored queries: a query with `scored: false` (and a one-line `unscored_reason`) runs in every test that selects it
and is reported per query, but it never enters a score: the geomeans and their confidence intervals, the category
scores and the headlines leave it out (Catalog.unscored).
"""
from __future__ import annotations

import glob
import hashlib
import os
from dataclasses import dataclass, field

import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DEFAULT_DIR = os.path.join(REPO_ROOT, "queries", "catalog")
W2_DIR = os.path.join(REPO_ROOT, "queries", "w2")      # the second workload's catalog (D-307, D-308)
WORKLOADS = {"w1": DEFAULT_DIR, "w2": W2_DIR}
SPECIAL = ("params.yaml", "mixes.yaml")
OVERLAY_SCHEMA = "obench-catalog-overlay/1"   # a file of other texts for catalog queries (clickstack.yaml)
# text key in the catalog -> (system, lang); the `cs` texts (ClickHouse on the ClickStack tables) come from the
# ClickStack overlay, generated from the `ch` texts (obench.clickstack.overlay)
TEXT_KEYS = {"ppl": ("os", "ppl"), "opensearch_sql": ("os", "sql"), "clickhouse_sql": ("ch", "chsql")}
LANG_KEY = {v: k for k, v in TEXT_KEYS.items()}


@dataclass
class Query:
    id: str
    title: str
    window: str
    params: list
    texts: dict                      # (system, lang) -> template text
    equivalence: dict
    macros: dict = field(default_factory=dict)
    meta: dict = field(default_factory=dict)  # every other catalog field, kept for the report
    source_file: str = ""
    level: int = 0                   # complexity level 1-9 (catalog `levels`); 0 for a plan-local extra query
    use_cases: list = field(default_factory=list)   # use-case keys (catalog `use_cases`)
    data: str = ""                   # layout read: logs | spans | logs+spans

    def text(self, system: str, lang: str) -> str | None:
        return self.texts.get((system, lang))

    @property
    def extra(self) -> bool:
        """A plan-local query (limits, freshness markers, capability probes): never part of `all` or a category."""
        return self.source_file.startswith("plan:")

    @property
    def categories(self) -> list:
        return (["lvl%d" % self.level] if self.level else []) + list(self.use_cases)

    @property
    def scored(self) -> bool:
        """False for a query the catalog marks `scored: false`: it runs and is reported, never scored."""
        return self.meta.get("scored", True) is not False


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
    levels: dict = field(default_factory=dict)      # level number -> name
    use_case_names: dict = field(default_factory=dict)  # use-case key -> name
    aliases: dict = field(default_factory=dict)     # source or covered query id (S1, QA3, T1-06, ...) -> query id
    sources: dict = field(default_factory=dict)     # source query id -> the query that runs its text
    workload: str = "w1"                            # D-308: w1 (queries/catalog) or w2 (queries/w2)

    def ids(self) -> list:
        """Every catalog query, in catalog order; plan-local extra queries are never part of "all"."""
        return [q for q, v in self.queries.items() if not v.extra]

    # ---- categories (D-104)
    def category_keys(self) -> list:
        """Every category key in report order: the levels, then the use cases."""
        return ["lvl%d" % n for n in sorted(self.levels)] + list(self.use_case_names)

    def category_label(self, key: str) -> str:
        if key.startswith("lvl") and key[3:].isdigit() and int(key[3:]) in self.levels:
            return "Level %s: %s" % (key[3:], self.levels[int(key[3:])])
        return self.use_case_names.get(key, key)

    def categories_of(self, qid: str) -> list:
        """Category keys of a query id. A source id of an archived run (S1, QB8, ...) takes the categories of the
        query that runs its text (`source`); an id the catalog only covers (S9, QA1, ...) ran other work, so it has
        none, nor has an id the catalog does not know."""
        q = self.queries.get(qid) or self.queries.get(self.sources.get(qid, ""))
        return q.categories if q is not None else []

    def in_category(self, ids, key: str) -> list:
        return [q for q in ids if key in self.categories_of(q)]

    def get(self, qid: str) -> Query:
        try:
            return self.queries[qid]
        except KeyError:
            raise KeyError("query %r is not in the catalog" % qid) from None

    def resolve(self, spec, query_sets: dict | None = None, timed: bool = False) -> list:
        """Expand a query selector: 'all', a data layout ('data:spans'), a category ('cat:lvl6', 'cat:dash'), a named
        set ('set:aa20'), a mix ('mix:M-SRE'), an id, or a list of any of these. Order is preserved, no duplicates.
        timed=True drops queries marked `unsupported` (TC-CAP-01) on either engine, so timed tests compare the same
        query set on both."""
        out = self._resolve(spec, query_sets)
        return [q for q in out if not self.unsupported(q)] if timed else out

    def unscored(self, qid: str) -> str:
        """The one-line reason a catalog query is not scored (`scored: false`), or "" for a scored query, a plan-local
        query and an id the catalog does not know."""
        q = self.queries.get(qid)
        if q is None or q.scored:
            return ""
        return str(q.meta.get("unscored_reason") or "not scored (catalog `scored: false`)")

    def scored_only(self, ids) -> list:
        """ids without the catalog's unscored queries, order kept."""
        return [q for q in ids if not self.unscored(q)]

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
        if spec is None:
            return []
        items = spec if isinstance(spec, list) else [spec]
        out = []
        for it in items:
            it = str(it)
            if it == "all":
                ids = self.ids()
            elif it.startswith("data:"):
                d = it.split(":", 1)[1]
                ids = [q for q in self.ids() if self.queries[q].data == d]
            elif it.startswith("cat:"):
                ids = self.in_category(self.ids(), it.split(":", 1)[1])
            elif it.startswith("set:"):
                name = it.split(":", 1)[1]
                if not query_sets or name not in query_sets:
                    raise KeyError("query set %r is not defined in the plan" % name)
                ids = self._resolve(query_sets[name], query_sets)
            elif it.startswith("mix:"):
                ids = list(self.mixes[it.split(":", 1)[1]]["weights"])
            else:
                self.get(it)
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


def load(catalog_dir: str | None = None, overlays: bool = True) -> Catalog:
    """overlays=False: the catalog without its ClickStack texts (what tools/clickstack_overlay.py generates them
    from)."""
    d = catalog_dir or DEFAULT_DIR
    files = sorted(glob.glob(os.path.join(d, "*.yaml")))
    if not files:
        raise FileNotFoundError("no catalog files in %s" % d)
    queries = {}
    params = mixes_doc = None
    levels, use_cases, aliases, sources = {}, {}, {}, {}
    workload = "w1"
    ovl = []
    for path in files:
        base = os.path.basename(path)
        with open(path, encoding="utf-8") as f:
            doc = yaml.safe_load(f)
        if (doc or {}).get("schema") == OVERLAY_SCHEMA:
            ovl.append((path, doc))        # other texts of the catalog's queries (clickstack.yaml), not queries
            continue
        if base == "params.yaml":
            params = doc
            continue
        if base == "mixes.yaml":
            mixes_doc = doc
            continue
        macros = doc.get("macros") or {}
        workload = str(doc.get("workload") or workload)
        levels.update({int(k): v for k, v in (doc.get("levels") or {}).items()})
        use_cases.update(doc.get("use_cases") or {})
        for q in doc.get("queries") or []:
            qid = q["id"]
            if qid in queries:
                raise ValueError("duplicate query id %s in %s" % (qid, base))
            texts = {}
            for key, sl in TEXT_KEYS.items():
                if q.get(key):
                    texts[sl] = q[key]
            if doc.get("workload") == "w2" and q.get("clickhouse_sql"):
                # D-308: the W2 table is one schema on every ClickHouse system, so `cs` runs the ClickHouse text
                texts[("cs", "chsql")] = q["clickhouse_sql"]
            known = {"id", "title", "window", "params", "equivalence", "level", "use_cases", "data"} | set(TEXT_KEYS)
            bad = [u for u in q.get("use_cases") or [] if u not in use_cases]
            if not q.get("level") or not q.get("use_cases") or bad:
                raise ValueError("query %s in %s needs a level and known use cases (%s)" % (qid, base, bad))
            queries[qid] = Query(
                id=qid, title=q.get("title", ""), window=str(q.get("window", "")), params=list(q.get("params") or []),
                texts=texts, equivalence=dict(q.get("equivalence") or {}), macros=dict(macros),
                meta={k: v for k, v in q.items() if k not in known}, source_file=base, level=int(q["level"]),
                use_cases=list(q["use_cases"]), data=str(q.get("data", "")))
            for a in [q.get("source")] + list(q.get("covers") or []):
                if a:
                    aliases[a] = qid
            if q.get("source"):
                sources[q["source"]] = qid
    if not overlays:
        files = [f for f in files if f not in {p for p, _ in ovl}]
        ovl = []
    for path, doc in ovl:
        if doc.get("overlay") != "clickstack":
            raise ValueError("%s: unknown overlay %r" % (os.path.basename(path), doc.get("overlay")))
        for ent in doc.get("texts") or []:
            q = queries.get(ent["id"])
            if q is None:
                raise KeyError("%s names %s, which the catalog does not have" % (os.path.basename(path), ent["id"]))
            q.texts[("cs", "chsql")] = ent["cs"]
            if ent.get("cs_equivalence"):
                q.meta["cs_equivalence"] = dict(ent["cs_equivalence"])
            q.meta["cs_changes"] = list(ent.get("cs_changes") or [])
    if params is None or mixes_doc is None:
        raise FileNotFoundError("params.yaml and mixes.yaml are required in %s" % d)
    cat = Catalog(queries=queries, params=params, mixes=mixes_doc.get("mixes") or {},
                  dashboards=mixes_doc.get("dashboards") or {}, alerts=mixes_doc.get("alerts") or {},
                  sweep=mixes_doc.get("sweep") or {}, hash=_hash_files(files), files=files, levels=levels,
                  use_case_names=use_cases, aliases=aliases, sources=sources, workload=workload)
    cat.drop_unsupported()
    return cat


def load_for(workload: str | None = None) -> Catalog:
    """D-308: the catalog of a workload (w1: queries/catalog, the default; w2: queries/w2)."""
    w = workload or "w1"
    if w not in WORKLOADS:
        raise ValueError("unknown workload %r (one of %s)" % (w, sorted(WORKLOADS)))
    return load(WORKLOADS[w])


_DEFAULT = {}


def default() -> Catalog:
    """The repository catalog, loaded once (report modules that only need categories and titles)."""
    if "cat" not in _DEFAULT:
        _DEFAULT["cat"] = load()
    return _DEFAULT["cat"]
