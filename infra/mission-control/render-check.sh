#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Render check on the build host: serve the built app and a set of dashboard JSON documents on 127.0.0.1 with the
# same security headers the web function sends (CSP included), open every view in headless Chromium, and copy back
# one screenshot per view plus the browser console errors. Nothing listens beyond loopback.
#   infra/mission-control/render-check.sh --state DIR --app APP.tgz --data DIR --out DIR
set -euo pipefail
cd "$(dirname "$0")/../.."
STATE=""; APP=""; DATA=""; OUT=""
while [ $# -gt 0 ]; do
  case $1 in --state) STATE=$2; shift 2;; --app) APP=$2; shift 2;; --data) DATA=$2; shift 2;; --out) OUT=$2; shift 2;; *) exit 2;; esac
done
# shellcheck disable=SC1091
. "$STATE/builder.env"
PW_IMAGE=mcr.microsoft.com/playwright:v1.48.2-jammy
mkdir -p "$OUT"
SSH=(ssh -F /dev/null -i "$KEY" -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$STATE/known_hosts" ubuntu@"$IP")
SCP=(scp -F /dev/null -i "$KEY" -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$STATE/known_hosts")
tar -czf "$OUT/rc.tgz" -C "$DATA" .
"${SCP[@]}" "$APP" ubuntu@"$IP":rc-app.tgz
"${SCP[@]}" "$OUT/rc.tgz" ubuntu@"$IP":rc-data.tgz
"${SSH[@]}" bash -s -- "$PW_IMAGE" > "$OUT/render.log" 2>&1 <<'R' || { tail -30 "$OUT/render.log"; exit 1; }
set -euo pipefail
rm -rf ~/rc && mkdir -p ~/rc/site/api ~/rc/shots && tar -xzf ~/rc-app.tgz -C ~/rc/site && tar -xzf ~/rc-data.tgz -C ~/rc/site/api
for f in ~/rc/site/api/*.json; do mv "$f" "${f%.json}"; done
cat > ~/rc/serve.py <<'P'
import http.server, functools
CSP = ("default-src 'self'; img-src 'self' data:; font-src 'self' data:; style-src 'self'; script-src 'self'; "
       "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
class H(http.server.SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        if "/api/" in self.path:
            self.send_header("Content-Type", "application/json")
        super().end_headers()
    def guess_type(self, path):
        return "application/json" if "/api/" in path else super().guess_type(path)
http.server.ThreadingHTTPServer(("127.0.0.1", 8811), functools.partial(H, directory="/home/ubuntu/rc/site")).serve_forever()
P
nohup python3 ~/rc/serve.py > ~/rc/serve.log 2>&1 &
sleep 1
cat > ~/rc/shot.js <<'J'
const { chromium } = require("playwright");
(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1500, height: 1100 } });
  const errs = [];
  p.on("console", (m) => { if (m.type() === "error") errs.push(m.text()); });
  p.on("pageerror", (e) => errs.push("pageerror " + e.message));
  for (const v of ["campaign", "job/t0-r1", "loading", "resources", "results", "events", "repro"]) {
    await p.goto("http://127.0.0.1:8811/#/" + v);
    await p.waitForTimeout(2500);
    await p.screenshot({ path: "/shots/" + v.replace("/", "_") + ".png", fullPage: false });
  }
  console.log(JSON.stringify({ errors: errs }));
  await b.close();
})();
J
sudo docker run --rm --network host -v ~/rc:/rc -v ~/rc/shots:/shots -w /rc "$1" sh -c 'cd /rc && npm init -y > /dev/null && npm i -s playwright@1.48.2 > /dev/null 2>&1 && node shot.js'
pkill -f rc/serve.py || true
tar -czf ~/rc-shots.tgz -C ~/rc/shots .
R
"${SCP[@]}" ubuntu@"$IP":rc-shots.tgz "$OUT/shots.tgz"
tar -xzf "$OUT/shots.tgz" -C "$OUT"
grep '"errors"' "$OUT/render.log"
