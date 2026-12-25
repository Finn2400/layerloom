"""Find the distinct rows of long lists of points or colors."""

from __future__ import annotations

import numpy as np

_FACTOR = np.uint64(0x9E3779B97F4A7C15)  # Odd, so that multiplying loses nothing.


def unique_rows(rows: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """The same as ``np.unique(rows, axis=0, return_inverse=True)``, in less time when rows repeat.

    numpy sorts all rows by comparing them column by column. Here one number stands for each row, and
    only the distinct rows are sorted. Different rows that get the same number are noticed; numpy then
    does the work after all.
    """
    rows = np.asarray(rows)
    if rows.dtype.kind == "f":
        rows = rows + 0.0  # Turns -0.0 into 0.0, which is equal but has other bits.
    bits = np.ascontiguousarray(rows).view(f"u{rows.dtype.itemsize}").reshape(rows.shape)
    numbers = np.zeros(len(rows), np.uint64)
    for column in bits.T:
        numbers = (numbers ^ column) * _FACTOR
        numbers ^= numbers >> np.uint64(32)
    _, first, index = np.unique(numbers, return_index=True, return_inverse=True)
    found = rows[first]
    if not np.array_equal(found[index], rows):
        found, index = np.unique(rows, axis=0, return_inverse=True)
        return found, index.reshape(-1)
    order = np.lexsort(found.T[::-1])
    place = np.empty(len(order), np.int64)
    place[order] = np.arange(len(order))
    return found[order], place[index]
