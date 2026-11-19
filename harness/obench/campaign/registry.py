# SPDX-License-Identifier: Apache-2.0
"""Campaign registry (D-73): one file shared by every engine instance on the controller,
`<registry>` (bindings `registry`, default /opt/obench-campaign/campaigns.json):

    {"campaigns": [{id, home, status_path, state_path, engine_unit, started_at, last_poll_at, active}],
     "leases":    [{stack, leased_to, since, account}]}

Each engine upserts its own entry on every poll. A lease lends a stack (by run id) to another campaign: while it is
leased, the owning campaign's engine does nothing on it. Writes take an exclusive lock and replace the file
atomically (tmp + rename).
"""
from __future__ import annotations

import fcntl
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

DEFAULT = "/opt/obench-campaign/campaigns.json"


def path(eng) -> Path:
    return Path(eng.bind.get("registry") or DEFAULT)


@contextmanager
def _locked(p: Path):
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(str(p) + ".lock", "a") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def _load(p: Path) -> dict:
    try:
        d = json.loads(p.read_text())
    except (OSError, ValueError):
        return {"campaigns": [], "leases": []}
    if isinstance(d, list):
        d = {"campaigns": d, "leases": []}
    d.setdefault("campaigns", [])
    d.setdefault("leases", [])
    return d


def _save(p: Path, d: dict):
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(d, indent=1, sort_keys=True))
    os.replace(tmp, p)


def read(eng) -> dict:
    return _load(path(eng))


def _iso(t=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t if t is not None else time.time()))


def upsert(eng):
    p = path(eng)
    with _locked(p):
        d = _load(p)
        ent = {"id": eng.spec.name, "home": str(eng.home),
               "status_path": str(eng.home / "www" / "campaign-status.json"), "state_path": str(eng.state_path),
               "engine_unit": eng.bind.get("engine_unit") or "obench-campaign.service",
               "started_at": eng.state.get("created"), "last_poll_at": _iso(),
               "active": not all(eng.state["jobs"][j.id]["phase"] in ("done", "rejected") for j in eng.spec.jobs
                                 if j.kind != "historical"),                     # D-150: never scheduled
               "spec": os.path.relpath(eng.spec.path, eng.src) if str(eng.spec.path).startswith(str(eng.src))
               else str(eng.spec.path)}
        d["campaigns"] = [c for c in d["campaigns"] if c.get("id") != ent["id"]] + [ent]
        _save(p, d)


def lease(eng, run: str, account: str | None) -> dict:
    """Lease stack `run` to this campaign (idempotent); refused if another campaign holds it."""
    p = path(eng)
    with _locked(p):
        d = _load(p)
        for le in d["leases"]:
            if le["stack"] == run:
                if le["leased_to"] != eng.spec.name:
                    raise RuntimeError("stack %s is leased to %s" % (run, le["leased_to"]))
                return le
        le = {"stack": run, "leased_to": eng.spec.name, "since": _iso(), "account": account}
        d["leases"].append(le)
        _save(p, d)
        return le


def unlease(eng, run: str) -> bool:
    p = path(eng)
    with _locked(p):
        d = _load(p)
        n = len(d["leases"])
        d["leases"] = [x for x in d["leases"] if not (x["stack"] == run and x["leased_to"] == eng.spec.name)]
        _save(p, d)
        return len(d["leases"]) != n
