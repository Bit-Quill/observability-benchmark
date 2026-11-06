# SPDX-License-Identifier: Apache-2.0
"""E1/E8: inventory of an OS-OPT domain: version, nodes, OS/JVM/process, fs, settings, stats fields available
for per-second telemetry sampling. Writes one JSON file per call into OUT (default ~/work/evidence/e1)."""
import json
import os
import sys

from osclient import OS

OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.expanduser("~/work/evidence/e1")
os.makedirs(OUT, exist_ok=True)
o = OS()
calls = {
    "root": "/",
    "cat_nodes": "/_cat/nodes?v&h=*&format=json",
    "nodes_info": "/_nodes/os,jvm,process,plugins,settings",
    "nodes_stats_os_fs": "/_nodes/stats/os,fs,process,jvm",
    "nodes_stats_all": "/_nodes/stats",
    "cluster_health": "/_cluster/health",
    "cluster_settings": "/_cluster/settings?include_defaults=true&flat_settings=true",
    "cat_plugins": "/_cat/plugins?format=json",
    "cat_thread_pool": "/_cat/thread_pool?v&format=json",
    "cat_indices": "/_cat/indices?v&format=json&expand_wildcards=all",
    "nodes_usage": "/_nodes/usage",
    "nodes_hot_threads": "/_nodes/hot_threads",
}
summary = {}
for name, path in calls.items():
    code, j = o.req("GET", path)
    with open(os.path.join(OUT, f"{name}.json"), "w") as f:
        json.dump({"path": path, "status": code, "body": j}, f, indent=1)
    summary[name] = code
print(json.dumps(summary))
r = json.load(open(os.path.join(OUT, "root.json")))["body"]
print("version:", json.dumps(r.get("version")))
ni = json.load(open(os.path.join(OUT, "nodes_info.json")))["body"].get("nodes", {})
for nid, n in ni.items():
    osd, jvm = n.get("os", {}), n.get("jvm", {})
    print(nid[:8], n.get("name"), osd.get("arch"), osd.get("available_processors"), osd.get("allocated_processors"),
          osd.get("name"), osd.get("version"), jvm.get("version"), jvm.get("mem", {}).get("heap_max_in_bytes"),
          n.get("roles"))
cs = json.load(open(os.path.join(OUT, "cluster_settings.json")))["body"]
flat = {**cs.get("defaults", {}), **cs.get("persistent", {}), **cs.get("transient", {})}
for k in sorted(flat):
    if any(s in k for s in ("plugins.query", "plugins.ppl", "plugins.sql", "analytics", "parquet", "datafusion",
                            "calcite", "search.max_buckets", "cache", "optimized", "engine")):
        print("setting", k, "=", str(flat[k])[:200])
