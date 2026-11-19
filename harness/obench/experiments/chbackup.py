# SPDX-License-Identifier: Apache-2.0
"""X4: ClickHouse BACKUP / RESTORE to S3 for a loaded tier.

The cluster has three shards and no coordination service, so every node backs up its own copy of the database to its
own S3 prefix (`BACKUP DATABASE db TO S3(url)`, credentials from the instance role), in parallel. The database is
then dropped on every node and restored from those prefixes (`RESTORE DATABASE db FROM S3(url)`), in parallel. The
G-03 identity (row counts and checksums through the Distributed tables) is compared with the dataset manifest before
the backup and after the restore. Times are wall times of the statements; sizes come from `system.backups`.

ClickHouse refuses the server's own credentials (the instance profile) in user queries unless the per-query setting
`s3_allow_server_credentials_in_user_queries` (tier Production) is set, so both statements carry it.
"""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .common import save


S3_SETTINGS = {"s3_allow_server_credentials_in_user_queries": 1}


def _sys_backup(h, host, name):
    name = name.replace("\\", "\\\\").replace("'", "\\'")
    r = h.query("SELECT id, name, status, error, start_time, end_time, num_files, total_size, num_entries, "
                "uncompressed_size, compressed_size, files_read, bytes_read FROM system.backups "
                f"WHERE name = '{name}' ORDER BY start_time DESC LIMIT 1", host=host)
    return dict(zip(r["columns"], r["rows"][0])) if r["rows"] else None


def _parts(h, host, db):
    r = h.query(f"SELECT table, sum(rows), sum(bytes_on_disk), count() FROM system.parts WHERE database = '{db}' "
                "AND active GROUP BY table ORDER BY table", host=host)
    return {t: {"rows": int(n), "bytes": int(b), "parts": int(p)} for t, n, b, p in r["rows"]}


def run(env: dict, out: Path, *, data_dir: str, s3_base: str, log=print) -> dict:
    from ..backends.chhttp import ChHttp
    from ..env import names
    from ..loaders import ChLoader
    from ..rowcheck import check_systems
    h = ChHttp(env)
    db = names(env)["cs_database"]          # the ClickStack schema ChLoader() loads (D-158)
    man = json.loads(Path(data_dir, "manifest.json").read_text())
    bucket, _, prefix = s3_base[5:].partition("/")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    region = env["region"]
    urls = {host: f"https://{bucket}.s3.{region}.amazonaws.com/{prefix.rstrip('/')}/{stamp}/shard-{i + 1}/"
            for i, host in enumerate(h.hosts)}
    res = {"experiment": "x4", "database": db, "settings": S3_SETTINGS, "ch_tag": env["ch"].get("tag"), "instance_type": env["ch"]
           .get("instance_type"), "shards": len(h.hosts), "s3": {k: v for k, v in urls.items()}, "steps": {}}
    ch = ChLoader()

    def ident(tag):
        g = check_systems(env, data_dir, man, [("ch", ch, "logs"), ("ch", ch, "spans")])
        res["steps"][f"identity_{tag}"] = {"pass": g["pass"], "results": g["results"], "checks": g["checks"]}
        return g["pass"]
    ident("before")
    res["parts_before"] = {host: _parts(h, host, db) for host in h.hosts}
    save(out, "result.json", res)

    def par(fn):
        t0 = time.time()
        with ThreadPoolExecutor(len(h.hosts)) as ex:
            rs = dict(zip(h.hosts, ex.map(fn, h.hosts)))
        return rs, round(time.time() - t0, 2)

    def backup(host):
        t0 = time.time()
        try:
            c = h.command(f"BACKUP DATABASE {db} TO S3('{urls[host]}')", host=host, settings=S3_SETTINGS,
                          timeout_s=7200)
            err = None
        except RuntimeError as e:
            c, err = b"", str(e)[:3000]
        return {"seconds": round(time.time() - t0, 2), "response": c.decode("utf-8", "replace")[:500], "error": err,
                "system_backups": _sys_backup(h, host, f"S3('{urls[host]}')")}
    log("backup")
    r, wall = par(backup)
    res["steps"]["backup"] = {"wall_s": wall, "per_host": r}
    save(out, "result.json", res)
    if any(v["error"] for v in r.values()):
        res["conclusion"] = "backup failed"
        save(out, "result.json", res)
        return res

    def drop(host):
        h.command(f"DROP DATABASE IF EXISTS {db} SYNC", host=host)
        return True
    log("drop")
    _, wall = par(drop)
    res["steps"]["drop"] = {"wall_s": wall}

    def restore(host):
        t0 = time.time()
        try:
            c = h.command(f"RESTORE DATABASE {db} FROM S3('{urls[host]}')", host=host, settings=S3_SETTINGS,
                          timeout_s=7200)
            err = None
        except RuntimeError as e:
            c, err = b"", str(e)[:3000]
        return {"seconds": round(time.time() - t0, 2), "response": c.decode("utf-8", "replace")[:500], "error": err,
                "system_backups": _sys_backup(h, host, f"S3('{urls[host]}')")}
    log("restore")
    r, wall = par(restore)
    res["steps"]["restore"] = {"wall_s": wall, "per_host": r}
    save(out, "result.json", res)
    ok = not any(v["error"] for v in r.values()) and ident("after")
    res["parts_after"] = {host: _parts(h, host, db) for host in h.hosts}
    # rows per table and node must match; part counts may differ (restored parts merge again in the background)
    res["rows_identical"] = all(
        {t: v["rows"] for t, v in res["parts_before"][host].items()} ==
        {t: v["rows"] for t, v in res["parts_after"][host].items()} for host in h.hosts)
    res["parts_identical"] = all(
        {t: (v["rows"], v["parts"]) for t, v in res["parts_before"][host].items()} ==
        {t: (v["rows"], v["parts"]) for t, v in res["parts_after"][host].items()} for host in h.hosts)
    res["pass"] = bool(ok)
    save(out, "result.json", res)
    return res
