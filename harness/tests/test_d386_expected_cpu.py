# SPDX-License-Identifier: Apache-2.0
"""D-386: an expected cluster setting may be CPU or CPU/<n>, resolved from the data nodes' processor count."""
import pytest

from obench.qualify import hooks

NODES = {"nodes": {
    "a": {"roles": ["data", "ingest"], "os": {"allocated_processors": 16, "available_processors": 16}},
    "b": {"roles": ["data"], "os": {"available_processors": 16}},
    "m": {"roles": ["cluster_manager"], "os": {"allocated_processors": 4}}}}     # not a data node


class Http:
    def __init__(self, nodes=NODES, settings=None):
        self.nodes, self.settings, self.calls = nodes, settings or {}, []

    def json(self, m, p, b=None, **k):
        assert m == "GET", (m, p)
        self.calls.append(p)
        if p.startswith("/_nodes/os"):
            return (200, self.nodes) if self.nodes is not None else (403, {})
        return 200, self.settings


def test_cpu_over_two_is_half_the_data_node_processors():
    exp, how, bad = hooks.resolve_expected({"search.concurrent.max_slice_count": "CPU/2"}, Http())
    assert exp == {"search.concurrent.max_slice_count": "8"} and not bad
    assert how == {"search.concurrent.max_slice_count": "CPU/2 with 16 processors per data node"}
    assert hooks.resolve_expected({"search.concurrent.max_slice_count": "CPU"}, Http())[0] == {
        "search.concurrent.max_slice_count": "16"}


def test_a_plain_value_reads_no_nodes():
    h = Http()
    assert hooks.resolve_expected({"search.concurrent.max_slice_count": "16"}, h) == (
        {"search.concurrent.max_slice_count": "16"}, {}, [])
    assert h.calls == []


def test_unreadable_processors_are_a_problem():
    exp, how, bad = hooks.resolve_expected({"search.concurrent.max_slice_count": "CPU/2"}, Http(nodes=None))
    assert exp == {} and bad and "not readable" in bad[0]


@pytest.mark.parametrize("live,ok", [("8", True), ("16", False), ("2", False)])
def test_g14_compares_the_resolved_value(tmp_path, monkeypatch, live, ok):
    from obench.backends import ppl
    ans = {"defaults": {"search.concurrent.max_slice_count": "2"},
           "persistent": {"search.concurrent.max_slice_count": live}}
    monkeypatch.setattr(ppl, "os_http", lambda env: Http(settings=ans))
    out = tmp_path / "run" / "unit" / "a1"
    out.mkdir(parents=True)
    r = hooks.g14({"round": 1, "os_expect_cluster_settings": {"search.concurrent.max_slice_count": "CPU/2"}}, str(out))
    assert (r["status"] == "pass") is ok, r["detail"]
    assert r["expected"] == {"search.concurrent.max_slice_count": "8"}
    assert r["expected_from"]["search.concurrent.max_slice_count"].startswith("CPU/2 with 16")


def test_a_coordinating_only_node_is_not_a_data_node():
    nodes = {"nodes": dict(NODES["nodes"], c={"roles": [], "os": {"allocated_processors": 4}})}
    assert hooks.resolve_expected({"search.concurrent.max_slice_count": "CPU"}, Http(nodes=nodes))[0] == {
        "search.concurrent.max_slice_count": "16"}
    no_roles = {"nodes": {"a": {"os": {"allocated_processors": 8}}, "b": {"os": {"allocated_processors": 16}}}}
    assert hooks.resolve_expected({"search.concurrent.max_slice_count": "CPU"}, Http(nodes=no_roles))[0] == {
        "search.concurrent.max_slice_count": "8"}
