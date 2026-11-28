# SPDX-License-Identifier: Apache-2.0
"""D-382: the environment report compares a captured Improved or improved-np spans index with its own file, under the
layout's name or the run's spans name."""
import copy
import json
from pathlib import Path

import pytest

from obench import osspans
from obench.report import envinfo
from obench.report.envinfo import template_diff

REPO = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("layout", ["improved", "improved-np"])
@pytest.mark.parametrize("name,conf", [("obench-spans-i1", "obench-spans-i1"), ("obench-spans-r1", None)])
def test_a_correct_capture_shows_its_file_and_no_difference(layout, name, conf):
    b = osspans.body(name, layout)
    live = {"settings": copy.deepcopy(b["settings"]), "mapping": copy.deepcopy(b["mappings"])}
    spans = {"layout": layout, **({"name": conf} if conf else {})}
    td = template_diff(name, live, str(REPO), "typed", None, None, spans)
    assert td["template"] == "improved/" + osspans.INDEX_FILES[layout]
    assert not td["settings_changed"] and not td["mapping_diff"]


def test_an_improved_capture_differs_from_the_np_file():
    b = osspans.body("obench-spans-i1", "improved")
    live = {"settings": copy.deepcopy(b["settings"]), "mapping": copy.deepcopy(b["mappings"])}
    td = template_diff("obench-spans-i1", live, str(REPO), "typed", None, None,
                       {"layout": "improved-np", "name": "obench-spans-i1"})
    assert td["mapping_diff"] or td["settings_added"]


def test_the_logs_index_and_a_current_spans_run_are_unchanged():
    td = template_diff("obench-spans-r1", {"settings": {}, "mapping": {}}, str(REPO), "typed")
    assert td["template"] == "obench-spans-index.json"


def test_os_live_records_the_spans_layout(tmp_path):
    a = tmp_path / "r1-TC-ING-01-os" / "a1"
    a.mkdir(parents=True)
    (a / "os-indices.json").write_text(json.dumps({"indices": {}}))
    (tmp_path / "env.json").write_text(json.dumps({"os_spans_layout": {"layout": "improved-np", "name": "s1"}}))
    rec = envinfo.os_live(str(tmp_path))
    assert rec.get("spans_layout") == {"layout": "improved-np", "name": "s1"}


def _live(layout="improved-np"):
    b = osspans.body("obench-spans-i1", layout)
    m = copy.deepcopy(b["mappings"])
    sa = m["properties"]["span_attributes"]
    sa.pop("type")                                                     # implicit in the capture
    sa["properties"]["browser.language"] = {"type": "keyword", "ignore_above": 8191, "index": False}
    return b, {"settings": copy.deepcopy(b["settings"]), "mapping": m}


def test_d394_template_added_fields_and_implicit_objects_are_not_differences():
    b, live = _live()
    td = template_diff("obench-spans-i1", live, str(REPO), "typed", None, None,
                       {"layout": "improved-np", "name": "obench-spans-i1"})
    assert td["mapping_diff"] == {} and td["mapping_templated"] == 1


def test_d394_a_template_field_with_another_parameter_still_differs():
    b, live = _live()
    live["mapping"]["properties"]["span_attributes"]["properties"]["browser.language"]["index"] = True
    td = template_diff("obench-spans-i1", live, str(REPO), "typed", None, None,
                       {"layout": "improved-np", "name": "obench-spans-i1"})
    assert "span_attributes.browser.language" in td["mapping_diff"]


def test_d399_a_live_mapping_that_leaves_a_true_default_out_matches():
    from obench import oslayout
    b = oslayout.chexact_body("obench-logs-r1", "ch-exact-np")
    m = copy.deepcopy(b["mappings"])

    def strip(props):
        for v in props.values():
            if isinstance(v, dict):
                if v.get("index") is True:
                    v.pop("index")
                strip(v.get("properties") or {})
    strip(m["properties"])
    td = template_diff("obench-logs-r1", {"settings": copy.deepcopy(b["settings"]), "mapping": m}, str(REPO), "typed",
                       None, {"layout": "ch-exact-np", "name": "obench-logs-r1"})
    assert td["mapping_diff"] == {}
    m["properties"]["severity"]["properties"]["text"]["index"] = False          # a real change still shows
    td = template_diff("obench-logs-r1", {"settings": copy.deepcopy(b["settings"]), "mapping": m}, str(REPO), "typed",
                       None, {"layout": "ch-exact-np", "name": "obench-logs-r1"})
    assert "severity.text.index" in td["mapping_diff"]



import pytest  # noqa: E402


@pytest.mark.parametrize("change,flagged", [
    ({}, False),                                            # keyword, doc_values omitted: the template's own field
    ({"type": "long"}, True),                               # a numeric value the type table does not give (D-164)
    ({"doc_values": False}, True)])                         # the template leaves doc_values at its default
def test_d402_the_report_and_g22_agree_on_templated_fields(change, flagged):
    from obench import oscomposite
    b, live = _live()
    node = live["mapping"]["properties"]["span_attributes"]["properties"]["browser.language"]
    node.update(change)
    if change.get("type") == "long":
        node.pop("ignore_above"), node.pop("index")
    td = template_diff("obench-spans-i1", live, str(REPO), "typed", None, None,
                       {"layout": "improved-np", "name": "obench-spans-i1"})
    g22 = oscomposite.check(b, live["mapping"], composite=True)
    assert ("span_attributes.browser.language" in td["mapping_diff"]) is flagged
    assert (not g22["ok"]) is flagged, g22["problems"]
