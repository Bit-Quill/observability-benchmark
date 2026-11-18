# SPDX-License-Identifier: Apache-2.0
"""builder: several SSH sources (python -m pytest tools/regen)."""
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(__file__))
pytest.importorskip("boto3")
import builder as bd  # noqa: E402


def test_ssh_source_keeps_a_list():
    a = types.SimpleNamespace(ssh_from="192.0.2.10/32,192.0.2.11/32")
    assert bd.ssh_source(a) == "192.0.2.10/32,192.0.2.11/32"
