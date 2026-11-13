# SPDX-License-Identifier: Apache-2.0
"""Read a run directory into one model for the final report, the live page and the watcher."""
from __future__ import annotations

import os

from .. import answers
from .. import catalog as catalog_mod
from .. import gates as gates_mod
from ..rundir import RunDir, read_json, read_jsonl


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
        self.events = read_jsonl(self.rd.p("events.jsonl"))
        self.cat = catalog_mod.load() if load_catalog else None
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
        self.units = {}
        for u in self.rd.units():
            um = self.rd.unit_manifest(u)
            atts = []
            for a in um.get("attempts", []):
                d = self.rd.p(u, "a%d" % a["attempt"])
                atts.append(dict(a, dir=d))
            cur = um.get("current") or (atts[-1]["attempt"] if atts else None)
            ad = self.rd.p(u, "a%d" % cur) if cur else None
            man = read_json(os.path.join(ad, "manifest.json"), {}) if ad else {}
            self.units[u] = {"unit": u, "attempts": atts, "current": cur, "dir": ad, "manifest": man or {},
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
        return tid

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
        return read_json(os.path.join(u["dir"], "validation.json"))

    def g20_failed(self, round_no: int) -> set:
        """D-98: the queries that failed G-20 in the round's TC-VAL-02 (empty on both systems in too many literal sets)."""
        u = self.units.get("r%d-TC-VAL-02-both" % round_no)
        if not u or not u["dir"]:
            return set()
        return answers.g20_failed(read_json(os.path.join(u["dir"], "validation.json")))
