# SPDX-License-Identifier: Apache-2.0
"""Factories that resolve the contract types for an environment.

`env["kind"] == "fake"` selects the in-process fake (obench.backends.fake); any other environment resolves the engine
modules by convention, imported lazily so the core runs without their dependencies:

| Need | Module | Factory |
|---|---|---|
| Backend os/ppl | obench.backends.ppl | make(env, system, lang) |
| Backend os/sql | obench.backends.osql | make(env, system, lang) |
| Backend ch/chsql, cs/chsql | obench.backends.chhttp | make(env, system, lang) (cs: the ClickStack database) |
| Loader | obench.loaders | make_loader(env, system) |
| Telemetry | obench.telemetry | make_telemetry(env, system) |
| Cold cycler | obench.cold | make_cycler(env) |
| Qualification (TC-ENV-*, compat gates) | obench.qualify | run(env, test_id, system, params, out_dir) -> dict |
| Storage (TC-STO-01) | obench.loaders | storage(env, system, targets) -> dict |
| Stream ingest / markers (TC-MIX-01, TC-FRS-01) | obench.loaders | make_stream(env, system) -> object with start(target, rows_per_s, out_dir), marker(target, marker_id, ts) and stop() -> dict |
"""
from __future__ import annotations

import importlib

from .base import Backend, ColdCycler, Loader, Result, Telemetry  # noqa: F401

_BACKENDS = {("os", "ppl"): "obench.backends.ppl", ("os", "sql"): "obench.backends.osql",
             ("ch", "chsql"): "obench.backends.chhttp", ("cs", "chsql"): "obench.backends.chhttp"}

LANG_OF = {"os": "ppl", "ch": "chsql", "cs": "chsql"}  # scored language per system


def _fake(env):
    return env.get("kind") == "fake"


def make_backend(env: dict, system: str, lang: str) -> Backend:
    if _fake(env):
        from . import fake
        return fake.make(env, system, lang)
    try:
        mod = _BACKENDS[(system, lang)]
    except KeyError:
        raise ValueError("no backend for system=%r lang=%r" % (system, lang)) from None
    return importlib.import_module(mod).make(env, system, lang)


def make_loader(env: dict, system: str) -> Loader:
    if _fake(env):
        from . import fake
        return fake.FakeLoader(env, system)
    return importlib.import_module("obench.loaders").make_loader(env, system)


def make_telemetry(env: dict, system: str) -> Telemetry:
    if _fake(env):
        from . import fake
        return fake.FakeTelemetry(env, system)
    return importlib.import_module("obench.telemetry").make_telemetry(env, system)


def make_cold_cycler(env: dict) -> ColdCycler:
    if _fake(env):
        from . import fake
        return fake.FakeColdCycler(env)
    return importlib.import_module("obench.cold").make_cycler(env)


def run_qualify(env: dict, test_id: str, system: str, params: dict, out_dir: str) -> dict:
    """Qualification and compat hooks; returns {"status": "pass"|"fail"|"skip", ...evidence}."""
    if _fake(env):
        from . import fake
        return fake.qualify(env, test_id, system, params, out_dir)
    return importlib.import_module("obench.qualify").run(env, test_id, system, params, out_dir)


def storage(env: dict, system: str, targets: list) -> dict:
    if _fake(env):
        from . import fake
        return fake.storage(env, system, targets)
    return importlib.import_module("obench.loaders").storage(env, system, targets)


def make_stream(env: dict, system: str):
    if _fake(env):
        from . import fake
        return fake.FakeStream(env, system)
    return importlib.import_module("obench.loaders").make_stream(env, system)
