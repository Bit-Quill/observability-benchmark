# SPDX-License-Identifier: Apache-2.0
"""Host and engine telemetry: 1 s host sampler, OS-OPT node stats, ClickHouse system tables, CloudWatch."""
from .collect import EngTelemetry, pull_cloudwatch

__all__ = ["EngTelemetry", "make_telemetry", "pull_cloudwatch"]


def make_telemetry(env: dict, system: str) -> EngTelemetry:
    """system "os": OS-OPT node stats + client host samples; "ch" and "cs" (both ClickHouse schemas): ClickHouse
    system tables + CH and client hosts."""
    return EngTelemetry(os_stats=system in ("os", "both"), ch_logs=system in ("ch", "cs", "both"))
