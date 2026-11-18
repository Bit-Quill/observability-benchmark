# SPDX-License-Identifier: Apache-2.0
"""Selection: turn a plan plus CLI filters (--only, --query, --system, --round, --reuse-load) into the ordered list of
steps the conductor runs. A step is one test case in one round; it holds one unit per system (or one joint unit)."""
from __future__ import annotations

from dataclasses import dataclass, field

from .plan import PHASES, Plan, TestSpec

JOINT_TYPES = {"validate", "capability", "cs_validate"}   # executors that compare or list both systems in one unit
NEEDS_DATA = {"validate", "measure"}
STACK_TYPES = {"qualify", "calibrate", "compat"}   # run on every fresh stack (--round-index)


@dataclass
class Selection:
    only: list = field(default_factory=list)
    queries: list = field(default_factory=list)
    system: str | None = None
    round: int | None = None
    reuse_load: bool = False
    include_optional: bool = False
    round_index: int | None = None
    tier: str | None = None                  # dataset tier override (--tier); recorded in run.json

    @classmethod
    def from_args(cls, only=None, query=None, system=None, round_no=None, reuse_load=False, include_optional=False,
                  round_index=None, tier=None):
        split = lambda s: [x.strip() for x in (s or "").split(",") if x.strip()]
        return cls(only=split(only), queries=split(query), system=system, round=round_no, reuse_load=reuse_load,
                   include_optional=include_optional, round_index=round_index, tier=tier)


@dataclass
class Step:
    round: int
    test: TestSpec
    systems: list
    queries: list
    prereq: bool = False

    @property
    def joint(self) -> bool:
        return self.test.type in JOINT_TYPES

    @property
    def key(self) -> str:
        # a load added only because a selected test needs data is its own unit, never a TC-ING-01 measurement
        return "r%d-%s" % (self.round, "LOAD" if self.prereq else self.test.id)

    def units(self) -> list:
        return ["%s-both" % self.key] if self.joint else ["%s-%s" % (self.key, s) for s in self.systems]


def unit_name(round_no: int, test_id: str, system: str) -> str:
    return "r%d-%s-%s" % (round_no, test_id, system)


def build_steps(plan: Plan, sel: Selection) -> list:
    known = {t.id for t in plan.tests}
    for tid in sel.only:
        if tid not in known:
            raise KeyError("--only %s: not in plan %s" % (tid, plan.name))
    if sel.round is not None and not 1 <= sel.round <= plan.rounds:
        raise KeyError("--round %d outside 1..%d" % (sel.round, plan.rounds))
    if sel.round_index is not None and not 1 <= sel.round_index <= plan.rounds:
        raise KeyError("--round-index %d outside 1..%d" % (sel.round_index, plan.rounds))
    steps = []
    for r in range(1, plan.rounds + 1):
        if sel.round is not None and r != sel.round:
            continue
        if sel.round_index is not None and r != sel.round_index:
            continue
        for phase in PHASES:
            for t in plan.tests:
                # one round on its own fresh stack (--round-index): the round's own tests plus the stack's
                # qualification, calibration and compat, which every fresh stack needs whatever its round index
                stack_test = sel.round_index is not None and t.type in STACK_TYPES
                if t.phase != phase or (r not in t.rounds and not stack_test) or not t.enabled:
                    continue
                if sel.only and t.id not in sel.only:
                    continue
                if t.optional and not sel.include_optional and t.id not in sel.only:
                    continue
                systems = [s for s in t.systems if sel.system in (None, s)]
                if not systems:
                    continue
                qs = list(t.queries)
                if sel.queries:
                    if qs:
                        qs = [q for q in qs if q in sel.queries]
                        if not qs:
                            continue
                    elif t.id not in sel.only:
                        continue
                steps.append(Step(round=r, test=t, systems=systems, queries=qs))
    if not sel.reuse_load:
        steps = _add_load_prereqs(plan, steps, sel)
    return steps


def _add_load_prereqs(plan, steps, sel):
    loaders = [t for t in plan.tests if t.phase == "load" and t.type == "ingest"]
    if not loaders:
        return steps
    load_t = loaders[0]
    out = []
    loaded = set()
    for st in steps:  # pre_load steps (TC-SCL-01) load their own data and need no prerequisite
        if st.test.phase == "load":
            loaded.add(st.round)
        if st.test.phase in NEEDS_DATA and st.round not in loaded:
            systems = [s for s in load_t.systems if sel.system in (None, s)]
            out.append(Step(round=st.round, test=load_t, systems=systems, queries=[], prereq=True))
            loaded.add(st.round)
        out.append(st)
    return out


def client_for(env: dict, round_no: int, system: str) -> str | None:
    """Crossover: client A drives OS-OPT in odd rounds and CH in even rounds (test-plan section 10)."""
    clients = env.get("clients") or []
    if not clients:
        return None
    names = [c.get("name", c.get("host", str(i))) if isinstance(c, dict) else str(c) for i, c in enumerate(clients)]
    if len(names) == 1:
        return names[0]
    a, b = names[0], names[1]
    odd = round_no % 2 == 1
    return (a if odd else b) if system == "os" else (b if odd else a)
