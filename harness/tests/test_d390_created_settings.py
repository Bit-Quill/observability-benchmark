# SPDX-License-Identifier: Apache-2.0
"""D-390: a newly created OS-OPT index is checked against its body before any bulk: a setting the service dropped or
rewrote stops the load."""
import copy

import pytest

from obench.loaders import os_bulk
from obench.ossettings import _flat

W2 = {"os_attr_layout": "typed", "round": 1, "workload": "w2", "os_index_caches": "off",
      "round_targets": {"1": {"os_logs": "obench-logs-r1", "os_spans": "obench-spans-r1",
                              "clickhouse_database": "obench_r1"}}}


class Domain:
    """Creates indexes; `rewrite` changes the settings the service reports for them."""
    def __init__(self, rewrite=None):
        self.indices, self.rewrite, self.calls = {}, rewrite or {}, []

    def json(self, m, p, b=None, **k):
        self.calls.append((m, p))
        ix = p.strip("/").split("/")[0].split("?")[0]
        if m == "HEAD":
            return (200 if ix in self.indices else 404), None
        if m == "PUT":
            self.indices[ix] = copy.deepcopy(b)
            return 200, {"acknowledged": True}
        if m == "GET" and "_settings" in p:
            st = {("index." + k if not k.startswith("index.") else k): v
                  for k, v in _flat(self.indices[ix]["settings"]).items()}
            st.update(self.rewrite)
            return 200, {ix: {"settings": st}}
        return 404, {}


def test_the_body_as_created_passes_and_is_recorded(monkeypatch):
    d = Domain()
    monkeypatch.setattr(os_bulk, "os_http", lambda env: d)
    rec = os_bulk.OsLoader().ensure_index(W2, "w2")
    assert rec["created"] and rec["settings_check"]["ok"]


@pytest.mark.parametrize("rewrite,key", [
    ({"index.composite.sorted_set_doc_values.enabled": "true"}, "index.composite.sorted_set_doc_values.enabled"),
    ({"index.parquet.compression_type": "LZ4"}, "index.parquet.compression_type"),
    ({"index.queries.cache.enabled": "true"}, "index.queries.cache.enabled")])
def test_a_rewritten_setting_stops_the_load_before_any_bulk(monkeypatch, rewrite, key):
    d = Domain(rewrite)
    monkeypatch.setattr(os_bulk, "os_http", lambda env: d)
    with pytest.raises(RuntimeError, match="D-390: obench-w2-r1 was created with other settings.*%s" % key.replace(".", r"\.")):
        os_bulk.OsLoader().ensure_index(W2, "w2")
    assert not [c for c in d.calls if "_bulk" in c[1]]


def test_place_shards_writes_the_record(monkeypatch, tmp_path):
    import json
    from obench import shardplace
    d = Domain()
    monkeypatch.setattr(os_bulk, "os_http", lambda env: d)
    monkeypatch.setattr(shardplace, "check", lambda *a, **k: None)
    monkeypatch.setattr(shardplace, "Sampler", lambda *a, **k: type("S", (), {"start": lambda self: self})())
    os_bulk.OsLoader().place_shards(W2, {}, ["w2"], ["obench-w2-r1"], str(tmp_path))
    rec = json.loads((tmp_path / os_bulk.CREATED_FILE).read_text())
    assert rec[0]["index"] == "obench-w2-r1" and rec[0]["settings_check"]["ok"]


def test_d396_settings_that_cannot_be_read_stop_the_load(monkeypatch):
    class Gone(Domain):
        def json(self, m, p, b=None, **k):
            if m == "GET" and "_settings" in p:
                self.calls.append((m, p))
                return 404, {}
            return super().json(m, p, b, **k)
    d = Gone()
    monkeypatch.setattr(os_bulk, "os_http", lambda env: d)
    monkeypatch.setattr(os_bulk, "CREATED_READ_PAUSE_S", 0.0)
    with pytest.raises(RuntimeError, match="D-396: the settings of the new index obench-w2-r1 could not be read"):
        os_bulk.OsLoader().ensure_index(W2, "w2")
    assert sum(1 for c in d.calls if "_settings" in c[1]) == os_bulk.CREATED_READS


def test_d396_a_late_answer_is_read_again(monkeypatch):
    class Late(Domain):
        n = 0

        def json(self, m, p, b=None, **k):
            if m == "GET" and "_settings" in p and Late.n < 2:
                Late.n += 1
                return 404, {}
            return super().json(m, p, b, **k)
    d = Late()
    monkeypatch.setattr(os_bulk, "os_http", lambda env: d)
    monkeypatch.setattr(os_bulk, "CREATED_READ_PAUSE_S", 0.0)
    assert os_bulk.OsLoader().ensure_index(W2, "w2")["settings_check"]["indices"]["obench-w2-r1"]["status"] == "same"
