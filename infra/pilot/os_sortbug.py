# SPDX-License-Identifier: Apache-2.0
"""E2 follow-up: isolate the shard failure seen with the AWS OTel templates. Creates indices with the AWS
mappings and (A) no index sort, (B) sort on @timestamp/start_time only, (C) sort on service.name only, loads XS
into each and reports health and PPL counts. Usage: python os_sortbug.py <schemas/opensearch> <xs parquet root>"""
import copy
import json
import os
import subprocess
import sys
import time

from osclient import OS

SD, XS = sys.argv[1], sys.argv[2]
o = OS()
lt = json.load(open(os.path.join(SD, "otel-logs-template.json")))["template"]
tt = json.load(open(os.path.join(SD, "otel-traces-template.json")))["template"]
variants = {
    "a-nosort": (lambda s: {k: v for k, v in s.items() if not k.startswith("index.sort")},) * 2,
    "b-timesort": (lambda s: {**s, "index.sort.field": ["@timestamp"], "index.sort.order": ["desc"]},
                   lambda s: {**s, "index.sort.field": ["start_time"], "index.sort.order": ["desc"]}),
    "c-svcsort": (lambda s: {**s, "index.sort.field": ["service.name"], "index.sort.order": ["asc"]},) * 2,
    "d-template": (lambda s: dict(s),) * 2,  # exactly the documented two-field sort
}
if len(sys.argv) > 3:
    variants = {k: v for k, v in variants.items() if k in sys.argv[3].split(",")}
out = {}
for v, (fl, ft) in variants.items():
    li, ti = f"sortbug-logs-{v}", f"sortbug-traces-{v}"
    for idx, tpl, f in ((li, lt, fl), (ti, tt, ft)):
        body = copy.deepcopy(tpl)
        body["settings"] = {**f(body["settings"]), "index.number_of_shards": 3, "index.number_of_replicas": 0}
        code, j = o.req("PUT", f"/{idx}", body)
        print(v, idx, code, str(j)[:200])
    r = subprocess.run([sys.executable, "os_load.py", XS, "otel", li, ti, "3", os.path.expanduser("~/work/evidence/e2bug")],
                       capture_output=True, text=True)
    print(v, r.stdout.strip()[-200:])
    time.sleep(20)
    o.req("POST", f"/{li},{ti}/_flush")
    time.sleep(20)
    _, h = o.req("GET", f"/_cluster/health/{li},{ti}?level=indices")
    counts = {}
    for idx in (li, ti):
        _, j, _ = o.ppl(f"source={idx} | stats count()")
        counts[idx] = (j.get("datarows") or [[None]])[0][0]
    out[v] = {"load": r.stdout.strip()[-300:], "health": {k: x["status"] for k, x in h.get("indices", {}).items()},
              "counts": counts}
    print(v, json.dumps(out[v]))
json.dump(out, open(os.path.expanduser(f"~/work/evidence/e2bug/sortbug-{'-'.join(out)}.json"), "w"), indent=1)
