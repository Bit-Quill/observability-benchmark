# SPDX-License-Identifier: Apache-2.0
"""D-51 load order (scored targets first), TC-STO-01 read after settle, D-94 open-loop window shift."""
import glob
import os
from types import SimpleNamespace

import pyarrow.parquet as pq
import pytest

from obench import catalog, cli, render
from obench.backends import fake
from obench.context import query_ranks
from obench.drivers import WINDOW_SHIFT_TYPES, common, ingest, load


# ------------------------------------------------------------------------------------------------ D-51
class _Loader:
    def __init__(self, man):
        self.man = man

    def drop(self, env, t):
        return t

    def identity(self, env, t):
        return dict((self.man.get("checksums") or {}).get(ingest.SIGNAL[t]) or {})


def _ingest_ctx(tmp_path, monkeypatch, targets_os, scored, kind="eks"):
    man = {"checksums": {"logs": {"count": 100}, "spans": {"count": 50}}, "files": []}
    env = {"kind": kind, "loader": {"concurrent_targets": True}, "datasets": {"M": {"manifest_doc": man}}}
    monkeypatch.setattr(ingest.backends, "make_loader", lambda env, system: _Loader(man))
    calls = []

    def conc(env, system, ds, targets, out_dir, ls):
        calls.append((list(targets), out_dir))
        per = {t: {"rows": 100 if ingest.SIGNAL[t] == "logs" else 50, "seconds": 10.0 * len(calls),
                   "last_ack_wall": 1.0} for t in targets}
        per["_wall_s"] = 10.0 * len(calls)
        return per
    monkeypatch.setattr(ingest, "_load_concurrent", conc)
    params = {"targets": {"os": targets_os}, "tier": "M"}
    if scored is not None:
        params["scored_targets"] = scored
    ctx = SimpleNamespace(env=env, system="os", ad=str(tmp_path), params=params, plan=SimpleNamespace(tier="M"),
                          step=SimpleNamespace(prereq=None), live=None)
    return ctx, calls


def test_scored_targets_load_first_then_the_rest(tmp_path, monkeypatch):
    ctx, calls = _ingest_ctx(tmp_path, monkeypatch, ["qlogs", "logs", "qlogs_tpl"], ["logs"])
    r = ingest.run_ingest(ctx)
    assert [c[0] for c in calls] == [["logs"], ["qlogs", "qlogs_tpl"]]
    assert calls[0][1] == os.path.join(str(tmp_path), "load")
    assert calls[1][1] == os.path.join(str(tmp_path), "load", "group2")
    assert r["groups"] == [
        {"targets": ["logs"], "wall_s": 10.0, "scored": True, "rows": 100, "rows_per_s": 10.0},
        {"targets": ["qlogs", "qlogs_tpl"], "wall_s": 20.0, "scored": False, "rows": 200, "rows_per_s": 10.0}]
    assert r["concurrent_wall_s"] == 10.0                     # the scored group's wall
    assert r["rows_per_s"] == pytest.approx(100 / 10.0)       # undiluted: scored rows over the scored finish
    assert r["all_targets_rows_per_s"] == pytest.approx(300 / 30.0)


def test_default_scored_targets_and_a_single_group(tmp_path, monkeypatch):
    ctx, calls = _ingest_ctx(tmp_path, monkeypatch, ["logs", "spans"], None)
    r = ingest.run_ingest(ctx)
    assert [c[0] for c in calls] == [["logs", "spans"]]          # no empty second group
    assert [g["scored"] for g in r["groups"]] == [True]
    assert ingest.load_groups(["qlogs"], ["logs"]) == [(["qlogs"], False)]


def test_fake_env_never_runs_the_concurrent_load(tmp_path, monkeypatch):
    ctx, calls = _ingest_ctx(tmp_path, monkeypatch, ["logs", "qlogs"], ["logs"], kind="fake")

    class L(_Loader):
        def load(self, env, man, t, files, tdir):
            return {"rows": 1, "seconds": 1.0}
    monkeypatch.setattr(ingest.backends, "make_loader", lambda env, system: L({"checksums": {}}))
    r = ingest.run_ingest(ctx)
    assert calls == [] and "groups" not in r and r["concurrent_wall_s"] is None


# ------------------------------------------------------------------------------------------------ TC-STO-01 settle
class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_storage_waits_until_settled():
    clk, polls = _Clock(), []

    def read(ts):
        polls.append(clk.t)
        n = len(polls)
        return {t: ((1, 40) if n < 3 else (0, 12)) for t in ts}  # merging until poll 3, stable from poll 3
    r = ingest.wait_settled(read, ["logs"], clock=clk, sleep=clk.sleep, poll_s=5.0, max_s=600.0)
    assert len(polls) == 4                    # poll 3 quiet, poll 4 confirms the same count
    assert r == {"logs": {"settled": True, "settle_wait_s": 15.0}}


def test_storage_wait_hits_the_limit_and_reads_anyway():
    clk = _Clock()
    r = ingest.wait_settled(lambda ts: {t: (2, 30) for t in ts}, ["logs", "spans"], clock=clk, sleep=clk.sleep,
                            poll_s=5.0, max_s=20.0)
    for t in ("logs", "spans"):
        assert r[t]["settled"] is False and r[t]["settle_wait_s"] == 20.0
        assert r[t]["settle_note"] == "not settled after 20 s"


def test_storage_settle_records_a_failed_reading_and_skips_the_fake_env():
    def bad(ts):
        raise RuntimeError("index stats HTTP 503")
    r = ingest.storage_settle({"kind": "eks"}, "os", ["logs"], {"settle_max_s": 1}, read=bad)
    assert r["logs"]["settled"] is False and r["logs"]["settle_note"].startswith("not measured")
    assert ingest.storage_settle({"kind": "fake"}, "os", ["logs"], {}) == {}


# ------------------------------------------------------------------------------------------------ D-94 open loop
@pytest.fixture(scope="module")
def rc():
    cat = catalog.load()
    return cat, render.RenderContext(cat.params, render.Pools(cat.params["pools"], fake.make_pools(cat.params)),
                                     {"os_logs": "l", "os_spans": "s", "os_qlogs": "q", "os_qlogs_tpl": "qt",
                                      "clickhouse_database": "d"}, ranks=query_ranks(cat))


def test_open_loop_builder_never_repeats_a_window_within_a_step(rc):
    cat, r = rc
    ctx = SimpleNamespace(cat=cat, round=1)
    items = common.poisson_items(ctx, {"QB1": 1.0}, 100.0, 4.0, 0.0, r, "s1", 7)
    assert len(items) >= 200
    wins = [(it.lit["t0"], it.lit["t1"]) for it in items[:200]]
    assert len(set(wins)) == 200
    assert all(isinstance(it.shift_s, int) and it.shift_s >= 1 for it in items)
    # the same seed gives the same sequence (both engines)
    again = common.poisson_items(ctx, {"QB1": 1.0}, 100.0, 4.0, 0.0, r, "s1", 7)
    assert [(a.lit, a.shift_s) for a in again] == [(b.lit, b.shift_s) for b in items]


def test_shift_index_moves_the_end_and_keeps_the_grid_offset(rc):
    cat, r = rc
    q = cat.get("QB1")
    offs = [render.parse_duration(o) for o in cat.params["windows"][q.window]["offsets"]]
    for n in (0, 5, 12, 13, 200):
        lit = render.literals(q, 1, n, "sweep", r, shift_index=n)
        grid = render.literals(q, 1, n, "sweep", r)           # no shift: the unshifted grid window
        g1 = render.parse_ts(grid["t1"])
        assert g1 == r.dataset_end - offs[n % len(offs)]
        assert g1 - render.parse_ts(lit["t1"]) == 1 + n // len(offs) == render.window_shift_s(q, n, r)
        # literal_key still identifies the rendered values; pool elements are unchanged by the shift
        assert {k: v for k, v in lit.items() if k not in ("t0", "t1", "t0_m5")} == \
            {k: v for k, v in grid.items() if k not in ("t0", "t1", "t0_m5")}


def test_dashboard_builder_never_repeats_a_window_within_a_step(rc):
    cat, r = rc
    ctx = SimpleNamespace(cat=cat, round=1, scale=lambda x: x, seed=lambda *a: 3)
    items, _ = load._dash_items(ctx, 10, {"dashboards": ["D-OPS"], "refresh_s": 30, "warmup_s": 60,
                                          "measure_s": 1200}, r)
    by = {}
    for it in sorted(items, key=lambda x: x.i):
        by.setdefault(it.qid, []).append((it.lit["t0"], it.lit["t1"]))
    assert by
    for qid, w in by.items():
        head = w[:200]
        assert len(set(head)) == len(head), qid
    assert all(it.shift_s is not None for it in items)


def test_alert_evaluation_keeps_its_pinned_window(rc):
    cat, r = rc
    q = cat.get("QB1")
    t1 = r.dataset_end - 3600 + 17
    a = render.literals(q, 1, 4, "sweep", r, window="15m", t1_epoch=t1)
    b = render.literals(q, 1, 4, "sweep", r, window="15m", t1_epoch=t1, shift_index=4)
    assert a == b and render.parse_ts(a["t1"]) == t1


@pytest.fixture(scope="module")
def fake_run(tmp_path_factory):
    os.environ["OBENCH_BOOT"] = "200"
    runs = str(tmp_path_factory.mktemp("runs"))
    only = "TC-ING-01,TC-STO-01,TC-SER-01,TC-CON-01,TC-DSH-01,TC-ALR-01"   # TC-CON-01 takes its estimate from TC-SER-01
    rc_ = cli.main(["run", "--plan", os.path.join(catalog.REPO_ROOT, "plans", "smoke-S.yaml"), "--env", "fake",
                    "--runs", runs, "--run-id", "rev3", "--only", only, "--round", "1"])
    return rc_, runs


def _units(runs):
    import json
    out = {}
    for p in glob.glob(os.path.join(runs, "**", "result.json"), recursive=True):
        d = os.path.dirname(p)
        with open(p) as f:
            res = json.load(f)
        out[d] = res
    return out


def test_open_loop_results_and_records_carry_the_shift(fake_run):
    rc_, runs = fake_run
    assert rc_ == 0
    units = _units(runs)
    seen = {"sweep": 0, "dash": 0, "alert": 0}
    for d, res in units.items():
        rp = os.path.join(d, "requests.parquet")
        if not os.path.exists(rp):
            continue
        rows = pq.read_table(rp).to_pylist()
        purposes = {x["purpose"] for x in rows}
        if purposes & {"sweep", "dash"}:
            assert res.get("window_shift") == "per-request", d
            ol = [x for x in rows if x["purpose"] in ("sweep", "dash")]
            assert ol and all(isinstance(x["shift_s"], int) and x["shift_s"] >= 1 for x in ol)
            for p_ in ("sweep", "dash"):
                seen[p_] += sum(1 for x in ol if x["purpose"] == p_)
        if "alert" in purposes:
            al = [x for x in rows if x["purpose"] == "alert"]
            assert all(x["shift_s"] == 0 for x in al)
            assert "window_shift" not in res
            seen["alert"] += len(al)
    assert all(seen.values()), seen
    assert {"sweep", "dashboard", "hold", "peak"} <= WINDOW_SHIFT_TYPES and "alerts" not in WINDOW_SHIFT_TYPES


def test_fake_storage_has_no_settle_wait(fake_run):
    rc_, runs = fake_run
    sto = [r for r in _units(runs).values() if isinstance(r.get("targets"), dict) and
           any(isinstance(v, dict) and "bytes_per_row" in v for v in r["targets"].values())]
    assert sto and all("settle_wait_s" not in v for r in sto for v in r["targets"].values())


def test_concurrent_os_load_finds_each_targets_index(tmp_path, monkeypatch):
    """The concurrent OS-OPT load maps every target to its index (loaders.targets.OS_KEY) for its records, its
    ambiguous requests, the after-load step and the refresh."""
    from obench import loaders, tuning
    from obench.backends import ppl
    from obench.loaders import multi
    calls = []
    monkeypatch.setattr(loaders, "ensure_targets", lambda env, s, t: None)
    monkeypatch.setattr(multi, "load_path", lambda env, ds, s, ls: {"conc": 2, "bulk_mb": 5, "prebuilt": None,
                                                                      "path": "parquet"})
    monkeypatch.setattr(multi, "rows_by_file", lambda ds: {})
    monkeypatch.setattr(ingest, "files_for", lambda ds, sig: [sig + ".parquet"])
    monkeypatch.setattr(multi, "run", lambda *a, **k: {
        "workers": [{"per_file": [{"ambiguous": [{"n": 1}], "index": "obench-logs-r1", "file": "f"}]}],
        "rc": {"cli-a": 0}, "clients": 1})
    monkeypatch.setattr(multi, "_records", lambda out, s: [{"index": "obench-logs-r1", "t": 5.0, "docs": 10,
                                                             "code": 200}])
    monkeypatch.setattr(tuning, "os_after_load", lambda env, idx: calls.append(("after", idx)))
    monkeypatch.setattr(ingest, "queryable", lambda env, s, ds, ends: {})

    class _Http:
        def json(self, method, path, timeout_s=None):
            calls.append((method, path))
            return 200, {}
    monkeypatch.setattr(ppl, "os_http", lambda env: _Http())
    per = ingest._load_concurrent({"load": "r1"}, "os", {}, ["logs"], str(tmp_path), {})
    assert per["logs"]["rows"] == 10 and per["logs"]["ambiguous_requests"] == 1
    assert calls == [("after", "obench-logs-r1"), ("POST", "/obench-logs-r1/_refresh")]
