# SPDX-License-Identifier: Apache-2.0
"""D-378: G-14 fails while a cluster setting the job expects (`os_expect_cluster_settings`) has another value."""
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
    r = _g14(monkeypatch, tmp_path, ANSWER, None)
    assert r["status"] == "pass" and r["expected"] == {}


def test_an_unreported_key_fails():
    assert hooks.expectation_problems({}, {"search.concurrent.max_slice_count": "16"}) == [
        "search.concurrent.max_slice_count is not reported by the domain; the job expects 16 (D-378)"]


def test_expected_settings_validation():
    assert hooks.expected_settings({}) == {}
    assert hooks.expected_settings({"os_expect_cluster_settings": {"plugins.intelligence.enabled": False}}) == {
        "plugins.intelligence.enabled": "false"}
    with pytest.raises(ValueError):
        hooks.expected_settings({"os_expect_cluster_settings": {"cluster.routing.allocation.enable": "all"}})
    with pytest.raises(ValueError):
        hooks.expected_settings({"os_expect_cluster_settings": {"search.concurrent.max_slice_count": [16]}})
    with pytest.raises(ValueError):
        hooks.expected_settings({"os_expect_cluster_settings": ["search.concurrent.max_slice_count"]})
