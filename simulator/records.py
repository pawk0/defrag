"""How much space NTFS needs to note where a file is.

Each file has a record in the MFT, which also lists its extents. If they do not fit in it,
they go to further records. The first one then has a list of those instead, called
$ATTRIBUTE_LIST, and if even that does not fit, the list gets clusters of its own. A record
that is full is split in half, and the halves are never joined again, even if the file is
in one piece later.

All of this was measured on Windows Server 2025, by reading the records while files were
moved. Files with more than contents and a name, such as a security descriptor of their
own, have less space in their first record than assumed here.
"""

USUAL_SIZE = 1024  # bytes; format /L makes them 4096
RECORDS_AT_ONCE = 256  # by which the MFT grows if there is none left
RESERVED_RECORDS = 24  # for system files, even if they do not exist

MFT = "\\$MFT"
LIST = "::$ATTRIBUTE_LIST"  # at the end of a path; what diskmap.py calls the list of a file
ENTRY = 32  # bytes in the list for each record, and for the two attributes that follow
OTHER_ENTRIES = 2
TIMES = 96  # bytes of the attribute with the times, before the one with the name
ATTRIBUTE_HEADER = 64  # bytes before the extents
LIST_HEADER = 24
END = 8

# Real records have far more space than that. It is for tiny disks, where it makes files
# with just a few pieces need further records and a list. See make_puzzle.
SMALLEST_ROOM = 12
LONGEST_RUN = 12  # bytes; most extents need 3 to 6


def round_up(value, unit):
    return -(-value // unit) * unit


def owner_path(path):
    """Return the path of the file that something belongs to, such as one of its streams."""
    folder, separator, name = path.removesuffix("\\").rpartition("\\")
    return folder + separator + name.partition(":")[0]


def header(size):
    return round_up(48 + 2 * (1 + size // 512), 8)


def room_in_first(size, name_length):
    """Return how many bytes there are for extents or the list in the first record."""
    name = round_up(90 + 2 * name_length, 8)
    return size - header(size) - TIMES - name - END


def room_for_extents(size, name_length=None):
    """Return how many bytes of extents fit in a record, by default in a further one."""
    room = size - header(size) - END if name_length is None else room_in_first(size, name_length)
    return max(room - ATTRIBUTE_HEADER, SMALLEST_ROOM)


def list_bytes(further):
    """Return the size of the list of a file with this many further records."""
    return ENTRY * (OTHER_ENTRIES + further)


def list_fits(size, name_length, further):
    return LIST_HEADER + list_bytes(further) <= room_in_first(size, name_length)


def number_bytes(value):
    """Return how many bytes a number with a sign needs."""
    return (value if value >= 0 else ~value).bit_length() // 8 + 1


def run_sizes(extents):
    """Yield how many bytes each extent takes up in a record."""
    previous = 0
    for _, lcn, count in extents:
        yield 1 + number_bytes(count) + number_bytes(lcn - previous)
        previous = lcn


def extents_size(extents):
    return sum(run_sizes(extents)) + 1


def split(extents, room):
    """Return the VCN where a record with these extents is split, or None if they fit."""
    if (len(extents) == 1 or len(extents) * LONGEST_RUN < room
            or extents_size(extents) <= room):
        return None
    size = 1
    for i, run in enumerate(run_sizes(extents)):
        size += run
        if size > room // 2 and i:
            return extents[i][0]
    return extents[-1][0]


def pack(extents, first_room, room):
    """Return the VCNs where the further records of a file begin, if they are all full.

    That is a guess for a file about which only the extents are known. Files that are
    written bit by bit are often like this.
    """
    if extents_size(extents) <= first_room:
        return []
    starts = [0]
    size = 1
    for (vcn, _, _), run in zip(extents, run_sizes(extents)):
        if size + run > room:
            starts.append(vcn)
            size = 1
        size += run
    return starts
