"""`is_valid_vector` の受理・拒否の境界。"""
from __future__ import annotations

import math
from array import array

import pytest

from sherpa.embed_vectors import is_valid_vector

_NAN, _INF = math.nan, math.inf


class _FloatSub(float):
    pass


class _Unconvertible(float):
    def __float__(self):
        raise OverflowError


@pytest.mark.parametrize("vector", [
    [0.25, -0.5, 0.0], array("f", [0.25, -0.5, 0.0]),
    [1, 2, 3], [1, 0.5, 0], [_FloatSub(0.5), 0.0, 0.0],
    [1e-150, 0.0, 0.0], [1e-161, 0.0, 0.0], [1e150, 1.0, 1.0], [1e154, 0.0, 0.0],
    [10 ** 150, 0, 0], array("f", [1e-45, 0.0, 0.0]), array("f", [3e38, 3e38, 3e38]),
])
def test_accepts(vector):
    assert is_valid_vector(vector, 3) is True


@pytest.mark.parametrize("vector", [
    [0.0, -0.0, 0.0], [0, 0, 0], array("f", [0.0, 0.0, 0.0]),
    [_NAN, 1.0, 1.0], [1.0, 1.0, _INF], [-_INF, 1.0, 1.0], [_INF, -_INF, _NAN],
    array("f", [1.0, _NAN, 1.0]), array("f", [1.0, _INF, 1.0]),
    [True, 0.5, 0.5], [0.5, 0.5, False], [1, 2, True],
    [0.5, "0.5", 0.5], [0.5, None, 0.5], [0.5, 1j, 0.5], [0.5, [0.5], 0.5],
    [10 ** 400, 0.5, 0.5], [0.5, 0.5, -(10 ** 400)], [_Unconvertible(0.5), 0.5, 0.5],
    [1e200, 1.0, 1.0], [1e154, 1e154, 1e154], [1e-170, 0.0, 0.0],
    [0.5, 0.5], [0.5] * 4, [], (0.5, 0.5, 0.5), None, "abc",
    array("d", [0.5, 0.5, 0.5]), array("b", [1, 2, 3]),
])
def test_rejects(vector):
    assert is_valid_vector(vector, 3) is False


@pytest.mark.parametrize("dimension", [0, -1, True, 1.0, "1", None])
def test_rejects_invalid_dimension(dimension):
    assert is_valid_vector([0.5], dimension) is False
