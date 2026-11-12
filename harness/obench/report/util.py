# SPDX-License-Identifier: Apache-2.0
"""Small helpers shared by the report builders: the geometric mean, spread and median of the numbers in a list
(finite numbers only; None, booleans, strings, NaN and infinities are skipped). obench.util.geomean keeps its own
filter (it counts True as 1 and refuses strings) and its callers' empty value, so the two stay apart."""
from __future__ import annotations

import math
import statistics


def _finite(v):
    return [x for x in v if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)]


def geomean(v):
    """Geometric mean of the positive finite numbers of `v`, None when there is none."""
    v = [x for x in _finite(v) if x > 0]
    return math.exp(sum(math.log(x) for x in v) / len(v)) if v else None


def spread(v):
    """max / min of the positive finite numbers of `v`, None with fewer than two."""
    v = [x for x in _finite(v) if x > 0]
    return (max(v) / min(v)) if len(v) > 1 else None


def median(v):
    """Median of the finite numbers of `v`, None when there is none."""
    v = _finite(v)
    return statistics.median(v) if v else None
