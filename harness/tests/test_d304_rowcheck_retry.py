# SPDX-License-Identifier: Apache-2.0
"""D-304: an OS-OPT row-check reading the engine answers 503 with "retryable": true is read again (at most twice,
30 s apart); any other failure is final at once."""
from types import SimpleNamespace

import pytest

from obench import rowcheck

R503 = SimpleNamespace(ok=False, http_status=503, rows=[], columns=[],
                       error='HTTP 503: {"error": {"context": {"retryable": true, "stage": "executing"}, '
                             '"reason": "lost the connection to node [x] mid-query"}}')
R400 = SimpleNamespace(ok=False, http_status=400, rows=[], columns=[], error='HTTP 400: {"retryable": false}')


class Be:
    def __init__(self, answers):
        self.answers, self.calls = list(answers), 0

    def execute(self, text, timeout_s=None, query_id=None):
        self.calls += 1
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


def test_retryable():
    assert rowcheck.retryable(R503) and not rowcheck.retryable(R400)
    assert not rowcheck.retryable(SimpleNamespace(http_status=503, error='{"retryable": false}'))


def test_a_retryable_503_is_read_again_then_final():
    slept = []
    be = Be([R503])
    with pytest.raises(rowcheck.RowCheckUnreadable):
        rowcheck.read_os({}, "obench-spans-r1", "spans", backend=be, sleep=slept.append)
    assert be.calls == 3 and slept == [rowcheck.RETRY_WAIT_S] * 2
    be = Be([R400])
    with pytest.raises(rowcheck.RowCheckUnreadable):
        rowcheck.read_os({}, "obench-spans-r1", "spans", backend=be, sleep=slept.append)
    assert be.calls == 1
