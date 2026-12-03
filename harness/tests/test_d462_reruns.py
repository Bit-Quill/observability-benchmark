"""D-462: every earlier attempt of a unit rerun in place is named in the concise view as in the full report."""
from __future__ import annotations

from obench.report import concise
from obench.report.campaign_tests import reruns_of


def _unit(attempts, current, **kw):
    return dict({"round": 1, "unit": "r1-TC-ING-01-os", "test": "TC-ING-01", "system": "os", "run": "run-1",
                 "current": current, "attempts": attempts}, **kw)


def test_only_earlier_attempts_of_rerun_units_are_listed():
    once = _unit([{"attempt": 1, "status": "done"}], 1, unit="r1-TC-STO-01-os", test="TC-STO-01")
    twice = _unit([{"attempt": 1, "status": "invalid", "started": "s1", "ended": "e1", "gates_failed": ["G-03"],
                    "superseded": {"reason": "G-03 could not be read on logs"}},
                   {"attempt": 2, "status": "done", "started": "s2", "ended": "e2", "gates_failed": []}], 2)
    assert reruns_of([once]) == []
    assert reruns_of([once, twice]) == [{
        "round": 1, "unit": "r1-TC-ING-01-os", "test": "TC-ING-01", "system": "os", "run": "run-1", "attempt": 1,
        "current": 2, "status": "invalid", "started": "s1", "ended": "e1", "gates_failed": ["G-03"],
        "why": "G-03 could not be read on logs"}]
    # an attempt with no recorded reason is still listed
    three = _unit([{"attempt": 1, "status": "failed"}, {"attempt": 2, "status": "done"}], 2)
    assert reruns_of([three])[0]["why"] == "earlier attempt"


def test_the_concise_view_names_each_rerun_and_superseded_run():
    assert concise.reruns_html({"tests": {}}) == ""
    doc = {"tests": {"reruns": reruns_of([_unit(
        [{"attempt": 1, "status": "invalid", "started": "2026-12-02T16:08:48Z", "ended": "2026-12-02T19:06:34Z",
          "gates_failed": ["G-03"], "superseded": {"reason": "G-03 could not be read on logs"}},
         {"attempt": 2, "status": "done"}], 2)]),
        "superseded": [{"round": 1, "unit": "r1-TC-CON-04-os", "run": "run-0", "status": "invalid", "by": "run-1",
                        "why": "rerun on the 5 s target"}]}}
    h = concise.reruns_html(doc)
    assert '<h3 id="reruns">Reruns</h3>' in h and 'href="index.html#attempts"' in h
    for s in ("TC-ING-01", "OS-OPT", "a1", "invalid", "2026-12-02T16:08:48Z", "2026-12-02T19:06:34Z", "G-03",
              "G-03 could not be read on logs; attempt a2 is the one scored", "r1-TC-CON-04-os", "run-0",
              "superseded by run-1: rerun on the 5 s target"):
        assert s in h, s
