# SPDX-License-Identifier: Apache-2.0
"""D-171: the label of an external OpenSearch target in the reports.

A run on an external domain (`os.external` in its env) names its OpenSearch system by the spec's label
(`pins.os_label`, carried into env as `os.label`, e.g. "OS 3.9 (external)") instead of "OS-OPT", and says that its
hardware is what the domain's owner declared, not something the run verified. A run on a domain of its own stack is
named by `os.label` only when its spec pins one (the campaign engine writes `pins.os_label` into every round's env):
then "OS-OPT" becomes the label and nothing else changes; without one, `relabel` returns its text unchanged.
"""
from __future__ import annotations

import json
import os
from html import escape

DECLARED = "declared by the domain owner, not verified"
LONG = "Amazon OpenSearch Service, Optimized engine"


def env_of(run_path: str) -> dict:
    for f in ("env.redacted.json", "env.json"):
        p = os.path.join(run_path, f)
        if os.path.exists(p):
            try:
                with open(p, encoding="utf-8") as fh:
                    return json.load(fh) or {}
            except (OSError, ValueError):
                return {}
    return {}


def is_external(env: dict) -> bool:
    return bool(((env or {}).get("os") or {}).get("external"))


def label(env: dict) -> str | None:
    """The external target's label; for a run on a domain of its own stack, its pinned label or None."""
    o = (env or {}).get("os") or {}
    if not o.get("external"):
        return str(o["label"]) if o.get("label") else None
    if o.get("label"):
        return str(o["label"])
    v = str(o.get("version_pin") or o.get("engine_version") or "").replace("OpenSearch", "").strip(" _")
    return ("OS %s (external)" % v) if v else "OS (external)"


def label_of_runs(run_paths) -> str | None:
    labels = {label(env_of(p)) for p in run_paths}
    labels.discard(None)
    return sorted(labels)[0] if labels else None


def external_of_runs(run_paths) -> bool:
    return any(is_external(env_of(p)) for p in run_paths)


def note_html(env: dict) -> str:
    o = (env or {}).get("os") or {}
    d = o.get("declared") or {}
    parts = ["%s: %s" % (escape(str(k).replace("_", " ")), escape(str(v))) for k, v in d.items()]
    return ('<div class="banner">%s is an external OpenSearch domain: it is not part of the deployed stack and not in '
            'this account. Its hardware is %s (%s). Only the EC2 hosts of the stack (ClickHouse nodes and load '
            'clients) are ours; CloudWatch domain metrics and the cold-restart step are n/a.</div>'
            % (escape(label(env) or "OS"), DECLARED, "; ".join(parts) or "nothing declared"))


def relabel(text: str, lab: str | None, external: bool = True) -> str:
    """`text` with the OpenSearch system named `lab`; unchanged when `lab` is None. On a domain of the run's own stack
    (`external` False) only the name changes."""
    if not lab:
        return text
    from .osengine import _DECISION, outside_kept   # D-417: a general-engine job's list of the Optimized engine's files

    def outside_decisions(fn):
        # D-419: a quoted decision row keeps its own words: the label names this run's domain, while the row may
        # describe another (e.g. D-02's 3.7 endpoint)
        return lambda t: "".join(p if i % 2 else fn(p) for i, p in enumerate(_DECISION.split(t)))
    if not external:
        return outside_kept(text, outside_decisions(lambda t: t.replace("OS-OPT", lab)))
    return outside_kept(text, outside_decisions(lambda t: (
        t.replace("OS-OPT (%s)" % LONG, "%s (external OpenSearch domain, hardware %s)" % (lab, DECLARED))
        .replace(LONG, "external OpenSearch domain").replace("OS-OPT", lab))))


def relabel_obj(obj, lab: str | None, external: bool = True):
    """D-177: every string of a JSON document (keys too) relabelled as `relabel` does; unchanged when `lab` is
    None."""
    if not lab:
        return obj
    if isinstance(obj, str):
        return relabel(obj, lab, external)
    if isinstance(obj, list):
        return [relabel_obj(x, lab, external) for x in obj]
    if isinstance(obj, dict):
        return {relabel_obj(k, lab, external): relabel_obj(v, lab, external) for k, v in obj.items()}
    return obj


def relabel_file(path: str, lab: str | None, external: bool = True) -> None:
    if not lab or not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        txt = f.read()
    new = relabel(txt, lab, external)
    if new != txt:
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            f.write(new)
        os.replace(path + ".tmp", path)
