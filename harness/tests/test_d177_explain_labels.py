# SPDX-License-Identifier: Apache-2.0
"""D-177: the catalog's answer explanations name the OpenSearch system and the version the run observed instead of a
fixed "OS-OPT 3.7"; Q23 has a text for its mismatch; the merged report's JSON names an external target as its pages
do. A run on a domain of the stack (OS-OPT 3.7) still reads as before; spec campaigns/eu-xs-dry-run-03.yaml."""
import json
import re
from pathlib import Path

import yaml

from obench.report import evidence, extos
from obench.report.evidence import fill_explain

ROOT = Path(__file__).resolve().parents[2]


def _cat():
    d = yaml.safe_load(open(ROOT / "queries" / "catalog" / "queries.yaml"))
    return {q["id"]: q for q in (d["queries"] if isinstance(d, dict) else d)}


SETS = [{"details": {"worst_rel_err": {"os": 0.0216, "ch": 0.0017}}}]


def test_no_catalog_explanation_names_a_fixed_system_or_version():
    for q, e in _cat().items():
        for o, t in (e.get("explain") or {}).items():
            assert "OS-OPT" not in t and not re.search(r"\b3\.\d+\b", t), (q, o)


def test_q25_and_q36_read_right_for_os_opt_37_and_an_external_os_39():
    qs = _cat()
    # D-292: the texts explain the HTTP 400 of the runs before the rewrite, with their system's name and version
    pre25 = "Runs before the rewrite (D-292) sent `match_phrase(body, ...)` inside `eval`/`IF`, which "
    pre36 = "Runs before the rewrite (D-292) sent `spath input=body` without a path, which on "
    a = fill_explain(qs["Q25"]["explain"]["error"], SETS, 3, "OS-OPT", "3.7.0")
    assert a.startswith(pre25 + "OS-OPT, OpenSearch 3.7.0, refuses (MATCH_PHRASE is not supported as a scalar function")
    b = fill_explain(qs["Q25"]["explain"]["error"], SETS, 3, "OS 3.9 (external)", "3.9.0")
    assert b.startswith(pre25 + "OS 3.9 (external), OpenSearch 3.9.0, refuses")
    c = fill_explain(qs["Q36"]["explain"]["error"], SETS, 3, "OS-OPT", "3.7.0")
    assert c.startswith(pre36 + "OS-OPT, OpenSearch 3.7.0, adds no field")
    d = fill_explain(qs["Q36"]["explain"]["error"], SETS, 3, "OS 3.9 (external)", "3.9.0")
    assert d.startswith(pre36 + "OS 3.9 (external), OpenSearch 3.9.0, adds no field")
    # a run that recorded no version (before G-01 kept it): the version part is left out, the sentence still reads
    assert fill_explain(qs["Q36"]["explain"]["error"], SETS, 3).startswith(pre36 + "OS-OPT adds no field")
    assert fill_explain(qs["Q25"]["explain"]["error"], SETS, 3).startswith(pre25 + "OS-OPT refuses")
    for t in (a, b, c, d):
        assert "{" not in t and "[[" not in t and "3.7 3" not in t and "(external) 3." not in t


def test_q23_mismatch_is_explained_like_q20_and_q43():
    qs = _cat()
    t = fill_explain(qs["Q23"]["explain"]["mismatch"], SETS, 3, "OS 3.9 (external)", "3.9.0")
    assert t.startswith("In 1 of 3 literal sets a daily distinct trace count differs from the exact count")
    # D-250: per engine, what the records show
    assert ("OS 3.9 (external) differed from the exact count by up to 2.16% in 1 of 1 literal sets; CH differed from "
            "the exact count by up to 0.17% in 1 of 1 literal sets") in t and t.endswith("Kept as written, with no workaround.")
    for q in ("Q20", "Q23", "Q43"):          # the default name keeps the OS-OPT runs' text
        assert "OS-OPT differed from the exact count by up to 2.16%" in fill_explain(qs[q]["explain"]["mismatch"],
                                                                                    SETS, 3), q


def test_explanations_take_the_name_and_version_of_their_rounds():
    class Cat:
        def get(self, q):
            return type("Q", (), {"meta": {"explain": _cat()[q]["explain"],
                                           "explain_earlier": _cat()[q].get("explain_earlier")}})()
    rounds = [{"os_name": "OS 3.9 (external)", "os_version": "3.9.0",
               "sets": [{"qid": "Q25", "test": "TC-VAL-01", "outcome": "error", "details": {}},
                        {"qid": "Q23", "test": "TC-VAL-01", "outcome": "mismatch", "details": SETS[0]["details"]}]}]
    out = evidence.explanations(rounds, Cat())
    assert "which OS 3.9 (external), OpenSearch 3.9.0, refuses" in out["Q25"][0][1]
    assert out["Q23"][0][0] == "mismatch" and "OS 3.9 (external) differed from the exact count by up to 2.16%" in \
        out["Q23"][0][1]
    rounds[0].update(os_name="OS-OPT", os_version="3.7.0")
    assert "which OS-OPT, OpenSearch 3.7.0, refuses" in evidence.explanations(rounds, Cat())["Q25"][0][1]


def test_report_json_is_relabelled_for_an_external_target_only():
    doc = {"validation_notes": {"Q9": [{"outcome": "mismatch", "text": "82 spans on OS-OPT, against 169 on CH"}]},
           "readings": {"label": "OS-OPT TC-SER-01 / CH TC-SER-04"}, "OS-OPT": 1, "n": 3}
    assert extos.relabel_obj(doc, None) is doc
    out = extos.relabel_obj(doc, "OS 3.9 (external)")
    assert "OS-OPT" not in json.dumps(out) and out["n"] == 3 and out["OS 3.9 (external)"] == 1
    assert out["readings"]["label"] == "OS 3.9 (external) TC-SER-01 / CH TC-SER-04"
    assert json.loads(json.dumps(out, indent=1)) == out           # still valid JSON, label with parentheses


def test_eu_xs_dry_run_03_is_02_under_its_own_name():
    a = yaml.safe_load(open(ROOT / "campaigns" / "eu-xs-dry-run-02.yaml"))
    b = yaml.safe_load(open(ROOT / "campaigns" / "eu-xs-dry-run-03.yaml"))
    assert b["name"] == "eu-xs-dry-run-03" and [j["id"] for j in b["jobs"]] == ["eu-xs-dry-run-03-a"]
    for k in ("topology", "region", "pins", "placements", "dataset", "frozen"):
        assert a[k] == b[k], k
    assert dict(a["jobs"][0], id=None) == dict(b["jobs"][0], id=None) and b["jobs"][0]["stack"] == "EA1"
    assert len("p0eu1ea1-eu-xs-dry-run-03-a") <= 36
