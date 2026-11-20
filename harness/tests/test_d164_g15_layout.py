# SPDX-License-Identifier: Apache-2.0
"""D-164: the G-15 template re-test of a COMPAT unit names the index layout of the dataset it loads. A sample without
`attribute_types` (the committed v3 sample) loads as `legacy`, one with them as `typed`, whatever the run's own layout;
the AWS template bodies go out unmodified; a load that names no layout still raises. The COMPAT unit runs end to end
(drivers.hooks.run_compat -> backends.run_qualify -> qualify.run -> template_retest) on a fake OS-OPT client."""
import json
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from obench.drivers import hooks
from obench.env import REPO
from obench.loaders import dataset, os_bulk
from obench.qualify import template_retest

MAPT = pa.map_(pa.string(), pa.string())
TS = pa.timestamp("ns", tz="UTC")
SAMPLE = "samples/v3/XS-sortbug-repro"
HEXV = "abc001deadbeef00"            # a remapped identifier value of a seed v3 sample: a hex string


def _logs(n):
    t = pa.array([1767830399123456789 + i for i in range(n)], TS)
    s = lambda v: pa.array([v] * n)  # noqa: E731
    return pa.table({
        "row_id": pa.array(list(range(1, n + 1)), pa.uint64()), "timestamp": t, "observed_timestamp": t,
        "trace_id": s("ab" * 16), "span_id": s("cd" * 8), "trace_flags": pa.array([1] * n, pa.uint8()),
        "severity_text": s("INFO"), "severity_number": pa.array([9] * n, pa.uint8()), "service_name": s("checkout"),
        "service_version": s("1"), "host_name": s("h"), "k8s_namespace_name": s("ns"), "k8s_pod_name": s("p"),
        "body": s("order placed"), "scope_name": s("s"), "scope_version": s(""),
        "resource_attributes": pa.array([[("service.name", "checkout")]] * n, MAPT),
        "log_attributes": pa.array([[("demo.order.amount", HEXV)]] * n, MAPT)})


def _spans(n):
    t = pa.array([1767830399123456789 + i for i in range(n)], TS)
    s = lambda v: pa.array([v] * n)  # noqa: E731
    return pa.table({
        "row_id": pa.array(list(range(1, n + 1)), pa.uint64()), "timestamp": t,
        "duration_ns": pa.array([1000] * n, pa.int64()), "trace_id": s("ab" * 16), "span_id": s("cd" * 8),
        "parent_span_id": s(""), "trace_state": s(""), "span_name": s("GET /"), "span_kind": s("SERVER"),
        "service_name": s("checkout"), "service_version": s("1"), "host_name": s("h"), "status_code": s("OK"),
        "status_message": s(""), "scope_name": s("s"), "scope_version": s(""),
        "resource_attributes": pa.array([[("service.name", "checkout")]] * n, MAPT),
        "span_attributes": pa.array([[("http.route", "/")]] * n, MAPT)})


ROWS = {"logs": 3, "spans": 2}


def _sample(root, typed: bool) -> dict:
    """A small sample on disk (one Parquet file per signal) and its manifest; `typed` adds `attribute_types`."""
    files = []
    for sig, mk in (("logs", _logs), ("spans", _spans)):
        p = root / sig / "part-000000.parquet"
        p.parent.mkdir(parents=True)
        pq.write_table(mk(ROWS[sig]), p)
        files.append({"path": "%s/part-000000.parquet" % sig, "signal": sig})
    man = {"files": files, "checksums": {s: {"count": n} for s, n in ROWS.items()}}
    if typed:
        man["attribute_types"] = {"types": {"log_attributes": {"demo.order.amount": "double"}}}
    return man


class _Os:
    """The OS-OPT domain: index templates, index creation, `_bulk` bodies and the PPL count per index."""

    def __init__(self):
        self.templates, self.created, self.docs = {}, [], {}
        self.endpoint = "https://os.test"

    def json(self, method, path, body=None, **k):
        if method == "PUT" and path.startswith("/_index_template/"):
            self.templates[path.rsplit("/", 1)[1]] = body
            return 200, {"acknowledged": True}
        if method == "PUT":
            self.created.append(path.strip("/"))
            return 200, {"acknowledged": True}
        if method == "POST" and path.startswith("/_bulk"):
            lines = body.decode().splitlines()
            for act, doc in zip(lines[0::2], lines[1::2]):
                self.docs.setdefault(json.loads(act)["index"]["_index"], []).append(json.loads(doc))
            return 200, {"errors": False}
        if method == "GET" and path.startswith("/_cat/shards/"):
            return 200, [{"shard": "0", "prirep": "p", "state": "STARTED"}]
        return 200, {}


@pytest.fixture
def domain(monkeypatch, tmp_path):
    os_ = _Os()
    jobs = []

    class _Http:
        def __init__(self, endpoint, region):
            pass

        def json(self, *a, **k):
            return os_.json(*a, **k)

    class _Ppl:
        def __init__(self, env, http):
            pass

        def execute(self, text, **k):
            idx = text.split()[0].split("=", 1)[1]
            return SimpleNamespace(status="ok", rows=[[len(os_.docs.get(idx, []))]], error=None)

    real_bulk = os_bulk._bulk_file

    def bulk(job):
        jobs.append(job)
        return real_bulk(job)

    monkeypatch.setattr(template_retest, "os_http", lambda env: os_)
    monkeypatch.setattr(template_retest, "PplBackend", _Ppl)
    monkeypatch.setattr(template_retest.time, "sleep", lambda s: None)
    monkeypatch.setattr(os_bulk, "OsHttp", _Http)
    monkeypatch.setattr(os_bulk, "_bulk_file", bulk)
    return SimpleNamespace(os=os_, jobs=jobs, root=tmp_path / "data")


def _compat(tmp_path, monkeypatch, d, man, run_layout):
    fetched = []

    def fetch(env, ds, dest):
        fetched.append((ds, dest))
        return {"manifest": man}
    monkeypatch.setattr(dataset, "fetch_dataset", fetch)
    real_files_for = dataset.files_for
    monkeypatch.setattr(dataset, "files_for", lambda dd, m, sig: real_files_for(str(d.root), m, sig))
    ad = tmp_path / "r1-COMPAT-os" / "a1"
    env = {"kind": "aws", "region": "us-west-2", "os": {"count": 3}, "os_attr_layout": run_layout}
    ctx = SimpleNamespace(params={"gates": ["G-15"], "g15_dataset": SAMPLE, "explain_all": False}, round=1,
                          plan=SimpleNamespace(tests=[]), system="os", env=env, ad=str(ad))
    res = hooks.run_compat(ctx)
    assert fetched == [(SAMPLE, "/opt/obench/data/XS-sortbug-repro")]
    return res, json.loads((ad / "compat" / "template-retest.json").read_text())


@pytest.mark.parametrize("typed,run_layout,want", [(False, "typed", "legacy"), (False, "legacy", "legacy"),
                                                   (True, "legacy", "typed"), (True, "typed", "typed")])
def test_compat_g15_loads_the_sample_with_its_own_layout(tmp_path, monkeypatch, domain, typed, run_layout, want):
    man = _sample(domain.root, typed)
    res, rec = _compat(tmp_path, monkeypatch, domain, man, run_layout)
    assert res["status"] == "ok" and res["gates"] == {"G-15": "pass"}
    assert rec["status"] == "pass" and rec["layout"] == want and rec["templates_ok"] is True
    # every bulk file named the sample's layout, and every row of the sample was loaded
    assert len(domain.jobs) == 2 and all(j[5] == {"layout": want} for j in domain.jobs)
    by_sig = {"logs": [], "spans": []}
    for idx, r in rec["indices"].items():
        sig = "logs" if "log" in idx else "spans"
        by_sig[sig].append(r)
        assert r["load"] == {"docs": ROWS[sig], "item_errors": 0, "retries_429": 0}
        assert r["ppl_count"] == r["manifest_rows"] == ROWS[sig]
    assert all(len(v) == 1 for v in by_sig.values())
    # the AWS template bodies go out as the repo files hold them, and the documents keep the captured values
    sd = REPO / "schemas" / "opensearch"
    for name, (tname, tfile, _shape) in template_retest.TEMPLATES.items():
        assert domain.os.templates[tname] == json.loads((sd / tfile).read_text())
    logs_docs = next(v for k, v in domain.os.docs.items() if "log" in k)
    assert [d["attributes"]["demo.order.amount"] for d in logs_docs] == [HEXV] * ROWS["logs"]


def test_g15_without_a_readable_manifest_raises(tmp_path, monkeypatch, domain):
    monkeypatch.setattr(dataset, "fetch_dataset", lambda env, ds, dest: {"manifest": None})
    with pytest.raises(RuntimeError, match="index layout is unknown"):
        template_retest.retest({"os": {"count": 3}, "region": "us-west-2"}, str(tmp_path), SAMPLE)
    assert domain.os.templates == {} and domain.jobs == []


@pytest.mark.parametrize("shape", ["otel-logs", "logs"])
def test_a_bulk_file_that_names_no_layout_still_raises(tmp_path, shape):
    f = tmp_path / "part-000000.parquet"
    pq.write_table(_logs(1), f)
    with pytest.raises(RuntimeError, match="names no index layout"):
        os_bulk._bulk_file((str(f), shape, "ix", "http://localhost:1", "us-west-2", {}))
    with pytest.raises(RuntimeError, match="names no index layout"):
        os_bulk._bulk_file((str(f), shape, "ix", "http://localhost:1", "us-west-2"))
