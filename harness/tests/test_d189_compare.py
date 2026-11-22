# SPDX-License-Identifier: Apache-2.0
"""D-189: `obench report --compare` (obench.report.compare) and the fields of campaign-report.json it reads.

The fixtures (mission-control/src/fixtures/compare/, written by tests/compare_fixtures.py) are shared with Mission
Control's compare.ts, whose test (compare.test.ts) checks its computation against the same expected.json."""
import json
import math
import os
import re

import pytest

import compare_fixtures as CF
from obench.report import compare as C


def _load(n):
    with open(os.path.join(CF.DIR, n + ".json"), encoding="utf-8") as f:
        return json.load(f)


def _geo(v):
    return math.exp(sum(math.log(x) for x in v) / len(v))


@pytest.fixture(scope="module")
def model():
    return C.compare([_load(n) for n in CF.NAMES], CF.NAMES)


def test_the_fixtures_are_what_the_generator_writes():
    for n, d in zip(CF.NAMES, CF.docs()):
        assert _load(n) == json.loads(json.dumps(d)), n


def test_the_comparison_of_the_fixtures_is_the_expected_one_mission_control_is_tested_against(model):
    with open(os.path.join(CF.DIR, "expected.json"), encoding="utf-8") as f:
        assert json.loads(json.dumps(model)) == json.load(f)


def test_campaigns_are_grouped_by_tier_in_the_order_given(model):
    assert [t["tier"] for t in model["tiers"]] == ["S", "M"]
    assert [r["name"] for r in model["tiers"][0]["runs"]] == CF.NAMES[:3]
    assert [r["name"] for r in model["tiers"][1]["runs"]] == CF.NAMES[3:]


def test_the_common_set_is_the_queries_every_campaign_of_the_tier_scored(model):
    assert model["tiers"][0]["common"] == {"ids": ["Q1", "Q2", "Q3", "Q5"], "n": 4}
    assert model["tiers"][1]["common"] == {"ids": ["Q1", "Q2", "Q3", "Q4", "Q6"], "n": 5}
    q = {x["id"]: x for x in model["tiers"][0]["queries"]}
    assert q["Q4"]["common"] is False and q["Q1"]["common"] is True


def test_headlines_over_the_common_set_and_the_own_set(model):
    docs = [_load(n) for n in CF.NAMES[:3]]
    ids = model["tiers"][0]["common"]["ids"]
    for d, r in zip(docs, model["tiers"][0]["runs"]):
        q = d["merged"]["queries"]
        assert r["common"]["geomean"] == pytest.approx(_geo([q[x]["geomean"] for x in ids]), rel=1e-12)
        assert r["own"]["geomean"] == pytest.approx(d["merged"]["overall"]["geomean"], rel=1e-12)   # its published one
        assert r["own"]["n"] == len(d["merged"]["common"]["ids"])


def test_the_ci_is_the_normal_approximation_over_the_log_bootstrap_sds(model):
    d = _load(CF.NAMES[0])                       # two rounds
    ids = model["tiers"][0]["common"]["ids"]
    q = d["merged"]["queries"]
    se = math.sqrt(sum(v * v for x in ids for v in q[x]["per_stack_log_sd"])) / (2 * len(ids))
    r = model["tiers"][0]["runs"][0]["common"]
    assert r["lo"] == pytest.approx(r["geomean"] * math.exp(-C.Z95 * se), rel=1e-12)
    assert r["hi"] == pytest.approx(r["geomean"] * math.exp(C.Z95 * se), rel=1e-12)
    old = model["tiers"][1]["runs"][0]
    assert old["common"]["lo"] is None and old["common"]["hi"] is None      # a report built before D-189


def test_flavour_ratios_direct_and_normalised_by_clickhouse(model):
    t = model["tiers"][0]
    ids = t["common"]["ids"]
    a, b = (_load(n)["merged"]["queries"] for n in CF.NAMES[:2])
    p = next(x for x in t["pairs"] if (x["x"], x["y"]) == (1, 0))
    assert p["os"] == pytest.approx(_geo([b[x]["os_ms"] for x in ids]) / _geo([a[x]["os_ms"] for x in ids]), rel=1e-12)
    assert p["ch"] == pytest.approx(_geo([b[x]["ch_ms"] for x in ids]) / _geo([a[x]["ch_ms"] for x in ids]), rel=1e-12)
    assert p["normalised"] == pytest.approx(_geo([b[x]["geomean"] for x in ids]) / _geo([a[x]["geomean"] for x in ids]),
                                            rel=1e-12)
    assert [(x["x"], x["y"]) for x in t["pairs"]] == [(1, 0), (2, 0), (2, 1)]
    lv = {c["key"]: c for c in t["categories"]}
    assert lv["lvl1"]["n"] == 2 and lv["search"]["n"] == 2 and "dash" not in lv      # Q6 is not in the common set
    q1 = next(x for x in t["queries"] if x["id"] == "Q1")
    assert q1["vs_ref"][0]["normalised"] == pytest.approx(b["Q1"]["geomean"] / a["Q1"]["geomean"], rel=1e-12)
    assert q1["ch_spread"] == pytest.approx(max(p["ch_ms"] for p in q1["per_run"]) / min(p["ch_ms"] for p in q1["per_run"]))


def test_flavours_from_the_identity_block_else_the_hardware_record(model):
    s, m = model["tiers"]
    assert [r["flavour"]["dedicated_managers"] for r in s["runs"]] == [True, False, True]
    assert [r["flavour"]["external"] for r in s["runs"]] == [False, True, True]
    assert s["runs"][0]["flavour"]["az_ids"] == ["usw2-az1", "usw2-az2"]
    assert s["runs"][1]["flavour"]["label"] == "OS 3.9.0, external domain, no dedicated cluster managers; eu-west-1 euw1-az2"
    old = m["runs"][0]
    assert old["flavour"]["source"] == "hardware record" and old["flavour"]["dedicated_managers"] is True
    assert old["identity"][0]["endpoint"] == "not recorded (report built before D-188)"


def test_warnings(model):
    s, m = model["tiers"]
    assert any("different code trees" in w for w in s["warnings"])
    assert any(w.startswith("The campaigns ran different tests than the reference flv-s-os37: flv-s-os39-nomgr "
                            "+TC-CAL-02") for w in s["warnings"])
    assert not any("manifests" in w for w in s["warnings"])
    assert any("manifests differ" in w for w in m["warnings"])
    assert any(w.startswith("old-m-os37: its campaign-report.json lacks per-query bootstrap spread") for w in m["warnings"])
    assert any("different plans" in w for w in m["warnings"]) is False      # the old report has no plan to differ


def test_left_out_queries_and_their_reasons(model):
    s = model["tiers"][0]
    ex = {(r["name"], e["qid"]): e["reason"] for r in s["runs"] for e in r["excluded"]}
    assert ex[("flv-s-os39-nomgr", "Q6")].startswith("Too many empty answers: 2 of 3 literal sets")
    assert ex[("flv-s-os37", "Q25")] == "OS-OPT returns an error for this query as written (TC-VAL-01)."
    assert ex[("flv-s-os39-mgr", "Q4")] == "Failed executions in a serial latency unit (D-184)."
    sf = s["runs"][2]["serial_failures"][0]
    assert sf == {"qid": "Q4", "text": "OS-OPT TC-SER-01 round 1: 5 of 5 executions failed (5 timeout); no answer within "
                                       "60 s (client read timeout); over-limit probe 83,031 ms"}
    fl = s["runs"][1]["floors"]
    assert fl["cal02"]["ch"]["engine_minus_frontend_p50_ms"] == -0.027 and s["runs"][0]["floors"]["cal02"]["os"] is None


def test_cli_writes_a_self_contained_page_and_the_json(tmp_path):
    from obench import cli
    paths = [os.path.join(CF.DIR, n + ".json") for n in CF.NAMES[:2]]
    assert cli.main(["report", "--compare", *paths, "--out", str(tmp_path)]) == 0
    html = (tmp_path / "compare.html").read_text()
    assert "<link" not in html and not re.search(r'(src|href)="https?:', html)     # D-197: the view's own script inline
    j = json.loads((tmp_path / "compare.json").read_text())
    assert j["campaigns"] == CF.NAMES[:2]
    m = re.search(r'<script type="application/json" id="cmpd-model">(.*?)</script>', html, re.S)
    assert json.loads(m.group(1)) == j


def test_a_campaign_report_carries_the_fields_the_comparison_needs(tmp_path):
    from test_report_concise import _build
    out = _build(tmp_path)
    doc = json.loads((out / "campaign-report.json").read_text())
    q = doc["merged"]["queries"]
    # the synthetic rounds keep no bootstrap replicates: one entry per round, None
    assert q and all(isinstance(v["per_stack_log_sd"], list) and len(v["per_stack_log_sd"]) == 2 for v in q.values())
    assert [r["plan"]["name"] for r in doc["runs"]] == ["synthetic", "synthetic"]
    assert set(doc["catalog"]) == {"categories", "titles", "labels", "order"} and doc["catalog"]["labels"]["lvl1"]
    m = C.compare([doc, doc], ["a", "b"])
    r = m["tiers"][0]["runs"][0]
    assert r["own"]["geomean"] == pytest.approx(doc["merged"]["overall"]["geomean"], rel=1e-12)
    assert m["tiers"][0]["pairs"][0]["normalised"] == pytest.approx(1.0)


def test_merge_keeps_each_rounds_sd_of_the_log_bootstrap_ratios():
    import numpy as np
    from obench.report import campaign
    rng = np.random.default_rng(1)
    b1, b2 = np.exp(rng.normal(np.log(2.0), 0.05, 4000)), np.exp(rng.normal(np.log(3.0), 0.02, 4000))
    runs = [{"run_id": "r%d" % i, "per_query": {"A1": {"ratio": x, "os_median": 2 * x, "ch_median": 2.0}},
             "_boots": {"A1": b}, "scored_ids": ["A1"], "ingest": {}} for i, (x, b) in enumerate(((2.0, b1), (3.0, b2)))]
    sd = campaign.merge(runs)["queries"]["A1"]["per_stack_log_sd"]
    assert sd == [float("%.6g" % np.log(b1).std()), float("%.6g" % np.log(b2).std())]
    assert sd[0] == pytest.approx(0.05, rel=0.05) and sd[1] == pytest.approx(0.02, rel=0.05)
    assert campaign.log_sd(None) is None and campaign.log_sd([2.0]) is None


def test_mission_control_keeps_the_ch_version_and_the_domain_arn_on_the_concise_page_and_in_the_compare(
        tmp_path, monkeypatch):
    """What the hub serves of an external-domain campaign, through the publisher's own steps (publish_concise for the
    concise page; redact_report and the denylist for campaign-report.json, as publish_merged_reports does): the
    concise page keeps "ClickHouse 26.10.5.57" and the full domain ARN, account included; the published JSON keeps
    them in the identity block, so the Compare view (and compare.py) shows both."""
    from pathlib import Path
    import test_report_concise
    import test_report_viz
    from obench.mc import publish as P
    acct, ep = "123456789012", "https://search-bench-dom-abcdefghijklmnopqrstuvwxyz.eu-west-1.es.amazonaws.com"
    arn = "arn:aws:es:eu-west-1:%s:domain/bench-dom" % acct
    orig = test_report_viz.main_run

    def main_run(tmp, rid, rnd, k):
        out = orig(tmp, rid, rnd, k)
        run = out[0]
        env = json.loads((run / "env.redacted.json").read_text())
        env.update(region="eu-west-1", az_id="euw1-az3", os={"external": True, "endpoint": ep, "label": "OS ext",
                                                              "instance_type": "or2.4xlarge.search", "count": 3},
                   ch={"version": "26.10.5.57"})
        (run / "env.redacted.json").write_text(json.dumps(env))
        (run / "compat").mkdir(exist_ok=True)
        (run / "compat" / "g01-baseline.json").write_text(json.dumps(
            {"os_version_number": "3.9.0", "ch_versions": ["26.10.5.57"], "ch_git_hashes": ["25ea79f784e1" + "0" * 28]}))
        d = run / ("r%d-COMPAT-os" % rnd) / "a1"
        d.mkdir(parents=True, exist_ok=True)
        (d / "health-before.json").write_text(json.dumps({"cluster_name": acct + ":bench-dom"}))
        return out
    monkeypatch.setattr(test_report_viz, "main_run", main_run)
    monkeypatch.setattr(test_report_concise, "main_run", main_run)
    out = test_report_concise._build(tmp_path)
    pub = P.Publisher.__new__(P.Publisher)
    pub.out, pub._hash, pub.bucket, pub.key = tmp_path / "pub", {}, None, None
    href = pub.publish_concise({"campaign": "c1"}, {"dir": "c1", "path": Path(out)})
    assert href == "reports/c1/merged-c1--concise.html"
    page = (tmp_path / "pub" / "reports" / "merged-c1--concise.html").read_text()
    assert "ClickHouse 26.10.5.57" in page and arn in page and ep in page
    js = pub.redact_report((out / "campaign-report.json").read_text())
    assert not [h for h in P.denied(js) if h != "64-hex id"]            # published, not refused
    doc = json.loads(js)
    m = C.compare([doc], ["c1"])
    ident = m["tiers"][0]["runs"][0]["identity"]
    assert {i["arn"] for i in ident} == {arn} and all(i["ch_versions"] == ["26.10.5.57"] for i in ident)
    html = C.render(m)
    assert arn in html and "26.10.5.57" in html
