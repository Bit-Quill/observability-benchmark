# SPDX-License-Identifier: Apache-2.0
"""D-391: TC-STO-01's settle wait ends only when every target is quiet in one reading at the end; a reading without
the counters is not quiet; a merge seen by the size reading itself makes the target unsettled."""
import pytest

from obench.drivers import ingest


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def _reader(seq):
    """read(targets) returning the next scripted answer {target: (merges, segments)} each call."""
    it = iter(seq)

    def read(ts):
        a = next(it)
        return {t: a[t] for t in ts}
    return read


def test_a_target_that_merges_again_restarts_the_wait():
    c = Clock()
    seq = [{"logs": (0, 5), "spans": (1, 9)}, {"logs": (0, 5), "spans": (1, 9)},     # logs quiet, spans merging
           {"spans": (0, 8)}, {"spans": (0, 8)},                                     # spans quiet
           {"logs": (1, 6), "spans": (0, 8)},                                        # final reading: logs merging again
           {"logs": (0, 4), "spans": (0, 8)}, {"logs": (0, 4), "spans": (0, 8)},     # the wait again
           {"logs": (0, 4), "spans": (0, 8)}]                                        # final reading: both quiet
    out = ingest.wait_settled(_reader(seq), ["logs", "spans"], clock=c, sleep=c.sleep, poll_s=10, max_s=600)
    assert out["logs"]["settled"] and out["spans"]["settled"]


def test_merging_again_at_the_limit_is_not_settled():
    c = Clock()
    seq = [{"logs": (0, 5)}, {"logs": (0, 5)}, {"logs": (2, 7)}]
    out = ingest.wait_settled(_reader(seq), ["logs"], clock=c, sleep=c.sleep, poll_s=10, max_s=5)
    assert out["logs"]["settled"] is False and out["logs"]["settle_note"] == "merging again after it was quiet"


def test_stats_without_the_counters_are_not_quiet(monkeypatch):
    from obench.backends import ppl

    class H:
        def json(self, m, p, b=None, **k):
            return 200, {"_all": {"total": {"docs": {"count": 1}}}}
    monkeypatch.setattr(ppl, "os_http", lambda env: H())
    monkeypatch.setattr(ingest, "_os_index", lambda env, t: "ix")
    read = ingest.settle_reader({}, "os")
    with pytest.raises(RuntimeError, match="without merges.current or segments.count"):
        read(["logs"])


def test_a_merge_at_the_size_reading_makes_the_target_unsettled(monkeypatch):
    from obench import backends
    from obench.loaders import sizes
    from test_d384_storage_settled import Ctx
    monkeypatch.setattr(ingest, "dataset", lambda env, tier: {"manifest": {}})
    monkeypatch.setattr(ingest, "storage_settle", lambda env, system, targets, p: {"logs": {"settled": True,
                                                                                          "settle_wait_s": 20.0}})
    monkeypatch.setattr(backends, "storage", lambda env, system, targets: {
        "targets": {"logs": {"bytes": 100, "rows": 10, "stats": {"merges_current": 2}}}, "read_at": "t"})
    monkeypatch.setattr(sizes, "dataset_sizes", lambda ds, sigs, local=True: {
        "logs": {"manifest_bytes": 50, "manifest_count": 10}})
    monkeypatch.setattr(sizes, "checks", lambda *a, **k: [])
    r = ingest.run_storage(Ctx("os"))
    assert r["status"] == "fail" and r["targets"]["logs"]["settled"] is False
    assert "a merge was running at the size reading (2)" in r["errors"][0]


def test_d397_stats_from_some_shards_only_are_not_a_reading(monkeypatch):
    from obench.backends import ppl

    class H:
        def json(self, m, p, b=None, **k):
            return 200, {"_shards": {"total": 6, "successful": 3, "failed": 3},
                         "_all": {"total": {"merges": {"current": 0}, "segments": {"count": 12}}}}
    monkeypatch.setattr(ppl, "os_http", lambda env: H())
    monkeypatch.setattr(ingest, "_os_index", lambda env, t: "ix")
    with pytest.raises(RuntimeError, match="index stats from 3 of 6 shards .3 failed"):
        ingest.settle_reader({}, "os")(["logs"])
    out = ingest.wait_settled(ingest.settle_reader({}, "os"), ["logs"], clock=Clock(), sleep=lambda s: None,
                              poll_s=1, max_s=5)
    assert out["logs"]["settled"] is False and out["logs"]["settle_note"].startswith("not measured")


def _storage(monkeypatch, system, settle, record):
    from obench import backends
    from obench.loaders import sizes
    from test_d384_storage_settled import Ctx
    monkeypatch.setattr(ingest, "dataset", lambda env, tier: {"manifest": {}})
    monkeypatch.setattr(ingest, "storage_settle", lambda env, s, targets, p: settle)
    monkeypatch.setattr(backends, "storage", lambda env, s, targets: {"targets": {"logs": record}, "read_at": "t"})
    monkeypatch.setattr(sizes, "dataset_sizes", lambda ds, sigs, local=True: {
        "logs": {"manifest_bytes": 50, "manifest_count": 10}})
    monkeypatch.setattr(sizes, "checks", lambda *a, **k: [])
    return ingest.run_storage(Ctx(system))


QUIET = {"logs": {"settled": True, "settle_wait_s": 20.0, "settle_count": 5}}


@pytest.mark.parametrize("system,record,note", [
    ("os", {"bytes": 100, "rows": 10, "stats": {"merges_current": 0, "segments_count": 3}},
     "3 segments at the size reading, 5 at the last quiet reading"),
    ("cs", {"bytes": 100, "rows": 10, "parts": 3}, "3 active parts at the size reading, 5 at the last quiet reading"),
    ("os", {"bytes": 100, "rows": 10, "stats": {}}, "the size reading has no segments or merge count"),
    ("cs", {"bytes": 100, "rows": 10}, "the size reading has no active parts or merge count")])
def test_d401_a_count_that_changed_or_is_missing_at_the_size_reading_is_unsettled(monkeypatch, system, record, note):
    r = _storage(monkeypatch, system, QUIET, record)
    assert r["status"] == "fail" and r["targets"]["logs"]["settled"] is False
    assert r["targets"]["logs"]["settle_note"] == note and r["unsettled_only"] is True


@pytest.mark.parametrize("system,record", [
    ("os", {"bytes": 100, "rows": 10, "stats": {"merges_current": 0, "segments_count": 5}}),
    ("cs", {"bytes": 100, "rows": 10, "parts": 5})])
def test_d401_the_same_count_passes(monkeypatch, system, record):
    assert _storage(monkeypatch, system, QUIET, record)["status"] == "ok"
