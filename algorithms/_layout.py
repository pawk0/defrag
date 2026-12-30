"""Puts files in a given order at the start of the disk, for algorithms that do that."""

from collections import deque

# How many files that are too large for a gap to pass over in search of one that fits
LOOK_AHEAD = 1000
# A file that only has to move by a fraction of its size moves in steps of that distance.
# With more steps than this it is better to move part of it out of the way first.
MOST_STEPS = 16


def arrange(disk, files):
    """Put each file in one piece directly behind the one before it.

    Files that cannot be moved, or are not in the list, are left where they are and the
    others go around them.
    """
    if not disk.available:
        return
    targets = plan(disk, files)
    for file in sorted(targets, key=targets.__getitem__):
        if file.fragments > 1 or file.start != targets[file]:
            place(disk, file, targets)


def plan(disk, files):
    """Return {file: first cluster} for the files that get a new place in one piece.

    On a full disk with many files that cannot be moved, there may be no such place for
    some of the others. They are then left where they are too, which leaves less space
    for the rest, so this starts again until there is a place for all.
    """
    files = [file for file in files if file.movable]
    moving = set(files)
    staying = [file for file in disk.files if file not in moving]
    while True:
        targets = {}
        waiting = deque(files)
        for start, count in space_around(disk, staying):
            too_large = []
            while waiting and count and len(too_large) < LOOK_AHEAD:
                file = waiting.popleft()
                if file.clusters <= count:
                    targets[file] = start
                    start += file.clusters
                    count -= file.clusters
                else:
                    too_large.append(file)
            waiting.extendleft(reversed(too_large))
        if not waiting:
            return targets
        staying += waiting
        files = [file for file in files if file in targets]


def space_around(disk, files):
    """Yield (first cluster, cluster count) for the space if there were only these files."""
    end = 0
    for lcn, count in sorted((lcn, count) for file in files for _, lcn, count in file.extents):
        if lcn > end:
            yield end, lcn - end
        end = lcn + count
    if disk.clusters > end:
        yield end, disk.clusters - end


def place(disk, file, targets):
    """Move a file to its target, after moving whatever is there out of the way."""
    target = targets[file]
    # With less free space than that, the file has to be moved bit by bit.
    step = disk.available
    distance = file.start - target
    if file.fragments == 1 and file.clusters <= distance * MOST_STEPS:
        step = min(step, distance)  # each step frees the clusters for the next one
    for vcn in range(0, file.clusters, step):
        count = min(step, file.clusters - vcn)
        clear(disk, file, target, vcn, count, targets)
        for lcn, free in free_parts(disk, target + vcn, target + vcn + count):
            disk.move(file, lcn, lcn - target, free)


def free_parts(disk, start, end):
    """Return the gaps between two clusters. The rest is already as it should be."""
    parts = []
    while (gap := disk.first_gap(1, start)) and gap[0] < end:
        start = min(sum(gap), end)
        parts.append((gap[0], start - gap[0]))
    return parts


def clear(disk, file, target, vcn, count, targets):
    """Free count clusters of the target, except for parts of the file that are in place."""
    lcn = start = target + vcn
    end = start + count
    while (extent := disk.next_extent(lcn)) and extent[2] < end:
        owner, owner_vcn, owner_lcn, owner_count = extent
        if owner is file and owner_lcn - owner_vcn == target:
            lcn = owner_lcn + owner_count
            continue
        if (owner is not file and owner.clusters <= disk.available
                and disk.is_free(targets[owner], owner.clusters)):
            disk.move(owner, targets[owner])  # straight to where it will go anyway
            continue
        first = max(owner_lcn, start)
        part = min(owner_lcn + owner_count, end) - first
        spot, space = find_space(disk, part, start, end)
        disk.move(owner, spot, owner_vcn + first - owner_lcn, min(part, space))


def find_space(disk, count, start, end):
    """Return a gap outside of start to end, of at least count clusters if there is one."""
    # Far behind, so that it is not in the way again soon
    gap = disk.largest_gap()
    if gap[1] >= count and gap[0] >= end:
        return gap[0] + gap[1] - count, count
    if gap := disk.first_gap(count, end):
        return gap
    parts = [
        (last - first, first)
        for lcn, length in disk.gaps()
        for first, last in ((lcn, min(lcn + length, start)), (max(lcn, end), lcn + length))
        if first < last
    ]
    space, spot = max(parts)
    return spot, space
