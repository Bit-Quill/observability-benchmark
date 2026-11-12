# SPDX-License-Identifier: Apache-2.0
"""Logical load targets and their tables, shared by the drivers, the loaders and the loader sweep.

A target is logs, spans, qlogs or qlogs_tpl (D-100: the suite Q documents in an index with the AWS logs template's
settings). SIGNAL names the dataset signal a target loads, OS_KEY the env.names key of its OS-OPT index, and
shape_of the OS-OPT document shape of its bulks."""
from __future__ import annotations

SIGNAL = {"logs": "logs", "qlogs": "logs", "qlogs_tpl": "logs", "spans": "spans"}
OS_KEY = {"logs": "os_logs", "spans": "os_spans", "qlogs": "os_qlogs", "qlogs_tpl": "os_qlogs_tpl"}
QLOGS_SHAPES = ("qlogs", "qlogs_tpl")      # targets whose documents have the suite Q shape
DEFAULT_TARGETS = {"os": ["logs", "spans", "qlogs"], "ch": ["logs", "spans"]}


def shape_of(target: str) -> str:
    """OS-OPT document shape of a target's bulks: qlogs for the suite Q targets, else the target's signal."""
    return "qlogs" if target in QLOGS_SHAPES else SIGNAL[target]
