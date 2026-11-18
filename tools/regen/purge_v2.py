# SPDX-License-Identifier: Apache-2.0
"""Remove superseded dataset copies and check that nothing carrying capture-host identity is left (D-72).

    purge_v2.py s3    --target [PROFILE@]BUCKET/PREFIX/ ... [--delete] [--report FILE]
    purge_v2.py keys  --target [PROFILE@]BUCKET --keys-file FILE [--delete] [--report FILE]
    purge_v2.py scan  --target [PROFILE@]BUCKET/PREFIX/ ... --needle-file FILE [--parquet-sample N] [--report FILE]
    purge_v2.py local --root DIR [--keep-version 0.3.0] [--delete]
    purge_v2.py paths --path P ... [--delete]

`s3` lists every object version and delete marker under each prefix (a dry run, with counts and bytes); with
`--delete` it deletes all of them and then verifies that the prefix holds no version and no marker. Prefixes of the
current data (any path with a `v3/` or `v4/` segment), the stored captures (`capture/`) and the empty prefix are refused.
`keys` does the same for a list of single keys (archived run files that held data rows); with `--allow-raw-capture`
it may delete keys under `capture/` that are not under `capture/v3/` (the captures as recorded, before scrubbing).

`scan` reads every current object under each prefix and counts occurrences of the strings in `--needle-file` (one per
line; they are never printed). JSON and text objects (also inside .tgz archives) are read whole. Parquet files up to
`--parquet-whole-max-mb` (64) are read whole (every string, map and list column); larger ones, the generated datasets, are sampled
(`--parquet-sample` files per prefix) with `obgen check`'s identity scan. Each occurrence is classed as
`data_row` (inside a `cloud.account.id` attribute), `reference` (a resource name or ARN: bucket names, roles) or
`other`; objects that are not text (binary column files, keys) are listed as not scanned.

`local` runs on a host (standard library only): it lists the dataset directories under DIR and, with `--delete`,
removes each one whose manifest.json is missing or whose generator version is not a kept version.
`paths` lists the given files or directories on a host with their sizes and, with `--delete`, removes them and checks
that they are gone (`/`, the home directory and paths with a `v3` or `v4` segment are refused).
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import sys
import tarfile
from concurrent.futures import ThreadPoolExecutor

PROTECTED = re.compile(r"(^|/)v[34]/|^capture/")   # v4: tiers XS and S of D-123
CURRENT = re.compile(r"(^|/)v[34]/")
TEXT_EXT = (".json", ".jsonl", ".txt", ".log", ".md", ".html", ".csv", ".sql", ".yaml", ".yml", ".tsv", ".sh",
            ".py", ".out", ".err", ".env")
SKIP_EXT = (".pem", ".key", ".crt", ".pub", ".zst", ".bin", ".cmrk2", ".cmrk4", ".idx", ".cidx", ".packed", ".dat",
            ".backup", ".tar", ".gz")
PARQUET_WHOLE_MAX = 64 * 1024 * 1024
_WHOLE_MAX = [PARQUET_WHOLE_MAX]
# a resource name, an ARN or an environment field (bucket names, roles, the OpenSearch cluster name "<account>:<domain>")
RX_REF = re.compile(r"(obench-[a-z0-9-]*-|arn:aws[a-z-]*:[a-z0-9-]*:[a-z0-9-]*:|account[_ ]?id\W{0,4}|::"
                    r"|\"(account|cluster_name|owner_id|OwnerId|AccountId)\"\s*:\s*\")$", re.I)


def _client(profile):
    import boto3
    return boto3.Session(profile_name=profile, region_name="us-west-2").client("s3")


def _target(t):
    prof, _, rest = t.rpartition("@")
    b, _, p = rest.partition("/")
    return (prof or None), b, p


# ------------------------------------------------------------------ s3 / keys
def _versions(s3, b, prefix=None, key=None):
    pg = s3.get_paginator("list_object_versions")
    out = []
    for page in pg.paginate(Bucket=b, Prefix=prefix if prefix is not None else key):
        for kind in ("Versions", "DeleteMarkers"):
            for o in page.get(kind, []):
                if key is not None and o["Key"] != key:
                    continue
                out.append({"Key": o["Key"], "VersionId": o["VersionId"], "Size": o.get("Size", 0),
                            "marker": kind == "DeleteMarkers", "latest": o["IsLatest"]})
    return out


def _delete(s3, b, vers):
    errors = []
    for i in range(0, len(vers), 1000):
        chunk = [{"Key": v["Key"], "VersionId": v["VersionId"]} for v in vers[i:i + 1000]]
        r = s3.delete_objects(Bucket=b, Delete={"Objects": chunk, "Quiet": True})
        errors += r.get("Errors", [])
    return errors


def _summary(vers):
    return {"versions": sum(not v["marker"] for v in vers), "noncurrent": sum(not v["marker"] and not v["latest"]
                                                                               for v in vers),
            "delete_markers": sum(v["marker"] for v in vers), "bytes": sum(v["Size"] for v in vers),
            "current_objects": sum(v["latest"] and not v["marker"] for v in vers)}


def cmd_s3(a):
    rep = []
    for t in a.target:
        prof, b, p = _target(t)
        if not p or not p.endswith("/") or PROTECTED.search(p):
            raise SystemExit("refused prefix %r: empty, not ending in '/', or current data (v3/, v4/, capture/)" % p)
        s3 = _client(prof)
        vers = _versions(s3, b, prefix=p)
        r = {"target": "%s/%s" % (b, p), **_summary(vers)}
        if a.delete and vers:
            r["errors"] = _delete(s3, b, vers)[:20]
            left = _versions(s3, b, prefix=p)
            r["left_after"] = len(left)
        r["deleted"] = bool(a.delete)
        rep.append(r)
        print(json.dumps(r), flush=True)
    return _finish(a, rep)


def cmd_keys(a):
    prof, b, _ = _target(a.target[0])
    s3 = _client(prof)
    keys = [k.strip() for k in open(a.keys_file) if k.strip()]
    rep = []
    for k in keys:
        if CURRENT.search(k) or (PROTECTED.search(k) and not (a.allow_raw_capture and k.startswith("capture/"))):
            raise SystemExit("refused key under current data: %s" % k)
        vers = _versions(s3, b, key=k)
        r = {"key": k, **_summary(vers)}
        if a.delete and vers:
            r["errors"] = _delete(s3, b, vers)[:5]
            r["left_after"] = len(_versions(s3, b, key=k))
        rep.append(r)
    tot = {"bucket": b, "keys": len(keys), "versions": sum(r["versions"] for r in rep),
           "bytes": sum(r["bytes"] for r in rep), "deleted": bool(a.delete),
           "left_after": sum(r.get("left_after", 0) for r in rep)}
    print(json.dumps(tot))
    return _finish(a, {"total": tot, "keys": rep})


# ------------------------------------------------------------------ scan
def _classify(text: str, needles) -> dict:
    out = {"data_row": 0, "reference": 0, "other": 0}
    for n in needles:
        for m in re.finditer(re.escape(n), text):
            pre = text[max(0, m.start() - 60):m.start()]
            if RX_REF.search(pre):
                out["reference"] += 1
            elif "cloud.account.id" in pre or "cloud_account_id" in pre:
                out["data_row"] += 1
            else:
                out["other"] += 1
    return out


def _strings(arr):
    """Every string leaf of an Arrow array (maps, lists and structs walked; other types skipped)."""
    import pyarrow as pa
    t = arr.type
    if pa.types.is_dictionary(t):
        arr = arr.dictionary_decode()
        t = arr.type
    if pa.types.is_string(t) or pa.types.is_large_string(t):
        yield arr
    elif pa.types.is_map(t):
        yield from _strings(arr.keys)
        yield from _strings(arr.items)
    elif pa.types.is_list(t) or pa.types.is_large_list(t):
        yield from _strings(arr.flatten())
    elif pa.types.is_struct(t):
        for i in range(t.num_fields):
            yield from _strings(arr.field(i))


def _parquet_text(raw: bytes) -> str:
    import pyarrow.parquet as pq
    t = pq.read_table(io.BytesIO(raw))
    parts = []
    for name in t.column_names:
        for s in _strings(t[name].combine_chunks()):
            parts.append("\n".join(x for x in s.to_pylist() if x))
    return "\n".join(parts)


def _scan_one(s3, b, o, needles):
    k, size = o["Key"], o["Size"]
    low = k.lower()
    res = {"key": k, "bytes": size}
    try:
        if low.endswith(".parquet"):
            if size > _WHOLE_MAX[0]:
                res["sampled_only"] = True
                return res
            raw = s3.get_object(Bucket=b, Key=k)["Body"].read()
            res.update(_classify(_parquet_text(raw), needles))
        elif low.endswith(".tgz") or low.endswith(".tar.gz"):
            raw = s3.get_object(Bucket=b, Key=k)["Body"].read()
            agg = {"data_row": 0, "reference": 0, "other": 0}
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tf:
                for m in tf.getmembers():
                    if m.isfile() and m.size < 256 * 1024 * 1024:
                        c = _classify(tf.extractfile(m).read().decode("utf-8", "replace"), needles)
                        for x in agg:
                            agg[x] += c[x]
            res.update(agg)
        elif low.endswith(SKIP_EXT) or (("." not in os.path.basename(low)) and size > 1024 * 1024):
            res["not_scanned"] = True
        else:
            raw = s3.get_object(Bucket=b, Key=k)["Body"].read()
            if b"\x00" in raw[:4096] and not low.endswith(TEXT_EXT):
                res["not_scanned"] = True
            else:
                res.update(_classify(raw.decode("utf-8", "replace"), needles))
    except Exception as e:  # noqa: BLE001
        res["error"] = "%s: %s" % (type(e).__name__, str(e)[:200])
    return res


def _sample_parquet(s3, b, objs, n, needles):
    """Generated dataset files: obgen check's identity scan plus the needles in the resource attribute values."""
    import tempfile
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "generator"))
    from obgen.check import _identity
    import pyarrow.compute as pc
    import pyarrow.parquet as pq
    out = []
    big = [o for o in objs if o["Key"].endswith(".parquet") and o["Size"] > _WHOLE_MAX[0]]
    step = max(1, len(big) // max(1, n))
    for o in big[::step][:n]:
        with tempfile.NamedTemporaryFile(suffix=".parquet") as f:
            s3.download_file(b, o["Key"], f.name)
            sig = "logs" if "/logs/" in o["Key"] else "spans"
            idf = _identity(f.name, sig)
            hits = 0
            for batch in pq.ParquetFile(f.name).iter_batches(batch_size=65536, columns=["resource_attributes"]):
                v = batch.column(0).items
                for nd in needles:
                    hits += int(pc.sum(pc.cast(pc.match_substring(v, nd), "int64")).as_py() or 0)
            out.append({"key": o["Key"], "identity": idf, "needle_values": hits})
    return out


def cmd_scan(a):
    needles = [x.strip() for x in open(a.needle_file) if x.strip()]
    _WHOLE_MAX[0] = a.parquet_whole_max_mb * 1024 * 1024
    rep = []
    for t in a.target:
        prof, b, p = _target(t)
        s3 = _client(prof)
        objs = []
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=b, Prefix=p):
            objs += page.get("Contents", [])
        with ThreadPoolExecutor(max_workers=a.threads) as ex:
            res = list(ex.map(lambda o: _scan_one(s3, b, o, needles), objs))
        hits = [r for r in res if r.get("data_row") or r.get("other")]
        refs = [r for r in res if r.get("reference")]
        r = {"target": "%s/%s" % (b, p), "objects": len(objs),
             "scanned": sum(1 for x in res if not (x.get("not_scanned") or x.get("sampled_only") or x.get("error"))),
             "not_scanned": sum(1 for x in res if x.get("not_scanned")),
             "sampled_parquet_files": sum(1 for x in res if x.get("sampled_only")),
             "errors": [x for x in res if x.get("error")][:10],
             "data_row_occurrences": sum(x.get("data_row", 0) for x in res),
             "other_occurrences": sum(x.get("other", 0) for x in res),
             "reference_occurrences": sum(x.get("reference", 0) for x in res),
             "objects_with_data_row_or_other": [{"key": x["key"], "data_row": x.get("data_row", 0),
                                                 "other": x.get("other", 0)} for x in hits],
             "objects_with_reference_only": len([x for x in refs if x not in hits]),
             "not_scanned_examples": [x["key"] for x in res if x.get("not_scanned")][:5]}
        if a.parquet_sample and r["sampled_parquet_files"]:
            r["parquet_sample"] = _sample_parquet(s3, b, objs, a.parquet_sample, needles)
        rep.append(r)
        print(json.dumps({k: (v if k != "objects_with_data_row_or_other" else len(v)) for k, v in r.items()
                          if k not in ("parquet_sample",)}), flush=True)
    return _finish(a, rep)


# ------------------------------------------------------------------ local (a host disk)
def _du(p):
    n = 0
    for dp, _, fs in os.walk(p):
        for f in fs:
            try:
                n += os.lstat(os.path.join(dp, f)).st_size
            except OSError:
                pass
    return n


def cmd_local(a):
    rep = []
    root = os.path.abspath(a.root)
    if root in ("/", os.path.expanduser("~")) or not os.path.isdir(root):
        raise SystemExit("refused root %s" % root)
    for d in sorted(os.listdir(root)):
        p = os.path.join(root, d)
        if not os.path.isdir(p) or os.path.islink(p):
            continue
        ver = None
        try:
            ver = json.load(open(os.path.join(p, "manifest.json"))).get("version")
        except (OSError, ValueError):
            pass
        old = ver not in a.keep_version
        r = {"dir": p, "version": ver, "bytes": _du(p), "old": old}
        if old and a.delete:
            shutil.rmtree(p)
            r["deleted"] = not os.path.exists(p)
        rep.append(r)
    print(json.dumps({"root": root, "dirs": rep, "old_bytes": sum(r["bytes"] for r in rep if r["old"]),
                      "left_old": sum(1 for r in rep if r["old"] and not r.get("deleted"))}))
    return 0


def cmd_paths(a):
    rep = []
    home = os.path.expanduser("~")
    for p in a.path:
        q = os.path.abspath(p)
        if q in ("/", home) or {"v3", "v4"} & set(q.split(os.sep)) or not os.path.lexists(q):
            raise SystemExit("refused path %s (root, home, current data or missing)" % q)
        r = {"path": q, "bytes": _du(q) if os.path.isdir(q) else os.lstat(q).st_size, "dir": os.path.isdir(q)}
        if a.delete:
            if r["dir"] and not os.path.islink(q):
                shutil.rmtree(q)
            else:
                os.unlink(q)
            r["deleted"] = not os.path.lexists(q)
        rep.append(r)
    print(json.dumps({"paths": rep, "bytes": sum(r["bytes"] for r in rep),
                      "left": sum(1 for r in rep if a.delete and not r.get("deleted"))}))
    return 0


def _finish(a, rep):
    if a.report:
        with open(a.report, "w") as f:
            json.dump(rep, f, indent=1)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="purge_v2")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("s3", "keys", "scan"):
        s = sub.add_parser(name)
        s.add_argument("--target", action="append", required=True)
        s.add_argument("--report")
        if name != "scan":
            s.add_argument("--delete", action="store_true")
    sub.choices["keys"].add_argument("--keys-file", required=True)
    sub.choices["keys"].add_argument("--allow-raw-capture", action="store_true",
                                     help="allow keys under capture/ that are not under capture/v3/")
    sc = sub.choices["scan"]
    sc.add_argument("--needle-file", required=True)
    sc.add_argument("--parquet-sample", type=int, default=0)
    sc.add_argument("--threads", type=int, default=8, help="parallel reads; memory grows with threads x file size")
    sc.add_argument("--parquet-whole-max-mb", type=int, default=64)
    lo = sub.add_parser("local")
    lo.add_argument("--root", required=True)
    lo.add_argument("--keep-version", action="append", default=None)
    lo.add_argument("--delete", action="store_true")
    pt = sub.add_parser("paths")
    pt.add_argument("--path", action="append", required=True)
    pt.add_argument("--delete", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "paths":
        return cmd_paths(a)
    if a.cmd == "local":
        a.keep_version = a.keep_version or ["0.3.0"]
        return cmd_local(a)
    return {"s3": cmd_s3, "keys": cmd_keys, "scan": cmd_scan}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
