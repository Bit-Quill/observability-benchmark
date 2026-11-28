# SPDX-License-Identifier: Apache-2.0
"""--live for the combined summary (D-406): re-read, read-only, each run's stack as it is now, beside the run's own
readings. On each stack's client A (over SSH, the stack's key and known_hosts in the campaign home) a reader runs
with a harness tree on that host that has the runs' size reader (a run's code tree, else the installed one): the stored size and identity of every benchmark table
(obench.loaders.sizes: OpenSearch GET requests, ClickHouse SELECT statements) and the domain's cluster settings
(GET _cluster/settings?flat_settings=true&include_defaults=true), and, per benchmark index, each primary shard's store
(GET _cat/shards) and its segments with their committed flag (GET _cat/segments, D-408). The reader does nothing
while a conductor or loader runs on the host (it reports `busy`).

The result per run, keyed "<workload>|<label>": {run, stack, domain, same_stack_env, busy, error, live_read_at,
os: {table: {...}}, ch: {table: {...}}, ch_cluster: {...}, settings: {code, persistent, transient, defaults}}.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess

READER = r'''
import glob, json, os, subprocess, sys
run, ot, ct = sys.argv[2], json.loads(sys.argv[3]), json.loads(sys.argv[4])
home = os.path.expanduser("~")
me = os.getpid()
ps = subprocess.run(["pgrep", "-af", "obench|conductor|loader"], capture_output=True, text=True).stdout.splitlines()
busy = [p for p in ps if str(me) != p.split()[0] and "combined_live" not in p and "pgrep" not in p
        and "telemetry/hostmon.py" not in p]
out = {"run": run, "busy": busy[:5]}
if busy:
    print("COMBINEDLIVE " + json.dumps(out)); sys.exit(0)
env = json.load(open(os.path.join(home, "run", "env-run.json")))
out["domain"] = (env.get("os") or {}).get("domain")
rd = os.path.join(home, "runs", run, "env.redacted.json")
if os.path.exists(rd):
    er = json.load(open(rd))
    out["same_stack_env"] = ((env.get("os") or {}).get("domain") == (er.get("os") or {}).get("domain") and
                             [h.get("private_ip") for h in env["ch"]["hosts"]] ==
                             [h.get("private_ip") for h in er["ch"]["hosts"]])
# the harness code on this host that has the runs' size reader (a run's own code tree, else the installed one)
CAND = sorted(set(glob.glob(os.path.join(home, "*", "harness")) + glob.glob(os.path.join(home, "*", "*", "harness")) +
                  glob.glob(os.path.join(home, "*", "src", "harness")))) + ["/opt/obench/src/harness"]
code = next((c for c in CAND if os.path.exists(os.path.join(c, "obench", "loaders", "sizes.py")) and
             os.path.exists(os.path.join(c, "obench", "backends", "ppl.py"))), None)
out["code"] = code
if not code:
    out["error"] = "no harness with obench/loaders/sizes.py on this host"
    print("COMBINEDLIVE " + json.dumps(out)); sys.exit(0)
sys.path.insert(0, code)
from obench.loaders import sizes
from obench.backends.ppl import os_http
try:
    from obench import oslayout
    oslayout.logs_name = lambda env: None   # every recorded target is one plain index: no alias lookup
except Exception:
    pass
OK = ("bytes", "store_bytes", "pri_store_bytes", "docs_count", "docs_deleted", "rows", "pri", "rep", "creation_date",
      "health")
CK = ("bytes", "bytes_on_disk", "data_compressed_bytes", "data_uncompressed_bytes", "rows", "parts",
      "secondary_indices_compressed_bytes")
def pick(r, ks):
    r = r or {}
    d = {k: r.get(k) for k in ks if k in r}
    for k in ("segments_count", "merges_current"):
        if k in (r.get("stats") or {}):
            d["stats." + k] = r["stats"][k]
    return d
try:
    lo = sizes.read_os(env, ot, cw={})
    out["os"] = {t: pick((lo.get("targets") or {}).get(t), OK) for t in ot}
except Exception as e:
    lo = {}; out["os_error"] = "%s: %s" % (type(e).__name__, str(e)[:300])
try:
    lc = sizes.read_ch(env, "ch", {k: tuple(v) for k, v in ct.items()})
    out["ch"] = {t: pick((lc.get("targets") or {}).get(t), CK) for t in ct}
    out["ch_cluster"] = lc.get("cluster")
except Exception as e:
    lc = {}; out["ch_error"] = "%s: %s" % (type(e).__name__, str(e)[:300])
out["live_read_at"] = [lo.get("read_at"), lc.get("read_at")]
# D-408: each primary shard's store and its segments with their committed flag (GET only)
try:
    h = os_http(env)
    out["os_shards"] = {}
    for tbl, idx in ot.items():
        c1, sh = h.json("GET", "/_cat/shards/%s?format=json&bytes=b&h=index,shard,prirep,state,store" % idx,
                        timeout_s=60)
        c2, sg = h.json("GET", "/_cat/segments/%s?format=json&bytes=b&h=index,shard,prirep,segment,size,committed"
                        % idx, timeout_s=120)
        if c1 != 200 or c2 != 200:
            out.setdefault("os_shards_error", []).append("%s: %s %s" % (tbl, c1, c2))
            continue
        rows = {}
        for s in sh or []:
            if s.get("prirep") == "p":
                rows[int(s["shard"])] = {"shard": int(s["shard"]), "store": int(s.get("store") or 0), "seg_bytes": 0,
                                         "segments": 0, "uncommitted": 0}
        for s in sg or []:
            r = rows.get(int(s["shard"])) if s.get("prirep") == "p" else None
            if r is None:
                continue
            r["seg_bytes"] += int(s.get("size") or 0)
            r["segments"] += 1
            r["uncommitted"] += 0 if str(s.get("committed")).lower() == "true" else 1
        out["os_shards"][tbl] = [rows[k] for k in sorted(rows)]
except Exception as e:
    out["os_shards_error"] = "%s: %s" % (type(e).__name__, str(e)[:300])
try:
    code, j = os_http(env).json("GET", "/_cluster/settings?flat_settings=true&include_defaults=true", timeout_s=60)
    out["settings"] = {"code": code, "persistent": (j or {}).get("persistent") or {},
                       "transient": (j or {}).get("transient") or {}, "defaults": (j or {}).get("defaults") or {}}
except Exception as e:
    out["settings"] = {"code": None, "error": "%s: %s" % (type(e).__name__, str(e)[:300])}
print("COMBINEDLIVE " + json.dumps(out, default=str))
'''


def targets_of(job: dict) -> tuple:
    """The tables the run's storage test read: ({table: OpenSearch index}, {table: [database, table]})."""
    ot, ct = {}, {}
    for t, v in ((job.get("sto_ident") or {}).get("os") or {}).get("targets", {}).items():
        ot[t] = v.get("alias") or v.get("index")
    for t, v in ((job.get("sto_ident") or {}).get("ch") or {}).get("targets", {}).items():
        db, local = str(v.get("table")).split(".", 1)
        ct[t] = [db, local[:-len("_local")] if local.endswith("_local") else local]
    return ot, ct


def ssh_args(home: str, stack: str, env: dict) -> list:
    return ["-F", "/dev/null", "-i", env["ssh"]["key_file"], "-o", "StrictHostKeyChecking=yes",
            "-o", "UserKnownHostsFile=%s" % os.path.join(home, "stacks", stack, "known_hosts"),
            "-o", "ConnectTimeout=10", "-o", "BatchMode=yes"]


def read_one(home: str, job: dict, run=subprocess.run, timeout=600) -> dict:
    """Run the reader on the job's client A; {error} when the stack cannot be reached."""
    st = job["stack"]
    try:
        with open(os.path.join(home, "stacks", st, "env.json")) as f:
            env = json.load(f)
    except (OSError, ValueError) as e:
        return {"run": job["run"], "error": "no env.json for stack %s: %s" % (st, e)}
    ot, ct = targets_of(job)
    host = "%s@%s" % (env["ssh"].get("user", "ubuntu"), env["clients"][0]["public_ip"])
    cmd = "/opt/obench/venv/bin/python - combined_live %s %s %s" % (
        shlex.quote(job["run"]), shlex.quote(json.dumps(ot)), shlex.quote(json.dumps(ct)))
    try:
        r = run(["ssh", *ssh_args(home, st, env), host, cmd], input=READER, capture_output=True, text=True,
                timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"run": job["run"], "error": "reader timed out"}
    for ln in (r.stdout or "").splitlines():
        if ln.startswith("COMBINEDLIVE "):
            return json.loads(ln[len("COMBINEDLIVE "):])
    return {"run": job["run"], "error": "reader rc %s: %s" % (r.returncode, (r.stderr or "")[-300:])}


def read_all(jobs: list, homes: dict, log=print, run=subprocess.run) -> dict:
    out = {}
    for j in jobs:
        x = read_one(homes[j["campaign"]], j, run=run)
        x["stack"] = j["stack"]
        out["%s|%s" % (j["wl"], j["label"])] = x
        log("live %s %s: %s" % (j["stack"], j["run"], x.get("error") or ("busy" if x.get("busy") else "read")))
    return out
