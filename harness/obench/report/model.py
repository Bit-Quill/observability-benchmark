# SPDX-License-Identifier: Apache-2.0
"""Read a run directory into one model for the final report, the live page and the watcher.

A new run scores OS-OPT against ClickHouse on the ClickStack tables (system cs, D-158): one comparison, whose report
is the run's primary report (report/). A run recorded with both ClickHouse schemas (systems ch and cs) renders two
comparisons, OS-OPT / exporter in report/ and OS-OPT / ClickStack in report-clickstack/. A report is built for one
comparison at a time: inside `ch_schema("cs")` the model reads the ClickStack units (`r1-TC-SER-01-cs`, ...) and the
ClickStack part of every validation document wherever the report code asks for the ClickHouse side (`ch`), so the
same report code shows either comparison.
"""
from __future__ import annotations

import os
from contextlib import contextmanager

from .. import answers
from .. import catalog as catalog_mod
from .. import gates as gates_mod
from ..rundir import RunDir, read_json


# the comparison read outside an explicit ch_schema() context (the unit names as recorded); report builders and the
# live page enter ch_schema() for each comparison a run has (run_context): a new run has ClickStack only (D-158)
_CH = ["ch"]
_BOTH = [True]          # the run (or campaign) has both ClickHouse schemas: the ClickStack report is the sibling
_DEPTH = [0]            # explicit ch_schema() contexts entered


def ch_system() -> str:
    """The ClickHouse schema the report being built compares OS-OPT with: ch (exporter) or cs (ClickStack)."""
    return _CH[0]


@contextmanager
def ch_schema(system: str, both: bool = True):
    """Build reports for one comparison: OS-OPT / `system` (ch or cs). The ClickHouse label of the report follows.
    both=False: the run has no exporter units, so the ClickStack comparison is the only one and its report is the
    primary report (report_dir)."""
    from ..systems import NAME as SYS_NAME
    from . import html
    if system not in ("ch", "cs"):
        raise ValueError(system)
    prev, prev_both, label = _CH[0], _BOTH[0], html.NAME.get("ch")
    _CH[0], _BOTH[0] = system, bool(both)
    _DEPTH[0] += 1
    html.NAME["ch"] = SYS_NAME[system]
    try:
        yield system
    finally:
        _DEPTH[0] -= 1
        _CH[0], _BOTH[0] = prev, prev_both
        html.NAME["ch"] = label


def single() -> bool:
    """The current comparison is the run's only one (ClickStack, no exporter units)."""
    return _CH[0] == "cs" and not _BOTH[0]


def run_context(path: str):
    """The ch_schema() context of a run folder's primary comparison: ClickStack alone when the run has no exporter
    units (every new run, D-158), else the exporter comparison (an archived run). Inside an explicit context, that
    context stays."""
    from contextlib import nullcontext
    if _DEPTH[0]:
        return nullcontext(_CH[0])
    names = os.listdir(path) if os.path.isdir(path) else []
    has = {s: any(n.endswith("-" + s) for n in names) for s in ("ch", "cs")}
    (s, both), = comparisons(has["ch"], has["cs"])[:1]
    return ch_schema(s, both)


def comparisons(has_ch: bool, has_cs: bool) -> list:
    """[(ClickHouse system, both)] of the reports to build: a run with exporter units keeps its two comparisons
    (exporter first, the primary); a run with ClickStack units only has one, the ClickStack comparison."""
    if has_ch:
        return [("ch", True)] + ([("cs", True)] if has_cs else [])
    return [("cs", False)]


def ch_unit(unit: str) -> str:
    """A unit name of the ClickHouse side in the current comparison (r1-TC-SER-01-ch -> r1-TC-SER-01-cs)."""
    if _CH[0] == "cs" and unit.endswith("-ch"):
        return unit[:-3] + "-cs"
    return unit


def shared_units(state: dict | None) -> set:
    """D-148: the `-ch` units that belong to both comparisons, from the plan the run recorded (state.json `steps`):
    the units of the tests the plan runs on the ClickHouse hosts only (system ch without cs: TC-ENV-* today). Which
    units happened to run does not enter, so a planned `-cs` unit that never ran is missing from the ClickStack
    comparison instead of being stood in for by the exporter's unit. Empty when the run recorded no steps."""
    out = set()
    for st in (state or {}).get("steps") or []:
        if "ch" in (st.get("systems") or []) and "cs" not in (st.get("systems") or []):
            out |= {u for u in st.get("units") or [] if u.endswith("-ch")}
    return out


def drop_other_schema(units: list, ch_sys: str, shared: set | None = None) -> list:
    """The unit names of one comparison: without the other ClickHouse schema's units. In the ClickStack comparison
    a `-ch` unit stays only when it is in `shared` (shared_units: a ClickHouse host check the plan runs once for both
    schemas), never because no `-cs` unit exists."""
    if ch_sys == "cs":
        shared = shared or set()
        return [u for u in units if not u.endswith("-ch") or u in shared]
    return [u for u in units if not u.endswith("-cs")]


def report_dir(base: str) -> str:
    """The report directory of the current comparison: `base` for the run's primary comparison (OS-OPT / exporter
    in a run that has both schemas, OS-OPT / ClickStack in a run that has only ClickStack); `<base>-clickstack`
    beside it for the ClickStack comparison of a run that has both (a sibling, so every place that lists report
    directories finds both)."""
    return base.rstrip("/") + "-clickstack" if _CH[0] == "cs" and _BOTH[0] else base


def answers_file(side: str) -> str:
    """The answers file of one side of a validation unit in the current comparison (answers-ch-cs.jsonl, ...)."""
    if _CH[0] == "cs" and side != "os":
        return "answers-%s-cs.jsonl" % side
    return "answers-%s.jsonl" % side


def val_view(doc: dict | None) -> dict | None:
    """A validation document (validation.json) as seen by the current comparison: the ClickStack entries and summary
    in place of the exporter's when the report compares OS-OPT with ClickStack. None when the document has no part
    for it."""
    if not doc or _CH[0] == (doc.get("ch_system") or "ch"):
        return doc
    part = (doc.get("systems") or {}).get(_CH[0])
    if not part:
        return None
    return dict(doc, entries=part.get("entries") or [], summary=part.get("summary") or {}, ch_system=_CH[0])


class RunModel:
    def __init__(self, path: str, load_catalog: bool = True, recorded_gates: bool = False):
        """recorded_gates: read each unit's gate verdicts from the gates.json its attempt recorded at run time
        (the verdicts the run's own report showed when it was built) instead of evaluating the gates with this
        code; a unit without a gates.json is evaluated."""
        self.path = os.path.abspath(path)
        self.recorded_gates = recorded_gates
        root, rid = os.path.split(self.path)
        self.rd = RunDir(root, rid)
        self.id = rid
        self.run = read_json(self.rd.p("run.json"), {}) or {}
        self.state = self.rd.state() or {}
        self.lock = read_json(self.rd.p("versions.lock.json"), {}) or {}
        self.env = read_json(self.rd.p("env.redacted.json"), {}) or {}
        # D-308: the catalog of the run's workload (versions.lock.json `workload`; W1 when absent)
        self.workload = str(self.lock.get("workload") or "w1")
        self.cat = catalog_mod.load_for(self.workload) if load_catalog else None
        self.plan = None
        if load_catalog and self.run.get("plan") and os.path.exists(self.run["plan"]):
            from .. import plan as plan_mod
            from ..cli import executor_types
            try:
                self.plan = plan_mod.load(self.run["plan"], self.cat, executor_types())
            except Exception:  # noqa: BLE001  the report still builds from the run files alone
                self.plan = None
        self.merged = read_json(self.rd.p("merged.json"), {}) or {}     # obench.report.merge
        self.origins = self.merged.get("origins") or {}
        self.ch_system = _CH[0]
        self.units = {}
        units = list(self.rd.units())
        # each comparison reads its own ClickHouse schema's units: the ClickStack units stand where the report reads
        # the ClickHouse side (under the exporter's names), and the other schema's units are left out; a unit the
        # recorded plan runs on the ClickHouse hosts for system ch only (TC-ENV-*) stays in both (D-148)
        units = drop_other_schema(units, self.ch_system, shared_units(self.state))
        for u in units:
            um = self.rd.unit_manifest(u)
            atts = []
            for a in um.get("attempts", []):
                d = self.rd.p(u, "a%d" % a["attempt"])
                atts.append(dict(a, dir=d))
            cur = um.get("current") or (atts[-1]["attempt"] if atts else None)
            ad = self.rd.p(u, "a%d" % cur) if cur else None
            man = read_json(os.path.join(ad, "manifest.json"), {}) if ad else {}
            key = u[:-3] + "-ch" if self.ch_system == "cs" and u.endswith("-cs") else u
            self.units[key] = {"unit": key, "real_unit": u, "attempts": atts, "current": cur, "dir": ad, "manifest": man or {},
                             "result": (read_json(os.path.join(ad, "result.json"), {}) or {}) if ad else {},
                             "gates": None, "status": atts[-1]["status"] if atts else "pending"}

    @property
    def synthetic(self) -> bool:
        return bool(self.run.get("synthetic") or self.env.get("synthetic") or self.env.get("kind") == "fake")

    def gates(self, unit: str) -> list:
        u = self.units[unit]
        if u["gates"] is None:
            rec = read_json(os.path.join(u["dir"], "gates.json"), None) if u["dir"] and self.recorded_gates else None
            u["gates"] = rec if isinstance(rec, list) else (
                gates_mod.evaluate(u["dir"], u["manifest"], self.state) if u["dir"] else [])
            if isinstance(rec, list):
                # D-262: a unit records its gates when it ends, before the run's archive is checked; G-09 reads only
                # the run state's archive record, so a recorded "not archived yet" is judged again from it
                u["gates"] = [gates_mod.g09(u["dir"], u["manifest"], self.state)
                              if x.get("gate") == "G-09" and x.get("status") == "n/a" and
                              "not archived yet" in str(x.get("detail") or "") else x for x in rec]
        return u["gates"]

    def unit(self, test: str, system: str, round_no: int):
        return self.units.get("r%d-%s-%s" % (round_no, test, system))

    def result(self, test: str, system: str, round_no: int) -> dict | None:
        """The result of a unit that ended, scored or not: the per-test tables show invalid, skipped and D-77-failed
        units too. Scores use scored_result()."""
        u = self.unit(test, system, round_no)
        if not u or (u["status"] not in ("done", "invalid", "skipped") and
                     not ((u.get("result") or {}).get("d77") or {}).get("failed")):
            return None
        return u["result"]

    def scored_result(self, test: str, system: str, round_no: int) -> dict | None:
        """The result of a unit whose numbers enter the scores, else None. A unit that fails a blocking gate is
        excluded from scoring (test plan section 11), and so is one that did not end as done."""
        u = self.unit(test, system, round_no)
        if not u or u["status"] != "done":
            return None
        if any(g["status"] == "fail" and g.get("blocking", True) for g in self.gates(u["unit"])):
            return None
        return u["result"]

    def rounds(self, test: str) -> list:
        out = set()
        for u in self.units.values():
            m = u["manifest"]
            if m.get("test") == test:
                out.add(int(m.get("round", 0)))
        return sorted(out)

    def tests(self) -> list:
        seen = []
        for s in self.state.get("steps", []):
            if s["test"] not in seen:
                seen.append(s["test"])
        return seen

    def test_title(self, tid: str) -> str:
        if self.plan:
            try:
                return self.plan.test(tid).title or tid
            except KeyError:
                pass
        # D-262: a run folder read where its plan file is not (a re-rendered round page): the title the repository's
        # plans give the test, as the merged report names it (campaign_tests.other_titles)
        from ..catalog import REPO_ROOT
        from .campaign_tests import other_titles
        return other_titles(REPO_ROOT).get(tid) or tid

    def test_params(self, tid: str) -> dict:
        if self.plan:
            try:
                return self.plan.test(tid).params
            except KeyError:
                pass
        for u in self.units.values():
            if u["manifest"].get("test") == tid:
                return u["manifest"].get("params") or {}
        return {}

    def validation(self, round_no: int) -> dict | None:
        u = self.units.get("r%d-TC-VAL-01-both" % round_no)
        if not u or not u["dir"]:
            return None
        return val_view(read_json(os.path.join(u["dir"], "validation.json")))

    def has_system(self, system: str) -> bool:
        """The run has units of `system` (every unit name ends in its system)."""
        return any(u.endswith("-" + system) for u in self.rd.units())

    def g20_failed(self, round_no: int) -> set:
        """D-98: the queries that failed G-20 in the round's TC-VAL-02 (empty on both systems in too many literal sets)."""
        u = self.units.get("r%d-TC-VAL-02-both" % round_no)
        if not u or not u["dir"]:
            return set()
        return answers.g20_failed(val_view(read_json(os.path.join(u["dir"], "validation.json"))))
