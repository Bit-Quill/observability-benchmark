# SPDX-License-Identifier: Apache-2.0
"""campaigns/p1-os39-repeat-1.yaml (D-285): the p1-os39 rounds again on its two kept stacks, as an instance added with
deploy/campaign-add.sh: everything that decides what is measured equals campaigns/p1-os39.yaml; only the name, the
job ids, the run signals and the estimates differ."""
from pathlib import Path

import yaml

from obench.campaign import campreport
from obench.campaign.instance import CAMPAIGN_ID
from obench.campaign.spec import load_spec
from obench.env import RUN_RX

ROOT = Path(__file__).resolve().parents[2]
SPEC = ROOT / "campaigns" / "p1-os39-repeat-1.yaml"


def test_the_repeat_measures_what_p1_os39_measured():
    s = load_spec(str(SPEC))
    ref = yaml.safe_load((ROOT / "campaigns" / "p1-os39.yaml").read_text())
    d = s.doc
    assert d["name"] == "p1-os39-repeat-1" and CAMPAIGN_ID.match(d["name"])
    for k in ("schema", "topology", "region", "pins", "placements", "dataset", "frozen"):
        assert d[k] == ref[k], k
    old = {j["stack"]: j for j in ref["jobs"]}
    js = {j.stack: j for j in s.jobs}
    assert set(js) == set(old) == {"SA", "MA"}
    for st, j in js.items():
        o = old[st]
        assert (j.kind, j.plan, j.round, j.loader_from) == (o["kind"], o["plan"], o["round"], o["loader_from"]), st
        assert j.params["tiers"] == o["params"]["tiers"] and "run_signal" not in j.params, st
        assert not j.teardown and not j.needs and j.post_plan is None, st
        assert j.id != o["id"] and j.id.startswith("p1-os39-repeat-1-"), st
    assert (js["SA"].id, js["MA"].id) == ("p1-os39-repeat-1-s", "p1-os39-repeat-1-m")
    assert sorted(x or "" for x in campreport.groups(type("E", (), {"spec": s})())) in (["M", "S"], [""])


def test_the_run_ids_are_not_cut_and_differ_from_the_first_campaign():
    s = load_spec(str(SPEC))
    for run, j in (("p1eu1sa", s.jobs[0]), ("p1eu1ma", s.jobs[1])):
        assert RUN_RX.match(run)
        rid = "%s-%s" % (run, j.id)
        assert len(rid) <= 36 and rid not in ("p1eu1sa-p1-os39-s", "p1eu1ma-p1-os39-m")


def test_the_spec_names_no_account_resource():
    txt = SPEC.read_text()
    assert "amazonaws" not in txt and "arn:" not in txt and "obench-data" not in txt
    assert not [w for w in txt.replace(",", " ").split() if w.isdigit() and len(w) == 12]
    assert "D-285" in txt and "campaign-add.sh" in txt


# ------------------------------------------------------------------------------------------------ D-291
SPEC2 = ROOT / "campaigns" / "p1-os39-repeat-2.yaml"


def test_the_second_repeat_is_p1_os39s_s_round_alone():
    s = load_spec(str(SPEC2))
    ref = yaml.safe_load((ROOT / "campaigns" / "p1-os39.yaml").read_text())
    d = s.doc
    assert d["name"] == "p1-os39-repeat-2" and CAMPAIGN_ID.match(d["name"])
    for k in ("schema", "topology", "region", "pins", "placements", "dataset", "frozen"):
        assert d[k] == ref[k], k
    [j] = s.jobs
    o = next(x for x in ref["jobs"] if x["stack"] == "SA")
    assert (j.id, j.stack) == ("p1-os39-repeat-2-s", "SA")
    assert (j.kind, j.plan, j.round, j.loader_from) == (o["kind"], o["plan"], o["round"], o["loader_from"])
    assert j.params["tiers"] == ["S"] and "run_signal" not in j.params
    assert not j.teardown and not j.needs and j.post_plan is None
    rid = "p1eu1sa-%s" % j.id
    assert len(rid) <= 36 and rid not in ("p1eu1sa-p1-os39-s", "p1eu1sa-p1-os39-repeat-1-s")
    txt = SPEC2.read_text()
    assert "amazonaws" not in txt and "arn:" not in txt and "obench-data" not in txt
    assert not [w for w in txt.replace(",", " ").split() if w.isdigit() and len(w) == 12]
    assert "D-291" in txt and "campaign-add.sh" in txt
