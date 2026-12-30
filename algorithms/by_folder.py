"""Lay out all files again from the start of the disk, folder by folder.

Files that are used together end up next to each other, but nearly everything has to be
moved, some of it twice.
"""

from algorithms._layout import arrange


def run(disk):
    arrange(disk, sorted(disk.files, key=lambda file: (file.folder, file.path)))
