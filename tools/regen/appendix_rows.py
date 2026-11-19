# SPDX-License-Identifier: Apache-2.0
"""Write samples/appendix/rows-XS.json from the tier XS files (input of tools/workloads_appendix.py).

    python tools/regen/appendix_rows.py --dir DATASET_DIR [--manifest samples/xs/manifest.json] \
        [--out samples/appendix/rows-XS.json]

DATASET_DIR is a generated tier XS, seed 42 (`obgen generate --tier XS --seed 42`). The first file of each signal is
checked against the committed manifest's SHA-256 first. For logs and spans the file holds: the canonical Parquet
schema; one canonical row as the OS-OPT document the loader builds for its index (harness `obench.loaders.osdocs.docs`)
and as the Parquet row the ClickHouse INSERT reads (`obench.loaders.ch_insert`, the same for both ClickHouse schemas),
keyed by canonical column; and preview rows (scalar columns only). The row positions in the file are fixed:
  logs   canonical 0; previews 0, 3, 17, 18 (the first row of each body format: access line, plain text, JSON with
         `level`, JSON with `LOG_LEVEL`) and 10608 (the first plain error line);
  spans  canonical 101 (a server span with an event and an HTTP status); previews 93-96 and 101 (one trace, from its
         root span).
The script fails when a fixed row no longer has the property it was chosen for.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "harness"))
from obench.loaders import ch_insert, osdocs  # noqa: E402

PICK = {"logs": {"canonical": 0, "preview": [0, 3, 17, 18, 10608], "shapes": ["logs"]},
        "spans": {"canonical": 101, "preview": [93, 94, 95, 96, 101], "shapes": ["spans"]}}


def _sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _rows(t: pa.Table, ids):
    rid = t["row_id"].to_numpy()
    first = int(rid[0])
    return pa.Table.from_batches([t.slice(i - first, 1).to_batches()[0] for i in ids]).combine_chunks()


def _value(col, i):
    if pa.types.is_timestamp(col.type):
        return osdocs.iso_ns(col.slice(i, 1))[0]
    if pa.types.is_map(col.type):
        return dict(col[i].as_py() or [])
    if pa.types.is_list(col.type):          # span events: [time, name, attributes], time with its nanoseconds
        st = col.type.value_type
        fields = [pa.field(f.name, pa.int64() if pa.types.is_timestamp(f.type) else f.type) for f in st]
        ev = col.slice(i, 1).cast(pa.list_(pa.struct(fields)))[0].as_py() or []
        return [[osdocs.ns_iso(e["time"]), e["name"], dict(e.get("attributes") or [])] for e in ev]
    return col[i].as_py()


def ch_columns(sig, names):
    """[(canonical column, input type)] the INSERT reads from the file."""
    if sig == "logs":
        return list(ch_insert.LOGS_INPUT) + [c for c in ch_insert.LOGS_OPTIONAL if c[0] in names]
    return list(ch_insert.SPANS_INPUT)


def ch_row(t, cols, i, scalar_only=False):
    out = {}
    for src, _typ in cols:
        col = t[src].combine_chunks()
        if scalar_only and (pa.types.is_map(col.type) or pa.types.is_list(col.type)):
            continue
        out[src] = _value(col, i)
    return out


def check_pick(sig, t):
    """The property each fixed row was chosen for."""
    if sig == "logs":
        b = t["body"].to_pylist()
        lt = t["logtype"].to_pylist()
        assert lt[0] == "access", "logs row 0 is not an access line"
        assert not b[1].startswith("{") and lt[1] != "access", "logs row 3 is not plain text"
        assert b[2].startswith('{"level":"'), "logs row 17 is not JSON with level"
        assert b[3].startswith('{"LOG_LEVEL":"'), "logs row 18 is not JSON with LOG_LEVEL"
        assert t["severity_text"].to_pylist()[4] == "ERROR" and not b[4].startswith("{"), \
            "logs row 10608 is not a plain error line"
    else:
        tid = set(t["trace_id"].to_pylist())
        assert len(tid) == 1, "spans rows 93-96, 101 are not one trace"
        assert t["parent_span_id"].to_pylist()[0] == "", "span row 93 is not the trace's root span"
        assert pc.list_value_length(t["events"]).to_pylist()[4], "span row 101 has no event"
        assert t["http_status_code"].to_pylist()[4] is not None, "span row 101 has no HTTP status code"


def build(d, manifest):
    man = json.load(open(manifest))
    out = {"_meta": {"tier": man["tier"]["name"], "seed": man["seed"], "generator": man["generator"],
                     "version": man["version"], "files": {}}}
    for sig in ("logs", "spans"):
        f = sorted([x for x in man["files"] if x["signal"] == sig], key=lambda x: x["row_id_first"])[0]
        p = os.path.join(d, f["path"])
        if _sha(p) != f["sha256"]:
            raise SystemExit("%s: SHA-256 differs from %s" % (f["path"], manifest))
        out["_meta"]["files"][sig] = {"path": f["path"], "sha256": f["sha256"], "rows": f["rows"]}
        t = pq.read_table(p)
        pick = PICK[sig]
        prev = _rows(t, pick["preview"])
        check_pick(sig, prev)
        can = _rows(t, [pick["canonical"]])
        cols = ch_columns(sig, t.column_names)
        out[sig] = {
            "parquet_schema": [[f_.name, str(f_.type)] for f_ in t.schema],
            "canonical_row_id": pick["canonical"],
            "os_documents": {s: next(iter(osdocs.docs(can.to_batches()[0], s))) for s in pick["shapes"]},
            "unmapped": {},
            "ch_row": ch_row(can, cols, 0),
            "ch_columns": [list(c) for c in cols],
            "preview_row_ids": pick["preview"],
            "preview": [ch_row(prev, cols, i, scalar_only=True) for i in range(prev.num_rows)],
        }
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(prog="appendix_rows")
    ap.add_argument("--dir", required=True)
    ap.add_argument("--manifest", default=os.path.join(ROOT, "samples", "xs", "manifest.json"))
    ap.add_argument("--out", default=os.path.join(ROOT, "samples", "appendix", "rows-XS.json"))
    a = ap.parse_args(argv)
    doc = build(a.dir, a.manifest)
    with open(a.out, "w") as f:
        json.dump(doc, f, indent=1, sort_keys=False, ensure_ascii=False)
        f.write("\n")
    print(json.dumps({"out": a.out, "files": doc["_meta"]["files"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
