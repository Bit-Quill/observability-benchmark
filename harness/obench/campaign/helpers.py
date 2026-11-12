# SPDX-License-Identifier: Apache-2.0
"""Clock, time parsing, the code tree hash and small summaries the campaign engine and its parts share."""
from __future__ import annotations

import datetime as dt
import os
import time


def now() -> float:
    return time.time()


def iso(t: float | None = None) -> str:
    return dt.datetime.fromtimestamp(t if t is not None else now(), dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str) -> float:
    s = s.replace("Z", "+00:00")
    return dt.datetime.fromisoformat(s).timestamp()


def treehash(root: str) -> tuple:
    """(SHA-256, file count) of the code tree at `root`, by that tree's own tools/treehash.py: the rule the client
    hosts run, so the engine's value and theirs come from one implementation."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("obench_treehash", os.path.join(root, "tools", "treehash.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.tree_hash(root)


def stack_rate(env: dict) -> float:
    p = env.get("prices") or {}
    return (env["os"]["count"] * p.get("os_node", 0) + ((env["os"].get("masters") or {}).get("count", 0)) *
            p.get("os_master", 0) + env["ch"]["count"] * p.get("ch_node", 0) +
            len(env.get("clients") or []) * p.get("client", 0))


def summarize_conductor(st: dict) -> dict:
    steps = st.get("steps", [])
    done = [s for s in steps if s["status"] in ("done", "skipped", "invalid")]
    failed = [u["unit"] for s in steps for u in (s.get("units_result") or []) if u["status"] in ("failed", "invalid")]
    rounds = {}
    for s in steps:
        r = rounds.setdefault(str(s["round"]), [0, 0])
        r[1] += len(s.get("units") or [])
        if s in done:
            r[0] += len(s.get("units") or [])
    return {"state": st.get("state"), "current": st.get("current"), "halted": st.get("halted"), "rounds": rounds,
            "steps_done": len(done), "steps": len(steps),
            "units_done": sum(len(s.get("units") or []) for s in done),
            "units": sum(len(s.get("units") or []) for s in steps), "failed_units": failed,
            "fault_count": st.get("failed_units"), "not_counted": st.get("not_counted") or [],
            "first_start": min((s["started"] for s in steps if s.get("started")), default=None)}
