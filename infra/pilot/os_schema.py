# SPDX-License-Identifier: Apache-2.0
"""E2: create the AWS OTel templates + obench variant indices on OS-OPT and probe which settings/mappings are
accepted. Usage: python os_schema.py <schemas/opensearch dir> <suffix e.g. s> <shards> <replicas> [OUT]"""
import json
import os
import sys

from osclient import OS

SD, SUF, SH, RE = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
OUT = sys.argv[5] if len(sys.argv) > 5 else os.path.expanduser("~/work/evidence/e2")
os.makedirs(OUT, exist_ok=True)
o = OS()
log = []


def call(name, method, path, body=None):
    code, j = o.req(method, path, body)
    log.append({"name": name, "method": method, "path": path, "body": body, "status": code, "response": j})
    err = j.get("error", {}) if isinstance(j, dict) else {}
    reason = (err.get("reason") or err.get("root_cause", [{}])[0].get("reason")) if isinstance(err, dict) else err
    print(f"{code} {name}: {str(reason)[:300] if code >= 300 else 'ok'}")
    return code, j


ld = lambda n: json.load(open(os.path.join(SD, n)))
shards = {"index.number_of_shards": SH, "index.number_of_replicas": RE}
call("template otel-logs", "PUT", "/_index_template/otel-logs-optimized", ld("otel-logs-template.json"))
call("template otel-traces", "PUT", "/_index_template/otel-traces-optimized", ld("otel-traces-template.json"))
call("simulate otel-logs", "POST", f"/_index_template/_simulate_index/otel-logs-{SUF}")
for idx in (f"otel-logs-{SUF}", f"otel-traces-{SUF}"):
    call(f"create {idx}", "PUT", f"/{idx}", {"settings": shards})
for idx, f in ((f"obench-logs-{SUF}", "obench-logs-index.json"), (f"obench-spans-{SUF}", "obench-spans-index.json")):
    b = ld(f)
    b["settings"].update(shards)
    call(f"create {idx}", "PUT", f"/{idx}", b)

# setting / mapping acceptance probes on throwaway indices
P = "obench-probe"
probes = [
    ("refresh 5s", {"settings": {"index.refresh_interval": "5s"}}),
    ("refresh 10s", {"settings": {"index.refresh_interval": "10s"}}),
    ("refresh -1", {"settings": {"index.refresh_interval": "-1"}}),
    ("replicas 1", {"settings": {"index.number_of_replicas": 1, "index.number_of_shards": 3}}),
    ("codec best_compression", {"settings": {"index.codec": "best_compression"}}),
    ("parquet compression body zstd", {"settings": {"index.parquet.compression.field": ["body"],
                                                     "index.parquet.compression.value": ["ZSTD"]}}),
    ("parquet encoding", {"settings": {"index.parquet.encoding.field": ["trace_id"],
                                        "index.parquet.encoding.value": ["PLAIN"]}}),
    ("numeric index true", {"mappings": {"properties": {"n": {"type": "long", "index": True}}}}),
    ("text with keyword subfield", {"mappings": {"properties": {"m": {"type": "text", "fields": {"k": {"type": "keyword"}}}}}}),
    ("match_only_text", {"mappings": {"properties": {"m": {"type": "match_only_text"}}}}),
    ("unsigned_long", {"mappings": {"properties": {"u": {"type": "unsigned_long"}}}}),
    ("date (ms)", {"mappings": {"properties": {"d": {"type": "date"}}}}),
    ("byte", {"mappings": {"properties": {"b": {"type": "byte"}}}}),
    ("keyword doc_values false", {"mappings": {"properties": {"k": {"type": "keyword", "doc_values": False}}}}),
    ("keyword index false", {"mappings": {"properties": {"k": {"type": "keyword", "index": False}}}}),
    ("object", {"mappings": {"properties": {"o": {"properties": {"a": {"type": "keyword"}}}}}}),
    ("geo_point", {"mappings": {"properties": {"g": {"type": "geo_point"}}}}),
    ("sort on text (expect reject)", {"settings": {"index.sort.field": ["m"]},
                                      "mappings": {"properties": {"m": {"type": "text"}}}}),
]
for i, (name, body) in enumerate(probes):
    idx = f"{P}-{i}"
    c, _ = call(f"probe {name}", "PUT", f"/{idx}", body)
    if c < 300:
        call(f"probe {name} get settings", "GET", f"/{idx}/_settings?include_defaults=false&flat_settings=true")
        call(f"probe {name} delete", "DELETE", f"/{idx}")
# dynamic update after creation
call("update refresh on obench-logs", "PUT", f"/obench-logs-{SUF}/_settings", {"index": {"refresh_interval": "30s"}})
call("update refresh back", "PUT", f"/obench-logs-{SUF}/_settings", {"index": {"refresh_interval": "10s"}})
call("update replicas 1", "PUT", f"/obench-logs-{SUF}/_settings", {"index": {"number_of_replicas": 1}})
call("update replicas back", "PUT", f"/obench-logs-{SUF}/_settings", {"index": {"number_of_replicas": RE}})
call("dynamic strict reject", "POST", f"/obench-logs-{SUF}/_doc", {"unknown_field": 1})
for idx in (f"otel-logs-{SUF}", f"otel-traces-{SUF}", f"obench-logs-{SUF}", f"obench-spans-{SUF}"):
    call(f"mapping {idx}", "GET", f"/{idx}/_mapping")
    call(f"settings {idx}", "GET", f"/{idx}/_settings?include_defaults=true&flat_settings=true")
with open(os.path.join(OUT, f"e2-{SUF}.json"), "w") as f:
    json.dump(log, f, indent=1)
