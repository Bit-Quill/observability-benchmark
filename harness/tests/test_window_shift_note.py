# SPDX-License-Identifier: Apache-2.0
"""The report's open-loop window note (D-94): a campaign whose open-loop unit results lack `window_shift` (each
request cycled its query's fixed windows) shows the note beside the knees; one whose results carry
`window_shift: "per-request"` shows none. Synthetic run folders only."""
import json

from obench.report import notes, readings
from obench.report.campaign import build_campaign

from test_campaign_tests import campaign
from test_readings import _unit, _units, run  # noqa: F401  (pytest fixture)

OPEN_LOOP = ("sweep", "hold", "peak", "dashboard")


def _mark_per_request(root):
    """Give every open-loop unit result under root the D-94 field, as runs after the change write it."""
    n = 0
    for m in root.rglob("a*/manifest.json"):
        if json.loads(m.read_text()).get("type") not in OPEN_LOOP:
            continue
        r = m.parent / "result.json"
        if r.exists():
            d = json.loads(r.read_text())
            d["window_shift"] = "per-request"
            r.write_text(json.dumps(d))
            n += 1
    return n


def _build(tmp_path, name, mark):
    mains, posts = campaign(tmp_path / name)
    for m in mains:
        (m / "report" / "report.json").write_text(json.dumps({"suites": {"Q": {"geomean": 2.0}},
                                                               "overall": {"geomean": 2.0}, "per_query": {}}))
    if mark:
        assert _mark_per_request(tmp_path / name) > 0
    out = tmp_path / name / "out"
    build_campaign([str(m) for m in mains], str(out), name="t", post_paths=[str(p) for p in posts],
                   repeat_cache={"pct": 75, "source": "this campaign"})
    return (out / "index.html").read_text(), json.loads((out / "campaign-report.json").read_text())


def test_campaign_without_window_shift_renders_the_note(tmp_path):
    page, doc = _build(tmp_path, "old", mark=False)
    w = doc["readings"]["window_shift"]
    assert w["without"] == w["open_loop_units"] > 0 and "TC-CON-04" in w["tests_without"]
    assert w["repeat_cache_pct"] == 75 and w["repeat_cache_source"] == "this campaign"
    assert page.count('id="window-shift"') == 1 and "Repeated filters in the open-loop tests." in page
    assert page.count("Repeated filters in the open-loop tests.") >= 2         # knees section and TC-CON-04 knees
    h4 = '<h4 class="tst" id="test-TC-CON-04">'
    if h4 in page:                                                              # and the TC-CON-04 test entry
        k = page.index("</h4>", page.index(h4)) + len("</h4>")
        assert page[k:].startswith('<p class="callout" role="note"><b>Repeated filters in the open-loop tests.</b>')
    assert 'data-j="readings|window_shift|repeat_cache_pct">75</span>%' in page
    assert 'href="#window-shift"' in page and "<!--wshift-->" not in page
    # the note sits in the throughput section, before its knee table
    i = page.index('<h2 id="throughput">')
    assert i < page.index("Repeated filters in the open-loop tests.", i) < page.index("<table", i)


def test_campaign_with_window_shift_renders_no_note(tmp_path):
    page, doc = _build(tmp_path, "new", mark=True)
    w = doc["readings"]["window_shift"]
    assert w["without"] == 0 and w["tests_without"] == [] and "repeat_cache_pct" not in w
    assert "Repeated filters" not in page and 'id="window-shift"' not in page and "<!--wshift-->" not in page


def test_window_shift_reading_counts_open_loop_units_only(run):  # noqa: F811  (the imported fixture)
    _unit(run, "r1-TC-CON-04-os", typ="sweep", result={"mix": "M-Q", "steps": []})
    _unit(run, "r1-TC-HOLD-01-ch", typ="hold", result={"window_shift": "per-request"})
    w = readings.window_shift(_units(run))
    assert (w["open_loop_units"], w["without"], w["tests_without"]) == (2, 1, ["TC-CON-04"])
    assert "repeat_cache_pct" not in w                      # no measured share passed in: the note names none
    assert readings.window_shift([u for u in _units(run) if u.get("type") not in OPEN_LOOP]) is None


def test_notes_script_adds_the_note_to_a_published_page(run, tmp_path):  # noqa: F811  (the imported fixture)
    _unit(run, "r1-TC-CON-04-os", typ="sweep", result={"mix": "M-Q", "steps": []})
    rep = tmp_path / "pub"
    rep.mkdir()
    page = ('<html><body><h2 id="throughput">Throughput</h2><p>9.99</p><h4 class="tst" id="test-TC-CON-04">TC-CON-04'
            '</h4><p>knee</p></body></html>')
    (rep / "index.html").write_text(page)
    (rep / "campaign-report.json").write_text('{"x": 1}')
    assert notes.main(["--report", str(rep), "--campaign", run, "--repeat-cache-pct", "75",
                       "--repeat-cache-source", "the full M campaign"]) == 0
    html = (rep / "index.html").read_text()
    assert html.count('id="window-shift"') == 1 and html.count("Repeated filters in the open-loop tests.") == 3
    assert html.index("TC-CON-04</h4>") < html.rindex("Repeated filters in the open-loop tests.") < html.index("knee</p>")
    assert ('in the serial runs of the full M campaign, <span data-j="readings|window_shift|repeat_cache_pct">75</span>% '
            'of repeated texts used it') in html
    assert html.index('<h2 id="throughput">') < html.rindex("Repeated filters in the open-loop tests.")
    assert "<p>9.99</p>" in html and (rep / "campaign-report.json").read_text() == '{"x": 1}'
    assert json.loads((rep / "review-notes.json").read_text())["readings"]["window_shift"]["without"] == 1
