#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Render check on the build host: serve the built app and a set of dashboard JSON documents on 127.0.0.1 with the
# same security headers the web function sends (CSP included), open every view in headless Chromium, and copy back
# one screenshot per view plus the browser console errors. Nothing listens beyond loopback.
#   [RC_HASH=c=<campaign>] infra/mission-control/render-check.sh --state DIR --app APP.tgz --data DIR --out DIR
# RC_HASH is the URL fragment without the leading # (a # would start a comment in the remote shell).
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
SSH=(ssh -F /dev/null -i "$KEY" ${PROXY:+-o "ProxyCommand=$PROXY"} -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$STATE/known_hosts" ubuntu@"$IP")
SCP=(scp -F /dev/null -i "$KEY" ${PROXY:+-o "ProxyCommand=$PROXY"} -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$STATE/known_hosts")
tar -czf "$OUT/rc.tgz" -C "$DATA" .
"${SCP[@]}" "$APP" ubuntu@"$IP":rc-app.tgz
"${SCP[@]}" "$OUT/rc.tgz" ubuntu@"$IP":rc-data.tgz
"${SSH[@]}" bash -s -- "$PW_IMAGE" "${RC_HASH:-}" > "$OUT/render.log" 2>&1 <<'R' || { tail -30 "$OUT/render.log"; exit 1; }
set -euo pipefail
if [ -d ~/rc ]; then mv ~/rc ~/rc.prev.$(date +%s); fi   # a previous run's tree (the build host is temporary)
mkdir -p ~/rc/site/api ~/rc/shots && tar -xzf ~/rc-app.tgz -C ~/rc/site && tar -xzf ~/rc-data.tgz -C ~/rc/site/api
find ~/rc/site/api -mindepth 2 -maxdepth 2 -type d -name reports | while read -r d; do c=$(basename "$(dirname "$d")"); mkdir -p ~/rc/site/reports; mv "$d" ~/rc/site/reports/"$c"; done
find ~/rc/site/api -name '*.json' | while read -r f; do mv "$f" "${f%.json}"; done
echo '{"token": "render-check", "controls": true, "mode": "render check (no commands are sent)"}' > ~/rc/site/api/session
cat > ~/rc/serve.py <<'P'
import http.server, functools
CSP = ("default-src 'self'; img-src 'self' data:; font-src 'self' data:; style-src 'self'; script-src 'self'; "
       "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
REP = ("sandbox allow-scripts allow-popups allow-downloads; default-src 'none'; script-src 'unsafe-inline'; "
       "style-src 'unsafe-inline'; img-src data:; frame-ancestors 'self'")
class H(http.server.SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Content-Security-Policy", REP if self.path.startswith("/reports/") else CSP)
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
  const errs = [];
  const out = {};
  for (const [w, h] of [[1440, 900], [1920, 1080]]) {
    const p = await b.newPage({ viewport: { width: w, height: h } });
    p.on("console", (m) => { if (m.type() === "error") errs.push(m.text()); });
    p.on("pageerror", (e) => errs.push("pageerror " + e.message));
    await p.goto("http://127.0.0.1:8811/" + (process.env.RC_HASH ? "#" + process.env.RC_HASH : ""));
    await p.waitForTimeout(3000);
    out["fold_" + w] = await p.evaluate(() => {
      const m = document.querySelector(".mx");
      return { matrix_bottom: m ? Math.round(m.getBoundingClientRect().bottom) : null, viewport: window.innerHeight };
    });
    await p.screenshot({ path: `/shots/overview-${w}x${h}.png` });
    if (w === 1440) {
      const row = (t) => `//table[contains(@class,'mx')]//tr[td[1]/span[1][normalize-space()='${t}']]`;
      for (const [name, selector] of [
          ["unit-running-ing01", `xpath=${row("TC-ING-01")}//span[contains(@class,'c-running')]`],
          ["unit-done", `xpath=//table[contains(@class,'mx')]//span[contains(@class,'c-done')]`],
          ["unit-failed", `xpath=//table[contains(@class,'mx')]//span[contains(@class,'c-failed')]`],
          ["explain-TC-ING-01", `xpath=${row("TC-ING-01")}/td[1]/span[1]`],
          ["explain-TC-SER-01", `xpath=${row("TC-SER-01")}/td[1]/span[1]`],
          ["unit-TC-SER-01", `xpath=${row("TC-SER-01")}//span[contains(@class,'c-done')]`]]) {
        const el = await p.$(selector);
        if (!el) { out[name] = "no element " + selector; continue; }
        await el.click();
        await p.waitForTimeout(1200);
        await p.screenshot({ path: `/shots/${name}.png` });
        out[name] = "ok, header height " + await p.evaluate(() => Math.round(document.querySelector(".strip").getBoundingClientRect().height)) + " px";
        out[name + " queries"] = await p.evaluate(() => (document.body.innerText.match(/(Queries: |queries: )[^\n]*/g) || []).slice(0, 2).join(" | ").slice(0, 300));
        out[name + " campaign plan"] = await p.evaluate(() => (document.body.innerText.match(/Conditions in campaign[^\n]*\n[^\n]*\n[^\n]*/) || [""])[0].slice(0, 300));
      }
      // the report view: the full run report in its sandboxed frame; open a drill-in inside the frame
      const tg = await p.$("xpath=//span[contains(@class,'vtoggle')]/button[normalize-space()='Report']");
      if (tg) {
        await p.keyboard.press("Escape");
        await tg.click();
        await p.waitForTimeout(2500);
        const fr = p.frames().find((f) => f.url().includes("/reports/"));
        let inner = { frame: !!fr };
        if (fr) {
          inner = await fr.evaluate(() => ({ frame: true, title: document.title, sections: document.querySelectorAll("section, h2").length,
            svg: document.querySelectorAll("svg").length, details: document.querySelectorAll("details").length,
            links: [...document.querySelectorAll("a[href]")].slice(0, 3).map((a) => a.getAttribute("href")),
            quick: document.body.innerText.includes("QUICK MODE") }));
          // drill-in: the report opens a query explanation panel through a #q-<id> link (CSS :target)
          const ql = await fr.$("a[href^='#q-']");
          if (ql) {
            const id = (await ql.getAttribute("href")).slice(1);
            await ql.click();
            await p.waitForTimeout(800);
            inner.drillIn = await fr.evaluate((i) => { const e = document.getElementById(i); return e ? getComputedStyle(e).display : "missing"; }, id);
            inner.drillId = id;
            await p.screenshot({ path: "/shots/report-drill-in.png" });
          }
          // a group report when the tier index lists groups
          const g = await fr.$("a[href$='/index.html']");
          if (g) { await g.click(); await p.waitForTimeout(2000); }
          const fr2 = p.frames().find((f) => f.url().includes("/reports/"));
          if (fr2) {
            const d = await fr2.$("details summary");
            if (d) { await d.click(); inner.drill = "opened"; }
            inner.svg2 = await fr2.evaluate(() => document.querySelectorAll("svg").length);
            inner.quick2 = await fr2.evaluate(() => document.body.innerText.includes("QUICK MODE"));
          }
          // sandbox: the frame cannot read the dashboard
          inner.parentReadable = await (fr2 || fr).evaluate(() => { try { return !!window.parent.document.title; } catch (e) { return false; } });
        }
        await p.waitForTimeout(800);
        await p.screenshot({ path: "/shots/report-view.png" });
        out["report-view"] = inner;
        const cb = await p.$("xpath=//span[contains(@class,'vtoggle')]/button[normalize-space()='Commands']");
        if (cb) { await cb.click(); await p.waitForTimeout(1200); await p.screenshot({ path: "/shots/commands-view.png" }); out["commands-view"] = "ok"; }
      } else out["report-view"] = "no Report toggle";
    }
    await p.close();
  }
  console.log(JSON.stringify({ errors: errs, checks: out }));
  await b.close();
})();
J
sudo docker run --rm --network host -u "$(id -u):$(id -g)" -e HOME=/tmp -e RC_HASH="${2:-}" -v ~/rc:/rc -v ~/rc/shots:/shots -w /rc "$1" sh -c 'cd /rc && npm init -y > /dev/null && npm i -s playwright@1.48.2 > /dev/null 2>&1 && node shot.js'
pkill -f rc/serve.py || true
tar -czf ~/rc-shots.tgz -C ~/rc/shots .
R
"${SCP[@]}" ubuntu@"$IP":rc-shots.tgz "$OUT/shots.tgz"
tar -xzf "$OUT/shots.tgz" -C "$OUT"
grep '"errors"' "$OUT/render.log"
grep -q '"errors":\[\]' "$OUT/render.log"
