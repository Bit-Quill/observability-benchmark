# SPDX-License-Identifier: Apache-2.0
"""The campaign header links the best merged report that exists: the final report with the latest overlay (D-84
secondary runs, then the H-30 re-derived verdicts), the final report, then the partial reports the same way; a
report that is not published is never linked. Names and times are synthetic."""
import json
import os
import time
from types import SimpleNamespace

from obench.mc.publish import Publisher


def test_rank_order():
    names = ["c1-partial", "c1-partial-h30", "c1", "c1-h30", "c1-d84", "other", "c1-partial-d84"]
    order = sorted(names, key=lambda n: Publisher.report_rank("c1", n), reverse=True)
    assert order[:6] == ["c1-d84", "c1-h30", "c1", "c1-partial-d84", "c1-partial-h30", "c1-partial"]
    assert Publisher.report_rank("c1", "other") == 0


def _dir(root, name, t):
    d = root / name
    d.mkdir(parents=True)
    (d / "index.html").write_text("<html>%s</html>" % name)
    (d / "campaign-report.json").write_text(json.dumps({"runs": []}))
    os.utime(d / "index.html", (t, t))


def test_merged_dirs_prefer_the_overlay_report_over_a_newer_partial(tmp_path):
    root = tmp_path / "www" / "reports"
    now = time.time()
    _dir(root, "c1-h30", now - 300)
    _dir(root, "c1-partial", now)            # newest, but a partial report
    p = SimpleNamespace(root_home=str(tmp_path), MERGED_DIR=Publisher.MERGED_DIR, report_rank=Publisher.report_rank)
    got = [x["dir"] for x in Publisher.merged_dirs(p, {"campaign": "c1"}, {"stacks": {}})]
    assert got == ["c1-h30", "c1-partial"]
    _dir(root, "c1-d84", now - 600)
    got = [x["dir"] for x in Publisher.merged_dirs(p, {"campaign": "c1"}, {"stacks": {}})]
    assert got[0] == "c1-d84"
