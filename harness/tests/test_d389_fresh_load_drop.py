# SPDX-License-Identifier: Apache-2.0
"""D-389: a fresh OS-OPT load stops before any bulk when an index it dropped still exists."""
import pytest

from obench.drivers import ingest


class Http:
    def __init__(self, head):
        self.head, self.calls = head, []

    def json(self, m, p, b=None, **k):
        self.calls.append((m, p))
        return self.head.get(p.strip("/"), 404), None


def test_a_surviving_index_stops_the_load():
    h = Http({"obench-logs-r1": 200})
    with pytest.raises(RuntimeError, match="obench-logs-r1 still exists after its drop .DELETE HTTP 503, HEAD HTTP 200"):
        ingest.confirm_dropped({}, [{"index": "obench-logs-r1", "status": 503}], http=h)


def test_an_absent_index_passes_whatever_the_delete_answered():
    h = Http({})
    ingest.confirm_dropped({}, [{"index": "obench-logs-r1", "status": 404}, {"index": "obench-spans-i1", "status": 200},
                                {"index": "obench-w2-r1", "status": 503}], http=h)
    assert h.calls == [("HEAD", "/obench-logs-r1"), ("HEAD", "/obench-spans-i1"), ("HEAD", "/obench-w2-r1")]


def test_a_record_without_an_index_is_skipped():
    ingest.confirm_dropped({}, [{"database": "obench_r1"}, None], http=Http({}))
