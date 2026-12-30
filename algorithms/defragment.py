"""Move each fragmented file to the smallest gap that takes it in one piece.

Files that fit in no gap are left alone, and the free space is not tidied up. This moves
the least data.
"""

from simulator.disk import MoveError


def run(disk):
    waiting = sorted(
        (file for file in disk.files if file.movable and file.fragments > 1),
        # The largest first, before the others use up the large gaps
        key=lambda file: (-file.clusters, file.path),
    )
    while waiting:
        left_over = []
        for file in waiting:
            gap = disk.best_gap(file.clusters)
            if not gap or file.clusters > disk.available:
                left_over.append(file)
                continue
            free = disk.free
            try:
                disk.move(file, gap[0])
            except MoveError:
                if disk.free == free:
                    raise
                left_over.append(file)  # NTFS has taken clusters where the rest should have gone
        if len(left_over) == len(waiting):
            return
        # The files that were moved left new gaps behind.
        waiting = left_over
