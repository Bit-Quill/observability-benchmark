# SPDX-License-Identifier: Apache-2.0
"""D-317: both OpenSearch index caches stay at the engine defaults (on) in both layouts and on the spans index;
D-249's settings check fails on an index that turns one off; both report views state the caches of both systems as
read live."""
from obench import caches, oslayout
from obench.loaders import os_bulk
from obench.report import caches as rcaches
from obench.report.concise import _caches_html
from obench.report.envinfo import _caches_html as full_caches_html
from test_d299_daily_layout import ENV, FakeOs

KEYS = caches.OS_KEYS


def test_a_daily_index_with_a_cache_off_fails_the_settings_check():
    o = FakeOs()
    oslayout.ensure(o, ENV, "obench-logs-d1")
    o.create("obench-logs-d1-2026.01.01")
    assert oslayout.settings_check(ENV, o)["ok"]
    for k in KEYS:
        o.indices["obench-logs-d1-2026.01.01"]["settings"][k] = "false"
        chk = oslayout.settings_check(ENV, o)
        assert not chk["ok"] and any(d["setting"] == k for d in chk["indices"]["obench-logs-d1-2026.01.01"]["diff"])
        del o.indices["obench-logs-d1-2026.01.01"]["settings"][k]
    o.indices["obench-logs-d1-write"]["settings"]["index.requests.cache.enable"] = "false"
    assert not oslayout.settings_check(ENV, o)["ok"]


def test_the_spans_and_single_logs_with_a_cache_off_fail_the_settings_check():
    for target, idx in (("spans", "obench-spans-r1"), ("logs", "obench-logs-r1")):
        o = FakeOs()
        o.create(idx, {"settings": os_bulk.index_body({"os_attr_layout": "typed"}, target)["settings"]})
        assert os_bulk.settings_check({"os_attr_layout": "typed"}, {target: idx}, http=o)["ok"]
        o.indices[idx]["settings"]["index.queries.cache.enabled"] = "false"
        r = os_bulk.settings_check({"os_attr_layout": "typed"}, {target: idx}, http=o)
        assert not r["ok"] and r["indices"][idx]["status"] == "differs"


class CacheOs:
    def __init__(self, off=()):
        self.off = set(off)

    def json(self, method, path, body=None, timeout_s=None, ndjson=False):
        if path.startswith("/_alias/"):
            return 200, {"obench-logs-d1-2026.01.01": {"aliases": {"obench-logs-d1": {}}},
                         "obench-logs-d1-write": {"aliases": {"obench-logs-d1": {"is_write_index": True}}}}
        ix = path.strip("/").split("/")[0]
        st = {k: "false" for k in KEYS if (ix, k) in self.off}
        return 200, {ix: {"settings": st, "defaults": {k: "true" for k in KEYS if k not in st}}}


class FakeCh:
    hosts = ["n1"]

    def query(self, q, host=None, timeout_s=None):
        if "system.server_settings" in q:
            return {"rows": [["mark_cache_size", "5368709120", 0], ["uncompressed_cache_size", "8589934592", 1]]}
        return {"rows": [["use_query_cache", "0", 0], ["use_query_condition_cache", "1", 0],
                         ["use_uncompressed_cache", "0", 0]]}


def _env(daily=True):
    e = dict(ENV) if daily else {"os_attr_layout": "typed"}
    e["round_targets"] = {"1": {"load": "r1", "os_logs": "obench-logs-r1", "os_spans": "obench-spans-r1",
                                "clickhouse_database": "obench_r1"}}
    e["round"] = 1
    return e


def test_capture_reads_every_index_with_its_source():
    rec = caches.os_capture(_env(), CacheOs())
    assert sorted(rec) == ["obench-logs-d1-2026.01.01", "obench-logs-d1-write", "obench-spans-r1"]
    assert rec["obench-logs-d1-write"]["kind"] == "daily logs, write index"
    assert rec["obench-spans-r1"]["index.requests.cache.enable"] == {"value": "true", "source": "engine default"}
    assert caches.os_problems({"os": rec}) == []
    bad = caches.os_capture(_env(), CacheOs(off={("obench-logs-d1-2026.01.01", "index.queries.cache.enabled")}))
    assert bad["obench-logs-d1-2026.01.01"]["index.queries.cache.enabled"] == {"value": "false",
                                                                                "source": "set on the index"}
    assert caches.os_problems({"os": bad}) == ["obench-logs-d1-2026.01.01 index.queries.cache.enabled=false"]
    single = caches.os_capture(_env(False), CacheOs())
    assert sorted(single) == ["obench-logs-r1", "obench-spans-r1"] and single["obench-logs-r1"]["kind"] == "single logs"
    ch = caches.ch_capture({}, FakeCh())
    assert ch["settings"]["use_query_cache"] == {"value": "0", "changed": False}
    assert ch["server_settings"]["uncompressed_cache_size"]["changed"] is True


def test_both_views_state_the_caches_in_full():
    rec = {"at": "t", "before_step": "r1-TC-STO-01", "os": caches.os_capture(_env(), CacheOs()),
           "ch": caches.ch_capture({}, FakeCh())}
    full = full_caches_html({"run": rec})
    conc = _caches_html({"caches": {"run": rec}})
    for h in (full, conc):
        assert "<h3>Caches</h3>" in h and "engine defaults, on, in both logs layouts and on the spans index" in h
        assert "same for both" in h
        for ix in ("obench-logs-d1-2026.01.01", "obench-logs-d1-write", "obench-spans-r1"):
            assert ix in h
        assert "<b>true</b> (engine default)" in h
        for n in ("use_query_cache", "use_query_condition_cache", "use_uncompressed_cache", "mark_cache_size",
                  "uncompressed_cache_size"):
            assert n in h
    assert rcaches.html({}) == "" and full_caches_html({"old": None}) == ""


def test_a_w2_run_reads_its_own_index():
    """p1-os39-nr2 (W2) is unchanged; its runs show the same block for the W2 index."""
    e = _env(False)
    e["workload"] = "w2"
    rec = caches.os_capture(e, CacheOs())
    assert [v["kind"] for v in rec.values()] == ["W2"] and all(v["index.queries.cache.enabled"]["value"] == "true"
                                                               for v in rec.values())
