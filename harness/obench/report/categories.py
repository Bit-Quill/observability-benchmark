# SPDX-License-Identifier: Apache-2.0
"""Query categories in the reports (D-104): the catalog's complexity levels and use cases.

Each query has one level and one or more use cases (queries/catalog/queries.yaml). Reports score every category:
a level holds each query once, so the levels partition the scored queries; a query counts in every use case it
serves, so use-case scores overlap and do not add up. A source id of an archived run (S1, QB8, ...) takes the
categories of the unified query that runs its text (catalog `source`); an id the set only covers ran other work and
stays uncategorised.
"""
from __future__ import annotations

from .. import catalog


def _cat():
    try:
        return catalog.default()
    except Exception:  # noqa: BLE001  a report of an archived tree without the catalog still builds, uncategorised
        return None


def keys() -> list:
    """Every category key in report order: lvl1..lvl9, then the use-case keys."""
    c = _cat()
    return c.category_keys() if c else []


def levels() -> list:
    return [k for k in keys() if k.startswith("lvl")]


def use_cases() -> list:
    return [k for k in keys() if not k.startswith("lvl")]


def label(key: str) -> str:
    """'Level 2: Group-by count', 'SRE / on-call'; the key itself when the catalog does not know it."""
    c = _cat()
    return c.category_label(key) if c else key


def short(key: str) -> str:
    """'level 2', 'SRE / on-call'."""
    return "level %s" % key[3:] if key.startswith("lvl") else label(key)


def of(qid: str) -> list:
    c = _cat()
    return c.categories_of(qid) if c else []


def level_of(qid: str) -> str | None:
    return next((k for k in of(qid) if k.startswith("lvl")), None)


def members(ids, key: str) -> list:
    return [q for q in ids if key in of(q)]


def ordered(ks) -> list:
    """Category keys in report order; keys the catalog does not know (an archived report's suites) go last."""
    order = keys()
    return sorted(ks, key=lambda k: (order.index(k) if k in order else len(order), str(k)))


_W2 = {}


def _w2_cat():
    """The W2 catalog (D-307), loaded once, or None (an archived tree without it)."""
    if "cat" not in _W2:
        try:
            _W2["cat"] = catalog.load_for("w2")
        except Exception:  # noqa: BLE001  as _cat
            _W2["cat"] = None
    return _W2["cat"]


def unscored(qid: str) -> str:
    """D-180: why a catalog query is not scored (catalog `scored: false`), or "" (a scored or unknown query). D-365: an
    id the W1 catalog does not know is looked up in the W2 catalog, so the W2 companions W01R-W19R stay out of a merged
    W2 headline."""
    c = _cat()
    if c is not None and qid in c.queries:
        return c.unscored(qid)
    w = _w2_cat()
    return w.unscored(qid) if w is not None else ""


def scored_only(ids) -> list:
    """ids without the catalog's unscored queries (D-180), order kept."""
    return [q for q in ids if not unscored(q)]


def scores(fn, ids) -> dict:
    """{category key: fn(ids in that category)} for every category with at least one id and a non-empty result.
    An unscored query (D-180) is in no category score."""
    out = {}
    ids = scored_only(ids)
    for k in keys():
        m = members(ids, k)
        v = fn(m) if m else None
        if v:
            out[k] = v
    return out


NOTE = ("Levels partition the queries (each query has one); use cases overlap (a query counts in every use case it "
        "serves), so their scores do not add up.")
