# SPDX-License-Identifier: Apache-2.0
"""Mission Control in tunnel mode: the same app on the controller's loopback only (reach it with `ssh -L`), reading
the publisher's documents, and writing commands into each campaign's local inbox (`<home>/inbox/`) for the engine.

    python3 tunnel_server.py --app DIR --data DIR --bindings B.yaml [--port 8766] [--deployment D]

With --deployment (a publisher feeding the hub, D-109) the campaigns are named by their keys <deployment>-<campaign>,
as in the local documents; a command for a key goes to that campaign's inbox.

It binds 127.0.0.1 only; SSH is the access gate. Commands need the same per-session CSRF token as the API, the same
action allowlist and params, and are written with exactly the keys the engine's command reader accepts.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import http.server
import json
import mimetypes
import os
import re
import secrets
import sys
import time
import uuid
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
try:
    from obench.mc.publish import builder_key, campaign_key, read_registry  # noqa: E402
except ImportError:
    from publish import builder_key, campaign_key, read_registry  # type: ignore  # noqa: E402

ACT = {"start-campaign": set(), "hold": {"reason"}, "release": set(), "stop": set(), "restart": set(),
       "run-test": {"tier", "only", "query", "reuse_load"}, "lease": set(), "unlease": set(), "teardown": {"confirm"},
       "build-combined": {"campaigns", "name", "live"}}


def combined_ok(p: dict) -> bool:
    """D-407: build-combined params: 1 to 8 distinct campaign ids, a summaries name, live true or false (the builder
    checks that each campaign is registered)."""
    cs = p.get("campaigns")
    return (isinstance(cs, list) and 1 <= len(cs) <= 8 and len(set(map(str, cs))) == len(cs) and
            all(isinstance(x, str) and CAMP.match(x) for x in cs) and isinstance(p.get("name"), str) and
            bool(CAMP.match(p["name"])) and isinstance(p.get("live", False), bool))
ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,79}$")
CAMP = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
DOC = re.compile(r"^/api/(?:([a-z0-9][a-z0-9-]{0,39})/)?([a-z0-9_-]{1,40})$")
REP = re.compile(r"^/reports/([a-z0-9][a-z0-9-]{0,39})/((?:run-[0-9T]{15}Z?/[A-Z]{1,2}/(?:[a-z0-9-]{1,20}/)?)?"
                 r"[A-Za-z0-9._-]{1,80}\.(html|json|md))$")
APP_CSP = ("default-src 'self'; img-src 'self' data:; font-src 'self' data:; style-src 'self'; script-src 'self'; "
           "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
REP_CSP = ("sandbox allow-scripts allow-popups allow-downloads; default-src 'none'; script-src 'unsafe-inline'; "
           "style-src 'unsafe-inline'; img-src data:; frame-ancestors 'self'")
KEY = secrets.token_bytes(32)
RATE = {}


def token(t):
    return "%d.%s" % (t, hmac.new(KEY, str(t).encode(), hashlib.sha256).hexdigest())


def inbox_home(bindings: str, c: str, deployment: str | None = None):
    """The home of the registered campaign named c (its key when deployment is set), or None. The controller's
    builder key (D-407) names the builder's directory, <home>/combined, whose inbox the builder service reads."""
    if c == builder_key(deployment):
        import yaml
        with open(bindings) as f:
            return os.path.join((yaml.safe_load(f) or {})["home"], "combined")
    for x in read_registry(bindings)["campaigns"]:
        if (campaign_key(deployment, x["id"]) if deployment else x["id"]) == c:
            return x.get("home")
    return None


def handler(app: Path, data: Path, bindings: str, deployment: str | None = None):
    class H(http.server.BaseHTTPRequestHandler):
        server_version = "obench-mc-tunnel"

        def log_message(self, fmt, *a):
            sys.stderr.write("%s %s\n" % (time.strftime("%H:%M:%S"), fmt % a))

        def send(self, code, body=b"", ctype="application/json", csp=APP_CSP, extra=None):
            self.send_response(code)
            for k, v in {"Content-Type": ctype, "Cache-Control": "no-store", "Content-Security-Policy": csp,
                         "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                         "X-Frame-Options": "SAMEORIGIN" if csp == REP_CSP else "DENY", **(extra or {})}.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def j(self, code, obj):
            self.send(code, json.dumps(obj).encode())

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/api/session":
                return self.j(200, {"token": token(int(time.time())), "controls": True, "mode": "tunnel"})
            m = DOC.match(path)
            if m:
                f = data / (m.group(1) or "") / (m.group(2) + ".json")
                return self.send(200, f.read_bytes()) if f.is_file() else self.j(404, {"error": "not found"})
            m = REP.match(path)
            if m:
                f = data / m.group(1) / "reports" / m.group(2)
                if ".." in m.group(2) or not f.is_file():
                    return self.j(404, {"error": "not found"})
                ct = {"html": "text/html; charset=utf-8", "json": "application/json", "md": "text/plain"}[m.group(3)]
                ex = {"Content-Disposition": "attachment"} if "download=1" in self.path else {}
                return self.send(200, f.read_bytes(), ct, REP_CSP, ex)
            rel = path.lstrip("/") or "index.html"
            if not re.match(r"^[A-Za-z0-9._/-]{1,200}$", rel) or ".." in rel or not (app / rel).is_file():
                return self.j(404, {"error": "not found"})
            ct = mimetypes.guess_type(rel)[0] or "application/octet-stream"
            return self.send(200, (app / rel).read_bytes(), ct)

        def do_POST(self):
            if self.path != "/api/commands":
                return self.j(404, {"error": "not found"})
            h = {k.lower(): v for k, v in self.headers.items()}
            if h.get("sec-fetch-site") not in (None, "same-origin") or ("origin" in h and h["origin"].split("//")[-1]
                                                                         != h.get("host")):
                return self.j(403, {"error": "cross-origin request refused"})
            tk = h.get("x-obench-csrf") or ""
            try:
                t = int(tk.split(".")[0])
                ok = time.time() - t < 600 and hmac.compare_digest(tk, token(t))
            except ValueError:
                ok = False
            if not ok:
                return self.j(403, {"error": "missing or invalid CSRF token"})
            if not (h.get("content-type") or "").startswith("application/json"):
                return self.j(415, {"error": "application/json required"})
            n = int(h.get("content-length") or 0)
            if n > 4096:
                return self.j(413, {"error": "too large"})
            try:
                b = json.loads(self.rfile.read(n))
            except ValueError:
                return self.j(400, {"error": "invalid JSON"})
            c, a, tg, p = b.get("campaign"), b.get("action"), b.get("target"), b.get("params") or {}
            if a not in ACT or not isinstance(p, dict) or set(p) - ACT[a] or not CAMP.match(str(c)) or \
                    not ID.match(str(tg)):
                return self.j(400, {"error": "action not on the allowlist, unknown params, or invalid target"})
            if a == "teardown" and p.get("confirm") != tg:
                return self.j(400, {"error": "teardown needs the job id typed again in params.confirm"})
            if a == "build-combined" and not combined_ok(p):
                return self.j(400, {"error": "build-combined needs 1 to 8 campaign ids, a name and live true or false"})
            if (a == "build-combined") != (c == builder_key(deployment)) or (a == "build-combined" and tg != c):
                return self.j(400, {"error": "build-combined goes to the controller's builder, and only it"})
            now = time.time()
            RATE[c] = [x for x in RATE.get(c, []) if now - x < 60]
            if len(RATE[c]) >= 10:
                return self.j(429, {"error": "rate limit: 10 commands a minute"})
            home = inbox_home(bindings, c, deployment)
            if not home:
                return self.j(404, {"error": "campaign not registered"})
            RATE[c].append(now)
            nonce = uuid.uuid4().hex
            cmd = {"action": a, "target": tg, "params": p, "nonce": nonce, "requested_by_ip": "127.0.0.1",
                   "requested_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            inbox = Path(home) / "inbox"
            inbox.mkdir(parents=True, exist_ok=True)
            tmp = inbox / (".%s.tmp" % nonce)
            tmp.write_text(json.dumps(cmd))
            os.replace(tmp, inbox / ("%d-%s.json" % (now * 1000, nonce)))     # the engine reads *.json only
            return self.j(202, {"queued": "local inbox", "nonce": nonce})
    return H


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--app", required=True)
    ap.add_argument("--data", required=True)
    ap.add_argument("--bindings", required=True)
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--deployment")
    a = ap.parse_args(argv)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", a.port), handler(Path(a.app), Path(a.data), a.bindings,
                                                                          a.deployment))
    srv.serve_forever()


if __name__ == "__main__":
    main()
