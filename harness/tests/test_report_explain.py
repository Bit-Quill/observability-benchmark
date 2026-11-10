# SPDX-License-Identifier: Apache-2.0
"""The merged campaign report explains itself (obench.report.explain), on synthetic run folders: every test, query,
gate, decision and mix id on the page opens a popover, which is also its entry in the Explanations appendix; every
number in an explanation equals campaign-report.json; every query text equals the catalog text (and, for suite Q,
its G-18 digest)."""
import json
import re
from html import unescape

from obench import catalog
from obench.qualify import g18
from obench.report import explain as X

from test_report_viz import main_run

ENTRY = re.compile(r'<div class="xp" id="(x-[^"]+)" popover>')
TRIG = re.compile(r'<button type="button" class="xr" popovertarget="(x-[^"]+)">([^<]*)</button>'
                  r'<a class="xa" href="#(x-[^"]+)">([^<]*)</a>')


def _build(tmp_path):
    from obench.report.campaign import build_campaign
    a = main_run(tmp_path, "rs-a1", 1, 1.0)
    b = main_run(tmp_path, "rs-b1", 2, 1.5)
    out = tmp_path / "out"
    build_campaign([str(a[0]), str(b[0])], str(out), name="synthetic", post_paths=[str(a[1]), str(b[1])],
                   secondary_paths=[str(a[2]), str(b[2])])
    return (out / "index.html").read_text(), json.loads((out / "campaign-report.json").read_text())


def _visible_text(html):
    """The page's text outside triggers, links, code, styles and SVG: where an id would not be clickable."""
    h = re.sub(r"<(style|title|svg|pre|code|button|a)\b[^>]*>.*?</\1>", " ", html, flags=re.S)
    h = re.sub(r"<h3>.*?</h3>", " ", h, flags=re.S)                  # an entry's own title names its id
    return unescape(re.sub(r"<[^>]+>", " ", h))


def test_every_id_has_one_popover_and_one_appendix_entry(tmp_path):
    html, doc = _build(tmp_path)
    ids = ENTRY.findall(html)
    assert len(ids) == len(set(ids)) and len(ids) > 20
    entries = set(ids)
    trig = TRIG.findall(html)
    assert trig
    for target, lab, href, lab2 in trig:
        assert target == href and lab == lab2 and target in entries, target
    for href in re.findall(r'<a class="xs" href="#([^"]+)">', html):                 # SVG query labels
        assert href in entries, href
    # every entry is used, and the kinds the brief names are all there
    used = {t for t, _, _, _ in trig} | set(re.findall(r'<a class="xs" href="#([^"]+)">', html))
    assert entries <= used
    for e in ("x-grp-serial", "x-grp-throughput", "x-grp-validity", "x-grp-cost", "x-grp-mixes", "x-suite-Q",
              "x-TC-SER-01", "x-TC-CON-04", "x-QA1", "x-A1", "x-G-06", "x-D-80", "x-M-Q", "x-rotation"):
        assert e in entries, e
    # no id is left as plain text where it could have been a trigger
    ex = X.Explainer(catalog.REPO_ROOT, doc)
    left = sorted(set(m.group(1) for m in ex.rx.finditer(_visible_text(html))))
    assert left == [], left
    # popovers only: no script, no external request
    assert "<script" not in html and not re.search(r'(src|href)="(https?:)?//', html)
    assert "popovertargetaction=\"hide\"" in html and "@supports not selector(:popover-open)" in html


def test_popover_numbers_equal_the_report_json(tmp_path):
    html, doc = _build(tmp_path)
    vals = re.findall(r'<span class="xv" data-j="([^"]+)">([^<]*)</span>', html)
    assert len(vals) > 50
    for path, shown in vals:
        assert X.fmtv(X.jget(doc, unescape(path))) == shown, (path, shown)
    # the explanations name the per-unit verdicts of the report's own gate table
    q = html[html.index('id="x-TC-CON-01"'):]
    q = q[:q.index("</div>")]
    assert "invalid" in q and "done" in q


def test_query_texts_equal_the_catalog_and_the_g18_digests(tmp_path):
    html, _ = _build(tmp_path)
    cat = catalog.load()
    pinned = json.loads(g18.PIN.read_text())["queries"]
    wa = X.appendix_json(catalog.REPO_ROOT)
    n = 0
    for qid, body in re.findall(r'<div class="xp" id="x-([A-Z]+\d+)" popover>(.*?)</div>', html, re.S):
        q = cat.queries[qid]
        pre = {k: unescape(v) for k, v in re.findall(r'<pre data-t="([^"]+)">(.*?)</pre>', body, re.S)}
        assert pre["template-ppl"] == q.text("os", "ppl").rstrip("\n")
        assert pre["template-clickhouse_sql"] == q.text("ch", "chsql").rstrip("\n")
        assert pre["rendered-ppl"] == wa["queries"][qid]["rendered"]["ppl"]
        assert pre["rendered-clickhouse_sql"] == wa["queries"][qid]["rendered"]["clickhouse_sql"]
        if qid in pinned:
            assert g18.digest(pre["template-ppl"]) == pinned[qid], qid
        n += 1
    assert n >= 2


def test_linkify_leaves_code_attributes_and_svg_titles_alone():
    doc = {"tests": {"gates": {"units": []}}}
    ex = X.Explainer(catalog.REPO_ROOT, doc, wa={"queries": {"QA1": {}}, "tests": {}, "test_purpose": {"TC-SER-01": {}},
                                                   "gate_meaning": {"G-06": "x"}})
    h = ex.linkify('<p title="QA1">QA1 and r1-TC-SER-01-os, G-06</p><code>QA1</code><svg><title>QA1</title>'
                   '<text class="ql" x="1" y="2">QA1</text></svg><!--x:grp:serial=Serial latency-->')
    assert '<p title="QA1"><button' in h and "r1-TC-SER-01-os" in h and 'popovertarget="x-G-06"' in h
    assert "<code>QA1</code>" in h and "<title>QA1</title>" in h
    assert '<a class="xs" href="#x-QA1"><text class="ql" x="1" y="2">QA1</text></a>' in h
    assert 'popovertarget="x-grp-serial">Serial latency</button>' in h
