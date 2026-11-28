# SPDX-License-Identifier: Apache-2.0
"""D-378: a run halts before its first unit, and G-14 fails a unit, while a cluster setting the job expects
(`os_expect_cluster_settings`) has another value."""
import pytest

from obench.qualify import hooks

ANSWER = {"defaults": {"search.concurrent.max_slice_count": "2", "analytics.shard_bucket_oversampling_factor": "1.5"}}


class FakeHttp:
    def __init__(self, answer):
        self.answer = answer

    def json(self, m, p, b=None, **k):
        assert m == "GET" and p.startswith("/_cluster/settings"), (m, p)     # D-270: G-14 never sets anything
        return 200, self.answer


def _g14(monkeypatch, tmp_path, answer, expect):
    from obench.backends import ppl
    monkeypatch.setattr(ppl, "os_http", lambda env: FakeHttp(answer))
    out = tmp_path / "run" / "unit" / "a1"
    out.mkdir(parents=True)
    env = {"round": 1}
    if expect is not None:
        env["os_expect_cluster_settings"] = expect
    return hooks.g14(env, str(out))


def test_a_differing_expected_setting_fails(monkeypatch, tmp_path):
    r = _g14(monkeypatch, tmp_path, ANSWER, {"search.concurrent.max_slice_count": 16})
    assert r["status"] == "fail" and r["expected"] == {"search.concurrent.max_slice_count": "16"}
    assert "search.concurrent.max_slice_count is 2 (default); the job expects 16 (D-378)" in r["detail"]


def test_a_holding_expected_setting_passes(monkeypatch, tmp_path):
    ans = {"defaults": dict(ANSWER["defaults"]), "persistent": {"search.concurrent.max_slice_count": "16"}}
    r = _g14(monkeypatch, tmp_path, ans, {"search.concurrent.max_slice_count": "16"})
    assert r["status"] == "pass", r["detail"]


def test_no_expectation_records_only(monkeypatch, tmp_path):
    # D-403: the default expects the slice count; a null drops it, and nothing is expected
    r = _g14(monkeypatch, tmp_path, ANSWER, {"search.concurrent.max_slice_count": None})
    assert r["status"] == "pass" and r["expected"] == {}


def test_an_unreported_key_fails():
    assert hooks.expectation_problems({}, {"search.concurrent.max_slice_count": "16"}) == [
        "search.concurrent.max_slice_count is not reported by the domain; the job expects 16 (D-378)"]


def test_expected_settings_validation():
    assert hooks.expected_settings({}) == {"search.concurrent.max_slice_count": "CPU"}      # D-403: the default
    assert hooks.expected_settings({"os_expect_cluster_settings": {"plugins.intelligence.enabled": False}}) == {
        "plugins.intelligence.enabled": "false", "search.concurrent.max_slice_count": "CPU"}
    with pytest.raises(ValueError):
        hooks.expected_settings({"os_expect_cluster_settings": {"cluster.routing.allocation.enable": "all"}})
    with pytest.raises(ValueError):
        hooks.expected_settings({"os_expect_cluster_settings": {"search.concurrent.max_slice_count": [16]}})
    with pytest.raises(ValueError):
        hooks.expected_settings({"os_expect_cluster_settings": ["search.concurrent.max_slice_count"]})


class FakeRun:
    def __init__(self, root):
        self.root, self.events = root, []

    def p(self, *parts):
        import os
        return os.path.join(str(self.root), *parts)

    def event(self, kind, **k):
        self.events.append((kind, k))


def _conductor(tmp_path, monkeypatch, answer, expect):
    from types import SimpleNamespace
    from obench import conductor
    from obench.backends import ppl
    calls = []

    class Http(FakeHttp):
        def json(self, m, p, b=None, **k):
            calls.append((m, p))
            return super().json(m, p, b, **k)
    monkeypatch.setattr(ppl, "os_http", lambda env: Http(answer))
    env = {"kind": "real"}
    if expect is not None:
        env["os_expect_cluster_settings"] = expect
    c = SimpleNamespace(env=env, run=FakeRun(tmp_path), lane_env=lambda s, r: dict(env, round=r, system=s))
    steps = [SimpleNamespace(round=1, systems=["os", "ch"]), SimpleNamespace(round=1, systems=["os"]),
             SimpleNamespace(round=2, systems=["ch"])]
    return conductor.Conductor.settings_problem(c, steps), calls, c


def test_the_run_halts_before_any_unit_on_a_differing_setting(tmp_path, monkeypatch):
    import json
    why, calls, c = _conductor(tmp_path, monkeypatch, ANSWER, {"search.concurrent.max_slice_count": "16"})
    assert why == "round 1: search.concurrent.max_slice_count is 2 (default); the job expects 16 (D-378): set it on " \
                  "the domain before the run"
    assert calls == [("GET", "/_cluster/settings?flat_settings=true&include_defaults=true")]   # once, round 1 only
    rec = json.loads((tmp_path / "cluster-settings-check.json").read_text())
    assert rec["ok"] is False and rec["rounds"][0]["got"]["search.concurrent.max_slice_count"]["value"] == "2"


def test_the_run_starts_when_the_settings_hold(tmp_path, monkeypatch):
    ans = {"defaults": dict(ANSWER["defaults"]), "persistent": {"search.concurrent.max_slice_count": "16"}}
    why, calls, _ = _conductor(tmp_path, monkeypatch, ans, {"search.concurrent.max_slice_count": 16})
    assert why is None and len(calls) == 1


def test_no_expectation_reads_nothing(tmp_path, monkeypatch):
    # D-403: only with the default dropped (null) does a run expect nothing
    why, calls, _ = _conductor(tmp_path, monkeypatch, ANSWER, {"search.concurrent.max_slice_count": None})
    assert why is None and calls == []
