# SPDX-License-Identifier: Apache-2.0
"""D-417: which OpenSearch engine a report describes, and the report texts of a general-engine job.

The system `os` runs the Optimized engine (OS-OPT) or the general engine (OS-GEN, obench.systems). A run's engine
mode is the first its records name: the run env's `os.engine_mode` (env.redacted.json, env.json, env-run.json), its
`os.domain_config.engine_mode`, G-01's describe-domain (the newest compat/g01.json), then the describe-domain after
the load (the newest TC-ING-01 os-indices.json). A run that records none is OPTIMIZED; a merged report is GENERAL only
when every round is.

The report code names OS-OPT in many places and quotes plan texts written for the Optimized engine, so a
general-engine job's pages are written as an OPTIMIZED job's and passed through `relabel`: the names change and the
clauses true of the Optimized engine only (snapshot refusal, join plan, no _count API) are removed. Quoted decision
rows stay as written; texts drawn from the records are written inside `systems.os_engine`. An OPTIMIZED job's pages
never pass through `relabel`, so they stay byte for byte as before.
"""
from __future__ import annotations

import glob
import json
import os
import re

from ..systems import GENERAL, LONG_NAME, NAME, OPTIMIZED, engine_mode, os_names

ENV_FILES = ("env.redacted.json", "env.json", "env-run.json")


def _rj(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _env_mode(run_path) -> tuple:
    for f in ENV_FILES:
        e = _rj(os.path.join(run_path, f))
        if isinstance(e, dict):
            o = e.get("os") if isinstance(e.get("os"), dict) else {}
            if o.get("engine_mode"):
                return o["engine_mode"], "%s os.engine_mode" % f
            dc = o.get("domain_config") if isinstance(o.get("domain_config"), dict) else {}
            if dc.get("engine_mode"):
                return dc["engine_mode"], "%s os.domain_config.engine_mode" % f
    return None, None


def recorded_mode(run_path) -> tuple:
    """(engine mode as recorded, where it was read) of one run folder; (None, None) when no record names one."""
    run_path = str(run_path or "")
    m, src = _env_mode(run_path)
    if m:
        return m, src
    from .osident import _g01
    c = ((_g01(run_path).get("os_identity") or {}).get("config") or {})
    if isinstance(c, dict) and c.get("engine_mode"):
        return c["engine_mode"], "compat/g01.json os_identity.config.engine_mode"
    for p in sorted(glob.glob(os.path.join(run_path, "*-TC-ING-01-os", "a*", "os-indices.json")), reverse=True):
        d = ((_rj(p) or {}).get("domain") or {}) if isinstance(_rj(p), dict) else {}
        if d.get("engine_mode"):
            return d["engine_mode"], "os-indices.json domain.engine_mode"
    return None, None


def run_mode(run_path) -> str:
    """OPTIMIZED or GENERAL for one run folder (OPTIMIZED when nothing is recorded)."""
    return engine_mode(recorded_mode(run_path)[0])


def runs_mode(run_paths) -> str:
    """GENERAL when every given run is GENERAL, else OPTIMIZED (a merged report names one OpenSearch system)."""
    ms = [run_mode(p) for p in run_paths or [] if p]
    return GENERAL if ms and all(m == GENERAL for m in ms) else OPTIMIZED


def doc_mode(doc: dict, run_id=None) -> str:
    """The engine mode of a merged report (campaign-report.json) or of one of its rounds, from its hardware records
    (`systems.hardware[run].os.engine_mode`, then `.domain_config.engine_mode`; the build copies them from the run
    env): GENERAL when every round considered is GENERAL."""
    hw = ((doc or {}).get("systems") or {}).get("hardware") or {}
    rids = [run_id] if run_id is not None else ([r.get("run_id") for r in (doc or {}).get("runs") or []] or list(hw))
    ms = []
    for r in rids:
        o = (hw.get(r) or {}).get("os") or {}
        ms.append(engine_mode(o.get("engine_mode") or (o.get("domain_config") or {}).get("engine_mode")))
    return GENERAL if ms and all(m == GENERAL for m in ms) else OPTIMIZED


# ------------------------------------------------------------------ the pages of a general-engine job

_REF = r"(?:<a\b[^>]*>)?D-\d+(?:</a>)?"
_REFS = r"(?: \(%s(?:, %s)*\))?" % (_REF, _REF)
_OPT = r"(?:OPTIMIZED|Optimized) engine"
_POSS = r"(?:&#x27;|')s"
_CODE = r"(?:<code>|`)?_count(?:</code>|`)?"
# clauses that state a property of the Optimized engine only; each is removed with the separator that opens it
DROP = tuple(re.compile(p) for p in (
    r",? which the %s(?:%s)? (?:plan does not|reads in full)%s" % (_OPT, _POSS, _REFS),       # the join plan (D-182)
    r"; the %s%s plan does not" % (_OPT, _POSS),
    r"; not applied by the %s%s plan, where a join reads its whole right side" % (_OPT, _POSS),
    r"(?:,? because|:) the %s (?:refuses manual snapshot repositories|has no manual snapshot repository)%s"
    % (_OPT, _REFS),                                                                            # D-57
    r",? because the %s has no %s API" % (_OPT, _CODE),
))
_DECISION = re.compile(r'(<section class="xe" id="[^"]*" data-kind="Decision"[^>]*>.*?</section>)', re.S)
# a part of a general-engine job's page that describes the Optimized engine's own files and must keep their names
# (the repository's schema file list): `keep` marks it while the page is rendered, `relabel` leaves it as written
KEEP_OPEN, KEEP_CLOSE = "<!--osengine:keep-->", "<!--/osengine:keep-->"
_KEPT = re.compile(r"(%s.*?%s)" % (re.escape(KEEP_OPEN), re.escape(KEEP_CLOSE)), re.S)


def keep(html: str) -> str:
    """`html` marked to stay as written in a general-engine job's page; unchanged (no mark) for any other job."""
    from ..systems import is_general
    return KEEP_OPEN + html + KEEP_CLOSE if is_general() and html else html


def outside_kept(text: str, fn) -> str:
    """`text` with `fn` applied to every part outside the `keep` marks (the marks stay)."""
    if KEEP_OPEN not in text:
        return fn(text)
    parts = _KEPT.split(text)
    return "".join(p if i % 2 else fn(p) for i, p in enumerate(parts))


def _names(text: str) -> str:
    short, long_ = os_names(GENERAL)
    return (text.replace(LONG_NAME["os"], long_).replace("OpenSearch Optimized engine", "OpenSearch general engine")
            .replace(NAME["os"], short))


def relabel_text(text: str) -> str:
    """One text of a general-engine job: the general engine's names, the Optimized-engine-only clauses removed."""
    for p in DROP:
        text = p.sub("", text)
    return _names(text)


def relabel(text: str, mode) -> str:
    """A page or text of a job on a domain of `mode`: unchanged for OPTIMIZED; for GENERAL every part outside the
    quoted decision entries through `relabel_text`."""
    if engine_mode(mode) != GENERAL or not text:
        return text

    def one(t):
        parts = _DECISION.split(t)
        return "".join(p if i % 2 else relabel_text(p) for i, p in enumerate(parts))
    return outside_kept(text, one).replace(KEEP_OPEN, "").replace(KEEP_CLOSE, "")


def relabel_obj(obj, mode):
    """Every string of a JSON document (keys too) as `relabel` gives it; the same object for OPTIMIZED."""
    if engine_mode(mode) != GENERAL:
        return obj
    if isinstance(obj, str):
        return relabel(obj, mode)
    if isinstance(obj, list):
        return [relabel_obj(x, mode) for x in obj]
    if isinstance(obj, dict):
        return {relabel_obj(k, mode): relabel_obj(v, mode) for k, v in obj.items()}
    return obj


def relabel_file(path: str, mode) -> None:
    """A written page (HTML or markdown) rewritten as `relabel` gives it; nothing is written for OPTIMIZED."""
    if engine_mode(mode) != GENERAL or not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        txt = f.read()
    new = relabel(txt, mode)
    if new != txt:
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            f.write(new)
        os.replace(path + ".tmp", path)
