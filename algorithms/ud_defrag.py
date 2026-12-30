"""Defragment like UltraDefrag: files in the most pieces first, each to the first gap.

Then joins small pieces of large files that fit in no gap as a whole. Repeats all this as long
as it helps, as each pass leaves new gaps. This moves little data, but does not tidy up the
free space.
"""

from algorithms._ultradefrag import Session


def run(disk):
    defragment(Session(disk))


def defragment(session):
    try_all(session)
    # Moves that Windows has refused get one more chance.
    refused = {file for file in session.failed if file.fragments > 1}
    if refused:
        session.failed -= refused
        try_all(session)


def try_all(session):
    while run_pass(session, join=False):
        pass
    while run_pass(session, join=True):
        pass


def run_pass(session, join):
    """Go through all fragmented files once. Return whether anything was moved.

    With join, this only joins the small pieces of files that are large.
    """
    session.start_pass()
    fragmented = [(file.fragments, file) for file in session.movable
                  if len(file.extents) > 1 and session.can_move(file)]
    fragmented.sort(key=lambda item: (-item[0], item[1].path.lower(), item[1].path))
    for _, file in fragmented:
        if join and file.clusters >= 2 * session.small:
            join_pieces(session, file)
        elif gap := session.first_gap(file.clusters):
            session.move(file, gap[0])
    return session.has_moved


def join_pieces(session, file):
    vcn = 0
    while file.fragments > 1 and session.can_move(file) and (gap := session.gaps.longest()):
        pieces = [(start, count) for start, _, count in file.extents if start >= vcn]
        part = find_part(pieces, session.small, gap[1])
        if not part:
            return
        start, count = part
        if gap := session.first_gap(count):
            session.move(file, gap[0], start, count)
        vcn = start + count


def find_part(pieces, small, space):
    """Return (vcn, count) of the next part of a file that should be in one piece, or None.

    Those are small pieces that follow each other. If they are still small together, some of
    a large one next to them is added, or all of it if the rest would be small then.
    """
    first = next((i for i, (_, count) in enumerate(pieces) if count < small), len(pieces))
    after = first
    total = 0
    while after < len(pieces) and pieces[after][1] < small:
        if total + pieces[after][1] > space:
            return (pieces[first][0], total) if after - first > 1 else None
        total += pieces[after][1]
        after += 1
    if after == first:
        return None

    vcn = pieces[first][0]
    missing = small - total
    if missing <= 0 or space < small:
        return (vcn, total) if after - first > 1 else None
    if after < len(pieces):
        large = pieces[after][1]
        return vcn, total + (missing if large - missing >= small else large)
    if first > 0:
        large = pieces[first - 1][1]
        added = missing if large - missing >= small else large
        return vcn - added, total + added
    return (vcn, total) if after - first > 1 else None
