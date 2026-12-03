# SPDX-License-Identifier: Apache-2.0
"""D-408: OpenSearch store space that no live segment uses.

Each run's storage test (TC-STO-01) records, per OpenSearch index, the primaries' store size (`pri_store_bytes`, from
`_cat/indices` and `_stats`) and the bytes of its live primary segments (`segments.primary.bytes`, from
`_cat/segments`). Their difference is the space on disk that no live segment uses. In the benchmark's counted records it
is at most a few hundred KB, except where it is gigabytes; an index above EXTRA_MIN is named on the page, with its store
on disk and the OpenSearch / ClickHouse ratio of the store, beside the live segments the page counts everywhere else
(D-460). The primaries are read here: every run recorded so far has no replica (rep 0), so they are the whole index.

With --live, the re-read gives each primary shard's store (`_cat/shards`) and its segments with their `committed` flag
(`_cat/segments`, GET only), so the page says whether the shards holding the space are the shards whose segments are
all uncommitted, and whether the space is still there.
"""
from __future__ import annotations

# 10 MB: the counted TC-STO-01 records of the campaigns this page was built for leave at most 136,456 B per index
# outside the live segments, and the smallest such space recorded above that (an attempt that was measured again)
# is 142,768,950 B; 10^7 lies 73 times above the one and 14 times below the other. A shard uses the same limit.
EXTRA_MIN = 10_000_000
SHARD_MIN = 10_000_000


def per_index(j) -> dict:
    """{table: (store, live segment bytes, store - live)} from the counted storage record, where both are recorded."""
    out = {}
    for t, v in (((j.get("sto_ident") or {}).get("os") or {}).get("targets") or {}).items():
        store = v.get("pri_store_bytes")
        seg = ((v.get("segments") or {}).get("primary") or {}).get("bytes")
        if isinstance(store, int) and isinstance(seg, int):
            out[t] = (store, seg, store - seg)
    return out


def affected(jobs) -> list:
    """[(job, table, store, live, extra)] for every index whose store exceeds its live segments by more than EXTRA_MIN."""
    return [(j, t, s, g, x) for j in jobs for t, (s, g, x) in per_index(j).items() if x > EXTRA_MIN]


def shard_list(xs) -> str:
    xs = sorted(xs)
    if not xs:
        return "none"
    s = [str(x) for x in xs]
    return s[0] if len(s) == 1 else ", ".join(s[:-1]) + " and " + s[-1]


def live_shards(L, t) -> dict | None:
    """From one run's re-read: {extra, extra_shards, all_uncommitted, any_uncommitted} for table t, or None."""
    sh = ((L or {}).get("os_shards") or {}).get(t)
    st = (((L or {}).get("os") or {}).get(t) or {}).get("pri_store_bytes")
    if not sh or not isinstance(st, int):
        return None
    seg = sum(x["seg_bytes"] for x in sh)
    return {"extra": st - seg, "store": st, "live": seg,
            "extra_shards": [x["shard"] for x in sh if x["store"] - x["seg_bytes"] > SHARD_MIN],
            "all_uncommitted": [x["shard"] for x in sh if x["segments"] and x["uncommitted"] == x["segments"]],
            "any_uncommitted": [x["shard"] for x in sh if x["uncommitted"]]}
