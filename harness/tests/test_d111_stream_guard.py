# SPDX-License-Identifier: Apache-2.0
"""D-111: stream sender liveness guard, bulk deadlines and stop() of every sender.

The senders are real spawned processes running tests/stream_fakes.FakeSender (no network); each test takes seconds."""
from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from obench.loaders.stream import Stream, StreamStalled, _tb_top

FAKE = "stream_fakes:FakeSender"


def _env(**kw):
    e = {"stream_class": FAKE, "stream_stall_s": 3.0, "stream_bulk_deadline_s": 1.0, "stream_procs": 2,
         "stream_no_verify": True, "os_attr_layout": "typed"}
    e.update(kw)
    return e


def _until(pred, limit=15.0):
    end = time.time() + limit
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.1)
    return False


def _rows_of(ist, t0):
    return sum(x[1] for x in ist["log"] if x[0] >= t0)


def test_healthy_senders_no_stall_no_files(tmp_path):
    st = Stream(_env(stream_stall_s=5.0), "os", batch_s=0.1)
    st.start("logs", 200.0, str(tmp_path))
    time.sleep(2.5)
    ist = st.stop()
    assert not ist.get("error") and ist["stalls"] == [] and ist["senders_down"] == [] and ist["restarts"] == 0
    assert ist["child_errors"] == [] and ist["deadline_errors"] == 0 and ist["errors"] == 0
    assert ist["rows"] > 0 and ist["procs"] == 2
    # both senders delivered (two id ranges, each about half of the rate)
    assert len(ist["log"]) >= 2 * 10
    assert not list(tmp_path.glob("*.traceback.txt")) and not list(tmp_path.glob(".stream-*"))


def test_blocked_sender_detected_dumped_restarted(tmp_path):
    st = Stream(_env(fake_hang={"1": "send_first"}), "os", batch_s=0.1)
    st.start("logs", 200.0, str(tmp_path))
    try:
        assert _until(lambda: any(c["gen"] == 1 for c in st._procs)), "stalled sender not restarted"
        assert _until(lambda: st._prog_arr[1 * 5 + 1] > 5), "restarted sender sends no bulk"
        st.check()                                      # one stall is recovered: the level goes on
        t_after = time.time()
        time.sleep(1.0)
    finally:
        ist = st.stop()
    assert not ist.get("error")
    (ev,) = ist["stalls"]
    assert ev["child"] == 1 and ev["gen"] == 0 and ev["no_first_batch"] and ev["restarted"]
    tb = Path(ev["traceback"]).read_text()
    assert "stream_fakes.py" in tb and "_send" in tb             # the stack of the post that never answered
    assert "stream_fakes.py" in ev["traceback_top"] or "stream.py" in ev["traceback_top"]
    assert ist["restarts"] == 1
    (down,) = ist["senders_down"]
    assert down[2] == 1 and down[0] < down[1] < t_after          # closed by the restarted sender's first answer
    assert [e["recovered"] for e in ist["child_errors"]] == [True]
    assert _rows_of(ist, t_after) > 0
    # the restart writes the upper half of its own id range
    first = {c["k"]: c["first_id"] for c in st._procs if c["gen"] == 0}
    again = next(c["first_id"] for c in st._procs if c["gen"] == 1)
    from obench.loaders.stream import PROC_ID_SPAN
    assert again - first[1] == PROC_ID_SPAN // 2


def test_second_stall_fails_fast_naming_sender(tmp_path):
    st = Stream(_env(fake_hang={"1": "send_always"}), "os", batch_s=0.1)
    t0 = time.time()
    st.start("logs", 200.0, str(tmp_path))
    try:
        assert _until(lambda: st._fail is not None), "second stall not detected"
        assert time.time() - t0 < 15
        with pytest.raises(StreamStalled) as ei:
            st.check()
        msg = str(ei.value)
        assert "stream sender 1 stalled again" in msg and "traceback top:" in msg and "stream_fakes.py" in msg
    finally:
        ist = st.stop()
    assert ist["error"].startswith("stream sender 1 stalled again")
    assert [(e["child"], e["gen"], e["recovered"]) for e in ist["child_errors"]] == [(1, 0, False), (1, 1, False)]
    assert all(Path(e["traceback"]).exists() for e in ist["stalls"])
    assert ist["senders_down"][0][2] == 1 and ist["senders_down"][0][1] >= ist["senders_down"][0][0]


def test_step_check_ends_level(tmp_path):
    from obench.drivers.load import _one_step

    def boom():
        raise StreamStalled("stream sender 3 stalled again")
    with pytest.raises(StreamStalled):
        _one_step(SimpleNamespace(stream_check=boom), None, {}, 1.0, {}, None, "L75-10%")


def test_stop_collects_every_error_and_kills_leftovers(tmp_path):
    env = _env(stream_procs=3, stream_stall_s=600.0, stream_stop_join_s=1.0,
               fake_hang={"0": "main_always", "2": "main_always"})
    st = Stream(env, "os", batch_s=0.1)
    st.start("logs", 300.0, str(tmp_path))
    time.sleep(2.0)
    ist = st.stop()
    errs = {e["child"]: e for e in ist["child_errors"]}
    assert sorted(errs) == [0, 2]                                   # both, not only the last
    for k in (0, 2):
        assert "did not end within" in errs[k]["error"] and errs[k]["exitcode"] is not None
        assert "sender %d:" % k in ist["error"]
        assert Path(errs[k]["traceback"]).exists() and "stream_fakes.py" in Path(errs[k]["traceback"]).read_text()
    assert all(not c["proc"].is_alive() for c in st._procs)
    assert sorted(d[2] for d in ist["senders_down"]) == [0, 2]
    assert ist["rows"] > 0                                          # sender 1's rows are kept


def test_bulk_deadline_frees_slot(tmp_path):
    from stream_fakes import FakeSender
    st = FakeSender(_env(stream_bulk_deadline_s=0.5, fake_hang={"0": "slow_first"}), "os", batch_s=0.1)
    st.stats["log"] = []
    st._stop = threading.Event()
    th = threading.Thread(target=st._loop, args=(100.0,))
    th.start()
    time.sleep(1.5)
    st._stop.set()
    th.join(10)
    assert not th.is_alive()
    assert st.stats["deadline_errors"] == 1 and st.stats["errors"] == 1
    assert st.stats["batches"] > 5                                  # the other slots kept sending
    assert _until(lambda: st.stats["late_answers"] == 1, 5)


def test_bulk_failed_at_its_deadline_before_it_was_sent_is_not_sent(tmp_path):
    # 8 hung bulks hold every pool thread, so the next bulks wait in the queue past their deadline and are counted
    # failed. Only the 8 bulks that were sent may answer late; a bulk counted failed before it was sent is never sent.
    from stream_fakes import FakeSender
    st = FakeSender(_env(stream_bulk_deadline_s=0.5, stream_inflight=4, fake_hang={"0": "hang_8"}), "os",
                    batch_s=0.1)
    st.stats["log"] = []
    st._stop = threading.Event()
    th = threading.Thread(target=st._loop, args=(100.0,))
    th.start()
    time.sleep(3.0)
    st._stop.set()
    th.join(10)
    assert _until(lambda: st.stats["late_answers"] >= 8, 5)
    assert st.stats["late_answers"] == 8


def test_tb_top():
    text = ('Thread 0x01 (most recent call first):\n  File "/x/stream_fakes.py", line 40 in _send\n'
            '  File "/x/thread.py", line 1 in run\n\nCurrent thread 0x02 (most recent call first):\n'
            '  File "/x/stream.py", line 9 in _loop_inner\n')
    assert _tb_top(text) == 'File "/x/stream_fakes.py", line 40 in _send | File "/x/stream.py", line 9 in _loop_inner'
    assert _tb_top("") == "no traceback written"
