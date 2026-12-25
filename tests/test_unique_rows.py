import numpy as np
import pytest

from layerloom import unique_rows as module
from layerloom.unique_rows import unique_rows


def same_as_numpy(rows):
    expected, index = np.unique(rows, axis=0, return_inverse=True)
    found, found_index = unique_rows(rows)
    assert found.dtype == expected.dtype and found_index.shape == (len(rows),)
    np.testing.assert_array_equal(found, expected)
    np.testing.assert_array_equal(found_index, index.reshape(-1))


@pytest.mark.parametrize("dtype", [np.uint8, np.int64, np.float32, np.float64])
@pytest.mark.parametrize("count", [0, 1, 2, 5000])
def test_agrees_with_numpy(dtype, count):
    rng = np.random.default_rng(count)
    for columns in (1, 3, 4):
        rows = rng.integers(0, 7, (count, columns)).astype(dtype)
        same_as_numpy(rows if dtype is np.uint8 else rows - dtype(3))
        same_as_numpy((rng.normal(size=(count, columns)) * 100).astype(dtype))


def test_zero_with_a_sign_equals_zero_and_missing_numbers_are_accepted():
    found, index = unique_rows(np.array([[0.0, 1.0], [-0.0, 1.0], [2.0, -0.0]]))
    assert found.tolist() == [[0, 1], [2, 0]] and index.tolist() == [0, 0, 1]
    same_as_numpy(np.array([[np.nan, 1.0], [0.0, np.nan], [0.0, 1.0]]))


def test_views_and_other_orders_are_read_correctly():
    rows = np.random.default_rng(2).integers(0, 4, (300, 6)).astype(float)
    same_as_numpy(rows[::-1, 1:4])
    same_as_numpy(np.asfortranarray(rows))


def test_different_rows_with_the_same_number_stay_apart(monkeypatch):
    monkeypatch.setattr(module, "_FACTOR", np.uint64(0))
    same_as_numpy(np.random.default_rng(3).integers(0, 9, (200, 3)).astype(np.float32))
