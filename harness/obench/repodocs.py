# SPDX-License-Identifier: Apache-2.0
"""Readers of the markdown tables in the repository's documents, shared by the reports, Mission Control and
tools/workloads_appendix.py: docs/test-purpose.md (sections 1 and 2), docs/decisions.md (decision rows) and
docs/test-plan.md (section 7 tests, section 11 gates). Only the standard library: the appendix tool imports this
module from the tree without installing the harness."""
from __future__ import annotations

import os
import re

GATE_ID = re.compile(r"\bG-\d{2}\b")


def cells(line: str) -> list:
    """The cells of a markdown table row, split on unescaped pipes and stripped (an escaped pipe stays `\\|`)."""
    return [x.strip() for x in re.split(r"(?<!\\)\|", line.strip().strip("|"))]


def _read(root: str, rel: str, missing_ok: bool) -> str:
    try:
        with open(os.path.join(root, "docs", rel), encoding="utf-8") as f:
            return f.read()
    except OSError:
        if missing_ok:
            return ""
        raise


def test_purpose(root: str, unescape: bool = False, missing_ok: bool = False) -> tuple:
    """docs/test-purpose.md: ({id: {what, why, pass, pass_gates}} from section 1, {gate: meaning} from section 2).
    Every row of section 1 counts (ids with a letter suffix too, e.g. TC-CON-03S); `unescape` shows an escaped pipe
    as a pipe; `missing_ok` gives empty tables when the file is missing."""
    tests, gates, sec = {}, {}, None
    for ln in _read(root, "test-purpose.md", missing_ok).splitlines():
        if ln.startswith("## "):
            sec = ln[3:5]
            continue
        if not ln.startswith("| ") or ln.startswith("| ID") or ln.startswith("| Gate") or ln.startswith("|---"):
            continue
        c = cells(ln)
        if unescape:
            c = [x.replace("\\|", "|") for x in c]
        if sec == "1." and len(c) >= 4:
            tests[c[0]] = {"what": c[1], "why": c[2], "pass": c[3], "pass_gates": sorted(set(GATE_ID.findall(c[3])))}
        elif sec == "2." and len(c) >= 2:
            gates[c[0]] = c[1]
    return tests, gates


def decisions(root: str) -> dict:
    """docs/decisions.md: {D-xx: {date, decision, alternatives, reason}}; {} when the file is missing."""
    out = {}
    for ln in _read(root, "decisions.md", True).splitlines():
        if ln.startswith("| D-"):
            c = cells(ln)
            if len(c) >= 5:
                out[c[0]] = {"date": c[1], "decision": c[2], "alternatives": c[3], "reason": c[4]}
    return out


def _section(text: str, num: str):
    on = False
    for ln in text.splitlines():
        if ln.startswith("## "):
            on = ln.startswith("## %s." % num)
            continue
        if on:
            yield ln


def test_plan_tests(root: str) -> dict:
    """docs/test-plan.md section 7: {id: {test, procedure, metrics, tier}}."""
    out = {}
    for ln in _section(_read(root, "test-plan.md", False), "7"):
        if ln.startswith("| ") and not ln.startswith("| ID"):
            c = cells(ln)
            if len(c) >= 5 and re.match(r"^[A-Z]", c[0]):
                out[c[0]] = {"test": c[1], "procedure": c[2], "metrics": c[3], "tier": c[4]}
    return out


def test_plan_gates(root: str) -> dict:
    """docs/test-plan.md section 11: {G-xx: {name, threshold, evidence}}; {} when the file is missing."""
    out = {}
    for ln in _section(_read(root, "test-plan.md", True), "11"):
        if ln.startswith("| G-"):
            c = cells(ln)
            m = re.match(r"^(G-\d{2})\s*(.*)$", c[0])
            if m and len(c) >= 3:
                out[m.group(1)] = {"name": m.group(2), "threshold": c[1], "evidence": c[2]}
    return out
