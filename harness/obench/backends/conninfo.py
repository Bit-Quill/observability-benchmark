# SPDX-License-Identifier: Apache-2.0
"""Connection identity of each HTTP request (D-279): which endpoint address and TCP connection a request used.

A domain endpoint name can resolve to several addresses, and a request that gets no response says nothing about the
connection it was sent on. `Track` (a mixin of the urllib3 connection classes in obench.backends.pool) records, on
the calling thread, for every request it sends:

- `peer`: the remote address and port of the connection ("192.0.2.10:443");
- `lport`: the client's local port of that TCP connection;
- `conn_reused`: false when the connection was opened for this request, true when it carried a request before
  (keep-alive);
- `conn_requests`: how many requests the connection carried before this one;
- `conn_age_s`: the connection's age when this request was handed to it (0 for a connection opened for it).

Capture happens when the request is written to the connection (`request()`), never from the response, so a request
that gets no response carries it too. The addresses are read once per socket (`getpeername`, `getsockname` on the
socket the connection already holds: no DNS lookup, no round trip); each later request on the same socket reads the
cached values. Pooling, keep-alive, timeouts, retries and the bytes sent are unchanged.

The record is thread-local: `begin()` clears it before a send and `last()` reads it after, on the same thread, so it
stays correct when one process has several requests open on different threads. A process's loaders
(obench.loaders.os_bulk) send one request at a time on one thread; the poll thread of obench.telemetry.collect has its
own record. When the address cannot be read (the request went through a proxy, or the socket gives none) the fields
are null and the reason is logged once per process; a load never fails over it.
"""
from __future__ import annotations

import json
import logging
import threading
import time

FIELDS = ("peer", "lport", "conn_reused", "conn_requests", "conn_age_s")
_tl = threading.local()
_warned = set()
log = logging.getLogger("obench.conninfo")


def begin() -> None:
    """Forget this thread's last record (a send that fails before it reaches a connection then records nothing)."""
    _tl.rec = None


def last() -> dict:
    """The connection fields of this thread's last request since begin(); {} when none was written."""
    return getattr(_tl, "rec", None) or {}


def _note(reason: str) -> None:
    if reason not in _warned:
        _warned.add(reason)
        log.warning("connection identity not recorded: %s (D-279; fields left null)", reason)


def _addr(a) -> str | None:
    if isinstance(a, tuple) and len(a) >= 2:
        h = str(a[0])
        return ("[%s]:%s" % (h, a[1])) if ":" in h else "%s:%s" % (h, a[1])
    return None


def _ident(conn, sock) -> tuple:
    """(peer, local port) of a socket, read once and cached on the connection."""
    if getattr(conn, "_ob_sock", None) is sock and hasattr(conn, "_ob_id"):
        return conn._ob_id
    peer = lport = None
    if getattr(conn, "_tunnel_host", None) or getattr(conn, "proxy", None):
        _note("the request went through a proxy, so the socket's peer is the proxy")
    else:
        try:
            peer = _addr(sock.getpeername())
            la = sock.getsockname()
            lport = int(la[1]) if isinstance(la, tuple) and len(la) >= 2 else None
        except (OSError, AttributeError, TypeError, ValueError) as e:
            _note("the socket gives no address (%s)" % type(e).__name__)
    conn._ob_id = (peer, lport)
    return conn._ob_id


class Track:
    """Mixin for urllib3's HTTPConnection / HTTPSConnection: records the connection identity of each request."""

    def request(self, *a, **kw):
        t = time.monotonic()
        sock = getattr(self, "sock", None)
        reused = sock is not None and sock is getattr(self, "_ob_sock", None)
        n = self._ob_n if reused else 0
        age = (t - self._ob_t) if reused else 0.0
        try:
            return super().request(*a, **kw)
        finally:
            try:
                sock = getattr(self, "sock", None)
                if sock is None:                 # the connection was never opened: nothing to identify
                    _tl.rec = None
                else:
                    if not reused:               # opened for this request (here or just before, by the pool)
                        self._ob_sock, self._ob_t, self._ob_n = sock, t, 0
                        self.__dict__.pop("_ob_id", None)
                    peer, lport = _ident(self, sock)
                    self._ob_n = n + 1
                    _tl.rec = {"peer": peer, "lport": lport, "conn_reused": reused, "conn_requests": n,
                               "conn_age_s": round(age, 3)}
            except Exception as e:              # noqa: BLE001  never fail a request over its diagnostics
                _tl.rec = None
                _note("capture failed (%s)" % type(e).__name__)


class RecordFile:
    """A request-record file (one JSON object per line) whose lines get the connection fields of the request this
    thread sent last. Every line must be written right after the request it describes, on the same thread, as
    obench.loaders.os_bulk does; a line that already names a field keeps its own value."""

    def __init__(self, f):
        self.f = f

    def write(self, s: str):
        rec = last()
        if rec and s.endswith("}\n") and s.startswith("{") and len(s) > 3:
            extra = {k: v for k, v in rec.items() if ('"%s":' % k) not in s}
            if extra:
                s = s[:-2] + ", " + json.dumps(extra)[1:] + "\n"
        return self.f.write(s)

    def close(self):
        return self.f.close()

    def flush(self):
        return self.f.flush()
