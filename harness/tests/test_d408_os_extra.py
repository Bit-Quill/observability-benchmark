# SPDX-License-Identifier: Apache-2.0
"""D-408: OpenSearch store space that no live segment uses, on the combined summary page. An index whose store
exceeds its live segments by more than 10 MB is named, with its live-segment size and the OpenSearch / ClickHouse
ratio counting only live segments, and its cells in the storage tables are marked; with --live, the shards holding
the space are compared with the shards whose segments are all uncommitted. combinedcheck recomputes every number."""
import json
import types

import pytest

from obench.report import combinedcheck
from obench.report.combined import collect, extra as X, model as cmodel, storage
from obench.report.combined.fmt import Numbers
from test_d406_combined import _fixture, _report


def _built(tmp_path, store, seg):
    run = "st1-r1"
    rdir, _, _ = _fixture(tmp_path, run)
    p = rdir / "r1-TC-STO-01-os" / "a1" / "result.json"
    r = json.loads(p.read_text())
    r["targets"]["logs"].update(bytes=store, pri_store_bytes=store, segments={"primary": {"bytes": seg, "count": 7}})
    p.write_text(json.dumps(r))
    raw = collect.Raw(str(tmp_path / "raw"))
    D = collect.collect(raw, [{"wl": "W1", "tier": "XS", "label": "XS", "stack": "st1", "run": run, "campaign": "c",
                               "s3": "", "unscored": []}], log=lambda *_: None)
    rp = _report(tmp_path, run, D)
    D["jobs"][0]["report"] = rp
    M, problems = cmodel.build(D, {rp: {"doc": json.load(open(rp)), "sha256": "0" * 64, "file": rp}})
    assert problems == []
    runs = [{"wl": "W1", "label": "XS", "stack": "st1", "run": run, "report": rp, "campaign": "c"}]
    return M, runs


def _ctx(M, live=None):
    nb = Numbers()
    return types.SimpleNamespace(jobs=M["jobs"], live=live, N=nb.n, nb=nb)


def test_no_extra_space_adds_nothing(tmp_path):
    M, _ = _built(tmp_path, 30_000_000, 30_000_000 - 136_456)
    assert X.affected(M["jobs"]) == []
    C = _ctx(M)
    assert storage.extra_block(C) == "" and C.nb.kv == []


def test_extra_space_is_named_with_live_segments_and_checked(tmp_path):
    M, runs = _built(tmp_path, 300_000_000, 180_000_000)
    (j, t, s, g, x), = X.affected(M["jobs"])
    assert (t, s, g, x) == ("logs", 300_000_000, 180_000_000, 120_000_000)
    C = _ctx(M)
    html = storage.extra_block(C)
    assert "OpenSearch space that no live segment uses" in html and "the W1 XS logs index" in html
    keys = {k["k"]: k for k in C.nb.kv}
    assert keys["W1|XS|sto|os_live|logs"]["v"] == 180_000_000 and keys["W1|XS|sto|os_extra|logs"]["v"] == 120_000_000
    assert keys["W1|XS|sto|ratio_live|logs"]["text"] == "180000.00\u00d7"         # ClickHouse holds 1,000 B
    assert keys["sto|os_extra_min"]["v"] == 10 ** 7
    res = combinedcheck.check(C.nb.kv, str(tmp_path / "raw"), runs)
    assert res["diffs"] == [] and res["checked"] == 2 * len(C.nb.kv)
    bad = [dict(k) for k in C.nb.kv]
    for k in bad:
        if k["k"] == "W1|XS|sto|os_live|logs":
            k["v"] += 1
    assert {d["key"] for d in combinedcheck.check(bad, str(tmp_path / "raw"), runs)["diffs"]} == \
        {"W1|XS|sto|os_live|logs"}


@pytest.mark.parametrize("shards,same,still", [
    ([(0, 100_000_000, 40_000_000, 3, 3), (1, 100_000_000, 100_000_000 - 9_000, 4, 0), (2, 100_000_000, 40_000_000, 2, 2)],
     True, True),
    ([(0, 100_000_000, 40_000_000, 3, 0), (1, 100_000_000, 100_000_000 - 9_000, 4, 4)], False, True),
    ([(0, 100_000_000, 100_000_000 - 9_000, 3, 0)], True, False),
])
def test_the_reread_compares_shards_with_extra_space_and_uncommitted_segments(tmp_path, shards, same, still):
    M, runs = _built(tmp_path, 300_000_000, 180_000_000)
    sh = [{"shard": a, "store": b, "seg_bytes": c, "segments": n, "uncommitted": u} for a, b, c, n, u in shards]
    live = {"W1|XS": {"live_read_at": ["2026-01-01T10:20:31Z", "2026-01-01T10:20:40Z"],
                      "os": {"logs": {"pri_store_bytes": sum(z["store"] for z in sh)}},
                      "os_shards": {"logs": sh}}}
    C = _ctx(M, live)
    html = storage.extra_block(C)
    assert ("(the same shards)" in html) is same and ("(not the same shards)" in html) is (not same)
    assert ("still there" in html) is still and ("is gone" in html) is (not still)
    res = combinedcheck.check(C.nb.kv, str(tmp_path / "raw"), runs, live=live)
    assert res["diffs"] == []


def test_marks_and_shard_lists():
    assert X.shard_list([5, 2]) == "2 and 5" and X.shard_list([0, 3, 5]) == "0, 3 and 5" and X.shard_list([]) == "none"
    assert X.EXTRA_MIN == combinedcheck.EXTRA_LIMIT == X.SHARD_MIN
