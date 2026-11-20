# SPDX-License-Identifier: Apache-2.0
"""X2: can the translog durability be relaxed on the Optimized engine?

Probes, each recorded with the HTTP status and the response body verbatim:
  1. the effective translog settings of a fresh index (include_defaults)
  2. create an index with `index.translog.durability: async` and `index.translog.sync_interval`
  3. create an index with `index.translog.durability: request` (the default value, to tell a refused key from a
     refused value)
  4. update `index.translog.durability` / `index.translog.sync_interval` on an existing index
  5. create and update with a shorter `index.remote_store.translog.buffer_interval` (the interval at which a
     remote-backed index uploads its translog, which a request-durable bulk waits for)
If async durability is accepted, the X1 size and concurrency steps rerun on an index created that way; otherwise, if
the shorter buffer interval is accepted, they rerun with that (`floor` and `floor_settings` in the result).
"""
from __future__ import annotations

import json
from pathlib import Path

from .common import save

ASYNC = {"index.translog.durability": "async", "index.translog.sync_interval": "5s"}
BUFFER = {"index.remote_store.translog.buffer_interval": "100ms"}


def _probe(http, method, path, body=None):
    code, j = http.json(method, path, body)
    return {"request": f"{method} {path}", "body": body, "status": code, "response": j}


def _translog(http, index):
    code, j = http.json("GET", f"/{index}/_settings?include_defaults=true&flat_settings=true")
    out = {}
    for _, v in (j or {}).items() if code == 200 else []:
        for part in ("settings", "defaults"):
            for k, val in (v.get(part) or {}).items():
                if "translog" in k:
                    out[f"{part}:{k}"] = val
    return {"status": code, "translog": out}


def run(env: dict, out: Path, *, data_dir: str | None = None, floor: bool = True, log=print, **floor_kw) -> dict:
    from ..backends.ppl import os_http
    from ..loaders.os_bulk import index_body
    http = os_http(env)
    # D-164: the body of the dataset's layout when a dataset is given (the floor reruns load it), else the run's
    if data_dir:
        from .bulkfloor import dataset_layout
        base = index_body(env, "logs", layout_=dataset_layout(data_dir))
    else:
        base = index_body(env, "logs")
    res = {"experiment": "x2", "domain": env["os"]["domain"],
           "service_software": (env["os"].get("service_software") or {}).get("CurrentVersion"), "probes": []}
    names = ["exp-x2-plain", "exp-x2-async", "exp-x2-request"]
    for n in names:
        http.json("DELETE", f"/{n}")
    p = _probe(http, "PUT", "/exp-x2-plain", base)
    res["probes"].append(p | {"what": "create plain index"})
    res["plain_effective"] = _translog(http, "exp-x2-plain")
    b = json.loads(json.dumps(base))
    b["settings"].update(ASYNC)
    res["probes"].append(_probe(http, "PUT", "/exp-x2-async", b) | {"what": "create with durability async"})
    b = json.loads(json.dumps(base))
    b["settings"]["index.translog.durability"] = "request"
    res["probes"].append(_probe(http, "PUT", "/exp-x2-request", b) | {"what": "create with durability request"})
    res["probes"].append(_probe(http, "PUT", "/exp-x2-plain/_settings", {"index.translog.durability": "async"})
                         | {"what": "update durability to async"})
    res["probes"].append(_probe(http, "PUT", "/exp-x2-plain/_settings", {"index.translog.sync_interval": "5s"})
                         | {"what": "update sync_interval"})
    res["after_update_effective"] = _translog(http, "exp-x2-plain")
    res["probes"].append(_probe(http, "PUT", "/exp-x2-plain/_settings", BUFFER) | {"what": "update buffer_interval"})
    res["after_buffer_update_effective"] = _translog(http, "exp-x2-plain")
    b = json.loads(json.dumps(base))
    b["settings"].update(BUFFER)
    names.append("exp-x2-buffer")
    http.json("DELETE", "/exp-x2-buffer")
    res["probes"].append(_probe(http, "PUT", "/exp-x2-buffer", b) | {"what": "create with buffer_interval"})
    res["exp-x2-buffer_effective"] = _translog(http, "exp-x2-buffer")
    for n in ("exp-x2-async", "exp-x2-request"):
        res[f"{n}_effective"] = _translog(http, n)
    created_async = res["probes"][1]["status"] == 200
    updated_async = res["probes"][3]["status"] == 200
    res["async_allowed"] = {"at_creation": created_async, "by_update": updated_async}
    by_what = {p["what"]: p["status"] for p in res["probes"]}
    res["buffer_allowed"] = {"at_creation": by_what.get("create with buffer_interval") == 200,
                             "by_update": by_what.get("update buffer_interval") == 200}
    eff = res.get("exp-x2-async_effective", {}).get("translog", {})
    res["async_effective_at_creation"] = eff.get("settings:index.translog.durability")
    for n in names:
        http.json("DELETE", f"/{n}")
    save(out, "result.json", res)
    log(json.dumps(res["async_allowed"]))
    settings = ASYNC if created_async else BUFFER if res["buffer_allowed"]["at_creation"] else None
    if floor and settings and data_dir:
        from . import bulkfloor
        res["floor_settings"] = settings
        res["floor"] = bulkfloor.run(env, out / "floor", data_dir=data_dir, extra_settings=settings, prefix="x2",
                                     log=log, **floor_kw)["analysis"]
        save(out, "result.json", res)
    return res
