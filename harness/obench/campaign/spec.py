# SPDX-License-Identifier: Apache-2.0
"""Campaign spec (repository) and bindings (operator file) loading and validation."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

import yaml

KINDS = ("adopt", "sweep", "round", "tune", "tuned_round", "repro", "experiment", "quick")
STACK_KINDS = ("sweep", "round", "tuned_round", "repro", "experiment")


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
                        estimate_h=float(j.get("estimate_h", doc.get("estimate_h", 16)))))
    # post_plan: {plan, kinds, estimate_h}: every job of those kinds runs the plan after its own (D-71); a job's
    # `post_plan: null` opts out, its own `post_plan: <path>` overrides
    pp = doc.get("post_plan") or {}
    raw_jobs = {j["id"]: j for j in doc.get("jobs") or []}
    for j in jobs:
        own = raw_jobs[j.id].get("post_plan", "inherit")
        if own == "inherit":
            own = pp.get("plan") if pp and j.kind in (pp.get("kinds") or ["round", "repro", "tuned_round"]) else None
        if own:
            j.post_plan = own
            j.estimate_h += float(pp.get("estimate_h", 4))
    ids = [j.id for j in jobs]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate job ids")
    frozen = set((doc.get("frozen") or {}).keys())
    for j in jobs:
        for d in j.needs + j.run_needs + j.loader_from:
            if d not in ids and not (d in j.loader_from and d in frozen):
                raise ValueError("job %s depends on unknown job %s" % (j.id, d))
    _acyclic(jobs)
    return Spec(path=path, hash=hashlib.sha256(raw).hexdigest(), doc=doc, jobs=jobs)


def _acyclic(jobs):
    ids = {j.id for j in jobs}
    deps = {j.id: {d for d in j.needs + j.run_needs + j.loader_from if d in ids} for j in jobs}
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
