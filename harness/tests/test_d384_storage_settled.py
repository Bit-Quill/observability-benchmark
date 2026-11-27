# SPDX-License-Identifier: Apache-2.0
"""D-384: TC-STO-01 fails when a target had not settled when its sizes were read; the sizes are kept."""
from obench.drivers import ingest


class Ctx:
    def __init__(self, system):
        self.system, self.params, self.plan = system, {"targets": {system: ["logs"]}}, type("P", (), {"tier": "XS"})()
        self.env = {"kind": "aws"}


def _run(monkeypatch, settle):
    from obench import backends
    from obench.loaders import sizes
    monkeypatch.setattr(ingest, "dataset", lambda env, tier: {"manifest": {}})
    monkeypatch.setattr(ingest, "storage_settle", lambda env, system, targets, p: settle)
    monkeypatch.setattr(backends, "storage", lambda env, system, targets: {
        "targets": {"logs": {"bytes": 100, "rows": 10}}, "read_at": "t"})
    monkeypatch.setattr(sizes, "dataset_sizes", lambda ds, sigs, local=True: {
        "logs": {"manifest_bytes": 50, "manifest_count": 10}})
    monkeypatch.setattr(sizes, "checks", lambda *a, **k: [])
    return ingest.run_storage(Ctx("os"))


def test_an_unsettled_target_fails_the_unit_and_keeps_its_sizes(monkeypatch):
    r = _run(monkeypatch, {"logs": {"settled": False, "settle_wait_s": None,
                                    "settle_note": "not settled after 600 s"}})
    assert r["status"] == "fail"
    assert r["errors"] == ["logs: not settled after 600 s; measure again once the merges end (obench campaign rerun)"]
    assert r["targets"]["logs"]["bytes"] == 100 and r["targets"]["logs"]["settled"] is False


def test_a_settled_target_passes(monkeypatch):
    r = _run(monkeypatch, {"logs": {"settled": True, "settle_wait_s": 12.0}})
    assert r["status"] == "ok" and "errors" not in r


def test_no_settle_reading_is_not_a_failure(monkeypatch):
    assert _run(monkeypatch, {})["status"] == "ok"            # the fake backend waits for nothing
