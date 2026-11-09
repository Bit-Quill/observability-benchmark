# SPDX-License-Identifier: Apache-2.0
"""Open-loop dispatch: simultaneous requests (dashboard panels, alert rules with the same phase) start on time.

Each test runs the real-clock scheduler (drivers.common._threaded) against a backend whose request preparation is CPU
work under the interpreter lock (like SigV4 signing), with a background thread doing Python work (like the telemetry
poller). The G-06 limit is 5 ms of scheduler lateness at p99; these tests hold the dispatcher to it."""
import json
import sys
import threading
import time
from types import SimpleNamespace

import numpy as np

from obench.backends.base import Result
from obench.backends.chhttp import ChBackend
from obench.backends.ppl import OsHttp, PplBackend
from obench.clock import RealClock
from obench.drivers import common
from obench.drivers.common import Item, _peak_in_window, _peak_waiting, prepare_leads, run_open_loop
from obench.rundir import Requests

G06_LIMIT_MS = 5.0


def _busy(ms):
    end = time.perf_counter() + ms / 1000.0
    x = 0
    while time.perf_counter() < end:
        x += 1
    return x


class SigningBackend:
    """prepare() burns CPU like request signing; fire() starts the clock and 'sends' for send_ms."""
    system, lang = "os", "ppl"

    def __init__(self, prep_ms=2.0, send_ms=20.0, with_prepare=True):
        self.prep_ms, self.send_ms = prep_ms, send_ms
        if not with_prepare:
            self.prepare = None

    def _res(self, t0):
        time.sleep(self.send_ms / 1000.0)
        return Result(status="ok", t_start_ns=t0, t_end_ns=time.monotonic_ns(), columns=[], rows=None, n_rows=0,
                      n_bytes=0, http_status=200, error=None, server_query_id=None)

    def prepare(self, text, *, timeout_s, query_id, capture=True):
        _busy(self.prep_ms)
        return lambda: self._res(time.monotonic_ns())

    def execute(self, text, *, timeout_s, query_id, capture=True):
        _busy(self.prep_ms)                    # the old path: preparation inside the timed send
        return self._res(time.monotonic_ns())


def _ctx():
    q = SimpleNamespace(id="P", text=lambda s, l: "SELECT 1", macros={})
    seq = [0]

    def qid_for(qid, purpose, lk, i=None):
        seq[0] += 1
        return "%s:%s:%d" % (qid, purpose, seq[0])
    return SimpleNamespace(clock=RealClock(), cat=SimpleNamespace(get=lambda qid: q), qid_for=qid_for,
                           rq=Requests("cli-a"))


def _lateness(be, items, workers=64, duration=1.0, noise=True):
    stop = threading.Event()

    def background():          # Python work in another thread, like the 1 s telemetry poller parsing JSON
        while not stop.is_set():
            _busy(3)
            time.sleep(0.001)
    th = threading.Thread(target=background, daemon=True)
    if noise:
        th.start()
    ctx = _ctx()
    try:
        info = run_open_loop(ctx, be, items, 5.0, workers, duration)
    finally:
        stop.set()
    rows = ctx.rq.rows
    lag = [(r["t_start_ns"] - r["t_sched_ns"]) / 1e6 for r in rows]
    return lag, info


def _panels(n_refresh=4, panels=12, period=0.2):
    return [Item(t=0.1 + k * period, qid="P", lit={}, purpose="dash", step="u", stream="d.u%d.r%d" % (p, k))
            for k in range(n_refresh) for p in range(panels)]


def test_simultaneous_panels_start_on_time():
    lag, info = _lateness(SigningBackend(prep_ms=2.0), _panels())
    assert len(lag) == 48 and info["completed"] == 48
    assert float(np.percentile(lag, 99)) < G06_LIMIT_MS, sorted(lag)[-5:]
    assert min(lag) >= 0.0


def test_old_dispatch_shape_would_fail_g06():
    """Sensitivity: when preparation happens inside the timed send (backend without prepare), the 12 simultaneous
    panels queue behind each other and the last one starts about 12 x 2 ms late."""
    lag, _ = _lateness(SigningBackend(prep_ms=2.0, with_prepare=False), _panels())
    assert float(np.percentile(lag, 99)) > 2 * G06_LIMIT_MS


def test_alert_rules_with_shared_phase_start_on_time():
    # 40 rules, 4 phases (10 rules each share a phase), 3 evaluations each
    items = [Item(t=0.05 + (r % 4) * 0.01 + e * 0.3, qid="P", lit={}, purpose="alert", step="n40",
                  stream="rule%d" % r) for r in range(40) for e in range(3)]
    items.sort(key=lambda x: x.t)
    lag, _ = _lateness(SigningBackend(prep_ms=1.0), items)
    assert float(np.percentile(lag, 99)) < G06_LIMIT_MS, sorted(lag)[-5:]


def test_worker_cap_still_limits_in_flight():
    items = [Item(t=0.05, qid="P", lit={}, step="s") for _ in range(10)]
    lag, info = _lateness(SigningBackend(prep_ms=0.1, send_ms=100), items, workers=2, duration=0.8, noise=False)
    assert info["max_inflight"] == 2
    assert max(lag) > 300           # the queueing in the client is measured, not hidden


def test_switch_interval_restored():
    before = sys.getswitchinterval()
    _lateness(SigningBackend(prep_ms=0.1, send_ms=1), _panels(1, 2), noise=False, duration=0.2)
    assert sys.getswitchinterval() == before
    with common._FastSwitch():
        with common._FastSwitch():
            assert sys.getswitchinterval() <= common.FAST_SWITCH_S
        assert sys.getswitchinterval() <= common.FAST_SWITCH_S
    assert sys.getswitchinterval() == before


def test_peak_in_window():
    assert _peak_in_window([0, 0, 0, 0.5, 0.51, 1.0], 0.02) == 3
    assert _peak_in_window([0.0, 0.1, 0.2], 0.02) == 1


def test_prepare_leads_cover_the_burst():
    offs = [0.0] * 12 + [1.0]
    leads = prepare_leads(offs, prep_s=0.002)
    # the first panel of a burst of 12 waits for the 11 after it to be prepared too
    assert abs(leads[0] - (0.02 + 2 * 0.002 * 12)) < 1e-9 and abs(leads[11] - (0.02 + 2 * 0.002)) < 1e-9
    assert abs(leads[12] - (0.02 + 2 * 0.002)) < 1e-9
    assert max(prepare_leads([0.0] * 10000, prep_s=0.01)) == common.PREPARE_LEAD_MAX_S
    assert _peak_waiting(offs, leads) == 12


class _Resp:
    def __init__(self, status, content, headers=None):
        self.status_code, self.content, self.headers = status, content, headers or {}


class _Session:
    def __init__(self, resp):
        self.resp, self.sent = resp, []

    def prepare_request(self, req):
        return req.prepare()

    def send(self, prep, timeout=None, verify=None):
        self.sent.append((prep, verify))
        return self.resp


def test_ppl_prepare_signs_at_fire():
    """D-79: prepare() only encodes; fire() signs and then starts the send clock (signing is not timed)."""
    signed = []
    s = _Session(_Resp(200, b'{"schema":[{"name":"n"}],"datarows":[[1]]}'))
    http = OsHttp("vpc-x.us-west-2.es.amazonaws.com", "us-west-2", session=s,
                  signer=lambda m, u, b, h: signed.append(time.monotonic_ns()) or dict(h, Authorization="sig"))
    fire = PplBackend({}, http=http).prepare("source=x | stats count() as n", timeout_s=5, query_id="q1")
    assert not signed and not s.sent                    # encoded only: nothing signed, nothing sent
    r = fire()
    assert len(signed) == 1
    assert r.status == "ok" and r.rows == [[1]] and r.n_rows == 1 and r.t_start_ns > signed[0]
    p = s.sent[0][0]
    assert json.loads(p.body) == {"query": "source=x | stats count() as n"} and p.headers["X-Opaque-Id"] == "q1"
    assert p.headers["Authorization"] == "sig"


def test_ppl_request_waiting_over_5_min_is_signed_fresh():
    """D-79 (r1-TC-CON-04-os, 403 Signature expired): a request prepared at t=0 that gets its in-flight slot after
    301 s is signed at 301 s, not at 0 s. The signer stamps the signature with its own clock, like SigV4's X-Amz-Date."""
    now = [0.0]
    s = _Session(_Resp(200, b'{"schema":[{"name":"n"}],"datarows":[[1]]}'))
    http = OsHttp("vpc-x.us-west-2.es.amazonaws.com", "us-west-2", session=s,
                  signer=lambda m, u, b, h: dict(h, **{"X-Amz-Date": "%.0f" % now[0]}))
    fire = PplBackend({}, http=http).prepare("source=x | stats count() as n", timeout_s=5, query_id="q1")
    now[0] = 301.0                                      # the wait for a free in-flight slot (backpressure)
    assert fire().status == "ok"
    assert s.sent[0][0].headers["X-Amz-Date"] == "301"  # signed after the wait: still valid on arrival
    now[0] = 302.0
    assert fire().status == "ok" and s.sent[1][0].headers["X-Amz-Date"] == "302"   # every send signs anew


def test_real_sigv4_date_is_the_fire_time(monkeypatch):
    """The real botocore SigV4 path: X-Amz-Date is taken when fire() runs, 301 s after prepare()."""
    pytest = __import__("pytest")
    auth = pytest.importorskip("botocore.auth")
    from botocore.credentials import Credentials
    import datetime as _dt
    t = [_dt.datetime(2026, 11, 8, 21, 0, 0)]

    class _DT(_dt.datetime):
        @classmethod
        def utcnow(cls):
            return t[0]

        @classmethod
        def now(cls, tz=None):
            return t[0].replace(tzinfo=tz) if tz else t[0]
    monkeypatch.setattr(auth.datetime, "datetime", _DT)
    s = _Session(_Resp(200, b'{"schema":[{"name":"n"}],"datarows":[[1]]}'))
    http = OsHttp("vpc-x.us-west-2.es.amazonaws.com", "us-west-2", session=s, credentials=Credentials("AKIDTEST",
                                                                                                         "secret"))
    fire = PplBackend({}, http=http).prepare("source=x | stats count() as n", timeout_s=5, query_id="q1")
    t[0] = t[0] + _dt.timedelta(seconds=301)
    assert fire().status == "ok"
    h = s.sent[0][0].headers
    assert h["X-Amz-Date"] == "20261108T210501Z" and "AKIDTEST/20261108/us-west-2/es/aws4_request" in h["Authorization"]


def test_open_loop_signs_after_the_slot_is_taken():
    """Through the open-loop driver: with one in-flight slot and a 300 ms answer, the second request (scheduled
    together with the first) waits for the slot and is signed only after the first answer returned."""
    signed, ends = [], []

    class _Slow(_Session):
        def send(self, prep, timeout=None, verify=None):
            time.sleep(0.3)
            ends.append(time.monotonic_ns())
            return super().send(prep, timeout, verify)
    s = _Slow(_Resp(200, b'{"schema":[{"name":"n"}],"datarows":[[1]]}'))
    http = OsHttp("vpc-x.us-west-2.es.amazonaws.com", "us-west-2", session=s,
                  signer=lambda m, u, b, h: signed.append(time.monotonic_ns()) or dict(h))
    be = PplBackend({}, http=http)
    be.system, be.lang = "os", "ppl"
    items = [Item(t=0.05, qid="P", lit={}, step="s") for _ in range(2)]
    ctx = _ctx()
    info = run_open_loop(ctx, be, items, 5.0, 1, 0.8)
    assert info["completed"] == 2 and info["max_inflight"] == 1
    assert len(signed) == 2 and signed[1] >= ends[0]   # the waiting request was signed after the slot freed
    assert max(info["slot_wait_ms"]) > 250             # and it did wait for the slot


def test_ch_prepare_builds_before_fire(env):
    env["ch"]["password"] = "pw"
    b = ChBackend(env)
    s = _Session(_Resp(200, b'{"meta":[{"name":"x"}],"data":[[1]]}', {"X-ClickHouse-Query-Id": "q9"}))
    b.http.s = s
    fire = b.prepare("SELECT 1 AS x", timeout_s=2.5, query_id="q9")
    assert not s.sent
    r = fire()
    assert r.status == "ok" and r.server_query_id == "q9" and r.n_rows == 1
    prep, verify = s.sent[0]
    assert "query_id=q9" in prep.url and "max_execution_time=3" in prep.url and "database=obench_r1" in prep.url
    assert prep.headers["X-ClickHouse-Key"] == "pw" and verify == "/opt/obench/tls/ca.pem"
    assert prep.body == b"SELECT 1 AS x"


def test_warmup_stall_does_not_count_as_client_lag():
    """D-82: a stall in the warm-up (the client's timers woke late there) is kept apart: the step's scheduling lag
    is that of the measured requests, which G-06 and the D-77 client-limit check both judge."""
    class _LateWarmupClock(RealClock):
        """Request timers due in the first 0.195 s (the warm-up) wake 30 ms late; the dispatcher is not delayed."""
        start = None

        def wait_until_ns(self, t):
            super().wait_until_ns(t)
            if self.start is None:
                self.start = t
            if threading.current_thread() is not threading.main_thread() and t - self.start < 195_000_000:
                time.sleep(0.03)
    items = [Item(t=0.05 + 0.01 * k, qid="P", lit={}, purpose="warmup" if k < 20 else "hot", step="s")
             for k in range(40)]
    ctx = _ctx()
    ctx.clock = _LateWarmupClock()
    info = run_open_loop(ctx, SigningBackend(prep_ms=0.1, send_ms=1), items, 5.0, 64, 0.6)
    assert len(info["sched_lag_ms"]) == 20 and len(info["sched_lag_warmup_ms"]) == 20
    assert sorted(info["sched_lag_warmup_ms"])[10] > 20.0          # the warm-up was late
    assert float(np.percentile(info["sched_lag_ms"], 99)) < G06_LIMIT_MS
