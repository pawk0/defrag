"""Move each fragmented file to the smallest gap that takes it in one piece.

Files that fit in no gap are left alone, and the free space is not tidied up. This moves
the least data.
"""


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
            if gap and file.clusters <= disk.available:
                disk.move(file, gap[0])
            else:
                left_over.append(file)
        if len(left_over) == len(waiting):
            return
        # The files that were moved left new gaps behind.
        waiting = left_over
