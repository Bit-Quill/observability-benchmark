# SPDX-License-Identifier: Apache-2.0
"""OpenSearch SQL backend (`_plugins/_sql`, default jdbc response format: `schema` + `datarows`, same as PPL)."""
from __future__ import annotations

from .ppl import PplBackend


class SqlBackend(PplBackend):
    lang = "sql"
    path = "/_plugins/_sql"
    explain_path = "/_plugins/_sql/_explain"


def make(env: dict, system: str, lang: str) -> SqlBackend:
    return SqlBackend(env)
