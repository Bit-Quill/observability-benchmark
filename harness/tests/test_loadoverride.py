# SPDX-License-Identifier: Apache-2.0
"""D-446: a rerun's OpenSearch load-setting override beyond D-437's re-send cap: the bulk size (os_bulk_mb) and index
settings of the indices the load creates (os_index_settings), checked, merged into the create body, read back by the
created-indices check (D-390), carried to every client's loader, and re-cutting the pre-built bodies."""
from __future__ import annotations

import copy
import json

import pytest

from obench import conductor, loadoverride
from obench.loaders import multi, os_bulk
from obench.ossettings import _flat

W2 = {"os_attr_layout": "typed", "round": 1, "workload": "w2", "os_index_caches": "off",
      "round_targets": {"1": {"os_logs": "obench-logs-r1", "os_spans": "obench-spans-r1",
                              "clickhouse_database": "obench_r1"}}}
IS = {"index.translog.batch_append.max_size": "16mb", "index.translog.batch_append.max_operations": "50000",
      "index.append_only.enabled": "true"}


def _ov(env, **ov):
    return dict(env, loader=dict(env.get("loader") or {}, **loadoverride.check(ov)))


# ------------------------------------------------------------------ checks
def test_the_override_keys_are_checked_and_normalised():
    got = conductor.check_loader_override({"os_bulk_mb": 16, "os_bulk_resend_cap": 1000, "os_index_settings": {
        "index.translog.batch_append.max_size": "16MB", "index.translog.batch_append.max_operations": 50000,
        "index.append_only.enabled": True}})
    assert got == {"os_bulk_mb": 16, "os_bulk_resend_cap": 1000, "os_index_settings": IS}
    assert loadoverride.check({"os_index_settings": dict(IS)})["os_index_settings"] == IS      # strings as given
    assert loadoverride.check({"os_bulk_mb": 12.5}) == {"os_bulk_mb": 12.5}
    assert loadoverride.check({"os_index_settings": {"index.append_only.enabled": "False"}}) == {
        "os_index_settings": {"index.append_only.enabled": "false"}}
    assert loadoverride.check({"os_index_settings": {"index.translog.batch_append.max_size": "64mb"}})
    for bad in ({"os_bulk_mb": 0}, {"os_bulk_mb": 65}, {"os_bulk_mb": True}, {"os_bulk_mb": "16"},
                {"os_index_settings": {}}, {"os_index_settings": []},
                {"os_index_settings": {"index.number_of_shards": 3}},
                {"os_index_settings": {"index.translog.batch_append.max_size": "65mb"}},
                {"os_index_settings": {"index.translog.batch_append.max_size": "16"}},
                {"os_index_settings": {"index.translog.batch_append.max_size": "1.5mb"}},
                {"os_index_settings": {"index.translog.batch_append.max_size": "0mb"}},
                {"os_index_settings": {"index.translog.batch_append.max_operations": 0}},
                {"os_index_settings": {"index.translog.batch_append.max_operations": "1000001"}},
                {"os_index_settings": {"index.translog.batch_append.max_operations": True}},
                {"os_index_settings": {"index.append_only.enabled": "yes"}},
                {"os_index_settings": {"index.append_only.enabled": 1}}):
        with pytest.raises(ValueError, match="not allowed or out of range"):
            loadoverride.check(bad)
    with pytest.raises(ValueError, match="index.number_of_shards"):
        loadoverride.check({"os_index_settings": {"index.number_of_shards": 3}})


def test_the_rerun_line_carries_every_key_at_once():
    from obench.campaign import rerun
    ov = loadoverride.check({"os_bulk_mb": 16, "os_bulk_resend_cap": 1000, "os_index_settings": dict(IS)})
    line = rerun.lines("run1", ["r1-TC-ING-01-os"], "'x'", 1, ov)
    import shlex
    arg = shlex.split(line.split("--loader-override", 1)[1])[0]
    assert loadoverride.check(json.loads(arg)) == ov


# ------------------------------------------------------------------ index settings
class Domain:
    """Creates indexes; `drop` names settings the service does not keep."""
    def __init__(self, drop=()):
        self.indices, self.drop, self.calls = {}, set(drop), []

    def json(self, m, p, b=None, **k):
        self.calls.append((m, p, copy.deepcopy(b)))
        ix = p.strip("/").split("/")[0].split("?")[0]
        if m == "HEAD":
            return (200 if ix in self.indices else 404), None
        if m == "PUT":
            self.indices[ix] = copy.deepcopy(b)
            return 200, {"acknowledged": True}
        if m == "GET" and "_settings" in p:
            st = {("index." + k if not k.startswith("index.") else k): v
                  for k, v in _flat(self.indices[ix]["settings"]).items() if k not in self.drop}
            return 200, {ix: {"settings": st}}
        return 404, {}


def test_index_settings_are_merged_into_the_create_body_and_read_back(monkeypatch):
    base = os_bulk.index_body(W2, "w2")["settings"]
    env = _ov(W2, os_index_settings=dict(IS))
    got = os_bulk.index_body(env, "w2")["settings"]
    assert {k: v for k, v in got.items() if k not in IS} == base           # no layout setting removed or changed
    assert {k: got[k] for k in IS} == IS
    d = Domain()
    monkeypatch.setattr(os_bulk, "os_http", lambda env: d)
    rec = os_bulk.OsLoader().ensure_index(env, "w2")
    assert rec["created"] and rec["settings_check"]["ok"]
    put = [b for m, p, b in d.calls if m == "PUT"][0]
    assert all(put["settings"][k] == v for k, v in IS.items())
    assert not [c for c in d.calls if "_cluster" in c[1]]                  # never a cluster setting


def test_a_setting_the_domain_did_not_keep_fails_the_load_before_any_bulk(monkeypatch):
    d = Domain(drop={"index.append_only.enabled"})
    monkeypatch.setattr(os_bulk, "os_http", lambda env: d)
    with pytest.raises(RuntimeError, match=r"D-390: obench-w2-r1 was created with other settings.*"
                                           r"index\.append_only\.enabled is null, the rerun's load-setting override "
                                           r"\(D-446\) gives \"true\""):
        os_bulk.OsLoader().ensure_index(_ov(W2, os_index_settings=dict(IS)), "w2")
    assert not [c for c in d.calls if "_bulk" in c[1]]


def test_a_key_the_layout_sets_and_the_daily_layout_are_refused():
    env = _ov(W2, os_index_settings={"index.append_only.enabled": "true"})
    with pytest.raises(ValueError, match="the w2 index layout sets index.append_only.enabled itself"):
        os_bulk.override_settings(env, "w2", {"index": {"append_only": {"enabled": "false"}}})
    with pytest.raises(ValueError, match="sets index.translog.batch_append.max_size itself"):
        os_bulk.override_settings(_ov(W2, os_index_settings={"index.translog.batch_append.max_size": "8mb"}), "w2",
                                  {"index.translog.batch_append.max_size": "5mb"})
    daily = _ov({"os_attr_layout": "typed", "os_logs_layout": {"layout": "daily", "name": "obench-logs-d1"}},
                os_index_settings={"index.append_only.enabled": "true"})
    with pytest.raises(ValueError, match="daily logs layout"):
        os_bulk.override_settings(daily, "logs", {})
    assert os_bulk.override_settings(W2, "w2", {}) == {}                    # no override: nothing added


# ------------------------------------------------------------------ bulk size
DS = {"tier": "S", "root": "/data/S", "manifest": {"files": []}}


def test_the_bulk_size_replaces_the_jobs_on_every_path():
    ls = {"os_procs": 96, "ch_procs": 8, "bulk_mb": 10, "os_bulk_mb": 16}
    lp = multi.load_path({}, DS, "os", ls)
    assert lp["bulk_mb"] == 16.0 and lp["bulk_mb_override"] == {"from": 10.0, "to": 16.0} and lp["prebuilt"] is None
    env = {"datasets": {"S": {"prebuilt": {"bucket": "b", "prefix": "p/"}}}}
    lp = multi.load_path(env, DS, "os", dict(ls, prebuilt=True))
    assert lp["path"] == "prebuilt" and lp["bulk_mb"] == 16.0 and lp["prebuilt"]["rechunk_mb"] == 16.0
    fb = multi.load_path({}, DS, "os", dict(ls, prebuilt=True, os_parquet={"os_procs": 48, "bulk_mb": 8}))
    assert fb["path"] == "parquet" and fb["bulk_mb"] == 16.0 and fb["conc"] == 48
    assert multi.load_path({}, DS, "ch", ls)["bulk_mb"] == 10.0              # ClickHouse keeps the job's
    no = multi.load_path(env, DS, "os", {"os_procs": 96, "bulk_mb": 10, "prebuilt": True})
    assert no["bulk_mb"] == 10.0 and "rechunk_mb" not in no["prebuilt"] and "bulk_mb_override" not in no


def test_the_override_reaches_every_clients_loader(tmp_path, monkeypatch):
    """The worker reads the job's env file, which holds no override: jobs.json carries it (D-437's cap as well)."""
    class P:
        def poll(self):
            return 0

        def wait(self):
            return 0
    calls = []
    monkeypatch.setattr(multi.subprocess, "Popen", lambda args, **k: calls.append(args) or P())
    ef = tmp_path / "env-run.json"
    ef.write_text(json.dumps({"loader": {"os_procs": 4, "bulk_mb": 10}}))
    env = _ov({"_path": str(ef), "loader": {"os_procs": 4, "bulk_mb": 10}},
              os_bulk_mb=16, os_bulk_resend_cap=1000, os_index_settings=dict(IS))
    multi.run(env, "os", {"logs": ["/d/a.parquet"]}, 4, str(tmp_path / "load"), bulk_mb=16.0)
    spec = json.loads((tmp_path / "load" / "client-local" / "jobs.json").read_text())
    assert spec["loader_override"] == {"os_bulk_mb": 16, "os_bulk_resend_cap": 1000, "os_index_settings": IS}
    assert calls[0][calls[0].index("--bulk-mb") + 1] == "16.0"
    wenv = multi.worker_env(json.loads(ef.read_text()), spec)
    assert wenv["loader"]["os_bulk_resend_cap"] == 1000 and wenv["loader"]["os_procs"] == 4
    plain = {"_path": str(ef), "loader": {"os_procs": 4, "bulk_mb": 10}}
    multi.run(plain, "os", {"logs": ["/d/a.parquet"]}, 4, str(tmp_path / "load2"), bulk_mb=10.0)
    assert "loader_override" not in json.loads((tmp_path / "load2" / "client-local" / "jobs.json").read_text())


# ------------------------------------------------------------------ pre-built bodies cut again
def _bodies(n_docs=1000, per=37, seed=5):
    import random
    rnd = random.Random(seed)
    docs = [json.dumps({"k": i, "body": "x" * rnd.randint(1, 400), "s": "a\\nb"}).encode() for i in range(n_docs)]
    out = []
    for i in range(0, n_docs, per):
        part = docs[i:i + per]
        out.append((b"".join(b'{"index":{}}\n' + d + b"\n" for d in part), len(part)))
    return docs, out


@pytest.mark.parametrize("limit", [300, 4096, 20000, 10 ** 9])
def test_rechunk_keeps_every_document_once_in_order(limit):
    docs, bodies = _bodies()
    got = list(os_bulk.rechunk(iter(bodies), limit))
    assert b"".join(r for r, _ in got) == b"".join(r for r, _ in bodies)   # same bytes: same documents, same order
    assert sum(n for _, n in got) == len(docs)
    for raw, n in got:
        lines = raw.rstrip(b"\n").split(b"\n")
        assert len(lines) == 2 * n and all(x == b'{"index":{}}' for x in lines[0::2])
        assert len(raw) <= limit or n == 1                                    # only a pair alone may exceed it
    seen = [json.loads(x)["k"] for raw, _ in got for x in raw.rstrip(b"\n").split(b"\n")[1::2]]
    assert seen == list(range(len(docs)))
    if limit == 10 ** 9:
        assert len(got) == 1


def test_rechunk_refuses_a_body_it_cannot_cut_exactly():
    for bad, why in (([(b'{"index":{}}\n{"a":1}', 1)], "not whole"),
                     ([(b'{"index":{}}\n{"a":1}\n', 2)], "manifest says 2"),
                     ([(b'{"index":{"_id":"1"}}\n{"a":1}\n', 1)], "not the action line")):
        with pytest.raises(ValueError, match=why):
            list(os_bulk.rechunk(iter(bad), 1000))


def test_a_prebuilt_load_sends_the_recut_bulks(monkeypatch, tmp_path):
    docs, bodies = _bodies(400, per=100)
    from obench.loaders import prebuilt
    monkeypatch.setattr(prebuilt, "iter_bodies", lambda *a, **k: iter(bodies))
    sent = []

    class Http:
        def __init__(self, *a, **k):
            pass

        def json(self, m, p, b=None, **k):
            sent.append((p, b))
            return 200, {"errors": False}
    monkeypatch.setattr(os_bulk, "OsHttp", Http)
    pre = {"entry": {"path": "logs/a.bulk.zst"}, "bucket": "b", "prefix": "p"}
    job = ("/d/a.parquet", "logs", "ix", "https://e", "us-east-1", {"prebuilt": dict(pre, rechunk_bytes=8000)})
    st = os_bulk._bulk_file(job)
    assert st["docs"] == 400 and st["bulks"] == len(sent) > len(bodies)
    assert b"".join(b for _, b in sent) == b"".join(r for r, _ in bodies)
    assert all(len(b) <= 8000 for _, b in sent) and all(p.startswith("/ix/_bulk") for p, _ in sent)
    sent.clear()
    st = os_bulk._bulk_file(job[:5] + ({"prebuilt": pre},))                  # no override: the bodies as built
    assert [b for _, b in sent] == [r for r, _ in bodies] and st["docs"] == 400


def test_prebuilt_code_hash_is_unchanged_by_the_override():
    """The pre-built bodies are pinned to the code that wrote them (prebuilt.code_hash): the re-cut lives in
    os_bulk.py, outside that hash, so the existing bodies stay usable."""
    from pathlib import Path
    src = (Path(os_bulk.__file__).parent / "prebuilt.py").read_text()
    assert "rechunk" not in src
