# SPDX-License-Identifier: Apache-2.0
"""D-249: an OS-OPT index's settings against a schema body (no engine access, no pyarrow): used before a run reuses a
loaded index (obench.loaders.os_bulk.settings_check) and by the reports to say how a loaded index differs from the
current schema file."""
from __future__ import annotations

# D-249: the settings a reused index must have as the schema file gives them. Settings the harness changes after the
# index is created (replicas, refresh interval, T1 after-load settings) are not compared. A setting in UNSET_UNLESS_BODY
# that the body does not give must not be set on the index (its default applies).
REUSE_SKIP = ("index.number_of_replicas", "index.refresh_interval")
UNSET_UNLESS_BODY = ("index.sort.field", "index.sort.order", "index.queries.cache.enabled",
                     "index.requests.cache.enable")


def _flat(d: dict, pre: str = "") -> dict:
    """Index settings as flat dotted keys, from the nested or the flat `_settings` form; a list given as
    `key.0`, `key.1`, ... is joined into one list."""
    out = {}
    for k, v in (d or {}).items():
        key = pre + k if not pre else pre + "." + k
        if isinstance(v, dict):
            out.update(_flat(v, key))
        else:
            out[key] = v
    lists = {}
    for k in list(out):
        head, _, tail = k.rpartition(".")
        if head and tail.isdigit():
            lists.setdefault(head, {})[int(tail)] = out.pop(k)
    for k, xs in lists.items():
        out[k] = [xs[i] for i in sorted(xs)]
    return out


def _norm(v):
    if isinstance(v, (list, tuple)):
        return [_norm(x) for x in v]
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def settings_diff(body_settings: dict, live_settings: dict, skip=()) -> list:
    """D-249: the differences between the settings of a schema body and an index's live settings: every body setting
    (but REUSE_SKIP and `skip`) with its value, and no UNSET_UNLESS_BODY setting the body leaves out.
    -> [{setting, want, live}] (want None: must not be set)."""
    want = {k if k.startswith("index.") else "index." + k: _norm(v) for k, v in _flat(body_settings).items()}
    live = {k if k.startswith("index.") else "index." + k: _norm(v) for k, v in _flat(live_settings).items()}
    out = []
    for k, v in sorted(want.items()):
        if k in REUSE_SKIP or k in skip:
            continue
        if live.get(k) != v:
            out.append({"setting": k, "want": v, "live": live.get(k)})
    for k in UNSET_UNLESS_BODY:
        if k not in want and k in live:
            out.append({"setting": k, "want": None, "live": live[k]})
    return out
