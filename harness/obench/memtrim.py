# SPDX-License-Identifier: Apache-2.0
"""Give memory freed after a step or a unit back to the operating system.

A step's request records are Python dicts. After a long step they are freed, but glibc keeps the freed memory in its
per-thread arenas (two units run in two threads of one conductor process), so the process's resident size ratchets
up across steps and units until the kernel kills it. `release()` runs a full garbage collection and asks glibc to
return free memory of every arena (`malloc_trim(0)`). It changes nothing that is measured: the drivers send their
requests from worker processes, and this runs in the conductor between steps and after a unit's gates."""
from __future__ import annotations

import ctypes
import gc
import sys

_LIBC = None


def release() -> bool:
    """gc.collect(), then malloc_trim(0) where glibc provides it. -> True when glibc returned memory."""
    global _LIBC
    gc.collect()
    if not sys.platform.startswith("linux"):
        return False
    try:
        if _LIBC is None:
            _LIBC = ctypes.CDLL("libc.so.6")
        return bool(_LIBC.malloc_trim(0))
    except (OSError, AttributeError):
        return False
