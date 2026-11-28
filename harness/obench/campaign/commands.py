# SPDX-License-Identifier: Apache-2.0
"""Operator command queue (D-73): commands from a local inbox (`<home>/inbox/*.json`) and, when the bindings name
one, an S3 prefix (`commands_s3: s3://<bucket>/commands/<campaign>/`, written by the dashboard API). Every command
is untrusted input:

- **Schema:** a JSON object of at most 4 KB with `action`, `target`, `nonce` and `requested_at` (strings) and
  optional `params` (object) and `requested_by_ip` (string); no other keys.
- **Allowlist:** start-campaign, hold, release, stop, restart, run-test, lease, unlease, teardown. Nothing else runs.
- **Target and state:** the job or stack exists in this campaign and is in a state the action allows; `teardown`
  needs `params.confirm` equal to the target and is refused for leased stacks.
- **Replay:** a nonce is applied once; a command older than `max_age_s` (1 h) is refused.

Each command is applied by writing an operator signal (or, for run-test and stop, by acting on the job), and
`{command, source, result, reason, applied_at}` (result applied, rejected, or failed when applying it raised) is
appended to `<home>/state/audit.jsonl` (append-only) and published as `www/audit.json`.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

ALLOWED = ("start-campaign", "hold", "release", "stop", "restart", "run-test", "lease", "unlease", "teardown")
KEYS = {"action", "target", "params", "requested_at", "requested_by_ip", "nonce"}
RX_TARGET = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,79}$")
RX_NONCE = re.compile(r"^[A-Za-z0-9-]{8,64}$")
RX_TEST = re.compile(r"^[A-Z][A-Z0-9-]{1,30}$")
TIERS = ("XS", "S", "M", "L")
MAX_BYTES = 4096


def _iso(t=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t if t is not None else time.time()))


def _ts(s):
    import datetime as dt
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class Rejected(Exception):
    pass


def validate(raw: bytes) -> dict:
    if len(raw) > MAX_BYTES:
        raise Rejected("command larger than %d bytes" % MAX_BYTES)
    try:
        c = json.loads(raw)
    except ValueError:
        raise Rejected("not JSON") from None
    if not isinstance(c, dict):
        raise Rejected("not a JSON object")
    extra = set(c) - KEYS
    if extra:
        raise Rejected("unknown keys %s" % sorted(extra))
    for k in ("action", "target", "nonce", "requested_at"):
        if not isinstance(c.get(k), str):
            raise Rejected("%s missing or not a string" % k)
    if c["action"] not in ALLOWED:
        raise Rejected("action %r is not allowed" % c["action"][:40])
    if not RX_TARGET.match(c["target"]):
        raise Rejected("target is not a valid name")
    if not RX_NONCE.match(c["nonce"]):
        raise Rejected("nonce is not valid")
    if "params" in c and not isinstance(c["params"], dict):
        raise Rejected("params is not an object")
    if "requested_by_ip" in c and not isinstance(c["requested_by_ip"], str):
        raise Rejected("requested_by_ip is not a string")
    return c


def _nonces(eng) -> Path:
    return eng.home / "state" / "nonces.json"


def audit(eng, cmd, source, result, reason=""):
    rec = {"command": cmd, "source": source, "result": result, "reason": reason, "applied_at": _iso()}
    p = eng.home / "state" / "audit.jsonl"
    with open(p, "a") as f:
        f.write(json.dumps(rec, default=str) + "\n")
    lines = p.read_text().splitlines()[-200:]
    (eng.home / "www" / "audit.json").write_text(json.dumps([json.loads(x) for x in lines], indent=1))
    eng.event(None, "command", "%s %s %s: %s %s" % (source, (cmd or {}).get("action"), (cmd or {}).get("target"),
                                                    result, reason), "info" if result == "applied" else "warn")


def _signal(eng, name, text=""):
    d = eng.home / "signals"
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(text)
    eng.state["signals"][name] = _iso()


def apply(eng, c: dict) -> str:
    """Apply a validated command; returns a short result text or raises Rejected."""
    jobs = {j.id: j for j in eng.spec.jobs}
    a, t, prm = c["action"], c["target"], c.get("params") or {}
    tag = "cmd-" + c["nonce"][:12]
    if a in ("hold", "release", "stop", "restart", "run-test", "teardown"):
        if t not in jobs:
            raise Rejected("job %s is not in campaign %s" % (t, eng.spec.name))
    js = eng.state["jobs"].get(t) if t in jobs else None
    if t in jobs and jobs[t].kind == "historical":
        raise Rejected("job %s is historical: kept for diagnosis, never scheduled (D-150)" % t)
    if a == "hold":
        _signal(eng, "hold-%s@%s" % (t, tag), str(prm.get("reason") or "held from Mission Control")[:200])
        return "hold signal written"
    if a == "release":
        if not js.get("held"):
            raise Rejected("job %s is not held" % t)
        _signal(eng, "release-%s@%s" % (t, tag))
        return "release signal written"
    if a == "restart":
        if jobs[t].kind not in ("round", "tuned_round", "repro", "tune"):
            raise Rejected("job kind %s cannot restart" % jobs[t].kind)
        _signal(eng, "restart-%s@%s" % (t, tag))
        return "restart signal written"
    if a == "stop":
        if jobs[t].kind == "quick":
            n = 0
            for st in (js.get("stacks") or {}).values():
                if st.get("state") == "running" and st.get("current"):
                    env = eng.stack_env(st["run"])
                    eng.ssh(env, "touch ~/runs/%s/STOP" % st["current"], timeout=30)
                    n += 1
            js["queue"] = []
            return "STOP written on %d running group(s); queue cleared" % n
        if js["phase"] != "running" or not js.get("conductor_run"):
            raise Rejected("job %s has no running conductor" % t)
        eng.ssh(eng.stack_env(js["run"]), "touch ~/runs/%s/STOP" % js["conductor_run"], timeout=30)
        return "STOP written for %s" % js["conductor_run"]
    if a == "run-test":
        if jobs[t].kind != "quick":
            raise Rejected("run-test applies to quick jobs only")
        tier = str(prm.get("tier") or "XS")
        if tier not in TIERS or tier not in (jobs[t].params.get("tiers") or []):
            raise Rejected("tier %s is not a tier of %s" % (tier, t))
        only = prm.get("only")
        only = only.split(",") if isinstance(only, str) else only
        from ..cli import load_plan
        plan, _ = load_plan(str(eng.src / jobs[t].plan))
        known = {x.id for x in plan.tests}
        if not only or not isinstance(only, list) or not all(isinstance(x, str) and RX_TEST.match(x) and x in known
                                                              for x in only):
            raise Rejected("only must list tests of the plan")
        q = prm.get("query")
        if q is not None and not (isinstance(q, str) and re.match(r"^[A-Za-z0-9,_-]{1,200}$", q)):
            raise Rejected("query is not valid")
        from .quick import queue_test
        part = queue_test(eng, jobs[t], js, plan, tier, only, q, bool(prm.get("reuse_load")))
        return "queued %s (%s)" % (part["id"], ",".join(part["tests"]))
    if a in ("lease", "unlease"):
        logical = next((k for k, v in eng.bind["stacks"].items() if t in (k, v.get("run_id"))), None)
        if not logical:
            raise Rejected("stack %s is not in the bindings" % t)
        if not any(j.kind == "quick" and logical in (j.params.get("stacks") or []) for j in eng.spec.jobs):
            raise Rejected("no job of %s leases stack %s" % (eng.spec.name, t))
        _signal(eng, "%s-%s@%s" % (a, logical, tag))
        return "%s signal written for %s" % (a, logical)
    if a == "start-campaign":
        if t not in (eng.spec.name, str(Path(eng.spec.path).name)):
            raise Rejected("this engine runs %s" % eng.spec.name)
        quick_done = [j for j in eng.spec.jobs if j.kind == "quick" and eng.state["jobs"][j.id]["phase"] == "done"]
        if quick_done:
            from .quick import reset
            return "; ".join("%s: run %d archived, new run pending" % (j.id, reset(eng, j, eng.state["jobs"][j.id]))
                             for j in quick_done)
        sigs = {j.params.get("start_signal") for j in eng.spec.jobs if j.params.get("start_signal")}
        if not sigs:
            raise Rejected("campaign %s has no start gate (it starts on its own)" % eng.spec.name)
        for s in sigs:
            _signal(eng, "%s@%s" % (s, tag))
        return "start signal written"
    if a == "teardown":
        if prm.get("confirm") != t:
            raise Rejected("teardown needs params.confirm equal to the job id")
        if jobs[t].kind == "quick" or not eng.bind.get("allow_teardown_commands"):
            raise Rejected("teardown from commands is not enabled for %s (leased stacks are never torn down)" % t)
        raise Rejected("teardown from commands is not implemented")
    raise Rejected("action not handled")


def handle(eng, raw: bytes, source: str) -> str:
    cmd = None
    try:
        cmd = validate(raw)
        age = time.time() - (_ts(cmd["requested_at"]) or 0)
        if age > float(eng.bind.get("command_max_age_s", 3600)) or age < -300:
            raise Rejected("requested_at outside the accepted window")
        np_ = _nonces(eng)
        seen = json.loads(np_.read_text()) if np_.exists() else {}
        if cmd["nonce"] in seen:
            raise Rejected("nonce already used")
        seen[cmd["nonce"]] = _iso()
        tmp = np_.with_name(".nonces.json.tmp")
        tmp.write_text(json.dumps(dict(list(seen.items())[-5000:])))
        tmp.replace(np_)
        res = apply(eng, cmd)
        audit(eng, cmd, source, "applied", res)
        return "applied"
    except Rejected as e:
        audit(eng, cmd if cmd is not None else {"raw": raw[:300].decode("utf-8", "replace")}, source, "rejected",
              str(e))
        return "rejected"
    except Exception as e:  # noqa: BLE001  an action that failed while applied (e.g. ssh timed out) is audited too
        audit(eng, cmd if cmd is not None else {"raw": raw[:300].decode("utf-8", "replace")}, source, "failed",
              "%s: %s" % (type(e).__name__, str(e)[:300]))
        return "failed"


def poll(eng):
    inbox = eng.home / "inbox"
    if inbox.exists():
        done = inbox / "processed"
        done.mkdir(exist_ok=True)
        for f in sorted(inbox.glob("*.json")):
            raw = f.read_bytes()
            f.rename(done / f.name)
            handle(eng, raw, "local:" + f.name)
    uri = eng.bind.get("commands_s3")
    if not uri:
        return
    import boto3
    b, _, pfx = uri[5:].partition("/")
    s3 = boto3.client("s3", region_name=eng.spec.doc.get("region", "us-west-2"))
    seen = eng.state.setdefault("commands_seen", [])
    keys = []
    for pg in s3.get_paginator("list_objects_v2").paginate(Bucket=b, Prefix=pfx):
        for o in pg.get("Contents", []):
            if o["Key"] not in seen and o["Size"] <= MAX_BYTES * 2:
                keys.append(o["Key"])
            elif o["Key"] not in seen:
                seen.append(o["Key"])
                audit(eng, {"key": o["Key"]}, "s3", "rejected", "object larger than allowed")
    for k in sorted(keys)[:20]:
        raw = s3.get_object(Bucket=b, Key=k)["Body"].read(MAX_BYTES + 1)
        seen.append(k)
        handle(eng, raw, "s3:" + k.rsplit("/", 1)[-1])
    eng.state["commands_seen"] = seen[-5000:]
