"""Defragment, then move files from the end of the disk into the gaps before them.

Leaves most of the free space in one piece at the end while moving few files, but files
that belong together get separated.
"""

from algorithms import defragment


def run(disk):
    defragment.run(disk)
    files = [file for file in disk.files if file.movable and file.fragments == 1]
    for file in sorted(files, key=lambda file: file.start, reverse=True):
        gap = disk.first_gap(file.clusters)
        if gap and gap[0] < file.start and file.clusters <= disk.available:
            disk.move(file, gap[0])
