# SPDX-License-Identifier: Apache-2.0
"""A pre-built body stream that S3 ends early is opened again at the first byte not read (D-118)."""
import pyarrow as pa
import pytest

from obench.loaders import prebuilt


def _object(frames):
    codec = pa.Codec("zstd")
    data, bodies, off = b"", [], 0
    for raw in frames:
        c = codec.compress(raw, asbytes=True)
        bodies.append([off, len(c), len(raw), 1])
        data += c
        off += len(c)
    return data, {"path": "logs/part-000001.bulk.zst", "bodies": bodies}


class _Body:
    def __init__(self, data, cut, boom):
        self.data, self.cut, self.boom, self.pos = data, cut, boom, 0

    def read(self, n):
        if self.boom and self.pos >= self.cut:
            raise ConnectionResetError("reset by peer")
        end = min(self.pos + n, self.cut)
        out = self.data[self.pos:end]
        self.pos = end
        return out

    def close(self):
        pass


class _S3:
    """get_object whose first `fails` streams end at `cut` bytes past their start (or raise there)."""
    def __init__(self, data, cut, fails, boom=False):
        self.data, self.cut, self.fails, self.boom, self.calls = data, cut, fails, boom, []

    def get_object(self, Bucket, Key, Range=None):
        start = int(Range[6:-1]) if Range else 0
        self.calls.append(start)
        chunk = self.data[start:]
        cut = self.cut if len(self.calls) <= self.fails else len(chunk)
        return {"Body": _Body(chunk, cut, self.boom and len(self.calls) <= self.fails)}


@pytest.mark.parametrize("boom", [False, True])
def test_stream_cut_mid_frame_is_reopened_at_the_byte_reached(boom):
    frames = [(b"x" * 5000 + bytes([i])) * 20 for i in range(5)]
    data, entry = _object(frames)
    s3 = _S3(data, cut=len(data) // 3, fails=2, boom=boom)
    out = list(prebuilt.iter_bodies({"region": "r"}, entry, "b", "p", client=s3, sleep=lambda s: None))
    assert [r for r, _ in out] == frames                     # every frame once, whole, in order
    assert len(s3.calls) == 3 and s3.calls[0] == 0 and s3.calls[1] > 0 and s3.calls[2] > s3.calls[1]


def test_gives_up_after_the_reopen_limit():
    data, entry = _object([b"y" * 100000])
    s3 = _S3(data, cut=0, fails=99)                           # the stream never comes back
    with pytest.raises(IOError, match="after 6 reopens"):
        list(prebuilt.iter_bodies({"region": "r"}, entry, "b", "p", client=s3, sleep=lambda s: None))
