# SPDX-License-Identifier: Apache-2.0
"""Sender check for the ingest stream (TC-CON-05, TC-MIX-01, TC-FRS-01): write a fixed rate into a scratch target on
an otherwise idle system and report whether the senders or the system hold it.

  python -m obench.loaders.streamprobe --env ~/run/env-run.json --system os --rows-per-s 30000 --seconds 90 \\
      [--tier S] [--inflight 4] [--per-proc 2000] [--out probe.json]

The scratch target (`<logs index>-sp`, `<database>_sp`) is created first and dropped at the end. Reported: achieved
rows/s over the steady part (the first and last 10 s left out), failed and rejected writes, sender CPU, client time of a
bulk against the server's own `took`, and the wait for a free in-flight slot."""
from __future__ import annotations

import argparse
import json
import time

from ..env import load_env, names


def scratch(env: dict) -> dict:
    nm = names(env)
    e = dict(env)
    e["targets"] = {"os_logs": nm["os_logs"] + "-sp", "os_spans": nm["os_spans"], "os_qlogs": nm["os_qlogs"],
                    "clickhouse_database": nm["ch_database"] + "_sp"}
    return e


def run(env: dict, system: str, rate: float, seconds: float, tier: str = "S", out_dir: str = "/tmp") -> dict:
    from ..context import dataset, files_for
    from .ch_insert import ChLoader
    from .os_bulk import OsLoader
    from .stream import Stream
    e = scratch(env)
    if not e.get("stream_source_files"):
        e["stream_source_files"] = files_for(dataset(e, tier), "logs")[:4]
    loader = OsLoader() if system == "os" else ChLoader()
    (loader.ensure_index(e, "logs", recreate=True) if system == "os" else loader.ensure_schema(e, "logs"))
    st = Stream(e, system)
    t0 = time.time()
    st.start("logs", rate, out_dir)
    try:
        time.sleep(seconds)
    finally:
        res = st.stop()
        try:
            res["dropped"] = loader.drop(e, "logs")
        except Exception as x:  # noqa: BLE001
            res["dropped"] = {"error": str(x)[:200]}
    log = res.pop("log", [])
    w0, w1 = t0 + 10, t0 + seconds - 10
    win = [x for x in log if w0 <= x[0] <= w1]
    res["steady_rows_per_s"] = round(sum(x[1] for x in win) / max(1e-9, w1 - w0), 1)
    res["steady_ratio"] = round(res["steady_rows_per_s"] / rate, 4) if rate else None
    res["target_rows_s"] = rate
    res["scratch"] = e["targets"]
    return res


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="obench.loaders.streamprobe")
    ap.add_argument("--env", required=True)
    ap.add_argument("--system", choices=("os", "ch"), required=True)
    ap.add_argument("--rows-per-s", type=float, required=True)
    ap.add_argument("--seconds", type=float, default=90)
    ap.add_argument("--tier", default="S")
    ap.add_argument("--inflight", type=int)
    ap.add_argument("--per-proc", type=float)
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    env = load_env(a.env)
    if a.inflight:
        env["stream_inflight"] = a.inflight
    if a.per_proc:
        env["stream_per_proc_rows_s"] = a.per_proc
    res = run(env, a.system, a.rows_per_s, a.seconds, a.tier)
    res.update(inflight_arg=a.inflight, per_proc_arg=a.per_proc)
    txt = json.dumps(res, indent=1, default=str)
    if a.out:
        with open(a.out, "w") as f:
            f.write(txt)
    print(txt)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
