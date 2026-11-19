# SPDX-License-Identifier: Apache-2.0
"""Stream senders without a network for the D-111 tests (loaded by the sender processes through env `stream_class`).

env `fake_hang` maps a sender slot ("0", "1", ...) to how it misbehaves:
  send_first   every bulk of its first process never answers; its restart is healthy
  send_always  every bulk never answers, also after the restart
  main_always  the send loop blocks before its first bulk and ignores the stop
  slow_first   the first bulk of the process answers after 3 s
  hang_8       the first 8 bulks answer after 2 s, enough to fill a pool of 2 x 4 threads
"""
from __future__ import annotations

import time

import pyarrow as pa

from obench.loaders.stream import BATCH_BASE, PROC_ID_SPAN, Stream

_TS = pa.timestamp("ns", tz="UTC")


class FakeSender(Stream):
    def _mode(self):
        return (self.env.get("fake_hang") or {}).get(str(self._slot))

    def _gen(self):
        return 1 if (self._next_id - BATCH_BASE) % PROC_ID_SPAN >= PROC_ID_SPAN // 2 else 0

    def _rows(self):
        if self._mode() == "main_always":
            while True:
                time.sleep(3600)
        b = pa.RecordBatch.from_pydict({"timestamp": pa.array([0] * 1000, _TS), "observed_timestamp":
                                        pa.array([0] * 1000, _TS), "trace_id": pa.array([""] * 1000),
                                        "body": pa.array(["x"] * 1000)})
        while True:
            yield b

    def _send(self, docs_):
        m = self._mode()
        if m == "send_always" or (m == "send_first" and self._gen() == 0):
            time.sleep(3600)
        if m == "slow_first" and not getattr(self, "_slowed", False):
            self._slowed = True
            time.sleep(3.0)
        if m == "hang_8":
            with self._lock:
                self._sends = getattr(self, "_sends", 0) + 1
                n = self._sends
            if n <= 8:
                time.sleep(2.0)
        time.sleep(0.01)
        with self._lock:
            self.stats["batch_ms"].append(10.0)
        return True, False
