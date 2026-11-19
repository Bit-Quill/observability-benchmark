# SPDX-License-Identifier: Apache-2.0
"""D-94: no serial or validation execution repeats a rendered text already run on that load, and every shifted
window stays inside the data. D-98: windowed pools pick elements valid for the execution's window."""
import os

import pytest

from obench import catalog, cli, render
from obench.backends import fake
from obench.context import query_ranks

OPEN_LOOP = {"sweep", "warmup", "heavy_warm"}       # purposes of open-loop requests (repeat by design)


@pytest.fixture(scope="module")
def texts(tmp_path_factory):
    """Run the serial and validation tests of the headline plan, round 1, on the fake backend, recording every text
    each system was sent with its purpose (TC-CON-01 runs too: TC-ISO-01 takes its rate from it)."""
    seen = []
    orig = fake.FakeBackend.execute

    def rec(self, text, *, timeout_s, query_id, capture=True, **kw):     # kw: raw (D-130, the answer units)
        seen.append((self.system, self.lang, " ".join(text.split()), query_id))
        return orig(self, text, timeout_s=timeout_s, query_id=query_id, capture=capture, **kw)
    fake.FakeBackend.execute = rec
    try:
        os.environ["OBENCH_BOOT"] = "500"
        runs = str(tmp_path_factory.mktemp("runs"))
        only = ",".join(["TC-CAL-01", "TC-VAL-01", "TC-VAL-02", "TC-SER-02", "TC-SER-01", "TC-AA-01", "TC-SER-04",
                         "TC-SER-05", "TC-CON-01", "TC-WIN-01", "TC-ISO-01"])
        rc = cli.main(["run", "--plan", os.path.join(catalog.REPO_ROOT, "plans", "smoke-S.yaml"), "--env", "fake",
                       "--runs", runs, "--run-id", "uniq1", "--only", only, "--round", "1"])
    finally:
        fake.FakeBackend.execute = orig
    return rc, seen


def test_no_text_repeats_per_load(texts):
    rc, seen = texts
    assert rc == 0
    units = {q.split(":")[0] for _, _, _, q in seen}
    for t in ("TC-VAL-01", "TC-VAL-02", "TC-SER-01", "TC-SER-04", "TC-SER-05", "TC-AA-01", "TC-WIN-01", "TC-ISO-01"):
        assert any(t in u for u in units), t
    first = {}
    dup = []
    for system, lang, text, qid in seen:
        purpose = qid.split(":")[2] if qid.count(":") >= 4 else ""
        unit = qid.split(":")[0]
        if purpose in OPEN_LOOP or "TC-CON-" in unit:
            continue
        key = (system, lang, text)
        if key in first:
            dup.append((first[key], qid))
        else:
            first[key] = qid
    assert not dup, dup[:5]
    # TC-SER-05 sends suite Q to the template-layout index only; TC-SER-04 runs on ClickHouse only
    s5 = [t for s, _, t, q in seen if "TC-SER-05" in q.split(":")[0]]
    assert s5 and all("obench-qlogs-tpl-" in t for t in s5) and all(s == "os" for s, _, _, q in seen
                                                                      if "TC-SER-05" in q.split(":")[0])
    assert all(s == "ch" for s, _, _, q in seen if "TC-SER-04" in q.split(":")[0])


def test_same_text_on_both_systems_for_the_same_execution():
    cat = catalog.load()
    rc = render.RenderContext(cat.params, render.Pools(cat.params["pools"], fake.make_pools(cat.params)),
                              {"os_logs": "l", "os_spans": "s", "os_qlogs": "q", "os_qlogs_tpl": "qt",
                               "clickhouse_database": "d"}, ranks=query_ranks(cat))
    q = cat.get("Q10")
    a = render.literals(q, 1, 3, "hot", rc, block="TC-SER-01")
    b = render.literals(q, 1, 3, "hot", rc, block="TC-SER-01")
    assert a == b and a["t0"] in render.render(q, "os", "ppl", a) and a["t0"] in render.render(q, "ch", "chsql", a)
    c = render.literals(q, 1, 3, "hot", rc)           # no block: the unshifted grid window
    assert c["t1"] != a["t1"]


def test_layout_capacity_every_slot_unique_and_inside_the_data():
    """Every slot of every block, for every catalog query, on every window class: distinct (t0, t1) per window class
    and inside [dataset start, dataset end]."""
    cat = catalog.load()
    params = cat.params
    pools = render.Pools(params["pools"], fake.make_pools(params))
    rc = render.RenderContext(params, pools, {}, ranks=query_ranks(cat))
    layout, slots = render.block_layout(params)
    assert slots == sum(s for _, s in layout.values())
    end, start = rc.dataset_end, rc.dataset_start
    for win, wspec in params["windows"].items():
        offs = [render.parse_duration(o) for o in wspec["offsets"]]
        seen = set()
        for qid, rank in rc.ranks.items():
            q = cat.get(qid)
            for u in range(rank * slots, (rank + 1) * slots, 7):      # every 7th slot keeps the test fast
                k = u % len(offs)
                t0, t1 = render.window_bounds(q, wspec, k, u, rc)
                assert start <= t0 < t1 <= end, (qid, win, u)
                key = (t0, t1)
                assert key not in seen, (qid, win, u)
                seen.add(key)
        # the shift stays within one offset step: never as far as the next window's end (15m: under 15 min)
        if len(offs) > 1:
            assert int(wspec["shift_max_s"]) < min(b - a for a, b in zip(offs, offs[1:])), win


def test_windowed_pools_pick_valid_elements():
    params = catalog.load().params
    doc = {"trace_ids_by_window_offset": {"0d": ["t0a", "t0b"], "2d": ["t2a"]},
           "pods_alive": [{"value": "p-old", "from": "2026-01-01 00:00:00", "to": "2026-01-07 20:00:00"},
                          {"value": "p-new", "from": "2026-01-07 20:00:00", "to": "2026-01-08 00:00:00"}],
           "error_services": [{"value": "always", "from": "2026-01-01 00:00:00", "to": "2026-01-08 00:00:00"},
                              {"value": "burst", "from": "2026-01-07 23:10:00", "to": "2026-01-07 23:25:00"}]}
    p = render.Pools(params["pools"], doc)
    ts = render.parse_ts
    assert p.windowed("trace_id", "2d", 0, 1, "hot") == ["t2a"]
    assert p.windowed("pod", "0m", ts("2026-01-07 23:00:00"), ts("2026-01-07 23:15:00"), "hot") == ["p-new"]
    assert p.windowed("pod", "0m", ts("2026-01-07 19:50:00"), ts("2026-01-07 20:05:00"), "hot") == []
    assert sorted(p.windowed("err_service", "0m", ts("2026-01-07 23:00:00"), ts("2026-01-07 23:15:00"), "hot")) == [
        "always", "burst"]
    assert p.windowed("err_service", "0m", ts("2026-01-07 22:00:00"), ts("2026-01-07 22:15:00"), "hot") == ["always"]
