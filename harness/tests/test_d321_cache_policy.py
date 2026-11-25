# SPDX-License-Identifier: Apache-2.0
"""D-321, D-322: the OS-OPT index cache policy at create time, its D-249 check, and the in-place conversion."""
import pytest

from obench import caches, oslayout
from obench.loaders import os_bulk
from test_d320_improved_spans import FakeOs

BASE = {"os_attr_layout": "typed", "round": 1,
        "round_targets": {"1": {"os_logs": "obench-logs-x", "os_spans": "obench-spans-x",
                                "clickhouse_database": "obench_x"}}}
OFF = dict(BASE, os_index_caches="off")
FALSE = {"index.queries.cache.enabled": False, "index.requests.cache.enable": False}


def test_policy_values():
    assert caches.policy({}) == "default" and caches.policy(OFF) == "off"
    assert caches.create_settings({}) == {} and caches.create_settings(OFF) == FALSE
    with pytest.raises(ValueError):
        caches.policy({"os_index_caches": "on"})


def test_every_index_kind_gets_the_policy_at_create_time():
    for t in ("logs", "spans", "w2"):
        st = os_bulk.index_body(OFF, t)["settings"]
        assert {k: st[k] for k in FALSE} == FALSE, t
        assert not any(k in os_bulk.index_body(BASE, t)["settings"] for k in FALSE), t   # default: unchanged bodies
    imp = os_bulk.index_body(dict(OFF, os_spans_layout={"layout": "improved"}), "spans")["settings"]
    assert {k: imp[k] for k in FALSE} == FALSE
    daily = dict(OFF, os_logs_layout={"layout": "daily", "name": "obench-logs-x"})
    st = oslayout.daily_index_body(daily, "obench-logs-x")["settings"]
    assert {k: st[k] for k in FALSE} == FALSE
    w = oslayout.write_index_settings(daily, "obench-logs-x")
    assert {k: w[k] for k in FALSE} == FALSE
    t = oslayout.template_body(daily, "obench-logs-x")["template"]["settings"]
    assert {k: t[k] for k in FALSE} == FALSE
    # without the policy the daily layout keeps the engine defaults, whatever the template file says
    st = oslayout.daily_index_body(dict(BASE, os_logs_layout={"layout": "daily", "name": "obench-logs-x"}),
                                   "obench-logs-x")["settings"]
    assert not any(k in st for k in FALSE)


def test_code_hash_unchanged():
    from obench.loaders import prebuilt
    assert prebuilt.code_hash().startswith("04e1918f07b93d51")


@pytest.mark.parametrize("target", ["logs", "spans"])
def test_d249_reports_a_mismatch_with_both_values(target, monkeypatch):
    o = FakeOs()
    idx = "obench-%s-x" % target
    o.indices[idx] = os_bulk.index_body(BASE, target)          # created with the engine defaults
    chk = os_bulk.settings_check(OFF, {target: idx}, o)
    assert not chk["ok"]
    d = {x["setting"]: x for x in chk["indices"][idx]["diff"]}
    for k in FALSE:
        assert d[k]["want"] == "false" and d[k]["live"] == "true (engine default)"
    msg = os_bulk.settings_problem(chk)
    assert "index.queries.cache.enabled is \"true (engine default)\", the schema file gives \"false\"" in msg
    o.indices[idx] = os_bulk.index_body(OFF, target)           # created under the policy: same
    assert os_bulk.settings_check(OFF, {target: idx}, o)["ok"]
    chk = os_bulk.settings_check(BASE, {target: idx}, o)       # an old spec against an index with caches off
    d = {x["setting"]: x for x in chk["indices"][idx]["diff"]}
    assert not chk["ok"] and d["index.queries.cache.enabled"]["want"] is None


def test_d249_daily_and_write_index():
    from test_d299_daily_layout import FakeOs as DailyOs
    env = dict(OFF, os_logs_layout={"layout": "daily", "name": "obench-logs-d1"})
    o = DailyOs()
    oslayout.ensure(o, env, "obench-logs-d1")
    o.create("obench-logs-d1-2026.01.01")
    assert oslayout.settings_check(env, o)["ok"]
    chk = oslayout.settings_check(dict(env, os_index_caches="default"), o)
    assert not chk["ok"] and {r["kind"] for r in chk["indices"].values() if r["status"] != "same"} == {"day", "write"}


def test_os_problems_follow_the_policy():
    rec = {"os_policy": "off", "os": {"a": {"index.queries.cache.enabled": {"value": "false"},
                                            "index.requests.cache.enable": {"value": "false"}},
                                      "b": {"index.queries.cache.enabled": {"value": "true"},
                                            "index.requests.cache.enable": {"value": "false"}}}}
    assert caches.os_problems(rec) == ["b index.queries.cache.enabled=true"]
    rec["os_policy"] = "default"
    assert len(caches.os_problems(rec)) == 3


class ConvOs:
    """An index with both caches at the defaults; close, settings and open as the domain answers them."""

    def __init__(self, close=200, change_docs=False):
        self.close_code, self.change_docs = close, change_docs
        self.settings = {"index.sort.field": ["@timestamp"], "index.number_of_shards": "6"}
        self.state, self.docs, self.calls = "open", 100, []

    def json(self, m, p, b=None, timeout_s=None, **k):
        p = p.split("?")[0]
        self.calls.append((m, p))
        if p.startswith("/_cat/indices/"):
            return 200, [{"health": "green" if self.state == "open" else "red", "status": self.state, "pri": "6",
                          "docs.count": str(self.docs), "store.size": "1000"}]
        if "/_stats/" in p:
            tl = 1000 if self.state == "open" and not getattr(self, "flushed", False) else 0
            return 200, {"_all": {"primaries": {"segments": {"count": 12}, "docs": {"count": self.docs},
                                                "translog": {"size_in_bytes": tl}}}}
        if p.startswith("/_cat/segments/"):
            return 200, [{"shard": "0", "segment": "_0", "docs.count": str(self.docs), "size": "500"}]
        if p.endswith("/_mapping"):
            return 200, {"ix": {"mappings": {"properties": {"a": {"type": "keyword"}}}}}
        if p.endswith("/_close"):
            if self.close_code == 200:
                self.state, self.flushed = "close", True
            return self.close_code, {"acknowledged": self.close_code == 200}
        if p.endswith("/_open"):
            self.state = "open"
            if self.change_docs:
                self.docs += 1
            return 200, {"acknowledged": True}
        if m == "PUT" and p.endswith("/_settings"):
            self.settings.update({k2: str(v).lower() for k2, v in b.items()})
            return 200, {"acknowledged": True}
        if p.endswith("/_settings"):
            return 200, {"ix": {"settings": dict(self.settings)}}
        if p.startswith("/_cluster/health"):
            return 200, {"status": "green" if self.state == "open" else "yellow"}
        return 404, {}


def test_convert_ok_and_already():
    o = ConvOs()
    rec = caches.convert(o, "ix", "off", allowed=("ix",))
    assert rec["status"] == "converted" and rec["changed"] == []
    assert rec["store_change"]["translog_bytes"] == [1000, 0]          # a close flushes: recorded, not a change
    assert [s["step"] for s in rec["steps"]] == ["close", "health while closed", "update settings", "open",
                                                 "wait for green"]
    assert rec["after"]["caches"] == {"index.queries.cache.enabled": "false", "index.requests.cache.enable": "false"}
    assert caches.convert(o, "ix", "off", allowed=("ix",))["status"] == "already"


def test_convert_refuses():
    with pytest.raises(caches.ConvertRefused, match="not one of the run's indices"):
        caches.convert(ConvOs(), "other", "off", allowed=("ix",))
    with pytest.raises(caches.ConvertRefused, match="refused to close it \\(HTTP 400\\).*loaded again") as e:
        caches.convert(ConvOs(close=400), "ix", "off", allowed=("ix",))
    assert e.value.record["status"] == "refused"
    with pytest.raises(caches.ConvertRefused, match="docs 100 -> 101.*segments_list_sha256.*load it again"):
        caches.convert(ConvOs(change_docs=True), "ix", "off", allowed=("ix",))


def test_cache_stats_around_a_pass():
    class B:
        system = "os"

        class http:
            n = [0]

            @classmethod
            def json(cls, m, p, b=None, timeout_s=None):
                cls.n[0] += 5
                return 200, {"nodes": {"a": {"indices": {"query_cache": {"hit_count": cls.n[0], "miss_count": 1},
                                                         "request_cache": {"hit_count": 0}}}}}
    res, st = caches.around(B, lambda: "done")
    assert res == "done" and st["delta"]["query_cache"]["hit_count"] == 5 and st["delta"]["query_cache"]["miss_count"] == 0

    class F:
        system = "os"
    assert caches.around(F, lambda: 1) == (1, None)        # the fake backend: no counters


def test_conductor_converts_reused_indices_before_d249(tmp_path, monkeypatch):
    from obench import conductor
    from obench.backends import ppl

    class Run:
        def p(self, n):
            return str(tmp_path / n)

        def event(self, *a, **k):
            pass
    o = ConvOs()

    class Self:
        env = dict(OFF, os_cache_convert=True, round_targets={"1": {"os_logs": "ix", "os_spans": "ix",
                                                                     "clickhouse_database": "obench_x"}})
        run = Run()

        def reused_os_rounds(self, st, by_key):
            return [1]

        def loaded_targets(self, st, by_key):
            return {1: {"os": {"spans"}}}

        def lane_env(self, system, r):
            return dict(self.env, round=r)
    monkeypatch.setattr(ppl, "os_http", lambda env: o)
    assert conductor.Conductor.caches_convert(Self(), {}, {}) is None
    import json
    doc = json.loads((tmp_path / caches.CONVERT_FILE).read_text())
    assert [c["status"] for c in doc["conversions"]] == ["converted"]
    s = Self()
    s.env = dict(s.env, os_cache_convert=False)
    assert conductor.Conductor.caches_convert(s, {}, {}) is None          # not asked: nothing happens
    o2 = ConvOs(close=403)
    monkeypatch.setattr(ppl, "os_http", lambda env: o2)
    why = conductor.Conductor.caches_convert(Self(), {}, {})
    assert "refused to close it (HTTP 403)" in why
