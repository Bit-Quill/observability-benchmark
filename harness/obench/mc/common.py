# SPDX-License-Identifier: Apache-2.0
"""Small helpers of the Mission Control publisher: times, run numbers, JSON reads and its poll periods."""
from __future__ import annotations

import datetime as dt
import json
import re
import time
from pathlib import Path


KEEP_S = 6 * 3600            # series window kept per host and metric
RESULTS_EVERY_S = 300        # archived result folders change once per unit at most
HOSTS_EVERY_S = 600          # host list per stack
NEW_RUN_GRACE_S = 2 * RESULTS_EVERY_S   # a round's first archived units reach S3 within two results polls


def failure_text(x):
    """A reason as text, or None for an empty value (None, "", "None")."""
    return None if x in (None, "", "None", "null") else str(x)


def iso(t=None):
    return dt.datetime.fromtimestamp(time.time() if t is None else t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


NEW_GROUP_GRACE_S = 180    # a group's first unit reaches the dashboard within one engine poll plus one publish


def _age_s(ts):
    """Seconds since an ISO UTC time, or None when it is not one."""
    try:
        return time.time() - dt.datetime.strptime(str(ts)[:19], "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=dt.timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def run_number(v):
    """The engine names runs 7 or "run-7"."""
    if isinstance(v, int):
        return v
    m = re.match(r"^(?:run-)?(\d+)$", str(v or ""))
    return int(m.group(1)) if m else None


def read_json(p):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return None
