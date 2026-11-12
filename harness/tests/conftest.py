# SPDX-License-Identifier: Apache-2.0
"""Shared by every test: the harness package and this folder on sys.path, so `obench` and the shared test builders
(tests/builders.py) import whether pytest starts in harness/ or at the repository root."""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
for _p in (str(HERE), str(HERE.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)
