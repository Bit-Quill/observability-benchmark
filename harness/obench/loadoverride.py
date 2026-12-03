# SPDX-License-Identifier: Apache-2.0
"""D-437, D-446: the load settings a rerun of an OpenSearch load unit may override, for that rerun's own load only,
with their checks (no engine access, no pyarrow: the conductor, the campaign engine, the loaders and the reports
import it).

- `os_bulk_resend_cap` (D-437): the per-client cap on whole-bulk re-sends (502 or no response), 1 to 10,000.
- `os_bulk_mb` (D-446): the OpenSearch bulk size of the load in MB (MiB, as `bulk_mb`), 1 to 64; it replaces the
  job's OpenSearch bulk size on the Parquet path and on the pre-built path, whose fixed bodies are then cut again into
  bulks of that size (obench.loaders.prebuilt.rechunk: the same documents in the same order, each exactly once).
- `os_index_settings` (D-446): index settings added to the create body of every index the load creates (never a
  cluster setting), only the keys in INDEX_SETTINGS: the translog batch-append sizes and the append-only index, and
  (D-456) the most primary shards of the index on one node (`index.routing.allocation.total_primary_shards_per_node`,
  1 to 1024; the service accepts it only on a remote-store domain and refuses the create otherwise). The
  layout's own settings are never removed, and a key the layout sets itself is refused (os_bulk.index_body). The
  created-indices check (D-390) reads them back: a setting the domain did not keep fails the load.

check() returns the override with each value in one normal form (sizes and booleans as lower-case strings, the
operation count as a decimal string, as the engine's flat `_settings` give them back), so the records, the read-back
and the reports compare the same text."""
from __future__ import annotations

import re

MAX_BATCH_BYTES = 64 * 1024 * 1024
_UNITS = {"b": 1, "kb": 1024, "mb": 1024 ** 2, "gb": 1024 ** 3}


def _int(v, lo, hi, what):
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise ValueError("%s must be an integer from %d to %d, got %r" % (what, lo, hi, v))
    return v


def _bulk_mb(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 1 <= v <= 64:
        raise ValueError("os_bulk_mb must be a number from 1 to 64 (MB), got %r" % (v,))
    return int(v) if float(v).is_integer() else float(v)


def _size(v):
    m = re.fullmatch(r"\s*(\d+)\s*(b|kb|mb|gb)\s*", v, re.I) if isinstance(v, str) else None
    if not m:
        raise ValueError("index.translog.batch_append.max_size must be a size such as \"16mb\" (b, kb, mb, gb), "
                         "got %r" % (v,))
    n = int(m.group(1)) * _UNITS[m.group(2).lower()]
    if not 0 < n <= MAX_BATCH_BYTES:
        raise ValueError("index.translog.batch_append.max_size must be above 0 and at most 64mb, got %r" % (v,))
    return "%d%s" % (int(m.group(1)), m.group(2).lower())


def _ops(v):
    if isinstance(v, str) and re.fullmatch(r"\d+", v.strip()):
        v = int(v.strip())
    return str(_int(v, 1, 1000000, "index.translog.batch_append.max_operations"))


def _flag(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str) and v.strip().lower() in ("true", "false"):
        return v.strip().lower()
    raise ValueError("index.append_only.enabled must be true or false (a boolean or \"true\"/\"false\"), got %r" % (v,))


def _per_node(v):
    if isinstance(v, str) and re.fullmatch(r"\d+", v.strip()):
        v = int(v.strip())
    return str(_int(v, 1, 1024, "index.routing.allocation.total_primary_shards_per_node"))


INDEX_SETTINGS = {"index.translog.batch_append.max_size": _size,
                  "index.translog.batch_append.max_operations": _ops,
                  "index.append_only.enabled": _flag,
                  "index.routing.allocation.total_primary_shards_per_node": _per_node}     # D-456


def _index_settings(v):
    if not isinstance(v, dict) or not v:
        raise ValueError("os_index_settings must be a non-empty object of index settings")
    bad = sorted(k for k in v if k not in INDEX_SETTINGS)
    if bad:
        raise ValueError("os_index_settings: not allowed: %s (allowed: %s)" % (", ".join(bad),
                                                                             ", ".join(sorted(INDEX_SETTINGS))))
    return {k: INDEX_SETTINGS[k](v[k]) for k in sorted(v)}


LOADER_OVERRIDE = {"os_bulk_resend_cap": lambda v: _int(v, 1, 10000, "os_bulk_resend_cap"),
                   "os_bulk_mb": _bulk_mb,
                   "os_index_settings": _index_settings}


def check(ov) -> dict:
    """The override checked and in normal form; ValueError names every key that is not allowed or out of range."""
    if not isinstance(ov, dict) or not ov:
        raise ValueError("loader override must be a non-empty JSON object")
    out, bad = {}, []
    for k, v in ov.items():
        if k not in LOADER_OVERRIDE:
            bad.append(k)
            continue
        try:
            out[k] = LOADER_OVERRIDE[k](v)
        except ValueError as e:
            bad.append("%s (%s)" % (k, e))
    if bad:
        raise ValueError("loader override: not allowed or out of range: %s (allowed: %s)" % (
            ", ".join(sorted(bad)), ", ".join(sorted(LOADER_OVERRIDE))))
    return out


def of(env: dict) -> dict:
    """The override keys a run env's `loader` holds ({} when none)."""
    ls = (env or {}).get("loader") or {}
    return {k: ls[k] for k in sorted(LOADER_OVERRIDE) if k in ls}


def index_settings(env: dict) -> dict:
    """D-446: the index settings a rerun's load adds to every index it creates ({} when none)."""
    return dict(((env or {}).get("loader") or {}).get("os_index_settings") or {})


def append_only(ov: dict) -> bool:
    """D-446: whether the override made the load's indices append-only."""
    return ((ov or {}).get("os_index_settings") or {}).get("index.append_only.enabled") == "true"
