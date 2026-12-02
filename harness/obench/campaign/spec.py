# SPDX-License-Identifier: Apache-2.0
"""Campaign spec (repository) and bindings (operator file) loading and validation."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

import yaml

KINDS = ("adopt", "sweep", "round", "tune", "tuned_round", "repro", "experiment", "quick", "addendum", "historical",
         "provision")
STACK_KINDS = ("sweep", "round", "tuned_round", "repro", "experiment", "provision")
# D-342: deploy (or take an existing stack), check and prepare it, then end `done` with the stack kept. Nothing is
# loaded and no plan runs, so the job names no plan, round, loader setting, post-plan or run signal
PROVISION = "provision"
# D-150: a round that ran earlier, kept for diagnosis only. The engine never deploys, prepares, runs, reruns or tears
# it down and never builds a report of its group; its `record` names its runs and where they are archived
HISTORICAL = "historical"
RECORD_KEYS = ("stack_run", "conductor_runs", "archive")


@dataclass
class Job:
    id: str
    kind: str
    stack: str
    needs: list = field(default_factory=list)          # jobs that must be done before this job deploys
    run_needs: list = field(default_factory=list)      # jobs that must be done before this job's run starts
    plan: str | None = None
    round: int | None = None
    loader_from: list = field(default_factory=list)     # sweep jobs whose frozen settings this job loads with (later
                                                        # jobs override earlier ones per system)
    scored: bool = True
    params: dict = field(default_factory=dict)
    teardown: bool = True
    estimate_h: float = 16.0
    post_plan: str | None = None      # a second conductor run on the same load after the job's plan (D-71)
    after: str | None = None          # addendum (D-124): the finished job whose kept stack and load it runs on
    record: dict = field(default_factory=dict)   # historical (D-150): {stack_run, conductor_runs, archive, why}


@dataclass
class Spec:
    path: str
    hash: str
    doc: dict
    jobs: list

    @property
    def name(self) -> str:
        return self.doc["name"]

    def job(self, jid: str) -> Job:
        return next(j for j in self.jobs if j.id == jid)


def _as_list(v) -> list:
    return [] if not v else ([v] if isinstance(v, str) else list(v))


def load_spec(path: str) -> Spec:
    raw = open(path, "rb").read()
    doc = yaml.safe_load(raw)
    if doc.get("schema") != "obench-campaign/1":
        raise ValueError("%s: schema must be obench-campaign/1" % path)
    jobs = []
    for j in doc.get("jobs") or []:
        if j.get("kind") not in KINDS:
            raise ValueError("job %s: kind %r not in %s" % (j.get("id"), j.get("kind"), KINDS))
        jobs.append(Job(id=j["id"], kind=j["kind"], stack=j["stack"], needs=list(j.get("needs") or []),
                        run_needs=list(j.get("run_needs") or []), plan=j.get("plan"), round=j.get("round"),
                        loader_from=_as_list(j.get("loader_from")), scored=bool(j.get("scored", True)),
                        params=dict(j.get("params") or {}), teardown=bool(j.get("teardown", True)),
                        estimate_h=float(j.get("estimate_h", doc.get("estimate_h", 16))), after=j.get("after"),
                        record=dict(j.get("record") or {})))
        if j["kind"] == HISTORICAL:
            _check_historical(j)
            jobs[-1].teardown, jobs[-1].estimate_h = False, 0.0
        if j["kind"] == PROVISION:
            _check_provision(j)
        if j["kind"] == "addendum":
            # D-124: no deploy, no load and no teardown of its own: the `after` job's kept stack
            jobs[-1].teardown = False
    # post_plan: {plan, kinds, estimate_h}: every job of those kinds runs the plan after its own (D-71); a job's
    # `post_plan: null` opts out, its own `post_plan: <path>` overrides
    pp = doc.get("post_plan") or {}
    raw_jobs = {j["id"]: j for j in doc.get("jobs") or []}
    for j in jobs:
        own = raw_jobs[j.id].get("post_plan", "inherit")
        if own == "inherit":
            own = pp.get("plan") if pp and j.kind in (pp.get("kinds") or ["round", "repro", "tuned_round"]) else None
        if own and j.kind not in ("addendum", HISTORICAL, PROVISION):
            j.post_plan = own
            j.estimate_h += float(pp.get("estimate_h", 4))
    ids = [j.id for j in jobs]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate job ids")
    by = {j.id: j for j in jobs}
    for j in jobs:
        if j.kind != "addendum":
            continue
        a = by.get(j.after or "")
        if a is None or a.kind not in STACK_KINDS or a.kind == PROVISION:
            raise ValueError("addendum %s: `after` must name a stack job that loads its stack (%r)" % (j.id, j.after))
        if a.stack != j.stack or a.teardown:
            raise ValueError("addendum %s: runs on the kept stack of %s (stack %s, teardown: false)" % (
                j.id, a.id, a.stack))
        if not j.plan or not j.round:
            raise ValueError("addendum %s needs a plan and a round" % j.id)
        j.post_plan = None
        # its report group is the `after` job's (D-117), unless it names one
        j.params.setdefault("report_group", a.params.get("report_group") or (list(a.params.get("tiers") or [None])[0]))
    frozen = set((doc.get("frozen") or {}).keys())
    hist = {j.id for j in jobs if j.kind == HISTORICAL}
    for j in jobs:
        for d in j.needs + j.run_needs + j.loader_from + ([j.after] if j.after else []):
            if d not in ids and not (d in j.loader_from and d in frozen):
                raise ValueError("job %s depends on unknown job %s" % (j.id, d))
            if d in hist:
                raise ValueError("job %s depends on historical job %s, which never runs" % (j.id, d))
    for j in jobs:
        # D-455: a job's own load-setting override (the keys of a rerun's, D-437, D-446), checked when the spec loads
        if j.params.get("loader_override") is not None:
            from ..loadoverride import check as _check_override
            try:
                j.params["loader_override"] = _check_override(j.params["loader_override"])
            except ValueError as e:
                raise ValueError("job %s: params.loader_override: %s" % (j.id, e))
    _acyclic(jobs)
    placement_of(doc)                 # validates `placements`
    return Spec(path=path, hash=hashlib.sha256(raw).hexdigest(), doc=doc, jobs=jobs)


def _check_historical(j: dict) -> None:
    """D-150: a historical job names its record and nothing the engine would act on."""
    rec = j.get("record")
    if not isinstance(rec, dict) or any(not rec.get(k) for k in RECORD_KEYS):
        raise ValueError("historical job %s: `record` needs %s" % (j.get("id"), ", ".join(RECORD_KEYS)))
    for k in ("conductor_runs", "archive"):
        if not isinstance(rec[k], list) or not all(isinstance(x, str) and x for x in rec[k]):
            raise ValueError("historical job %s: record.%s is a list of names" % (j.get("id"), k))
    for k in ("needs", "run_needs", "loader_from", "after", "post_plan"):
        if j.get(k):
            raise ValueError("historical job %s: %s is not allowed (the job never runs)" % (j.get("id"), k))


def _check_provision(j: dict) -> None:
    """D-342: a provision job keeps its stack (`teardown: false`) and names nothing that loads or runs."""
    if j.get("teardown", True) is not False:
        raise ValueError("provision job %s: needs teardown: false (it exists to leave its stack up)" % j.get("id"))
    for k in ("plan", "round", "loader_from", "run_needs", "post_plan"):
        if j.get(k):
            raise ValueError("provision job %s: %s is not allowed (nothing is loaded and no plan runs)" % (
                j.get("id"), k))
    if (j.get("params") or {}).get("run_signal"):
        raise ValueError("provision job %s: params.run_signal is not allowed (no run starts)" % j.get("id"))


def spec_stack_names(doc: dict) -> set:
    """Every logical stack the spec deploys: each stack job's `stack`, and a quick job's own `params.stacks`."""
    names = set()
    for j in doc.get("jobs") or []:
        if j.get("kind") in STACK_KINDS:
            names.add(j["stack"])
        p = j.get("params") or {}
        if j.get("kind") == "quick" and p.get("deploy"):
            names.update(p.get("stacks") or [])
    return names


def placement_of(doc: dict) -> dict:
    """D-115: `placements` maps an AZ ID to the logical stacks deployed there ({usw2-az2: [A1, A2], usw2-az1: [B1]});
    each AZ ID gets a subnet of its own in the bindings (accounts.<key>.subnets). Returns stack -> AZ ID, empty when
    the spec has no `placements` (every stack in `pins.az_id`). With `placements`, every stack the spec deploys must be
    named exactly once."""
    pl = doc.get("placements")
    if not pl:
        return {}
    if not isinstance(pl, dict):
        raise ValueError("placements: a map of AZ ID to a list of logical stacks")
    out = {}
    for az, stacks in pl.items():
        for st in _as_list(stacks):
            if st in out:
                raise ValueError("placements: stack %s is placed in %s and %s" % (st, out[st], az))
            out[st] = az
    missing = sorted(spec_stack_names(doc) - set(out))
    if missing:
        raise ValueError("placements: stacks without a placement: %s" % ", ".join(missing))
    return out


def _acyclic(jobs):
    ids = {j.id for j in jobs}
    deps = {j.id: {d for d in j.needs + j.run_needs + j.loader_from + ([j.after] if j.after else []) if d in ids}
            for j in jobs}
    seen, stack = set(), set()

    def visit(n):
        if n in stack:
            raise ValueError("dependency cycle at %s" % n)
        if n in seen:
            return
        stack.add(n)
        for d in deps[n]:
            visit(d)
        stack.discard(n)
        seen.add(n)
    for n in deps:
        visit(n)


def load_bindings(path: str) -> dict:
    with open(path) as f:
        b = yaml.safe_load(f)
    for k in ("home", "accounts", "stacks", "ssh_cidrs", "key_dir"):
        if k not in b:
            raise ValueError("bindings %s: missing %s" % (path, k))
    return b
