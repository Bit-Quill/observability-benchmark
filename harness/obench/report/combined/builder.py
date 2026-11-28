# SPDX-License-Identifier: Apache-2.0
"""D-407: the controller's combined-summary builder, an always-running service (unit obench-mc-builder) that applies
the Mission Control command `build-combined`. A campaign's engine exits once its jobs are done, and a combined summary
is built after that, so the command is addressed to the controller's builder key, `<deployment>--build` (hub mode) or
`local--build`: no campaign key can take that form, because a campaign id starts with a letter or digit.

    python -m obench.report.combined.builder --bindings B.yaml [--bucket HUB --deployment D] [--interval 15]
                                             [--raw DIR] [--no-fetch] [--timeout-s 3600] [--once]

Commands arrive in the local inbox `<home>/combined/inbox/*.json` (the tunnel server writes them there) and, with
--bucket, under `commands/<builder key>/` of the hub bucket (the hub commands function writes them there; it needs
`data/<builder key>/controls.json`, which the publisher keeps while this service's heartbeat is fresh). Every command
is untrusted input:

- a JSON object of at most 4 KB with exactly the commands keys (`action`, `target`, `nonce`, `requested_at`, optional
  `params` and `requested_by_ip`); `action` is `build-combined` and `target` this controller's builder key;
- a nonce of 8 to 64 of A-Z a-z 0-9 '-' that has not been used, `requested_at` within the last hour;
- params: only `campaigns` (1 to 8 distinct campaign ids, each in the controller's registry with a state file),
  `name` (the summaries name rule) and `live` (true or false);
- one build at a time.

An accepted command starts `obench report --combined CAMPAIGN... --publish NAME` as a detached child (its own
session) under `timeout`; the loop never waits for it. Its state and every command's result (applied or rejected,
with the reason) are kept in `<home>/combined/state.json` and `audit.jsonl`, and written for the dashboard as
`<home>/combined/www/builds.json` ({heartbeat, key, current, history, entries}), which the publisher copies to
`data/<builder key>/builds.json`. A build is `building` until its exit code is recorded, then `ready` (rc 0: built,
checked and installed as `<home>/www/summaries/NAME/`, where the publisher lists it on each covered campaign's row)
or `failed` (2: the check found differences, 124: timed out, `lost`: the child is gone without an exit code).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

ACTION = "build-combined"
KEYS = {"action", "target", "params", "requested_at", "requested_by_ip", "nonce"}
PARAMS = {"campaigns", "name", "live"}
RX_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
RX_NONCE = re.compile(r"^[A-Za-z0-9-]{8,64}$")
MAX_BYTES = 4096
MAX_CAMPAIGNS = 8
MAX_AGE_S = 3600
HISTORY = 20
ENTRIES = 100


def builder_key(deployment: str | None) -> str:
    """The controller's builder key: `<deployment>--build`, or `local--build` without a deployment."""
    return "%s--build" % (deployment or "local")


def iso(t=None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if t is None else t))


def _ts(s):
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class Rejected(Exception):
    pass


def registry(bindings: str) -> tuple:
    """(root home, {campaign id: home}) from the controller's bindings and campaign registry."""
    import yaml
    with open(bindings) as f:
        home = (yaml.safe_load(f) or {}).get("home")
    try:
        with open(os.path.join(home, "campaigns.json")) as f:
            reg = json.load(f)
    except (OSError, ValueError):
        reg = []
    camps = reg.get("campaigns") if isinstance(reg, dict) else reg
    return home, {c["id"]: c["home"] for c in camps or [] if isinstance(c, dict) and c.get("id") and c.get("home")}


class Builder:
    def __init__(self, bindings, bucket=None, deployment=None, raw=None, fetch=True, timeout_s=3600, s3=None,
                 python=None, src=None, popen=subprocess.Popen, alive=None, now=time.time):
        self.bindings, self.bucket, self.deployment = bindings, bucket, deployment
        self.key = builder_key(deployment)
        self.home, _ = registry(bindings)
        self.dir = Path(self.home) / "combined"
        for d in ("inbox", "inbox/processed", "www", "builds"):
            (self.dir / d).mkdir(parents=True, exist_ok=True)
        self.raw = raw or str(self.dir / "raw")
        self.fetch, self.timeout_s = fetch, int(timeout_s)
        self.python = python or sys.executable
        self.src = src or str(Path(__file__).resolve().parents[3])        # the harness directory of this tree
        self._s3, self.popen, self.now = s3, popen, now
        self.alive = alive or _alive
        self.state = self.load()

    # ------------------------------------------------------------------ state
    def load(self) -> dict:
        try:
            with open(self.dir / "state.json") as f:
                st = json.load(f)
        except (OSError, ValueError):
            st = {}
        st.setdefault("nonces", {})
        st.setdefault("seen", [])
        st.setdefault("history", [])
        st.setdefault("current", None)
        return st

    def save(self):
        _write(self.dir / "state.json", json.dumps(self.state, indent=1, sort_keys=True))
        entries = []
        try:
            with open(self.dir / "audit.jsonl") as f:
                entries = [json.loads(x) for x in f.read().splitlines()[-ENTRIES:]]
        except (OSError, ValueError):
            entries = []
        doc = {"key": self.key, "heartbeat": iso(self.now()), "timeout_s": self.timeout_s,
               "current": self.state["current"], "history": self.state["history"][-HISTORY:],
               "entries": entries}
        _write(self.dir / "www" / "builds.json", json.dumps(doc, indent=1, sort_keys=True))

    def audit(self, cmd, source, result, reason=""):
        c = cmd if isinstance(cmd, dict) else {}
        rec = {"action": c.get("action"), "target": c.get("target"), "params": c.get("params"),
               "nonce": c.get("nonce"), "source": source, "result": result, "reason": reason,
               "applied_at": iso(self.now())}
        with open(self.dir / "audit.jsonl", "a") as f:
            f.write(json.dumps(rec, default=str) + "\n")

    # ------------------------------------------------------------------ validation
    def validate(self, raw: bytes) -> tuple:
        """(command, campaigns, name, live) or Rejected."""
        if len(raw) > MAX_BYTES:
            raise Rejected("command larger than %d bytes" % MAX_BYTES)
        try:
            c = json.loads(raw)
        except ValueError:
            raise Rejected("not JSON") from None
        if not isinstance(c, dict):
            raise Rejected("not a JSON object")
        if set(c) - KEYS:
            raise Rejected("unknown keys %s" % sorted(set(c) - KEYS)[:5])
        for k in ("action", "target", "nonce", "requested_at"):
            if not isinstance(c.get(k), str):
                raise Rejected("%s missing or not a string" % k)
        if c["action"] != ACTION:
            raise Rejected("action %r is not applied here (only %s)" % (c["action"][:40], ACTION))
        if c["target"] != self.key:
            raise Rejected("target is not this controller's builder %s" % self.key)
        if not RX_NONCE.match(c["nonce"]):
            raise Rejected("nonce is not valid")
        if c["nonce"] in self.state["nonces"]:
            raise Rejected("nonce already used")
        age = self.now() - (_ts(c["requested_at"]) or 0)
        if age > MAX_AGE_S or age < -300:
            raise Rejected("requested_at outside the accepted window")
        if "requested_by_ip" in c and not isinstance(c["requested_by_ip"], str):
            raise Rejected("requested_by_ip is not a string")
        p = c.get("params", {})
        if not isinstance(p, dict):
            raise Rejected("params is not an object")
        if set(p) - PARAMS:
            raise Rejected("unknown params %s" % sorted(set(p) - PARAMS)[:5])
        camps = p.get("campaigns")
        if not isinstance(camps, list) or not 1 <= len(camps) <= MAX_CAMPAIGNS:
            raise Rejected("campaigns must list 1 to %d campaign ids" % MAX_CAMPAIGNS)
        if not all(isinstance(x, str) and RX_ID.match(x) for x in camps) or len(set(camps)) != len(camps):
            raise Rejected("campaigns must be distinct campaign ids")
        name = p.get("name")
        if not isinstance(name, str) or not RX_ID.match(name):
            raise Rejected("name: 1 to 40 of a-z 0-9 '-', starting with a letter or digit")
        live = p.get("live", False)
        if not isinstance(live, bool):
            raise Rejected("live must be true or false")
        _, homes = registry(self.bindings)
        missing = [x for x in camps if x not in homes]
        if missing:
            raise Rejected("not registered on this controller: %s" % ", ".join(missing))
        for x in camps:
            if not (Path(homes[x]) / "state" / "campaign-state.json").is_file():
                raise Rejected("campaign %s has no state on this controller" % x)
        return c, camps, name, live, {x: homes[x] for x in camps}

    # ------------------------------------------------------------------ builds
    def running(self) -> bool:
        cur = self.state["current"]
        return bool(cur and cur.get("state") == "building")

    def start(self, c, camps, name, live, homes) -> str:
        if self.running():
            raise Rejected("a combined summary build (%s) is running" % self.state["current"]["name"])
        n = len(self.state["history"]) + 1
        out = self.dir / "builds" / ("%s-%d" % (name, int(self.now())))
        out.mkdir(parents=True, exist_ok=True)
        log, rcf = out / "build.log", out / "build.rc"
        argv = [self.python, "-m", "obench.cli", "report", "--combined", *camps, "--out", str(out / "out"),
                "--homes", *("%s=%s" % (x, homes[x]) for x in camps), "--raw", self.raw,
                "--publish", name, "--home", str(self.home)]
        if not self.fetch:
            argv.append("--no-fetch")
        if live:
            argv.append("--live")
        sh = "timeout %d %s > %s 2>&1; echo $? > %s" % (self.timeout_s, " ".join(shlex.quote(x) for x in argv),
                                                         shlex.quote(str(log)), shlex.quote(str(rcf)))
        p = self.popen(["sh", "-c", sh], cwd=self.src, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, start_new_session=True,
                       env=dict(os.environ, PYTHONPATH=self.src))
        self.state["current"] = {"n": n, "nonce": c["nonce"], "name": name, "campaigns": camps, "live": live,
                                 "pid": p.pid, "state": "building", "started": iso(self.now()), "ended": None,
                                 "rc": None, "dir": str(out)}
        self.state["nonces"][c["nonce"]] = iso(self.now())
        return "build of combined summary %s started (pid %d)" % (name, p.pid)

    def poll_build(self):
        cur = self.state["current"]
        if not cur or cur.get("state") != "building":
            return
        rcf = Path(cur["dir"]) / "build.rc"
        if rcf.is_file():
            try:
                cur["rc"] = int(rcf.read_text().strip() or -1)
            except ValueError:
                cur["rc"] = -1
        elif not self.alive(cur["pid"]):
            cur["rc"] = "lost"
        else:
            return
        cur["ended"] = iso(self.now())
        cur["state"] = "ready" if cur["rc"] == 0 else "failed"
        cur["why"] = {0: "built, checked and published", 2: "the independent check found differences",
                      124: "timed out after %d s" % self.timeout_s, "lost": "the build process is gone"}.get(
            cur["rc"], "the build exited with %s" % cur["rc"])
        tail = _tail(Path(cur["dir"]) / "build.log")
        if cur["state"] == "failed" and tail:
            cur["last_line"] = tail[-200:]
        self.state["history"] = (self.state["history"] + [dict(cur)])[-HISTORY:]

    def handle(self, raw: bytes, source: str) -> str:
        c = None
        try:
            c, camps, name, live, homes = self.validate(raw)
            res = self.start(c, camps, name, live, homes)
            self.audit(c, source, "applied", res)
            return "applied"
        except Rejected as e:
            if c is None:
                try:
                    c = json.loads(raw[:MAX_BYTES])
                except ValueError:
                    c = {"raw": raw[:200].decode("utf-8", "replace")}
            if isinstance(c, dict) and isinstance(c.get("nonce"), str) and RX_NONCE.match(c["nonce"]):
                self.state["nonces"].setdefault(c["nonce"], iso(self.now()))
            self.audit(c, source, "rejected", str(e))
            return "rejected"
        except Exception as e:  # noqa: BLE001  a failure to start is recorded, never raised into the loop
            self.audit(c, source, "failed", "%s: %s" % (type(e).__name__, str(e)[:300]))
            return "failed"

    # ------------------------------------------------------------------ the loop
    def s3(self):
        if self._s3 is None:
            import boto3
            self._s3 = boto3.client("s3")
        return self._s3

    def poll_inbox(self):
        inbox = self.dir / "inbox"
        for f in sorted(inbox.glob("*.json")):
            raw = f.read_bytes()[:MAX_BYTES * 2]
            f.rename(inbox / "processed" / f.name)
            self.handle(raw, "local:" + f.name)

    def poll_s3(self):
        if not self.bucket:
            return
        pre = "commands/%s/" % self.key
        seen = set(self.state["seen"])
        keys = []
        for pg in self.s3().get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=pre):
            for o in pg.get("Contents", []):
                if o["Key"] in seen:
                    continue
                if o["Size"] > MAX_BYTES * 2:
                    self.state["seen"].append(o["Key"])
                    self.audit({"key": o["Key"]}, "s3", "rejected", "object larger than allowed")
                    continue
                keys.append(o["Key"])
        for k in sorted(keys)[:20]:
            raw = self.s3().get_object(Bucket=self.bucket, Key=k)["Body"].read(MAX_BYTES + 1)
            self.state["seen"].append(k)
            self.handle(raw, "s3:" + k.rsplit("/", 1)[-1])
        self.state["seen"] = self.state["seen"][-5000:]

    def cycle(self):
        self.poll_build()
        self.poll_inbox()
        try:
            self.poll_s3()
        except Exception as e:  # noqa: BLE001  the hub bucket is read again next cycle
            print("commands from s3: %s: %s" % (type(e).__name__, e), flush=True)
        self.state["nonces"] = dict(list(self.state["nonces"].items())[-5000:])
        self.save()


def _alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def _tail(p: Path) -> str:
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 2000))
            lines = f.read().decode("utf-8", "replace").strip().splitlines()
        return lines[-1] if lines else ""
    except OSError:
        return ""


def _write(p: Path, body: str):
    tmp = p.with_name("." + p.name + ".tmp")
    with open(tmp, "w") as f:
        f.write(body)
    os.replace(tmp, p)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="obench-mc-builder", description=__doc__.split("\n\n")[0])
    ap.add_argument("--bindings", required=True)
    ap.add_argument("--bucket", help="the Mission Control (hub) bucket whose commands/<builder key>/ is read")
    ap.add_argument("--deployment", help="the hub deployment id (the builder key is <deployment>--build)")
    ap.add_argument("--interval", type=float, default=15)
    ap.add_argument("--raw", help="local copy of the runs prefix (default <home>/combined/raw)")
    ap.add_argument("--no-fetch", action="store_true", help="build from --raw only (tests)")
    ap.add_argument("--timeout-s", type=int, default=3600)
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args(argv)
    if a.deployment and not re.match(r"^[a-z0-9]{2,21}$", a.deployment):
        ap.error("bad deployment id")
    b = Builder(a.bindings, a.bucket, a.deployment, raw=a.raw, fetch=not a.no_fetch, timeout_s=a.timeout_s)
    print("builder %s started: home %s, bucket %s" % (b.key, b.home, a.bucket or "-"), flush=True)
    while True:
        try:
            b.cycle()
        except Exception as e:  # noqa: BLE001  one bad cycle never stops the service
            print("cycle: %s: %s" % (type(e).__name__, e), flush=True)
        if a.once:
            return 0
        time.sleep(a.interval)


if __name__ == "__main__":
    sys.exit(main())
