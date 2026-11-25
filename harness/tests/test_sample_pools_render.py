# SPDX-License-Identifier: Apache-2.0
"""Every step query of every plan renders from the sample pools and D-98 windowed pools of the tier the step loads
(`load_tier`, else the plan's tier). Tier XS had no windowed pools: TC-SCL-01 raised RenderError on Q2, Q5, Q11 and
Q24 and halted round 1."""
import glob
import os

import pytest
import yaml

from obench import catalog, cli, context, plan, prepare, render

ROOT = catalog.REPO_ROOT
SAMPLES = {"XS": "samples/xs/pools.json", "S": "samples/S.pools.json", "M": "samples/v5/M.pools.json"}  # M: D-167
PLANS = sorted(f for f in glob.glob(os.path.join(ROOT, "plans", "*.yaml"))
               if (yaml.safe_load(open(f, encoding="utf-8")) or {}).get("schema") == "obench-plan/1")


@pytest.fixture(scope="module")
def cat():
    return catalog.load()


W2_SAMPLE = os.path.join("samples", "w2", "XS.pools.json")


def _rc(cat, pl, tier):
    if pl.workload == "w2":       # D-308: the W2 sample pools (generated at tier XS) stand for every W2 tier
        env = {"kind": "aws", "run_id": "pools-test", "workload": "w2",
               "datasets_w2": {tier: {"pools": os.path.join(ROOT, W2_SAMPLE)}}}
        return context.render_context(env, pl, cat, 1, tier=tier)
    p = os.path.join(ROOT, SAMPLES[tier])
    ds = {"pools": p, "pools_overlay": prepare.windowed_overlay(p, tier)}
    env = {"kind": "aws", "run_id": "pools-test", "datasets": {tier: ds}}
    return context.render_context(env, pl, cat, 1, tier=tier)


@pytest.mark.parametrize("path", PLANS, ids=os.path.basename)
def test_every_step_query_renders_on_each_tier_it_loads(path, cat):
    if plan.workload_of(path) == "w2":
        cat = catalog.load_for("w2")
    pl = plan.load(path, cat, cli.executor_types())
    bad = []
    for t in pl.tests:
        tier = (t.params or {}).get("load_tier") or pl.tier
        if tier not in SAMPLES and pl.workload == "w1":
            continue
        rc = _rc(cat, pl, tier)
        for qid in t.queries or []:
            q = cat.queries.get(qid)
            if q is None:
                continue
            try:
                render.literals(q, 1, 0, "hot", rc)
            except render.RenderError as e:
                bad.append("%s %s on %s: %s" % (t.id, qid, tier, e))
    assert not bad, bad
