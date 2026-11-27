# SPDX-License-Identifier: Apache-2.0
"""The ch-exact-svc OpenSearch logs layout: the ch-exact index with `service_name` indexed, and the PPL texts that
filter or group on the service name reading the top-level `service_name` (obench.oslayout.service_name_text, at
render time; the catalog is unchanged)."""
from __future__ import annotations

import copy
import json
from pathlib import Path

from obench import catalog, oscomposite, oslayout, osspans, render
from obench.loaders import prebuilt
from obench.report import chexact, concise

ROOT = Path(__file__).resolve().parents[2]
CHX = ROOT / "schemas" / "opensearch" / "chexact"
SVC = "resource.attributes.`service.name`"
REWRITTEN = ["Q2", "Q7", "Q10", "Q11", "Q12", "Q15", "Q22", "Q29", "Q30", "Q37", "Q38", "Q43"]
COLUMN_ONLY = ["Q4", "Q28", "Q32", "Q40"]          # return the service name as a column, filter nothing on it


def _ppl(qid: str) -> str:
    return catalog.load().get(qid).text("os", "ppl")


def _diff(a, b, path=""):
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            yield from _diff(a.get(k), b.get(k), path + "/" + k)
    elif a != b:
        yield path, a, b


def test_the_svc_file_differs_from_the_ch_exact_file_only_in_service_name_index():
    a = json.loads((CHX / "obench-logs-chexact-index.json").read_text())
    b = json.loads((CHX / "obench-logs-chexact-svc-index.json").read_text())
    assert list(_diff(a, b)) == [("/mappings/properties/service_name/index", False, True)]
    assert oslayout.chexact_body("obench-logs-r1", "ch-exact-svc")["mappings"]["properties"]["service_name"]["index"]


def test_the_twelve_texts_are_rewritten_and_no_other():
    changed = []
    for q in catalog.load().queries.values():
        t = q.text("os", "ppl")
        if t and oslayout.service_name_text(t) != t:
            changed.append(q.id)
    assert sorted(changed, key=lambda x: int(x[1:])) == REWRITTEN


def test_a_rewritten_text_filters_and_groups_on_service_name_and_keeps_its_columns():
    q10 = oslayout.service_name_text(_ppl("Q10"))
    assert "where service_name = '${service}'" in q10 and SVC not in q10
    q7 = oslayout.service_name_text(_ppl("Q7"))
    assert "eval `resource.attributes.service.name` = service_name |" in q7
    assert "by `resource.attributes.service.name`" in q7          # the returned column keeps its name
    q43 = oslayout.service_name_text(_ppl("Q43"))
    assert "eval `l.resource.attributes.service.name` = l.service_name |" in q43


def test_texts_that_only_return_the_column_are_unchanged():
    for qid in COLUMN_ONLY:
        t = _ppl(qid)
        assert SVC in t and oslayout.service_name_text(t) == t, qid


def test_only_the_svc_layout_renders_the_rewrite():
    t = _ppl("Q10").replace("${os_logs}", "obench-logs-r1")
    assert "where service_name = " in oslayout.layout_text(t, "obench-logs-r1", "ch-exact-svc")
    for lay in ("daily", "ch-exact"):
        assert "where service_name = " not in oslayout.layout_text(t, "obench-logs-r1", lay), lay
    assert oslayout.layout_text(t, "obench-logs-r1", "ch-exact-svc") == oslayout.service_name_text(
        oslayout.layout_text(t, "obench-logs-r1", "ch-exact"))


def test_render_applies_the_layout():
    q = catalog.load().get("Q11")
    lit = {"os_logs": "obench-logs-r1", "err_service": "cart", "t0": "a", "t1": "b"}
    single = render.render(q, "os", "ppl", lit)
    svc = render.render(q, "os", "ppl", dict(lit, os_logs_layout="ch-exact-svc"))
    assert SVC in single and "where service_name = 'cart'" in svc


def test_g22_accepts_the_svc_mapping_as_mapping_returns_it():
    b = oslayout.chexact_body("obench-logs-r1", "ch-exact-svc")
    live = copy.deepcopy(b["mappings"])
    live["properties"]["service_name"].pop("index")              # `_mapping` leaves `index: true` out
    live["properties"]["severity"]["properties"]["text"].pop("index")
    r = oscomposite.check(b, live, composite=True)
    assert not [p for p in r["problems"] if ": index is " in p], r["problems"]


def test_env_accessors_and_labels():
    env = {"os_logs_layout": {"layout": "ch-exact-svc", "name": "obench-logs-r1"}}
    assert oslayout.is_chexact(env) and oslayout.index_name(env) == "obench-logs-r1"
    assert not oslayout.is_chexact({"os_logs_layout": {"layout": "daily", "name": "x"}})
    assert osspans.label(env).startswith("logs: ch-exact single, service_name indexed")
    assert concise.LOGS_LAYOUT_FILES["ch-exact-svc"] == "chexact/obench-logs-chexact-svc-index.json"
    svc_row = dict((r[0], r) for r in chexact.rows("ch-exact-svc"))["ServiceName"]
    assert "indexed" in svc_row[3] and "index: false" not in svc_row[3]
    assert dict((r[0], r) for r in chexact.rows("ch-exact"))["ServiceName"][3].endswith("index: false")


def test_the_pre_built_bodies_stay_valid():
    assert prebuilt.code_hash().startswith("04e1918f07b93d51")
