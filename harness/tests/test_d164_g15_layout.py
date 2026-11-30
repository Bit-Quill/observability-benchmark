# SPDX-License-Identifier: Apache-2.0
"""This module holds no tests. test_d175_external_fixes.py imports helpers from it; the tests are in test_schemas.py."""
import pytest

from test_schemas import SAMPLE, _domain, _sample  # noqa: F401


@pytest.fixture
def domain(monkeypatch, tmp_path):
    return _domain(monkeypatch, tmp_path)
