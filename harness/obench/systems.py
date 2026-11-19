# SPDX-License-Identifier: Apache-2.0
"""The systems a plan can name, and the engine each one runs on.

  os  Amazon OpenSearch Service with the Optimized engine (OS-OPT)
  ch  ClickHouse on the OpenTelemetry Collector exporter's tables (obench.chschema)
  cs  ClickHouse on the ClickStack tables (obench.chschema), on the same nodes as `ch`, in its own database

`ch` and `cs` are two schemas of one ClickHouse cluster: everything engine-level (hosts, health, telemetry, settings
gates, cold restarts, the client that drives ClickHouse) is the same for both; the database, the tables and the query
texts differ. OS-OPT is compared with each of them on its own (two comparisons, no combined figure).
"""
from __future__ import annotations

SYSTEMS = ("os", "ch", "cs")
CH_SYSTEMS = ("ch", "cs")
ENGINE = {"os": "os", "ch": "ch", "cs": "ch"}
NAME = {"os": "OS-OPT", "ch": "CH exporter", "cs": "CH ClickStack"}
LONG_NAME = {"os": "Amazon OpenSearch Service, Optimized engine",
             "ch": "ClickHouse, OpenTelemetry exporter schema", "cs": "ClickHouse, ClickStack schema"}


def engine(system: str) -> str:
    """The engine a system runs on: os, or ch for both ClickHouse schemas. Other values (both) pass through."""
    return ENGINE.get(system, system)


def is_ch(system: str) -> bool:
    return engine(system) == "ch"
