# SPDX-License-Identifier: Apache-2.0
"""D-403: every run expects search.concurrent.max_slice_count = CPU (the data nodes' processor count) unless its plan
or its job overrides it; a null drops the expectation for that key."""
from types import SimpleNamespace

import pytest

from obench import plan as planmod
from obench.qualify import hooks

K = "search.concurrent.max_slice_count"
NODES = {"nodes": {n: {"roles": ["data", "ingest"], "os": {"allocated_processors": 16}} for n in "abc"}}


class Http:
    def __init__(self, value, source="persistent"):
        self.value, self.source, self.calls = value, source, []

    def json(self, m, p, b=None, **k):
        assert m == "GET", (m, p)                    # D-270: nothing is set
        self.calls.append(p)
        if p.startswith("/_nodes/os"):
            return 200, NODES
        if self.source == "default":
            return 200, {"defaults": {K: self.value}}
        return 200, {"defaults": {K: "2"}, self.source: {K: self.value}}


def _g14(monkeypatch, tmp_path, http, env):
    from obench.backends import ppl
    monkeypatch.setattr(ppl, "os_http", lambda e: http)
    out = tmp_path / "run" / "unit" / "a1"
    out.mkdir(parents=True)
    return hooks.g14(dict(env, round=1), str(out))


def test_the_default_is_cpu():
    assert hooks.DEFAULT_EXPECTED == {K: "CPU"}
    assert hooks.expected_settings({}) == {K: "CPU"}
    assert hooks.expected_sources({}) == {K: "default"}


def test_plan_then_job_override_and_null_drops():
    ov, src = hooks.merge_expected({K: "CPU/2"}, {})
    assert hooks.expected_settings({hooks.EXPECT_KEY: ov}) == {K: "CPU/2"} and src == {K: "plan"}
    ov, src = hooks.merge_expected({K: "CPU/2"}, {K: 12})
    assert hooks.expected_settings({hooks.EXPECT_KEY: ov}) == {K: "12"} and src == {K: "job"}
    ov, _ = hooks.merge_expected({K: None}, {})
    assert hooks.expected_settings({hooks.EXPECT_KEY: ov}) == {}
    with pytest.raises(ValueError, match="plan: os_expect_cluster_settings: cluster.routing"):
        hooks.merge_expected({"cluster.routing.allocation.enable": "all"}, {})


def test_g14_checks_the_default_without_any_override(monkeypatch, tmp_path):
    r = _g14(monkeypatch, tmp_path, Http("2", "default"), {})
    assert r["status"] == "fail" and r["expected"] == {K: "16"} and r["expected_source"] == {K: "default"}
    assert "%s is 2 (default); the run expects 16 (the default, D-403)" % K in r["detail"]
    ok = _g14(monkeypatch, tmp_path / "b", Http("16"), {})
    assert ok["status"] == "pass", ok["detail"]


def test_g14_with_the_default_dropped_records_only(monkeypatch, tmp_path):
    h = Http("2", "default")
    r = _g14(monkeypatch, tmp_path, h, {hooks.EXPECT_KEY: {K: None}})
    assert r["status"] == "pass" and r["expected"] == {} and not any(p.startswith("/_nodes") for p in h.calls)


def test_the_conductor_puts_the_job_over_the_plan(tmp_path):
    from obench import conductor
    p = SimpleNamespace(doc={hooks.EXPECT_KEY: {K: "CPU/2"}}, workload="w1")
    c = conductor.Conductor(p, SimpleNamespace(), {"kind": "fake"}, SimpleNamespace(), None)
    assert c.env[hooks.EXPECT_KEY] == {K: "CPU/2"} and c.env[hooks.EXPECT_SOURCE_KEY] == {K: "plan"}
    c = conductor.Conductor(p, SimpleNamespace(), {"kind": "fake", hooks.EXPECT_KEY: {K: "CPU"}}, SimpleNamespace(),
                            None)
    assert hooks.expected_settings(c.env) == {K: "CPU"} and hooks.expected_sources(c.env) == {K: "job"}
    c = conductor.Conductor(SimpleNamespace(doc={}, workload="w1"), SimpleNamespace(), {"kind": "fake"},
                            SimpleNamespace(), None)
    assert hooks.expected_settings(c.env) == {K: "CPU"} and hooks.expected_sources(c.env) == {K: "default"}


def _plan(tmp_path, name, text):
    f = tmp_path / name
    f.write_text("schema: obench-plan/1\n" + text)
    return str(f)


def test_a_plan_override_merges_through_extends(tmp_path):
    _plan(tmp_path, "base.yaml", "name: base\nrounds: 1\nos_expect_cluster_settings: {%s: CPU/2}\ntests: []\n" % K)
    child = _plan(tmp_path, "child.yaml", "extends: base.yaml\nname: child\n")
    assert planmod.read_doc(child)[hooks.EXPECT_KEY] == {K: "CPU/2"}
    over = _plan(tmp_path, "over.yaml", "extends: base.yaml\nname: over\nos_expect_cluster_settings: {%s: null}\n" % K)
    assert planmod.read_doc(over)[hooks.EXPECT_KEY] == {K: None}


def test_a_plan_with_an_untracked_key_does_not_load(tmp_path):
    bad = _plan(tmp_path, "bad.yaml", "name: bad\nrounds: 1\nos_expect_cluster_settings: {cluster.routing.allocation"
                                      ".enable: all}\ntests: []\n")
    with pytest.raises(planmod.PlanError, match="is not a setting G-14 records"):
        planmod.load(bad, SimpleNamespace(workload="w1"))       # checked before the catalog is read
