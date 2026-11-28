# SPDX-License-Identifier: Apache-2.0
"""D-381: the scratch logs of a throughput unit (TC-CON-05, an ingesting TC-HOLD-01) never resolve to the measured
logs index, also on a logs layout with its own name; the drop refuses the measured name."""
import pytest

from obench import oslayout
from obench.drivers import throughput
from obench.env import names
from obench.loaders import os_bulk

BASE = {"os_attr_layout": "typed", "round": 1, "kind": "aws",
        "round_targets": {"1": {"os_logs": "obench-logs-r1", "os_spans": "obench-spans-r1",
                                "clickhouse_database": "obench_r1"}}}


@pytest.mark.parametrize("layout", ["ch-exact-np", "ch-exact", "daily"])
def test_a_named_layout_writes_the_scratch_name(layout):
    env = dict(BASE, os_logs_layout={"layout": layout, "name": "w1-final-logs"})
    assert names(env)["os_logs"] == "w1-final-logs"
    e = throughput._scratch_env(env, 25)
    assert names(e)["os_logs"] == "w1-final-logs-tp25" and oslayout.of(e) == layout
    assert names(e)["ch_database"] == "obench_r1_tp25"
    assert env["os_logs_layout"]["name"] == "w1-final-logs"         # the run's env is not changed


def test_the_single_layout_is_unchanged():
    e = throughput._scratch_env(dict(BASE), 125)
    assert names(e)["os_logs"] == "obench-logs-r1-tp125" and "os_logs_layout" not in e


class Http:
    def __init__(self):
        self.calls = []

    def json(self, m, p, b=None, **k):
        self.calls.append((m, p))
        return 200, {}


def test_the_drop_deletes_the_scratch_index_only(monkeypatch):
    o = Http()
    monkeypatch.setattr(os_bulk, "os_http", lambda env: o)
    env = dict(BASE, os_logs_layout={"layout": "ch-exact-np", "name": "w1-final-logs"})
    throughput._drop_scratch(throughput._scratch_env(env, 25), env, "os")
    assert ("DELETE", "/w1-final-logs-tp25") in o.calls
    assert not any(p.rstrip("/").endswith("/w1-final-logs") for _, p in o.calls)
    with pytest.raises(RuntimeError, match="refusing to drop w1-final-logs"):
        throughput._drop_scratch(env, env, "os")
    assert ("DELETE", "/w1-final-logs") not in o.calls
