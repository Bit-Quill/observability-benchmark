# SPDX-License-Identifier: Apache-2.0
"""The systems a plan can name, and the engine each one runs on.

  os  Amazon OpenSearch Service with the Optimized engine (OS-OPT)
  cs  ClickHouse on the ClickStack tables (obench.chschema): the ClickHouse system of every new run (D-158)
  ch  ClickHouse on the OpenTelemetry Collector exporter's tables: read only for runs recorded with it (no plan of
      the repository runs it)

New runs compare OS-OPT with ClickHouse (ClickStack), one comparison. A run recorded with both ClickHouse schemas
(the same nodes, one database each) still renders its two comparisons. Everything engine-level (hosts, health,
telemetry, settings gates, cold restarts, the client that drives ClickHouse) is keyed by the engine, `ch`.
"""
from __future__ import annotations

SYSTEMS = ("os", "ch", "cs")
CH_SYSTEMS = ("ch", "cs")
ENGINE = {"os": "os", "ch": "ch", "cs": "ch"}
NAME = {"os": "OS-OPT", "ch": "CH exporter", "cs": "ClickHouse (ClickStack)"}
LONG_NAME = {"os": "Amazon OpenSearch Service, Optimized engine",
             "ch": "ClickHouse, OpenTelemetry exporter schema", "cs": "ClickHouse, ClickStack schema"}
CURRENT = ("os", "cs")          # the systems of a new run


def engine(system: str) -> str:
    """The engine a system runs on: os, or ch for both ClickHouse schemas. Other values (both) pass through."""
    return ENGINE.get(system, system)


def is_ch(system: str) -> bool:
    return engine(system) == "ch"
