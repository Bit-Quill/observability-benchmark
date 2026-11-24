# SPDX-License-Identifier: Apache-2.0
"""HTTP connection pools of the engine clients and per-request connection telemetry.

The default `requests` adapter keeps at most 10 connections per host. A driver process with more requests in flight
than that opens a new connection (TCP and TLS handshake) for every request beyond the pool, inside the timed window,
and closes it afterwards. `ensure(session, inflight, hosts)` sizes the session's pool to the process's in-flight cap
per host, so a request finds a pooled connection once the pool is warm.

`TimedHTTPSConnection` (urllib3's connection class, installed through `PoolAdapter`) records on the calling thread
whether a request opened a connection and how long `connect()` took (TCP connect plus TLS handshake). `begin()` before
a send and `end()` after it read the record; backends attach it to the Result (`new_conn`, `connect_ms`). The latency
clock is unchanged: a connection opened inside a request stays inside its latency.

`replay(...)` is the same pool rule as a model over recorded start and end times, for records that carry no
connection telemetry.
"""
from __future__ import annotations

import http.client
import threading
import time

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError, ReadTimeoutError

from .conninfo import Track

DEFAULT_POOL = 10              # requests' default pool_maxsize (connections kept per host)
_tl = threading.local()


def begin() -> None:
    """Start recording connection opens of the next request on this thread."""
    _tl.n, _tl.ns, _tl.last = 0, 0, (None, None)


def end() -> tuple:
    """-> (opened a connection: bool, connect time ms or None) of the request since begin(); also kept for last()."""
    n = getattr(_tl, "n", None)
    out = (None, None) if n is None else (n > 0, round(_tl.ns / 1e6, 3) if n else None)
    _tl.n, _tl.last = None, out
    return out


def last() -> tuple:
    return getattr(_tl, "last", (None, None))


def transport_error(e: requests.RequestException) -> str:
    """Error text of a request that got no full answer: `timeout: ...` or `connection: ...`. `requests` raises a read
    timeout after the headers as a ConnectionError wrapping urllib3's ReadTimeoutError; that is a timeout too. The
    kind of the failure (transport_kind) is kept for this thread in last_transport()."""
    _tl.transport = transport_kind(e)
    if isinstance(e, requests.Timeout) or any(isinstance(a, ReadTimeoutError) for a in e.args):
        return "timeout: " + str(e)[:300]
    return "connection: " + str(e)[:500]


# D-278: the server closed the connection before any response (http.client raises RemoteDisconnected when the status
# line reads end of file; a reset or a broken pipe while the request was sent or the answer awaited)
CLOSED = (http.client.RemoteDisconnected, ConnectionResetError, ConnectionAbortedError, BrokenPipeError)


def _causes(e) -> list:
    """The exception and every exception it wraps (args, urllib3's `reason`, __cause__, __context__)."""
    seen, todo = [], [e]
    while todo and len(seen) < 32:
        x = todo.pop()
        if not isinstance(x, BaseException) or any(x is y for y in seen):
            continue
        seen.append(x)
        todo += [a for a in x.args if isinstance(a, BaseException)]
        todo += [getattr(x, "reason", None), x.__cause__, x.__context__]
    return seen


def transport_kind(e: BaseException) -> str:
    """D-278: what a request without an answer tells, from the exception the client library raised (never from its
    text): `timeout` (no answer in time: the server may still be applying the request), `connect` (the connection was
    never opened: urllib3's NewConnectionError or ConnectTimeoutError, raised before any byte of the request is
    sent), `closed` (the server closed the connection before any response: CLOSED, as urllib3 wraps them in
    ProtocolError and requests in ConnectionError) or `other` (anything else, such as a TLS error or a response cut
    off after its status line)."""
    xs = _causes(e)
    if any(isinstance(x, (ReadTimeoutError, requests.ReadTimeout)) for x in xs):
        return "timeout"
    if isinstance(e, requests.ConnectTimeout) or any(isinstance(x, (NewConnectionError, ConnectTimeoutError))
                                                     for x in xs):
        return "connect"
    if any(isinstance(x, (requests.Timeout, TimeoutError)) for x in xs):
        return "timeout"
    if any(isinstance(x, CLOSED) for x in xs):
        return "closed"
    return "other"


def last_transport() -> str | None:
    """The transport_kind of this thread's last request that got no answer (None before any)."""
    return getattr(_tl, "transport", None)


def tag(res):
    """Attach the last request's connection record to a Result (returns it)."""
    res.new_conn, res.connect_ms = last()
    return res


def _timed_connect(self, base):
    t0 = time.perf_counter_ns()
    try:
        return base.connect(self)
    finally:
        if getattr(_tl, "n", None) is not None:
            _tl.n += 1
            _tl.ns += time.perf_counter_ns() - t0


class TimedHTTPConnection(Track, HTTPConnection):      # Track: the connection identity (D-279)
    def connect(self):
        return _timed_connect(self, HTTPConnection)


class TimedHTTPSConnection(Track, HTTPSConnection):
    def connect(self):          # TCP connect and the TLS handshake
        return _timed_connect(self, HTTPSConnection)


class _HTTPPool(HTTPConnectionPool):
    ConnectionCls = TimedHTTPConnection


class _HTTPSPool(HTTPSConnectionPool):
    ConnectionCls = TimedHTTPSConnection


class PoolAdapter(HTTPAdapter):
    """HTTPAdapter whose pools use the timed connection classes."""

    def init_poolmanager(self, *a, **kw):
        super().init_poolmanager(*a, **kw)
        self.poolmanager.pool_classes_by_scheme = {"http": _HTTPPool, "https": _HTTPSPool}


def mount(s: requests.Session, maxsize: int = DEFAULT_POOL, hosts: int = 1) -> requests.Session:
    """Mount a PoolAdapter keeping `maxsize` connections per host for `hosts` hosts (at least the default 10)."""
    maxsize, hosts = max(DEFAULT_POOL, int(maxsize)), max(1, int(hosts))
    old = s.adapters.get("https://")
    a = PoolAdapter(pool_connections=hosts, pool_maxsize=maxsize)
    s.mount("https://", a)
    s.mount("http://", a)
    s.obench_pool = (maxsize, hosts)
    if old is not None and old is not a:
        old.close()
    return s


def session(maxsize: int = DEFAULT_POOL, hosts: int = 1) -> requests.Session:
    return mount(requests.Session(), maxsize, hosts)


def ensure(s, inflight: int, hosts: int = 1) -> tuple | None:
    """Grow the session's pool to `inflight` connections per host (never shrinks: re-mounting drops the pooled
    connections). A session that is not a requests.Session (a test double) is left alone. -> (maxsize, hosts)."""
    if not isinstance(s, requests.Session):
        return None
    cur = getattr(s, "obench_pool", None)
    if cur and cur[0] >= int(inflight) and cur[1] >= int(hosts):
        return cur
    mount(s, max(int(inflight), cur[0] if cur else 0), max(int(hosts), cur[1] if cur else 0))
    return s.obench_pool


def replay(reqs: list, pool: int = DEFAULT_POOL) -> list:
    """The pool rule over recorded requests of ONE pool (one driver process, one host): reqs [(t_start, t_end)].
    urllib3 keeps a LIFO queue of `pool` slots; a request takes an idle pooled connection or opens a new one, and a
    finished request returns its connection while fewer than `pool` are pooled, else closes it. Server-side idle
    closes are not modelled. -> [opened a connection] per request, in input order."""
    ev = []
    for k, (s, e) in enumerate(reqs):
        ev.append((s, 1, k))
        ev.append((e, 0, k))             # a request ending at the same instant returns its connection first
    ev.sort()
    empty, idle = pool, 0
    new = [False] * len(reqs)
    for _t, kind, k in ev:
        if kind == 1:
            if idle:
                idle -= 1
            else:
                if empty:
                    empty -= 1
                new[k] = True
        elif idle + empty < pool:
            idle += 1
    return new
