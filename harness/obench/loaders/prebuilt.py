# SPDX-License-Identifier: Apache-2.0
"""Pre-built OpenSearch bulk bodies (D-61): the NDJSON `_bulk` bodies of every canonical Parquet file, built once,
compressed and hashed, so a load spends no client CPU on Parquet decoding and JSON encoding.

Object per source file and target: `<prefix>/<target>/<stem>.bulk.zst`, a concatenation of zstd frames, one frame
per bulk body (action line `{"index":{}}` + document line per row, bodies up to `bulk_mb` MB raw). The body carries no
index name: the loader posts it to `/<index>/_bulk`, so the same object loads into any round's or step's index. The
documents are the ones `osdocs.docs` builds from the same rows, in the same order.

Manifest `<prefix>/manifest.json` (dataset-manifest shaped, so `campaign.dscopy` copies and verifies it):
`files` [{path, sha256 (compressed object), bytes, target, source (parquet path), source_sha256, docs, raw_bytes,
raw_sha256 (concatenated raw bodies), bodies: [[offset, comp_len, raw_len, docs], ...]}], `parquet_manifest_sha256`,
`bulk_mb`, `code` (SHA-256 of osdocs.py, placement.py, this file, osmapping.py and both layouts' index bodies; the
loader refuses bodies whose `code` differs from its own tree's, so bodies built before a document change are rebuilt,
as those of tier M are for the target schemas: docs/operations.md section 7).

    python -m obench.loaders.prebuilt build --env ENV --tier M --targets logs,spans --part K/N --out DIR
                                           [--procs 30] [--bulk-mb 10] [--s3 s3://bucket/prefix/]
    python -m obench.loaders.prebuilt merge --parts DIR_OR_S3_PREFIX ... --out manifest.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
from multiprocessing import get_context
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from .. import osmapping

ACTION = b'{"index":{}}\n'
SIGNAL = {"logs": "logs", "spans": "spans"}
LEVEL = 3


def code_hash() -> str:
    h = hashlib.sha256()
    here = Path(__file__).resolve().parent
    for f in ("osdocs.py", "placement.py", "prebuilt.py"):
        h.update((here / f).read_bytes())
    # the documents also follow the logs index's listed types (obench.osmapping)
    h.update((here.parent / "osmapping.py").read_bytes())
    sd = here.parents[2] / "schemas" / "opensearch"
    for d in (sd, sd / "legacy"):           # D-164: both layouts' bodies
        for f in ("obench-logs-index.json", "obench-spans-index.json"):
            h.update((d / f).read_bytes())
    return h.hexdigest()


def _sha_file(p) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def build_one(job) -> dict:
    """job = (target, parquet path, out path, bulk_bytes, layout) -> file entry (bodies index, hashes); `layout` is the
    dataset's index layout (D-164), which the job must name."""
    from collections import Counter
    from .osdocs import docs
    target, src, out, limit, layout = job
    unmapped = Counter()
    shape = SIGNAL[target]
    t0 = time.time()
    raw_h = hashlib.sha256()
    bodies, off, ndocs, nraw = [], 0, 0, 0
    codec = pa.Codec("zstd", compression_level=LEVEL)
    tmp = out + ".tmp"
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    with open(tmp, "wb") as fo:
        buf, nbytes, nb = [], 0, 0

        def flush():
            nonlocal buf, nbytes, nb, off, nraw
            if not buf:
                return
            raw = b"".join(buf)
            raw_h.update(raw)
            comp = codec.compress(raw, asbytes=True)
            fo.write(comp)
            bodies.append([off, len(comp), len(raw), nb])
            off += len(comp)
            nraw += len(raw)
            buf, nbytes, nb = [], 0, 0
        for batch in pq.ParquetFile(src).iter_batches(batch_size=20000):
            for doc in docs(batch, shape, unmapped, layout):
                line = json.dumps(doc, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode() + b"\n"
                if buf and nbytes + len(line) + len(ACTION) > limit:
                    flush()
                buf += [ACTION, line]
                nbytes += len(ACTION) + len(line)
                nb += 1
                ndocs += 1
        flush()
    if unmapped:      # D-142: bodies that leave out a value would load other data than the ClickHouse schemas hold
        os.remove(tmp)
        raise RuntimeError("%s: unmapped attribute values %s" % (src, dict(unmapped)))
    os.replace(tmp, out)
    return {"target": target, "source": src, "out": out, "docs": ndocs, "raw_bytes": nraw,
            "raw_sha256": raw_h.hexdigest(), "bodies": bodies, "bytes": os.path.getsize(out), "sha256": _sha_file(out),
            "build_s": round(time.time() - t0, 1)}


def build(env_path, tier, targets, part, out_dir, procs=30, bulk_mb=10.0, s3=None) -> dict:
    """Build this part's objects (files dealt round robin over N parts in manifest order), upload each finished
    object to `s3` and delete it locally, write `part-K.json` with the file entries."""
    import boto3
    from ..cli import load_env
    from ..context import dataset
    env = load_env(env_path)
    ds = dataset(env, tier)
    layout = osmapping.layout_of(ds["manifest"])          # D-164: the bodies of the dataset's layout
    k, n = (int(x) for x in part.split("/"))
    root = ds["root"].rstrip("/")
    src_by_path = {f["path"]: f for f in ds["manifest"]["files"]}
    jobs = []
    i = 0
    for t in targets:
        for f in ds["manifest"]["files"]:
            if f["signal"] != SIGNAL[t]:
                continue
            if i % n == k:
                stem = Path(f["path"]).stem
                jobs.append((t, root + "/" + f["path"], str(Path(out_dir) / t / (stem + ".bulk.zst")),
                             int(bulk_mb * 1024 * 1024), layout))
            i += 1
    s3c = boto3.client("s3", region_name=env["region"]) if s3 else None
    bucket, _, pfx = (s3[5:].partition("/") if s3 else ("", "", ""))
    pfx = pfx.rstrip("/") + "/" if pfx else ""
    entries = []
    t0 = time.time()
    with get_context("spawn").Pool(procs) as pool:
        for e in pool.imap_unordered(build_one, jobs, chunksize=1):
            rel = "%s/%s" % (e["target"], Path(e["out"]).name)
            src_rel = os.path.relpath(e["source"], root)
            e.update(path=rel, source=src_rel, source_sha256=src_by_path[src_rel]["sha256"])
            if s3c:
                s3c.upload_file(e["out"], bucket, pfx + rel, ExtraArgs={"ServerSideEncryption": "AES256"})
                os.unlink(e["out"])
            e.pop("out")
            entries.append(e)
            print(json.dumps({"done": rel, "docs": e["docs"], "s": e["build_s"], "n": len(entries),
                              "of": len(jobs)}), flush=True)
    res = {"part": part, "files": entries, "seconds": round(time.time() - t0, 1), "code": code_hash(),
           "bulk_mb": bulk_mb, "parquet_manifest_sha256": _sha_file(ds["manifest_path"])}
    pj = Path(out_dir) / ("part-%d.json" % k)
    pj.parent.mkdir(parents=True, exist_ok=True)
    pj.write_text(json.dumps(res))
    if s3c:
        s3c.upload_file(str(pj), bucket, pfx + "parts/" + pj.name, ExtraArgs={"ServerSideEncryption": "AES256"})
    return res


def merge(parts: list, out: str, expect_parts: int | None = None) -> dict:
    docs = [json.loads(Path(p).read_text()) for p in parts]
    codes = {d["code"] for d in docs}
    pms = {d["parquet_manifest_sha256"] for d in docs}
    if len(codes) != 1 or len(pms) != 1:
        raise SystemExit("parts were built from different code or datasets: %s %s" % (codes, pms))
    if expect_parts and len(docs) != expect_parts:
        raise SystemExit("%d parts, expected %d" % (len(docs), expect_parts))
    files = sorted((f for d in docs for f in d["files"]), key=lambda f: (f["target"], f["path"]))
    man = {"kind": "os-bulk-prebuilt", "code": codes.pop(), "parquet_manifest_sha256": pms.pop(),
           "bulk_mb": docs[0]["bulk_mb"], "files": files,
           "docs": {t: sum(f["docs"] for f in files if f["target"] == t) for t in sorted({f["target"] for f in files})},
           "bytes": sum(f["bytes"] for f in files), "raw_bytes": sum(f["raw_bytes"] for f in files)}
    Path(out).write_text(json.dumps(man, indent=1))
    return {k: man[k] for k in ("docs", "bytes", "raw_bytes", "code", "parquet_manifest_sha256")} | {
        "files": len(files), "sha256": _sha_file(out)}


# ---------------------------------------------------------------------------------------------- loading
REOPEN_TRIES = 6


def iter_bodies(env: dict, entry: dict, bucket: str, prefix: str, client=None, sleep=None):
    """Yield (raw body bytes, docs) of one object, streamed from S3 frame by frame.

    One object is read over the whole load (an hour or more at the loader's rate), and S3 can end such a stream
    early: the read then returns fewer bytes than the frame holds, or raises. The stream is opened again with a
    Range request at the first byte not yet read, up to REOPEN_TRIES times per frame with a growing pause; a frame
    is yielded only once it is whole, so no body is sent twice or cut. Each reopen is logged to stderr (the
    worker log)."""
    import sys
    import time as _time
    if client is None:
        import boto3
        client = boto3.client("s3", region_name=env["region"])
    sleep = sleep or _time.sleep
    key = prefix.rstrip("/") + "/" + entry["path"]
    codec = pa.Codec("zstd")

    def open_at(pos):
        kw = {"Range": "bytes=%d-" % pos} if pos else {}
        return client.get_object(Bucket=bucket, Key=key, **kw)["Body"]
    obj, pos = open_at(0), 0
    for off, clen, rlen, nd in entry["bodies"]:
        if off != pos:                          # frames are contiguous; reopen if the manifest says otherwise
            obj, pos = open_at(off), off
        buf, tries = bytearray(), 0
        while len(buf) < clen:
            try:
                chunk = obj.read(clen - len(buf))
                err = None
            except Exception as e:  # noqa: BLE001  a reset connection or a read timeout ends the stream
                chunk, err = b"", e
            if chunk:
                buf += chunk
                continue
            tries += 1
            if tries > REOPEN_TRIES:
                raise IOError("short read in %s at %d (%d of %d bytes) after %d reopens%s" % (
                    entry["path"], off, len(buf), clen, REOPEN_TRIES, ": %s" % err if err else ""))
            print("prebuilt: stream of %s ended at byte %d (%s); reopening, try %d" % (
                entry["path"], off + len(buf), type(err).__name__ if err else "short read", tries), file=sys.stderr)
            sleep(min(2 ** tries, 30))
            try:
                obj.close()
            except Exception:  # noqa: BLE001
                pass
            obj = open_at(off + len(buf))
        pos = off + clen
        yield codec.decompress(bytes(buf), decompressed_size=rlen, asbytes=True), nd


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="obench-prebuilt")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--env", required=True)
    b.add_argument("--tier", default="M")
    b.add_argument("--targets", default="logs,spans")
    b.add_argument("--part", default="0/1")
    b.add_argument("--out", required=True)
    b.add_argument("--procs", type=int, default=30)
    b.add_argument("--bulk-mb", type=float, default=10.0)
    b.add_argument("--s3")
    m = sub.add_parser("merge")
    m.add_argument("--parts", nargs="+", required=True)
    m.add_argument("--out", required=True)
    m.add_argument("--expect-parts", type=int)
    a = ap.parse_args(argv)
    if a.cmd == "build":
        r = build(a.env, a.tier, a.targets.split(","), a.part, a.out, a.procs, a.bulk_mb, a.s3)
        print(json.dumps({"part": r["part"], "files": len(r["files"]), "seconds": r["seconds"]}))
    else:
        print(json.dumps(merge(a.parts, a.out, a.expect_parts), indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
