# SPDX-License-Identifier: Apache-2.0
"""D-111: the TC-CON-05 ingest shortfall cause and the steps measured while a stream sender was down."""
from __future__ import annotations

from obench.drivers.throughput import STALLED, _sender_down, shortfall_cause

# ---- the shortfall cause (task 4); the numbers are those of a measured TC-CON-05 level 75 failure
F54 = {"procs": 8, "inflight_per_sender": 4, "slot_waits": 3, "slot_wait_ms_max": 5.6, "late_batches": 0,
       "sender_cpu_pct_mean": 2.6, "batches": 6233, "rows": 11362759, "rows_per_s": 14582.26, "seconds": 6863.6,
       "errors": 0, "rejected": 0, "error": "stream process ended without stats (exit code None)"}


def test_f54_cause_is_client_not_system():
    """Fails on the code before D-111, which read 'system: every in-flight bulk slot was busy'."""
    c = shortfall_cause(F54, ["L75-10%"])
    assert c["cause"] == STALLED and not c["by_rule"]


def test_free_slots_under_share_is_client():
    ist = {k: v for k, v in F54.items() if k != "error"}
    c = shortfall_cause(ist, ["L75-10%"])
    assert c["cause"].startswith("client: senders under their share") and not c["by_rule"]
    # many waits: still the server's limit, as before
    c = shortfall_cause(dict(ist, slot_waits=900), ["L75-10%"])
    assert c["by_rule"] and c["cause"].startswith("system: every in-flight")


def test_sender_down_windows():
    ist = {"senders_down": [[100.0, 200.0, 3]]}
    assert _sender_down(ist, 150, 400) and _sender_down(ist, 0, 100) and not _sender_down(ist, 201, 300)
    assert not _sender_down({}, 0, 1)
