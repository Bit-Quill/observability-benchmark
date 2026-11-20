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
    p = SimpleNamespace(home=str(tmp_path), root_home=str(tmp_path), MERGED_DIR=Publisher.MERGED_DIR, report_rank=Publisher.report_rank,
                        campaign_ids=())
    got = [x["dir"] for x in Publisher.merged_dirs(p, {"campaign": "c1"}, {"stacks": {}})]
    assert got == ["c1-h30", "c1-partial"]
    _dir(root, "c1-d84", now - 600)
    got = [x["dir"] for x in Publisher.merged_dirs(p, {"campaign": "c1"}, {"stacks": {}})]
    assert got[0] == "c1-d84"


def _on_stack(root, name, stack, t):
    _dir(root, name, t)
    (root / name / "campaign-report.json").write_text(json.dumps({"runs": [
        {"stack": stack, "path": "/x/runs/%s/conductor/%s-r1" % (stack, stack)}]}))


def test_a_report_named_after_another_campaign_is_not_claimed_through_a_shared_stack(tmp_path):
    """Campaigns a and a-b share stack s1: a report named after a campaign belongs to it alone (the longest
    matching id wins), while a report named after no campaign is still assigned by its stacks."""
    root = tmp_path / "www" / "reports"
    now = time.time()
    _on_stack(root, "core-d1", "s1", now - 300)       # named after no campaign: both campaigns by the stack
    _on_stack(root, "core-d1-v2", "s1", now - 200)
    _on_stack(root, "a-b-preview", "s1", now - 10)    # campaign a-b's, though it also starts with "a-"
    _on_stack(root, "a-b-d84", "s1", now)
    _on_stack(root, "a-partial", "s9", now - 100)     # campaign a's by its name, on no stack of a
    p = SimpleNamespace(home=str(tmp_path), root_home=str(tmp_path), MERGED_DIR=Publisher.MERGED_DIR, report_rank=Publisher.report_rank,
                        campaign_ids=("a", "a-b", "q"))
    st = {"stacks": {"s1": {}}}
    got = [x["dir"] for x in Publisher.merged_dirs(p, {"campaign": "a"}, st)]
    assert got == ["a-partial", "core-d1-v2", "core-d1"]
    got = [x["dir"] for x in Publisher.merged_dirs(p, {"campaign": "a-b"}, st)]
    assert got == ["a-b-d84", "a-b-preview", "core-d1-v2", "core-d1"]
    assert [x["dir"] for x in Publisher.merged_dirs(p, {"campaign": "q"}, {"stacks": {}})] == []
