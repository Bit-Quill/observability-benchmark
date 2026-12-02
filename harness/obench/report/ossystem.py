# SPDX-License-Identifier: Apache-2.0
"""D-453: the short name of a campaign job's OpenSearch system (`params.os_system`, e.g. "OS-GEN (r8g.4xlarge)").

The name reaches a merged report in one of two ways, the first that names one wins:

1. the run env's `os.system` (env.redacted.json, else env.json, else env-run.json in the run folder), when the
   campaign engine writes it there;
2. the environment variable OBENCH_OS_SYSTEM, a JSON object {conductor run id: name} that the campaign's report job
   (campaign.campreport) sets for its merged report build from the spec's jobs.

The merged report keeps it as `systems.os_system` {run id: name}, so the multi-system report and the combined page
read it from the record, not from the spec. When a job names its system, the merged report's pages and JSON name the
OpenSearch system by it wherever they name it today (report.extos.relabel, which a pinned `os_label` drives
otherwise); a job without `os_system` is written exactly as before.
"""
from __future__ import annotations

import json
import os

ENV_VAR = "OBENCH_OS_SYSTEM"
ENV_FILES = ("env.redacted.json", "env.json", "env-run.json")


def _env_name(run_path: str) -> str | None:
    for f in ENV_FILES:
        p = os.path.join(str(run_path or ""), f)
        if os.path.exists(p):
            try:
                with open(p, encoding="utf-8") as fh:
                    o = (json.load(fh) or {}).get("os") or {}
            except (OSError, ValueError, AttributeError):
                return None
            v = o.get("system") if isinstance(o, dict) else None
            return str(v) if v else None
    return None


def _var() -> dict:
    try:
        v = json.loads(os.environ.get(ENV_VAR) or "{}")
    except ValueError:
        return {}
    return {str(k): str(x) for k, x in v.items() if x} if isinstance(v, dict) else {}


def of_runs(runs: list) -> dict:
    """{run id: name} of the rounds that name their OpenSearch system; runs: [{path, run_id}]. Empty when none."""
    var = _var()
    out = {}
    for r in runs:
        rid = r.get("run_id")
        nm = _env_name(r.get("path")) or var.get(str(rid)) or var.get(os.path.basename(str(r.get("path") or "")))
        if rid and nm:
            out[rid] = nm
    return out


def label(names: dict) -> str | None:
    """The one name of a merged report's OpenSearch system, or None (no round names one, or the rounds disagree)."""
    ns = sorted(set(names.values()))
    return ns[0] if len(ns) == 1 else None
