# SPDX-License-Identifier: Apache-2.0
"""Vectorised keyed hashing and hex encoding (numpy). All functions are pure and elementwise, so results never
depend on how rows are split across chunks or workers."""
import hashlib

import numpy as np
import pyarrow as pa

GOLDEN = np.uint64(0x9E3779B97F4A7C15)
_HEX = np.frombuffer(b"0123456789abcdef", dtype=np.uint8)


def derive_key(seed: int, stream: str) -> np.uint64:
    """64-bit key for one named stream, derived with BLAKE2b from the user seed."""
    d = hashlib.blake2b(f"obgen:{seed}:{stream}".encode(), digest_size=8).digest()
    return np.uint64(int.from_bytes(d, "big"))


def mix64(x: np.ndarray) -> np.ndarray:
    """SplitMix64 finaliser (bijective on uint64)."""
    with np.errstate(over="ignore"):
        x = np.asarray(x, dtype=np.uint64).copy()
        x ^= x >> np.uint64(30)
        x *= np.uint64(0xBF58476D1CE4E5B9)
        x ^= x >> np.uint64(27)
        x *= np.uint64(0x94D049BB133111EB)
        x ^= x >> np.uint64(31)
    return x


def khash(key: np.uint64, *parts: np.ndarray) -> np.ndarray:
    """Keyed hash of one or more equal-length integer arrays (or scalars broadcast)."""
    n = max(np.size(p) for p in parts)
    acc = np.full(n, key, dtype=np.uint64)
    with np.errstate(over="ignore"):
        for p in parts:
            acc = mix64(acc ^ (np.asarray(p).astype(np.uint64) + GOLDEN))
    return acc


def unit_float(h: np.ndarray) -> np.ndarray:
    """uint64 -> float64 in [0, 1) using the top 53 bits."""
    return (h >> np.uint64(11)).astype(np.float64) * (1.0 / (1 << 53))


def _hex_from_bytes(b: np.ndarray) -> pa.StringArray:
    n, w = b.shape
    out = np.empty((n, 2 * w), dtype=np.uint8)
    out[:, 0::2] = _HEX[b >> 4]
    out[:, 1::2] = _HEX[b & 15]
    offsets = np.arange(0, 2 * w * n + 1, 2 * w, dtype=np.int32)
    return pa.StringArray.from_buffers(n, pa.py_buffer(offsets.tobytes()), pa.py_buffer(out.tobytes()))


def hex64(a: np.ndarray) -> pa.StringArray:
    b = np.ascontiguousarray(np.asarray(a, dtype=np.uint64).astype(">u8")).view(np.uint8).reshape(-1, 8)
    return _hex_from_bytes(b)


def hex128(hi: np.ndarray, lo: np.ndarray) -> pa.StringArray:
    hb = np.ascontiguousarray(np.asarray(hi, dtype=np.uint64).astype(">u8")).view(np.uint8).reshape(-1, 8)
    lb = np.ascontiguousarray(np.asarray(lo, dtype=np.uint64).astype(">u8")).view(np.uint8).reshape(-1, 8)
    return _hex_from_bytes(np.concatenate([hb, lb], axis=1))
