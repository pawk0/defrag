"""Small disks written as text, and an overview of large ones.

In a drawing such as "AAB.#.A", each character is a cluster: a letter or digit is a file
(this A is in two pieces), "." is free and "#" cannot be moved. While algorithms run, "+"
can appear: a list that NTFS makes for a file in many pieces.
"""

import re

from simulator.disk import Disk, File
from simulator.records import LIST

FREE = "."
FIXED = "#"
OF_NTFS = "+"
NAMES = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"


def parse_drawing(drawing):
    """Return the Disk for a drawing. The pieces of each file are in order."""
    extents = {}
    for match in re.finditer(r"([A-Za-z0-9#])\1*", drawing):
        own = extents.setdefault(match[1], [])
        vcn = own[-1][0] + own[-1][2] if own else 0
        own.append((vcn, match.start(), len(match[0])))
    if re.search(r"[^A-Za-z0-9#.]", drawing) or not drawing:
        raise ValueError(f"not a drawing of a disk: {drawing!r}")
    return Disk(len(drawing), [
        File(f"\\{name}", own, "marked # in the drawing" if name == FIXED else None)
        for name, own in extents.items()
    ])


def symbol(file):
    """Return the character for a file whose name has only one, or that is special."""
    if file.path.endswith(LIST):
        return OF_NTFS
    return file.path[-1] if file.movable else FIXED


def draw(disk):
    """Return the drawing of a disk whose files can all be drawn."""
    clusters = [FREE] * disk.clusters
    for file in disk.files:
        for _, lcn, count in file.extents:
            clusters[lcn:lcn + count] = symbol(file) * count
    return "".join(clusters)


def overview(disk, width=64, height=16):
    """Return lines that show roughly what is where on a disk of any size.

    Each character stands for what most of the clusters in its part of the disk are.
    """
    cells = min(width * height, disk.clusters)
    kinds = "=%#"  # in one piece, fragmented, cannot be moved
    counts = [[0] * cells for _ in kinds]
    for file in disk.files:
        kind = 2 if file.fixed else 1 if file.fragments > 1 else 0
        for _, lcn, count in file.extents:
            end = lcn + count
            while lcn < end:
                cell = lcn * cells // disk.clusters
                cell_end = -(-(cell + 1) * disk.clusters // cells)
                part = min(end, cell_end) - lcn
                counts[kind][cell] += part
                lcn += part
    line = ""
    for cell in range(cells):
        start = -(-cell * disk.clusters // cells)
        size = -(-(cell + 1) * disk.clusters // cells) - start
        own = [count[cell] for count in counts]
        own.append(size - sum(own))
        line += (kinds + FREE)[own.index(max(own))]
    return [line[i:i + width] for i in range(0, cells, width)]
