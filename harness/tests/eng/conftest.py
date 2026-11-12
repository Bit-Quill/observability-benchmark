# SPDX-License-Identifier: Apache-2.0
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def env():
    return json.loads((ROOT / "harness" / "tests" / "fixtures" / "env.sample.json").read_text())
