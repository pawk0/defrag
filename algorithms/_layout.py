"""Puts files in a given order at the start of the disk, for algorithms that do that."""

from collections import deque

from simulator.disk import MoveError

# How many files that are too large for a gap to pass over in search of one that fits
LOOK_AHEAD = 1000
# A file that only has to move by a fraction of its size moves in steps of that distance.
# With more steps than this it is better to move part of it out of the way first.
MOST_STEPS = 16


def arrange(disk, files):
    """Put each file in one piece directly behind the one before it.

    Files that cannot be moved, or are not in the list, are left where they are and the
    others go around them. NTFS can take clusters in the meantime, for the MFT or for a list
    of where the pieces of a file are. This then starts again, with the lists at the end.
    What is in its place already stays there, so that is little work.
    """
    files = list(files)
    while True:
        known = set(disk.files)
        free = disk.free
        targets = plan(disk, files)
        for file in sorted(targets, key=targets.__getitem__):
            try:
                if not place(disk, file, targets):
                    break
            except MoveError:
                if disk.free == free:
                    raise
                break  # NTFS has taken clusters where the rest of a file should have gone
        if disk.free == free or not disk.available:
            return
        files += [file for file in disk.files if file not in known]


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
    """Move a file to its target, after moving whatever is there out of the way.

    Returns False if that is not possible, because NTFS has taken clusters.
    """
    target = targets[file]
    if file.fragments == 1 and file.start == target:
        return True
    step = file.clusters
    distance = file.start - target
    if file.fragments == 1 and file.clusters <= distance * MOST_STEPS:
        step = min(step, distance)  # each step frees the clusters for the next one
    vcn = 0
    while vcn < file.clusters:
        # With less free space than that, the file has to be moved bit by bit.
        count = min(step, disk.available, file.clusters - vcn)
        if not count or not clear(disk, file, target, vcn, count, targets):
            return False
        for lcn, free in free_parts(disk, target + vcn, target + vcn + count):
            if free > disk.available:
                return False
            disk.move(file, lcn, lcn - target, free)
        vcn += count
    return file.fragments == 1


def free_parts(disk, start, end):
    """Return the gaps between two clusters. The rest is already as it should be."""
    parts = []
    while (gap := disk.first_gap(1, start)) and gap[0] < end:
        start = min(sum(gap), end)
        parts.append((gap[0], start - gap[0]))
    return parts


def clear(disk, file, target, vcn, count, targets):
    """Free count clusters of the target, except for parts of the file that are in place.

    Returns False if there is something that cannot be moved, or no other space for it.
    """
    lcn = start = target + vcn
    end = start + count
    while (extent := disk.next_extent(lcn)) and extent[2] < end:
        owner, owner_vcn, owner_lcn, owner_count = extent
        if owner is file and owner_lcn - owner_vcn == target:
            lcn = owner_lcn + owner_count
            continue
        if not owner.movable or not disk.available:
            return False
        if (owner is not file and owner in targets and owner.clusters <= disk.available
                and disk.is_free(targets[owner], owner.clusters)):
            disk.move(owner, targets[owner])  # straight to where it will go anyway
            continue
        first = max(owner_lcn, start)
        part = min(owner_lcn + owner_count, end) - first
        spot, space = find_space(disk, part, start, end)
        if not space:
            return False
        disk.move(owner, spot, owner_vcn + first - owner_lcn,
                  min(part, space, disk.available))
    return True


def find_space(disk, count, start, end):
    """Return a gap outside of start to end, of at least count clusters if there is one.

    It has no clusters if all the free space is between start and end.
    """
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
    space, spot = max(parts, default=(0, end))
    return spot, space
