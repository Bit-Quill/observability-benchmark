# SPDX-License-Identifier: Apache-2.0
"""Plan model: a plan YAML (plans/*.yaml) lists rounds, test cases, their executor type, systems, rounds and
parameters. The harness has no built-in test list; everything that runs comes from the plan."""
from __future__ import annotations

import copy
import hashlib
import json
import os
from dataclasses import dataclass, field

import yaml

from .catalog import TEXT_KEYS, Catalog, Query
from .systems import CURRENT, SYSTEMS

PHASES = ("qualify", "compat", "pre_load", "load", "validate", "measure")


class PlanError(ValueError):
    pass


@dataclass
class TestSpec:
    id: str
    type: str
    phase: str
    systems: list
    rounds: list
    params: dict
    queries: list                     # resolved query ids (may be empty)
    title: str = ""
    optional: bool = False
    enabled: bool = True
    raw: dict = field(default_factory=dict)


@dataclass
class Plan:
    name: str
    path: str
    hash: str
    tier: str
    tuning: str
    rounds: int
    systems: list
    tests: list
    query_sets: dict
    doc: dict
    extra_queries: dict = field(default_factory=dict)

    @property
    def workload(self) -> str:
        """D-308: the workload the plan runs (`workload` in the plan file; w1 when absent)."""
        return str(self.doc.get("workload") or "w1")

    def test(self, tid: str) -> TestSpec:
        for t in self.tests:
            if t.id == tid:
                return t
        raise KeyError("test %s is not in plan %s" % (tid, self.name))

    @property
    def halt_failed_units(self) -> int:
        return int((self.doc.get("halt") or {}).get("failed_units", 2))


def _rounds(spec, n):
    if spec in (None, "all"):
        return list(range(1, n + 1))
    if isinstance(spec, int):
        spec = [spec]
    out = []
    for r in spec:
        if r == "last":
            r = n
        r = int(r)
        if not 1 <= r <= n:
            raise PlanError("round %d outside 1..%d" % (r, n))
        out.append(r)
    return out


MERGE_DICTS = ("query_sets", "extra_queries", "halt", "os_expect_cluster_settings")   # D-403: merged per key
CONTROL = ("extends", "drop_tests", "keep_tests", "test_overrides")


def read_doc(path: str, _depth: int = 0) -> dict:
    """Read a plan file and resolve `extends` (a base plan relative to this file), `drop_tests`, `keep_tests`,
    `test_overrides` ({id: {rounds, queries, systems, optional, enabled, params}}) and `tests` (added or replaced by id;
    a test with `after: <id>` is placed right after that test, otherwise at the end)."""
    if _depth > 4:
        raise PlanError("extends nests too deep at %s" % path)
    with open(path, encoding="utf-8") as f:
        doc = yaml.safe_load(f) or {}
    if doc.get("schema") != "obench-plan/1":
        raise PlanError("%s: schema must be obench-plan/1" % path)
    if not doc.get("extends"):
        return doc
    base = read_doc(os.path.join(os.path.dirname(os.path.abspath(path)), doc["extends"]), _depth + 1)
    out = copy.deepcopy(base)
    for k, v in doc.items():
        if k in CONTROL or k == "tests":
            continue
        if k in MERGE_DICTS:
            out.setdefault(k, {}).update(v or {})
        elif k == "defaults":
            for typ, d in (v or {}).items():
                out.setdefault("defaults", {})[typ] = dict(d or {})
        else:
            out[k] = v
    tests = list(out.get("tests") or [])
    drop = set(doc.get("drop_tests") or [])
    keep = doc.get("keep_tests")
    tests = [t for t in tests if t["id"] not in drop and (keep is None or t["id"] in keep)]
    if keep is not None:
        missing = set(keep) - {t["id"] for t in tests}
        if missing:
            raise PlanError("keep_tests names tests not in the base plan: %s" % sorted(missing))
    for tid, ov in (doc.get("test_overrides") or {}).items():
        hit = [t for t in tests if t["id"] == tid]
        if not hit:
            raise PlanError("test_overrides: %s is not in the plan" % tid)
        t = hit[0]
        for k, v in ov.items():
            if k == "params":
                t.setdefault("params", {}).update(v)
            else:
                t[k] = v
    for t in doc.get("tests") or []:
        t = dict(t)
        after = t.pop("after", None)          # D-181: a test placed right after a test of the base plan
        tests = [x for x in tests if x["id"] != t["id"]]
        at = next((i + 1 for i, x in enumerate(tests) if x["id"] == after), None) if after else None
        if after and at is None:
            raise PlanError("tests: %s is placed after %s, which is not in the plan" % (t["id"], after))
        tests = tests[:at] + [t] + tests[at:] if at is not None else tests + [t]
    out["tests"] = tests
    out["schema"] = "obench-plan/1"
    return out


def workload_of(path: str) -> str:
    """D-308: the workload of a plan file (w1 when it names none)."""
    return str(read_doc(path).get("workload") or "w1")


def load(path: str, catalog: Catalog, executors: set | None = None) -> Plan:
    doc = read_doc(path)
    wl = str(doc.get("workload") or "w1")
    if wl != getattr(catalog, "workload", "w1"):
        raise PlanError("%s: the plan runs workload %s, the catalog is workload %s (catalog.load_for)"
                        % (path, wl, getattr(catalog, "workload", "w1")))
    from .qualify import hooks as _hooks              # D-403: a plan's expected cluster settings, checked at load
    try:
        _hooks.expect_overrides(doc.get(_hooks.EXPECT_KEY), "plan %s" % os.path.basename(path))
    except ValueError as e:
        raise PlanError(str(e)) from None
    raw = json.dumps(doc, sort_keys=True, default=str).encode()
    n = int(doc["rounds"])
    systems = list(doc.get("systems") or CURRENT)        # D-158: OS-OPT and ClickHouse (ClickStack)
    qsets = dict(doc.get("query_sets") or {})
    defaults = dict(doc.get("defaults") or {})
    extras = dict(doc.get("extra_queries") or {})
    for qid, q in extras.items():   # plan-local probe queries (limits, freshness markers, capability probes)
        if qid in catalog.queries and not catalog.queries[qid].source_file.startswith("plan:"):
            raise PlanError("extra query %s collides with a catalog query" % qid)
        texts = {sl: q[k] for k, sl in TEXT_KEYS.items() if q.get(k)}
        if q.get("clickhouse_sql"):
            # the ClickStack text: written in the plan, else the ClickHouse text in ClickStack's UI form (D-135)
            if q.get("clickstack_sql"):
                texts[("cs", "chsql")] = q["clickstack_sql"]
            else:
                from .clickstack.overlay import rewrite
                texts[("cs", "chsql")] = rewrite(q["clickhouse_sql"], q.get("signal") or "logs")[0]
        catalog.queries[qid] = Query(
            id=qid, title=q.get("title", qid), data=q.get("signal", ""),
            window=str(q.get("window", "1h")), params=list(q.get("params") or ["window"]),
            texts=texts, equivalence=dict(q.get("equivalence") or {}),
            meta={k: v for k, v in q.items() if k not in TEXT_KEYS}, source_file="plan:" + os.path.basename(path))
    tests, seen = [], set()
    for t in doc.get("tests") or []:
        tid = t["id"]
        if tid in seen:
            raise PlanError("duplicate test %s" % tid)
        seen.add(tid)
        typ = t["type"]
        if executors is not None and typ not in executors:
            raise PlanError("%s: unknown executor type %r" % (tid, typ))
        phase = t.get("phase", "measure")
        if phase not in PHASES:
            raise PlanError("%s: unknown phase %r" % (tid, phase))
        tsys = list(t.get("systems") or systems)
        if not set(tsys) <= set(SYSTEMS):
            raise PlanError("%s: unknown systems %s" % (tid, tsys))
        params = dict(defaults.get(typ) or {})
        params.update(t.get("params") or {})
        try:
            qs = catalog.resolve(t.get("queries"), qsets, timed=typ not in ("validate", "capability"))
        except KeyError as e:
            raise PlanError("%s: %s" % (tid, e)) from None
        tests.append(TestSpec(id=tid, type=typ, phase=phase, systems=tsys, rounds=_rounds(t.get("rounds"), n),
                              params=params, queries=qs, title=t.get("title", ""), optional=bool(t.get("optional")),
                              enabled=t.get("enabled", True), raw=t))
    return Plan(name=doc.get("name") or os.path.splitext(os.path.basename(path))[0], path=os.path.abspath(path),
                hash=hashlib.sha256(raw).hexdigest(), tier=str(doc.get("tier", "")), tuning=str(doc.get("tuning", "")),
                rounds=n, systems=systems, tests=tests, query_sets=qsets, doc=doc,
                extra_queries=extras)
