# SPDX-License-Identifier: Apache-2.0
"""Run directory layout (design section 7) and the small I/O helpers every module uses.

    <runs>/<run-id>/run.json                 run id, plan, selection, env summary, created
    <runs>/<run-id>/versions.lock.json       versions, hashes (plan, catalog, dataset manifest)
    <runs>/<run-id>/state.json               conductor state and step list
    <runs>/<run-id>/events.jsonl             one line per state change / unit start / unit end
    <runs>/<run-id>/STOP                     created by `obench stop`; the conductor halts before the next unit
    <runs>/<run-id>/<unit>/manifest.json     unit, attempts, current attempt
    <runs>/<run-id>/<unit>/a<k>/             one attempt: manifest.json, requests.parquet, result.json,
                                             answers-*.json, validation.json, gates.json, health-*.json, telemetry/
    <runs>/<run-id>/report/                  final report and summary.md
    <runs>/<run-id>/live/index.html          live page
Every attempt is kept: a rerun creates a<k+1> and the unit manifest points at it.
"""
from __future__ import annotations

import json
import os
import time

import pyarrow as pa
import pyarrow.parquet as pq

REQ_SCHEMA = pa.schema([
    ("query_id", pa.string()), ("qid", pa.string()), ("purpose", pa.string()), ("iter", pa.int32()),
    ("literal_key", pa.string()), ("step", pa.string()), ("stream", pa.string()),
    ("t_sched_ns", pa.int64()), ("t_start_ns", pa.int64()), ("t_end_ns", pa.int64()),
    ("latency_ms", pa.float64()), ("latency_corr_ms", pa.float64()), ("status", pa.string()),
    ("http_status", pa.int32()), ("n_rows", pa.int64()), ("n_bytes", pa.int64()), ("error", pa.string()),
    ("server_query_id", pa.string()), ("client", pa.string()),
])


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def write_json(path: str, obj) -> str:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, sort_keys=True, default=str)
        f.write("\n")
    os.replace(tmp, path)
    return path


def read_json(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def append_jsonl(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, sort_keys=True, default=str) + "\n")


def read_jsonl(path: str) -> list:
    try:
        with open(path, encoding="utf-8") as f:
            return [json.loads(x) for x in f if x.strip()]
    except FileNotFoundError:
        return []


class RunDir:
    def __init__(self, root: str, run_id: str):
        self.root = os.path.abspath(root)
        self.id = run_id
        self.path = os.path.join(self.root, run_id)

    def p(self, *parts) -> str:
        return os.path.join(self.path, *parts)

    def exists(self) -> bool:
        return os.path.isfile(self.p("run.json"))

    # --- run level
    def state(self) -> dict:
        return read_json(self.p("state.json"), {})

    def save_state(self, st: dict) -> None:
        st["updated"] = now_iso()
        write_json(self.p("state.json"), st)

    def event(self, kind: str, **kw) -> None:
        append_jsonl(self.p("events.jsonl"), dict(kw, kind=kind, ts=now_iso()))

    def stop_requested(self) -> bool:
        return os.path.exists(self.p("STOP"))

    def request_stop(self, reason: str = "operator") -> None:
        with open(self.p("STOP"), "w") as f:
            f.write(reason + "\n")

    def clear_stop(self) -> None:
        if os.path.exists(self.p("STOP")):
            os.remove(self.p("STOP"))

    # --- units and attempts
    def unit_manifest(self, unit: str) -> dict:
        return read_json(self.p(unit, "manifest.json"), {"unit": unit, "attempts": []})

    def units(self) -> list:
        if not os.path.isdir(self.path):
            return []
        return sorted(d for d in os.listdir(self.path) if os.path.isfile(self.p(d, "manifest.json")) and d.startswith("r"))

    def new_attempt(self, unit: str, info: dict) -> str:
        um = self.unit_manifest(unit)
        k = len(um["attempts"]) + 1
        um["attempts"].append({"attempt": k, "status": "running", "started": now_iso(), **info})
        um["current"] = k
        write_json(self.p(unit, "manifest.json"), um)
        d = self.p(unit, "a%d" % k)
        os.makedirs(d, exist_ok=True)
        return d

    def finish_attempt(self, unit: str, status: str, **kw) -> None:
        um = self.unit_manifest(unit)
        um["attempts"][-1].update(status=status, ended=now_iso(), **kw)
        write_json(self.p(unit, "manifest.json"), um)

    def attempt_dir(self, unit: str, k: int | None = None) -> str | None:
        um = self.unit_manifest(unit)
        if not um["attempts"]:
            return None
        k = k or um.get("current") or len(um["attempts"])
        return self.p(unit, "a%d" % k)

    def attempts(self, unit: str) -> list:
        return self.unit_manifest(unit)["attempts"]


class Requests:
    """Collects per-request records of one attempt and writes requests.parquet."""

    def __init__(self, client: str | None = None):
        self.rows = []
        self.client = client

    def add(self, res, *, qid: str, query_id: str, purpose: str, i: int = 0, literal_key: str = "",
            step: str = "", stream: str = "", t_sched_ns: int | None = None):
        corr = (res.t_end_ns - t_sched_ns) / 1e6 if t_sched_ns is not None else None
        self.rows.append({
            "query_id": query_id, "qid": qid, "purpose": purpose, "iter": int(i), "literal_key": literal_key,
            "step": step, "stream": stream, "t_sched_ns": t_sched_ns, "t_start_ns": int(res.t_start_ns),
            "t_end_ns": int(res.t_end_ns), "latency_ms": (res.t_end_ns - res.t_start_ns) / 1e6,
            "latency_corr_ms": corr, "status": res.status, "http_status": res.http_status, "n_rows": int(res.n_rows),
            "n_bytes": int(res.n_bytes), "error": (res.error or None) and str(res.error)[:500],
            "server_query_id": res.server_query_id, "client": self.client})

    def write(self, path: str) -> str:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tbl = pa.Table.from_pylist(self.rows, schema=REQ_SCHEMA)
        pq.write_table(tbl, path, compression="zstd")
        return path


def read_requests(path: str) -> list:
    if not os.path.exists(path):
        return []
    return pq.read_table(path).to_pylist()
