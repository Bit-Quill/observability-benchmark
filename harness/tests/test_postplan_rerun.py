# SPDX-License-Identifier: Apache-2.0
"""A rerun of a post-plan unit reads the round's own results, as the post-plan run itself does (D-71)."""
import os

from obench import catalog, cli, conductor
from obench.backends import fake
from obench.select import Selection

SMOKE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "plans",
                     "smoke-S.yaml")


def test_a_post_plan_rerun_reads_the_round_s_results(tmp_path, monkeypatch):
    runs = str(tmp_path)
    cat = catalog.load()
    plan, _ = cli.load_plan(SMOKE, cat)
    os.makedirs(os.path.join(runs, "round"))
    env = dict(fake.fake_env(), results_from=os.path.join(runs, "round"))
    conductor.run(plan, cat, env, Selection.from_args(only="TC-SER-01", query="Q7", reuse_load=True), runs,
                  run_id="round-tp", report=False)
    seen = []
    orig = conductor.Conductor.run_unit

    def spy(self, step, system, unit):
        seen.append(self.env.get("results_from"))
        return orig(self, step, system, unit)
    monkeypatch.setattr(conductor.Conductor, "run_unit", spy)
    conductor.rerun(runs, "round-tp", "r1-TC-SER-01-os", env=fake.fake_env())     # the env file has no results_from
    assert seen == [os.path.join(runs, "round")]
