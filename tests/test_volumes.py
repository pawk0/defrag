"""Tests the parts of volumes.py that do not call Windows, so they run anywhere."""

import random
import re

import pytest

import volumes


def bitmap(bits):
    """Turn a drawing such as "##..####" into a bitmap; # is a cluster in use."""
    bits = bits.ljust(-(-len(bits) // 8) * 8, ".")  # padding bits look free
    return bytes(
        sum(1 << i for i, bit in enumerate(bits[start:start + 8]) if bit == "#")
        for start in range(0, len(bits), 8)
    )


def find_gaps(*drawings):
    """Find the gaps in a volume whose bitmap is read in the given pieces."""
    pieces = []
    lcn = 0
    for drawing in drawings:
        pieces.append((lcn, len(drawing), bitmap(drawing)))
        lcn += len(drawing)
    return list(volumes.find_gaps(pieces))


@pytest.mark.parametrize(("drawings", "expected"), [
    ([], []),
    (["########"], []),
    (["........"], [(0, 8)]),
    # The first cluster is the least significant bit.
    ([".#######"], [(0, 1)]),
    (["#######."], [(7, 1)]),
    (["#.#..#.#"], [(1, 1), (3, 2), (6, 1)]),
    # Across bytes, with and without whole free bytes in between
    (["######..", "..######"], [(6, 4)]),
    (["######....######"], [(6, 4)]),
    (["#######.................#######"], [(7, 17)]),
    # Across pieces, and separate gaps on both sides of a border
    (["########........", "........########"], [(8, 16)]),
    (["#######.", "........", ".#######"], [(7, 10)]),
    (["......##", "##......"], [(0, 6), (10, 6)]),
    (["........", "########", "........"], [(0, 8), (16, 8)]),
    # The bits after the last cluster are not free space.
    (["###"], []),
    (["########", "#.."], [(9, 2)]),
    (["..........."], [(0, 11)]),
])
def test_find_gaps(drawings, expected):
    assert find_gaps(*drawings) == expected


def test_find_gaps_in_random_bitmaps():
    rng = random.Random(0)
    for _ in range(500):
        # Long runs, so that there are completely free and used bytes too
        drawing = "".join(
            rng.choice("#.") * rng.randint(1, 30) for _ in range(rng.randint(1, 20))
        )
        # Pieces start at whole bytes.
        cut = rng.randrange(0, len(drawing), 8)
        expected = [(m.start(), len(m.group())) for m in re.finditer(r"\.+", drawing)]
        assert find_gaps(drawing[:cut], drawing[cut:]) == expected, (drawing, cut)
