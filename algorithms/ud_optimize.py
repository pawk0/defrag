"""Sort small files by path at the start of the disk like UltraDefrag's full optimization.

Moves small and fragmented files to the end to make space, then the small ones back in order,
and defragments the rest. Most files are moved at least twice, and those of 20 MiB or more stay
where they are if they are in one piece.
"""

from collections import deque

from algorithms._ultradefrag import Session
from algorithms.ud_defrag import defragment

# Files are split to fill the gaps at the end, and there may be no space to join them again.
MAY_FRAGMENT = True


def run(disk):
    session = Session(disk)
    waiting = deque(sorted(
        (file for file in session.movable if file.clusters < session.small),
        key=lambda file: (file.path.lower(), file.path),
    ))
    too_large = set()
    start = end = 0  # where the next file goes, and up to where the disk has been cleared
    while waiting:
        end = clear(session, end)
        start = place(session, waiting, start, end, too_large)
    defragment(session)


def clear(session, lcn):
    """Move files from a cluster on to the end of the disk, until there are no gaps left there.

    Returns up to where this has got.
    """
    session.start_pass()
    while extent := session.disk.next_extent(lcn):
        file, vcn, start, count = extent
        lcn = start + count
        if not session.can_move(file) or (file.clusters >= session.small and file.fragments == 1):
            continue
        while count:
            gap = session.last_gap()
            if not gap or gap[0] < lcn:
                return start
            part = min(count, gap[1])
            if not session.move(file, sum(gap) - part, vcn, part):
                break
            vcn += part
            count -= part
    return session.disk.clusters


def place(session, waiting, start, end, too_large):
    """Move files to the first gaps between two clusters, each behind the one before it.

    Stops at the first file that does not fit, so that more space can be made for it. If that
    did not help, it is left out. Returns where to continue.
    """
    session.start_pass()
    skipped = False
    while waiting:
        file = waiting[0]
        if session.can_move(file):
            gap = session.first_gap(file.clusters, start)
            if gap and gap[0] < end:
                if session.move(file, gap[0]):
                    start = gap[0] + 1
                session.movable.remove(file)  # it stays there from now on
            elif file in too_large or (skipped and not session.has_moved):
                skipped = True
            else:
                too_large.add(file)
                return start
        waiting.popleft()
    return start
