# SPDX-License-Identifier: Apache-2.0
"""D-343, D-344: update a kept stack's OpenSearch domain to a given service-software build and prove that nothing
else changed.

    obench env software-update --env /opt/obench-campaign/stacks/<run>/env.json --to <build> --dry-run
    obench env software-update --env /opt/obench-campaign/stacks/<run>/env.json --to <build> --confirm <run>
        [--timeout-h 6] [--poll-s 60] [--home /opt/obench-campaign]

Run on the controller (`deploy/os-update.sh` does it from an operator checkout). Steps:

1. Refusals, before anything is written: the env is an external domain; the stack is leased (the registry's
   `leases`); a registered campaign whose engine unit is active has a job on the stack that has not ended; the
   domain is Processing or an update is pending or in progress; the target is not the domain's `NewVersion` with
   `UpdateAvailable` true. A domain already on the target reports "already on <build>" and exits 0.
2. Before: on the stack's client A (the domain accepts only the client security group) a read-only capture of
   `_cat/indices?expand_wildcards=all` (docs, deleted docs, store, segments per index), `_cat/aliases`,
   `_index_template`, `_ingest/pipeline`, `_cluster/settings` (flat, with defaults), every index's flat settings and
   mapping (and their SHA-256), the shard placement (`_cat/shards`, data nodes numbered in name order, D-274) and the
   cluster health, then the D-294 data check (OpenSearch side: the row check's readings against the tier's dataset)
   and the D-249 settings check of the round indexes the client's run env names. Both checks must pass. On the
   controller: `describe-domain` and the D-275 record of it.
3. Update (not with --dry-run; --confirm <run id> is required): the stack is leased to `os-software-update` in the
   registry for the whole update (a campaign added meanwhile is refused, an engine leaves the stack alone), then
   `start-service-software-update --schedule-at NOW`, and `describe-domain` every --poll-s seconds until
   UpdateStatus COMPLETED, CurrentVersion the target and Processing false; each change of the update state is
   recorded with its time. Past --timeout-h, or when the update ends without the target, the command stops with
   rc 5 (nothing is cancelled).
4. After: the cluster is waited for (green, nothing relocating or initializing, at most --settle-s), the capture and
   both checks are taken again and compared (`compare`). Must be equal: the index list, documents and deleted
   documents per index and per shard, every index's settings and mapping, aliases, index templates, ingest
   pipelines, the persistent and transient cluster settings except the allocation filters a blue/green deployment
   uses to move shards, the data node count, health green, every index evenly placed. Allowed to differ and
   recorded: store bytes and segment counts (a blue/green deployment migrates the data to new nodes, which copies
   and can merge segments), node names and which node holds which shard (new nodes), and the cluster setting
   defaults (a new build may ship new defaults: the reason rounds before and after are not pooled, D-02).
5. Record: env.json `os.service_software`, `os.domain_config` (D-275) and `os.service_software_updates` are written
   on the controller (backup `env.json.bak-<UTC>`, a temporary file, os.replace) and copied to the run's S3 env.json
   that the clients pull; `stacks/<run>/software-update-<UTC>.json` holds every step, its time and the diff, written
   after each step. rc 0 when the domain is on the target and nothing differs outside the allowed list, else 4.

--dry-run evaluates every refusal, takes the before capture and both checks (read-only), prints what it would do and
writes nothing on the controller. The reports show the update next to the service software (report_note).

The client part (`client` subcommand) runs with the client's own code tree: this file is copied to client A and run
there with PYTHONPATH at the tree's harness/, so the checks use the code that created the indexes.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HOME = "/opt/obench-campaign"
LEASE_HOLDER = "os-software-update"
POLL_S = 60
TIMEOUT_H = 6.0
SETTLE_S = 1800
BUILD_RX = re.compile(r"^OpenSearch_\d+_\d+_R\d{8}(-P\d+)?$")
CAT_H = "index,health,status,pri,rep,docs.count,docs.deleted,store.size,pri.store.size,segments.count"
TERMINAL = ("done", "halted", "failed_deploy", "rejected", "historical")
PENDING = ("PENDING_UPDATE", "IN_PROGRESS")
# persistent/transient cluster settings a blue/green deployment sets to move shards off the old nodes
ALLOC_FILTER = re.compile(r"^cluster\.routing\.allocation\.(exclude|include|require)\.")
CLIENT_DIR = "/home/ubuntu/camp"
CLIENT_FILE = CLIENT_DIR + "/obench-swupdate.py"
CLIENT_PY = "/opt/obench/venv/bin/python"
# the service's own description of what the command relies on (AWS API reference and developer guide pages)
DOCS = {"api": "StartServiceSoftwareUpdate (ScheduleAt NOW | TIMESTAMP | OFF_PEAK_WINDOW)",
        "updates": "Service software updates in Amazon OpenSearch Service (every update is a blue/green deployment)",
        "blue_green": "Making configuration changes in Amazon OpenSearch Service (the data is migrated to new nodes)"}


def iso(t: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if t is None else t))


def stamp(t: float | None = None) -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(time.time() if t is None else t))


def sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# --------------------------------------------------------------------------------------------- refusals
def registry(home: Path) -> dict:
    try:
        d = json.loads((Path(home) / "campaigns.json").read_text())
    except (OSError, ValueError):
        return {"campaigns": [], "leases": []}
    if isinstance(d, list):
        d = {"campaigns": d, "leases": []}
    return d if isinstance(d, dict) else {"campaigns": [], "leases": []}


def sh_run(argv: list) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=120)


def claims(reg: dict, run: str, sh=sh_run, own_pid: int | None = None) -> list:
    """Why a campaign holds stack `run`: a lease (except a stale one of this command whose process is gone), or a
    job of an active campaign (its engine unit active) that has not ended. -> reasons."""
    out = []
    for le in reg.get("leases") or []:
        if le.get("stack") != run:
            continue
        if le.get("leased_to") == LEASE_HOLDER and le.get("pid") and not _alive(le["pid"]) and le["pid"] != own_pid:
            continue                     # a stale lease of an earlier update whose process ended
        out.append("stack %s is leased to %s since %s" % (run, le.get("leased_to"), le.get("since")))
    for c in reg.get("campaigns") or []:
        if not c.get("engine_unit"):
            continue
        r = sh(["systemctl", "is-active", c["engine_unit"]])
        if (r.stdout or "").strip() != "active":
            continue
        try:
            st = json.loads(Path(c.get("state_path") or Path(c.get("home") or "") / "state" /
                                 "campaign-state.json").read_text())
        except (OSError, ValueError):
            out.append("campaign %s (%s, active): its state cannot be read" % (c.get("id"), c["engine_unit"]))
            continue
        for jid, js in sorted((st.get("jobs") or {}).items()):
            if js.get("run") == run and js.get("phase") not in TERMINAL:
                out.append("stack %s: job %s of campaign %s (%s, active) is %s" % (
                    run, jid, c.get("id"), c["engine_unit"], js.get("phase")))
    return out


def _alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def sso_view(ds: dict) -> dict:
    s = ds.get("ServiceSoftwareOptions") or {}
    return {k: s.get(k) for k in ("CurrentVersion", "NewVersion", "UpdateAvailable", "UpdateStatus", "Cancellable",
                                  "OptionalDeployment", "AutomatedUpdateDate", "Description")}


def domain_state(ds: dict) -> dict:
    s = ds.get("ServiceSoftwareOptions") or {}
    return {"UpdateStatus": s.get("UpdateStatus"), "CurrentVersion": s.get("CurrentVersion"),
            "NewVersion": s.get("NewVersion"), "UpdateAvailable": s.get("UpdateAvailable"),
            "Processing": ds.get("Processing"), "DomainProcessingStatus": ds.get("DomainProcessingStatus")}


def evaluate(ds: dict, target: str, held: list) -> tuple:
    """-> (verdict, checks): verdict "already", "refused" or "eligible"; checks: [{check, ok, value}] in order."""
    s = ds.get("ServiceSoftwareOptions") or {}
    cur = s.get("CurrentVersion")
    checks = [{"check": "no campaign holds the stack (lease, or an active campaign's job that has not ended)",
               "ok": not held, "value": held or "none"},
              {"check": "domain not Processing", "ok": ds.get("Processing") is False,
               "value": ds.get("Processing")},
              {"check": "no update pending or in progress", "ok": s.get("UpdateStatus") not in PENDING,
               "value": s.get("UpdateStatus")},
              {"check": "target is NewVersion with UpdateAvailable true",
               "ok": s.get("UpdateAvailable") is True and s.get("NewVersion") == target,
               "value": "NewVersion %s, UpdateAvailable %s" % (s.get("NewVersion") or "none",
                                                               s.get("UpdateAvailable"))},
              {"check": "domain not already on the target", "ok": cur != target, "value": cur}]
    if cur == target:
        return "already", checks
    return ("eligible" if all(c["ok"] for c in checks) else "refused"), checks


# ---------------------------------------------------------------------------------- client-side capture
def _rows(j):
    return j if isinstance(j, list) else []


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def capture_http(h) -> dict:
    """The read-only capture over HTTP (h.json(method, path) -> (status, body)); pure apart from h."""
    out = {"captured_at": iso(), "errors": []}

    def get(path, missing=None):
        code, j = h.json("GET", path, timeout_s=300)
        if code == 404 and missing is not None:
            return missing
        if code != 200:
            out["errors"].append("GET %s: HTTP %s %s" % (path.split("?")[0], code, str(j)[:200]))
            return None
        return j
    cat = get("/_cat/indices?expand_wildcards=all&format=json&bytes=b&h=" + CAT_H)
    out["indices"] = {r.get("index"): {"health": r.get("health"), "status": r.get("status"), "pri": _int(r.get("pri")),
                                      "rep": _int(r.get("rep")), "docs": _int(r.get("docs.count")),
                                      "docs_deleted": _int(r.get("docs.deleted")),
                                      "store_bytes": _int(r.get("store.size")),
                                      "pri_store_bytes": _int(r.get("pri.store.size")),
                                      "segments": _int(r.get("segments.count"))} for r in _rows(cat)}
    al = get("/_cat/aliases?format=json&expand_wildcards=all")
    out["aliases"] = sorted((json.dumps(r, sort_keys=True) for r in _rows(al)))
    out["index_templates"] = get("/_index_template", missing={"index_templates": []})
    out["ingest_pipelines"] = get("/_ingest/pipeline", missing={})
    cs = get("/_cluster/settings?flat_settings=true&include_defaults=true") or {}
    out["cluster_settings"] = {k: cs.get(k) or {} for k in ("persistent", "transient", "defaults")}
    st = get("/_all/_settings?flat_settings=true&expand_wildcards=all") or {}
    mp = get("/_all/_mapping?expand_wildcards=all") or {}
    out["index_settings"] = {ix: (v or {}).get("settings") or {} for ix, v in st.items()}
    out["mappings"] = {ix: (v or {}).get("mappings") or {} for ix, v in mp.items()}
    out["hashes"] = {ix: {"settings": sha(out["index_settings"].get(ix)), "mapping": sha(out["mappings"].get(ix))}
                     for ix in sorted(set(out["index_settings"]) | set(out["mappings"]))}
    sh_ = get("/_cat/shards?format=json&bytes=b&h=index,shard,prirep,state,docs,store,node")
    nd = get("/_cat/nodes?format=json&h=name,node.role")
    out["placement"] = placement(_rows(sh_), _rows(nd))
    out["health"] = get("/_cluster/health")
    return out


def placement(shards: list, nodes: list) -> dict:
    """D-274's view: data nodes numbered in name order; per index the shards per data node and the docs per shard
    copy ({"<shard>/<p|r>": docs}). No node name is recorded."""
    data = sorted(str(n.get("name")) for n in nodes if "d" in str(n.get("node.role") or ""))
    num = {n: i + 1 for i, n in enumerate(data)}
    per = {}
    for s in shards:
        ix = s.get("index")
        p = per.setdefault(ix, {"per_node": {}, "docs": {}, "states": {}, "store": {}})
        node = num.get(str(s.get("node")), "unassigned" if not s.get("node") else "not a data node")
        key = "data node %s" % node if isinstance(node, int) else node
        p["per_node"][key] = p["per_node"].get(key, 0) + 1
        sk = "%s/%s" % (s.get("shard"), s.get("prirep"))
        p["docs"][sk] = _int(s.get("docs"))
        p["store"][sk] = _int(s.get("store"))
        p["states"][str(s.get("state"))] = p["states"].get(str(s.get("state")), 0) + 1
    for ix, p in per.items():
        n = sum(p["per_node"].values())
        cap = math.ceil(n / len(data)) if data else n
        on = [v for k, v in p["per_node"].items() if k.startswith("data node ")]
        p["shards"] = n
        p["even"] = bool(data) and sum(on) == n and max(on or [0]) <= cap
    return {"data_nodes": len(data), "indices": per}


def client_checks(env: dict) -> dict:
    """The D-294 data check (OpenSearch side) and the D-249 settings check of the round indexes the client's run env
    names, with the client's own code tree."""
    from obench.env import names
    out = {}
    try:
        from obench.datacheck import check, problem
        try:
            from obench.datacheck import signals_of
            sigs = signals_of(env)
        except ImportError:
            sigs = ("logs", "spans")
        from obench.context import dataset
        key = "datasets_w2" if env.get("workload") == "w2" else "datasets"
        tiers = sorted((env.get(key) or {}).keys())
        if len(tiers) != 1:
            raise ValueError("the run env names %d tiers (%s), not one" % (len(tiers), tiers))
        e = dict(env, system="os")
        rec = check(lambda s: e, ["os"], dataset(env, tiers[0]), signals=sigs)
        syn = bool(rec.get("synthetic"))       # no Parquet files on the client: counts from the manifest only
        out["datacheck"] = {"ok": bool(rec.get("ok")) and not syn, "tier": tiers[0], "synthetic": syn,
                            "problem": problem(rec) or ("the expected values are a stub from the manifest (the "
                                                        "dataset's Parquet files are not on client A)"
                                                        if syn else None),
                            "checks": [{k: c.get(k) for k in ("system", "signal", "ok")} | {
                                "totals": (c.get("rows") or {}).get("totals"),
                                "error": (c.get("rows") or {}).get("error")} for c in rec.get("checks") or []]}
    except Exception as e:  # noqa: BLE001  a check that cannot run is a failed check
        out["datacheck"] = {"ok": False, "problem": "the data check could not run: %s: %s" % (type(e).__name__,
                                                                                             str(e)[:300])}
    try:
        from obench.loaders.os_bulk import TARGETS, settings_check, settings_problem
        nm = names(env)
        if env.get("workload") == "w2":
            from obench.loaders.os_bulk import W2_TARGET
            idx = {"w2": nm[W2_TARGET[0]]}
        else:
            idx = {t: nm[k] for t, (k, _, _) in TARGETS.items()}
        rec = settings_check(env, idx)
        out["settings"] = {"ok": bool(rec.get("ok")), "problem": settings_problem(rec),
                           "indices": {k: {"target": v.get("target"), "status": v.get("status")}
                                       for k, v in (rec.get("indices") or {}).items()}}
    except Exception as e:  # noqa: BLE001
        out["settings"] = {"ok": False, "problem": "the settings check could not run: %s: %s" % (type(e).__name__,
                                                                                                str(e)[:300])}
    return out


def wait_green(h, settle_s: float, poll_s: float = 30.0, sleep=time.sleep, clock=time.time) -> dict:
    """Wait (at most settle_s) until the cluster is green with nothing relocating, initializing or unassigned."""
    t_end = clock() + settle_s
    while True:
        code, j = h.json("GET", "/_cluster/health", timeout_s=120)
        j = j if isinstance(j, dict) else {}
        ok = code == 200 and j.get("status") == "green" and not any(
            j.get(k) for k in ("relocating_shards", "initializing_shards", "unassigned_shards"))
        if ok or clock() >= t_end:
            return {"settled": ok, "at": iso(), "health": j}
        sleep(poll_s)


def client_main(argv) -> int:
    ap = argparse.ArgumentParser(prog="obench-swupdate client")
    ap.add_argument("--env", required=True)
    ap.add_argument("--settle-s", type=float, default=0)
    ap.add_argument("--no-checks", action="store_true")
    a = ap.parse_args(argv)
    from obench.backends.ppl import os_http
    env = json.load(open(os.path.expanduser(a.env)))
    h = os_http(env)
    out = {"settle": wait_green(h, a.settle_s) if a.settle_s else None}
    out["capture"] = capture_http(h)
    out["checks"] = None if a.no_checks else client_checks(env)
    print(json.dumps(out, sort_keys=True))
    return 0


# ------------------------------------------------------------------------------------------- compare
def _dict_diff(a: dict, b: dict, limit=50) -> list:
    keys = sorted(set(a) | set(b))
    return [{"key": k, "before": a.get(k), "after": b.get(k)} for k in keys if a.get(k) != b.get(k)][:limit]


def service_owned(ix: str) -> bool:
    """An index the service or its plugins own (the name starts with '.'): not benchmark data, and a new build may
    change it; its differences are recorded, not failed."""
    return str(ix).startswith(".")


def compare(before: dict, after: dict, domain_before: dict | None = None, domain_after: dict | None = None) -> dict:
    """Every capture before against after. -> {ok, differences: [...], allowed: [...]}; `differences` fail the
    update, `allowed` are recorded (store bytes, segments, node names and shard-to-node mapping, setting defaults,
    service-owned indexes). With the D-275 domain records, every field but the service software must be equal."""
    bad, allowed = [], []

    def fail(d):          # a difference of a service-owned index is recorded with the allowed ones
        what = str(d.get("what") or "")
        ix = what[len("index "):].split(":")[0] if what.startswith("index ") else None
        (allowed if ix is not None and service_owned(ix) else bad).append(
            dict(d, service_owned=True) if ix is not None and service_owned(ix) else d)
    bi, ai = before.get("indices") or {}, after.get("indices") or {}
    for own in (False, True):
        b_, a_ = {x for x in bi if service_owned(x) == own}, {x for x in ai if service_owned(x) == own}
        if b_ != a_:
            (allowed.append if own else bad.append)({"what": "index list" + (" (service-owned)" if own else ""),
                                                     "before_only": sorted(b_ - a_), "after_only": sorted(a_ - b_)})
    for ix in sorted(set(bi) & set(ai)):
        b, a = bi[ix], ai[ix]
        for k in ("docs", "docs_deleted", "pri", "rep", "status"):
            if b.get(k) != a.get(k):
                fail({"what": "index %s: %s" % (ix, k), "before": b.get(k), "after": a.get(k)})
        if a.get("health") != "green":
            fail({"what": "index %s: health" % ix, "before": b.get("health"), "after": a.get("health")})
        for k in ("store_bytes", "pri_store_bytes", "segments"):
            if b.get(k) != a.get(k):
                allowed.append({"what": "index %s: %s" % (ix, k), "before": b.get(k), "after": a.get(k),
                                "change_pct": round(100.0 * (a[k] - b[k]) / b[k], 3)
                                if isinstance(a.get(k), int) and b.get(k) else None})
    bh, ah = before.get("hashes") or {}, after.get("hashes") or {}
    for ix in sorted(set(bh) | set(ah)):
        for k, src in (("settings", "index_settings"), ("mapping", "mappings")):
            if (bh.get(ix) or {}).get(k) != (ah.get(ix) or {}).get(k):
                bv, av = (before.get(src) or {}).get(ix), (after.get(src) or {}).get(ix)
                d = _dict_diff(bv, av) if isinstance(bv, dict) and isinstance(av, dict) and k == "settings" else None
                fail({"what": "index %s: %s" % (ix, k), "diff": d,
                      "before_sha256": (bh.get(ix) or {}).get(k), "after_sha256": (ah.get(ix) or {}).get(k)})
    for k in ("aliases", "index_templates", "ingest_pipelines"):
        if sha(before.get(k)) != sha(after.get(k)):
            fail({"what": k, "before_sha256": sha(before.get(k)), "after_sha256": sha(after.get(k))})
    bc, ac = before.get("cluster_settings") or {}, after.get("cluster_settings") or {}
    for scope in ("persistent", "transient"):
        for d in _dict_diff(bc.get(scope) or {}, ac.get(scope) or {}, limit=1000):
            (allowed.append if ALLOC_FILTER.match(d["key"]) else fail)(dict(d, what="cluster setting (%s)" % scope))
    dd = _dict_diff(bc.get("defaults") or {}, ac.get("defaults") or {}, limit=1000)
    if dd:
        allowed.append({"what": "cluster setting defaults", "count": len(dd), "diff": dd[:200]})
    bp, ap_ = before.get("placement") or {}, after.get("placement") or {}
    if bp.get("data_nodes") != ap_.get("data_nodes"):
        fail({"what": "data nodes", "before": bp.get("data_nodes"), "after": ap_.get("data_nodes")})
    for ix, p in sorted((ap_.get("indices") or {}).items()):
        q = (bp.get("indices") or {}).get(ix) or {}
        if not p.get("even"):
            fail({"what": "index %s: shard placement not even" % ix, "after": p.get("per_node")})
        if q and q.get("docs") != p.get("docs"):
            fail({"what": "index %s: docs per shard copy" % ix, "before": q.get("docs"), "after": p.get("docs")})
        if q and sorted(q.get("per_node", {}).values()) != sorted(p.get("per_node", {}).values()):
            allowed.append({"what": "index %s: shards per data node" % ix, "before": q.get("per_node"),
                            "after": p.get("per_node")})
    h = after.get("health") or {}
    if h.get("status") != "green" or any(h.get(k) for k in ("relocating_shards", "initializing_shards",
                                                             "unassigned_shards")):
        fail({"what": "cluster health", "after": {k: h.get(k) for k in (
            "status", "relocating_shards", "initializing_shards", "unassigned_shards")}})
    for k in ("number_of_nodes", "number_of_data_nodes"):     # shard counts: per index above (service-owned apart)
        if (before.get("health") or {}).get(k) != h.get(k):
            fail({"what": "cluster health %s" % k, "before": (before.get("health") or {}).get(k),
                  "after": h.get(k)})
    if after.get("errors"):
        fail({"what": "capture errors after", "errors": after["errors"]})
    if domain_before is not None and domain_after is not None:
        skip = ("service_software", "recorded_at")
        for d in _dict_diff({k: v for k, v in domain_before.items() if k not in skip},
                            {k: v for k, v in domain_after.items() if k not in skip}):
            fail(dict(d, what="domain configuration (describe-domain, D-275)"))
    return {"ok": not bad, "differences": bad, "allowed": allowed}


def checks_summary(chk: dict | None) -> dict:
    """The checks in one line each: the D-294 data check's tier and rows per signal, D-249's status per index."""
    c = chk or {}
    dc, st = c.get("datacheck") or {}, c.get("settings") or {}
    return {"D-294 data check": {"ok": dc.get("ok"), "tier": dc.get("tier"), "synthetic": dc.get("synthetic"),
                                 "rows": {"%s %s" % (x.get("system"), x.get("signal")): (x.get("totals") or {}).get(
                                     "rows") for x in dc.get("checks") or []}},
            "D-249 settings check": {"ok": st.get("ok"), "indices": {k: v.get("status") for k, v in (
                st.get("indices") or {}).items()}}}


def checks_problem(chk: dict | None) -> str | None:
    if not chk:
        return "no checks"
    p = [c.get("problem") or "%s not ok" % k for k, c in sorted(chk.items()) if not (c or {}).get("ok")]
    return "; ".join(p) or None


# ----------------------------------------------------------------------------------------- controller
def ssh_args(env: dict, env_path: Path) -> list:
    return ["-F", "/dev/null", "-i", env["ssh"]["key_file"], "-o", "StrictHostKeyChecking=accept-new",
            "-o", "UserKnownHostsFile=%s" % (Path(env_path).parent / "known_hosts"), "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=8", "-o", "BatchMode=yes"]


def remote_client(env: dict, env_path: Path, settle_s: float = 0, timeout_s: int = 5400) -> dict:
    """This file copied to client A and run there (`client`): -> its JSON answer."""
    host = "%s@%s" % ((env.get("ssh") or {}).get("user", "ubuntu"), env["clients"][0]["public_ip"])
    o = ssh_args(env, env_path)
    r = subprocess.run(["ssh", *o, host, "mkdir -p %s" % CLIENT_DIR], capture_output=True, text=True, timeout=120)
    if r.returncode == 0:
        r = subprocess.run(["scp", "-q", *o, str(Path(__file__).resolve()), "%s:%s" % (host, CLIENT_FILE)],
                           capture_output=True, text=True, timeout=300)
    if r.returncode:
        raise RuntimeError("client A of %s: copy failed: %s" % (env["run_id"], (r.stderr or "")[-300:]))
    cmd = "cd ~/obench/harness && PYTHONPATH=. timeout %d %s %s client --env ~/run/env-run.json%s; rc=$?; rm -f %s; " \
          "exit $rc" % (timeout_s, CLIENT_PY, CLIENT_FILE, " --settle-s %d" % settle_s if settle_s else "", CLIENT_FILE)
    r = subprocess.run(["ssh", *o, host, cmd], capture_output=True, text=True, timeout=timeout_s + 120)
    if r.returncode:
        raise RuntimeError("client A of %s: capture failed (rc %s): %s" % (env["run_id"], r.returncode,
                                                                           (r.stderr or "")[-500:]))
    return json.loads(r.stdout.strip().splitlines()[-1])


def update_env(env_path: Path, ds: dict, entry: dict, aws=None, now=None) -> dict:
    """env.json `os.service_software`, `os.domain_config` (D-275) and `os.service_software_updates`: a backup copy,
    a temporary file in the same directory (the file's mode kept), flushed, os.replace; then the S3 copy."""
    from .qualify.osinfo import domain_config
    p = Path(env_path)
    env = json.loads(p.read_text())
    o = env["os"]
    o["service_software"] = {k: v for k, v in (ds.get("ServiceSoftwareOptions") or {}).items()}
    o["domain_config"] = dict(domain_config(ds), recorded_at=iso(now))
    o["service_software_updates"] = list(o.get("service_software_updates") or []) + [entry]
    bak = p.with_name("env.json.bak-%s" % stamp(now))
    shutil.copy2(p, bak)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".env.json.")
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(env, indent=1, sort_keys=True))
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, p.stat().st_mode & 0o777)
    os.replace(tmp, p)
    if aws is not None and env.get("bucket"):
        aws("s3", "cp", str(p), "s3://%s/runs/%s/env.json" % (env["bucket"], env["run_id"]), parse=False)
    return {"backup": bak.name, "s3": "runs/%s/env.json" % env["run_id"] if env.get("bucket") else None}


def lease(home: Path, run: str, take: bool, account=None) -> None:
    """The registry lease of the stack to os-software-update (take) or its release, under the registry's lock."""
    from .campaign import registry as reg

    class _E:
        bind = {"registry": str(Path(home) / "campaigns.json")}
    p = reg.path(_E)
    with reg._locked(p):
        d = reg._load(p)
        d["leases"] = [x for x in d["leases"] if not (x.get("stack") == run and x.get("leased_to") == LEASE_HOLDER)]
        if take:
            d["leases"].append({"stack": run, "leased_to": LEASE_HOLDER, "since": iso(), "account": account,
                                "pid": os.getpid()})
        reg._save(p, d)


class Update:
    def __init__(self, env_path, aws, target, home=HOME, dry_run=True, confirm=None, timeout_s=TIMEOUT_H * 3600,
                 poll_s=POLL_S, settle_s=SETTLE_S, client=remote_client, sh=sh_run, sleep=time.sleep,
                 clock=time.time, out=print):
        self.env_path, self.aws, self.target, self.home = Path(env_path), aws, target, Path(home)
        self.dry_run, self.confirm, self.timeout_s, self.poll_s, self.settle_s = (dry_run, confirm, timeout_s,
                                                                                 poll_s, settle_s)
        self.client, self.sh, self.sleep, self.clock, self.out = client, sh, sleep, clock, out
        self.path = None
        self.rec = {"schema": "obench-software-update/1", "target": target, "dry_run": dry_run, "steps": [],
                    "status_changes": [], "docs": DOCS}

    def step(self, name, **kw):
        s = dict(step=name, at=iso(self.clock()), **kw)
        self.rec["steps"].append(s)
        self.out("%s %s %s" % (s["at"], name, json.dumps({k: v for k, v in kw.items() if k != "capture"},
                                                          sort_keys=True, default=str)[:600]))
        self.save()

    def save(self):
        if self.path is None or self.dry_run:
            return
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".swu.")
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(self.rec, indent=1, sort_keys=True, default=str))
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def describe(self) -> dict:
        return (self.aws.must("opensearch", "describe-domain", "--domain-name", self.domain) or {}).get(
            "DomainStatus") or {}

    def end(self, rc, result, **kw):
        self.rec.update(rc=rc, result=result, ended_at=iso(self.clock()), **kw)
        self.step("end", rc=rc, result=result)
        return rc

    def run(self) -> int:
        if not BUILD_RX.match(self.target or ""):
            raise SystemExit("--to %r: give a service-software build like OpenSearch_3_9_R20261119-P2" % self.target)
        env = json.loads(self.env_path.read_text())
        run = env["run_id"]
        self.rec.update(run_id=run, env=str(self.env_path), started_at=iso(self.clock()))
        if not self.dry_run:
            if self.confirm != run:
                raise SystemExit("refusing the update of %s: pass --confirm %s (or --dry-run)" % (run, run))
            self.path = self.env_path.parent / ("software-update-%s.json" % stamp(self.clock()))
        if (env.get("os") or {}).get("external"):
            return self.end(3, "refused", reasons=["an external OpenSearch domain (D-171) is not ours to update"])
        self.domain = env["os"]["domain"]
        self.rec["domain"] = self.domain
        held = claims(registry(self.home), run, self.sh, own_pid=os.getpid())
        ds = self.describe()
        verdict, checks = evaluate(ds, self.target, held)
        self.ds_before = ds
        self.rec["before_domain"] = {"service_software": sso_view(ds), "state": domain_state(ds)}
        self.step("refusal checks", verdict=verdict, checks=checks)
        if verdict == "already":
            self.out("already on %s" % self.target)
            return self.end(0, "already on %s" % self.target)
        if verdict == "refused":
            return self.end(3, "refused", reasons=[c["check"] + ": " + str(c["value"]) for c in checks
                                                   if not c["ok"]])
        frm = ds["ServiceSoftwareOptions"]["CurrentVersion"]
        self.rec["from"] = frm
        if not self.dry_run:
            lease(self.home, run, True, account=env.get("account"))
            self.step("lease", leased_to=LEASE_HOLDER)
        try:
            return self._update(env, run, frm)
        except Exception as e:  # noqa: BLE001  recorded, then the command fails
            return self.end(6, "error: %s: %s" % (type(e).__name__, str(e)[:500]))
        finally:
            if not self.dry_run:
                lease(self.home, run, False)
                self.rec["steps"].append({"step": "lease released", "at": iso(self.clock())})
                self.save()

    def _update(self, env, run, frm) -> int:
        b = self.client(env, self.env_path, 0)
        self.rec["before"] = b
        bp = checks_problem(b.get("checks"))
        cap = b.get("capture") or {}
        self.step("before capture", indices={k: v.get("docs") for k, v in (cap.get("indices") or {}).items()},
                  data_nodes=(cap.get("placement") or {}).get("data_nodes"),
                  health=(cap.get("health") or {}).get("status"), errors=cap.get("errors"),
                  checks=checks_summary(b.get("checks")), problem=bp)
        if bp or cap.get("errors"):
            return self.end(3, "refused", reasons=["before the update: %s" % (bp or cap["errors"])])
        plan = ["start-service-software-update --domain-name %s --schedule-at NOW (%s -> %s)" % (
                    self.domain, frm, self.target),
                "describe-domain every %d s until UpdateStatus COMPLETED, CurrentVersion %s, Processing false "
                "(timeout %.1f h)" % (self.poll_s, self.target, self.timeout_s / 3600.0),
                "wait for green with nothing relocating (at most %d s), capture again, D-294 and D-249 checks, "
                "compare" % self.settle_s,
                "env.json os.service_software, os.domain_config, os.service_software_updates (backup, atomic) and "
                "its S3 copy; record %s/software-update-<UTC>.json" % self.env_path.parent]
        if self.dry_run:
            self.step("dry run: would", plan=plan)
            return self.end(0, "dry run: eligible, %s -> %s; nothing changed" % (frm, self.target))
        r = self.aws("opensearch", "start-service-software-update", "--domain-name", self.domain,
                     "--schedule-at", "NOW")
        self.step("start-service-software-update", response=(r or {}).get("ServiceSoftwareOptions"))
        t0, last, seen_pending = self.clock(), None, False
        while True:
            ds = self.describe()
            st = domain_state(ds)
            if st != last:
                self.rec["status_changes"].append(dict(st, at=iso(self.clock())))
                self.step("update state", **st)
                last = st
            seen_pending = seen_pending or st["UpdateStatus"] in PENDING or bool(st["Processing"])
            if st["UpdateStatus"] == "COMPLETED" and st["CurrentVersion"] == self.target and \
                    st["Processing"] is False:
                break
            if seen_pending and st["UpdateStatus"] not in PENDING and not st["Processing"] and \
                    st["CurrentVersion"] != self.target:
                return self.end(5, "the update ended without the target (%s, %s)" % (st["UpdateStatus"],
                                                                                   st["CurrentVersion"]))
            if self.clock() - t0 > self.timeout_s:
                return self.end(5, "timeout after %.1f h: %s (nothing cancelled)" % (self.timeout_s / 3600.0,
                                                                                     st))
            self.sleep(self.poll_s)
        self.rec["update_s"] = round(self.clock() - t0)
        a = self.client(env, self.env_path, self.settle_s)
        self.rec["after"] = a
        from .qualify.osinfo import domain_config
        ds_after = self.describe()
        diff = compare(b.get("capture") or {}, a.get("capture") or {}, domain_config(self.ds_before),
                       domain_config(ds_after))
        ap = checks_problem(a.get("checks"))
        if ap:
            diff["differences"].append({"what": "checks after the update", "problem": ap})
            diff["ok"] = False
        if a.get("settle") and not a["settle"].get("settled"):
            diff["differences"].append({"what": "cluster not settled within %d s" % self.settle_s,
                                        "health": a["settle"].get("health")})
            diff["ok"] = False
        self.rec["compare"] = diff
        self.step("compare", ok=diff["ok"], differences=[d.get("what") for d in diff["differences"]],
                  allowed=[d.get("what") for d in diff["allowed"]], checks=checks_summary(a.get("checks")))
        ds = ds_after
        entry = {"from": frm, "to": self.target, "started_at": self.rec["started_at"],
                 "completed_at": iso(self.clock()), "record": self.path.name, "compare_ok": diff["ok"]}
        w = update_env(self.env_path, ds, entry, aws=self.aws, now=self.clock())
        self.step("env.json", **w)
        if not diff["ok"]:
            return self.end(4, "on %s; %d difference(s) outside the allowed list" % (self.target,
                                                                                    len(diff["differences"])))
        return self.end(0, "on %s; no difference outside the allowed list" % self.target)


# -------------------------------------------------------------------------------------------- reports
def report_note(o: dict, current: str | None) -> str:
    """D-344: " (updated from <build> on <date>[, ...])" when env.json's os.service_software_updates has an entry
    that ends on `current` (the build the run used), else ""."""
    ups = [u for u in (o or {}).get("service_software_updates") or [] if isinstance(u, dict)]
    if not ups or not current:
        return ""
    u = ups[-1]
    if u.get("to") != current:
        return ""
    when = str(u.get("completed_at") or "")[:10]
    return " (updated from %s on %s%s)" % (u.get("from"), when or "an unrecorded date",
                                          "" if u.get("compare_ok") else
                                          "; the update record lists differences")


# ------------------------------------------------------------------------------------------------ CLI
def add_parser(sub) -> None:
    p = sub.add_parser("software-update", help="D-343: update the stack's domain to a service-software build")
    p.add_argument("--env", required=True)
    p.add_argument("--profile", default=os.environ.get("AWS_PROFILE"))
    p.add_argument("--region", default=None)
    p.add_argument("--to", required=True, help="the target build, e.g. OpenSearch_3_9_R20261119-P2")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--confirm", help="the stack's run id (required without --dry-run)")
    p.add_argument("--timeout-h", type=float, default=TIMEOUT_H)
    p.add_argument("--poll-s", type=float, default=POLL_S)
    p.add_argument("--settle-s", type=float, default=SETTLE_S)
    p.add_argument("--home", default=HOME)


def cli(a, aws) -> int:
    u = Update(a.env, aws, a.to, home=a.home, dry_run=a.dry_run, confirm=a.confirm, timeout_s=a.timeout_h * 3600,
               poll_s=a.poll_s, settle_s=a.settle_s)
    rc = u.run()
    print("SOFTWARE_UPDATE=%s rc=%d %s: %s" % ("ok" if rc == 0 else "fail", rc, u.rec.get("run_id"),
                                               u.rec.get("result")), flush=True)
    if u.rec.get("reasons"):
        for r in u.rec["reasons"]:
            print("  refused: %s" % r, flush=True)
    return rc


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "client":
        sys.exit(client_main(sys.argv[2:]))
    sys.exit("usage: obench-swupdate.py client --env <run env> [--settle-s S] (the controller runs "
             "`obench env software-update`)")
