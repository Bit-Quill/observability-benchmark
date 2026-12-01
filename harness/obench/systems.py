# SPDX-License-Identifier: Apache-2.0
"""The systems a plan can name, and the engine each one runs on.

  os  Amazon OpenSearch Service with the Optimized engine (OS-OPT), or with the general engine (OS-GEN, D-417)
  cs  ClickHouse on the ClickStack tables (obench.chschema): the ClickHouse system of every new run (D-158)
  ch  ClickHouse on the OpenTelemetry Collector exporter's tables: read only for runs recorded with it (no plan of
      the repository runs it)

New runs compare OS-OPT with ClickHouse (ClickStack), one comparison. A run recorded with both ClickHouse schemas
(the same nodes, one database each) still renders its two comparisons. Everything engine-level (hosts, health,
telemetry, settings gates, cold restarts, the client that drives ClickHouse) is keyed by the engine, `ch`.

D-417: the system `os` is the domain a run used, and its name follows that domain's engine mode as the run recorded
it: OPTIMIZED, or no mode recorded, is OS-OPT (every run before the general-engine runs); GENERAL is OS-GEN (Amazon
OpenSearch Service, general engine). `os_names(mode)` gives both names. The reports render one job at a time inside
`os_engine(mode)`, so code deep in a report asks `is_general()` instead of passing the mode down.
"""
from __future__ import annotations

import contextlib
import contextvars

SYSTEMS = ("os", "ch", "cs")
CH_SYSTEMS = ("ch", "cs")
ENGINE = {"os": "os", "ch": "ch", "cs": "ch"}
NAME = {"os": "OS-OPT", "ch": "CH exporter", "cs": "ClickHouse (ClickStack)"}
LONG_NAME = {"os": "Amazon OpenSearch Service, Optimized engine",
             "ch": "ClickHouse, OpenTelemetry exporter schema", "cs": "ClickHouse, ClickStack schema"}
CURRENT = ("os", "cs")          # the systems of a new run

OPTIMIZED, GENERAL = "OPTIMIZED", "GENERAL"
OS_NAMES = {OPTIMIZED: (NAME["os"], LONG_NAME["os"]),
            GENERAL: ("OS-GEN", "Amazon OpenSearch Service, general engine")}
_MODE = contextvars.ContextVar("obench_os_engine_mode", default=OPTIMIZED)


def engine_mode(value) -> str:
    """The OpenSearch engine mode a record names, as OPTIMIZED or GENERAL: GENERAL only when the record says GENERAL
    (any case); OPTIMIZED, no value and any other value are OPTIMIZED, so every run recorded before D-417 keeps its
    names."""
    return GENERAL if str(value or "").strip().upper() == GENERAL else OPTIMIZED


def os_names(mode=None) -> tuple:
    """(short, long) name of the OpenSearch system on a domain of `mode` (None: the mode `os_engine` set)."""
    return OS_NAMES[engine_mode(_MODE.get() if mode is None else mode)]


def os_mode() -> str:
    """The engine mode of the job being rendered (OPTIMIZED outside `os_engine`)."""
    return _MODE.get()


def is_general(mode=None) -> bool:
    return engine_mode(_MODE.get() if mode is None else mode) == GENERAL


@contextlib.contextmanager
def os_engine(mode):
    """Render inside: `os_mode`, `os_names` and `is_general` answer for `mode` until the block ends."""
    tok = _MODE.set(engine_mode(mode))
    try:
        yield
    finally:
        _MODE.reset(tok)


def engine(system: str) -> str:
    """The engine a system runs on: os, or ch for both ClickHouse schemas. Other values (both) pass through."""
    return ENGINE.get(system, system)


def is_ch(system: str) -> bool:
    return engine(system) == "ch"
