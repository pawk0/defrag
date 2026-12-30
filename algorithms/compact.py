"""Move all files together at the start of the disk, in the order they are in now.

Leaves the free space in one piece, apart from gaps before files that cannot be moved.
"""

from algorithms._layout import arrange


def run(disk):
    arrange(disk, sorted(disk.files, key=lambda file: file.start))
