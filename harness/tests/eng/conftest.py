# SPDX-License-Identifier: Apache-2.0
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "harness"))


@pytest.fixture
def env():
    return json.loads((ROOT / "harness" / "tests" / "fixtures" / "env.sample.json").read_text())
