"""How much space NTFS needs to note where a file is.

Each file has a record in the MFT, which also lists the extents of its contents and of its
other streams. If they do not all fit in it, the largest part goes to a further record. The
first one then has a list of what is where instead, called $ATTRIBUTE_LIST, and once that is
the largest part, it gets clusters of its own. A further record that is full is split in
half. The second half goes to the record after it if there is space, or else to a new one.
Apart from that, records are never joined again, even if the file is in one piece later.

All of this was measured on Windows Server 2025, by reading the records while files were
moved. One thing is simpler here: with a long and a short name, NTFS can also move the long
one out of the first record.
"""

from bisect import bisect_left, bisect_right

USUAL_SIZE = 1024  # bytes; format /L makes them 4096
RECORDS_AT_ONCE = 256  # by which the MFT grows if there is none left
RESERVED_RECORDS = 24  # for system files, even if they do not exist

MFT = "\\$MFT"
LIST = "::$ATTRIBUTE_LIST"  # at the end of a path; what diskmap.py calls the list of a file
INDEX = "$I30"  # the name of the streams that make up the index of a folder
TIMES = 96  # bytes of the attribute with the times, before the ones with the names
RESIDENT_HEADER = 24  # bytes before what is stored in the record itself, such as the list
EXTENTS_HEADER = 64  # bytes before the extents
END = 8
UNUSED = 8  # bytes that NTFS leaves free in a further record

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


def stream_name(path):
    """Return the name of a stream within its file. It is empty for the contents."""
    if path.endswith("\\"):
        return INDEX
    return path.rpartition("\\")[2].partition(":")[2].partition(":")[0]


def capacity(size):
    """Return how many bytes of attributes fit in a record."""
    return size - round_up(48 + 2 * (1 + size // 512), 8) - END


def resident_size(content, name_length=0):
    """Return the size of an attribute that is stored in the record itself."""
    return RESIDENT_HEADER + round_up(2 * name_length, 8) + round_up(content, 8)


def name_size(length):
    """Return the size of the attribute with a name of the file."""
    return resident_size(66 + 2 * length)


def extents_attribute_size(content, name_length=0):
    """Return the size of an attribute with this many bytes of extents."""
    return EXTENTS_HEADER + round_up(2 * name_length, 8) + round_up(content, 8)


def entry_size(name_length=0):
    """Return how many bytes the list needs for an attribute, in each record that has it."""
    return round_up(26 + 2 * name_length, 8)


def usual_others(name_length):
    """Return File.others for a file with one name and nothing but streams with clusters."""
    return TIMES + name_size(name_length), 2 * entry_size()


def room_for_extents(size, name_length=0):
    """Return how many bytes of extents fit in a further record."""
    return max(capacity(size) - UNUSED - extents_attribute_size(0, name_length), SMALLEST_ROOM)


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


def pack(extents, room):
    """Return the VCNs where the further records of a file begin, if they are all full.

    That is a guess for a file about which only the extents are known. Files that are
    written bit by bit are often like this.
    """
    starts = [0]
    size = 1
    for (vcn, _, _), run in zip(extents, run_sizes(extents)):
        if size + run > room:
            starts.append(vcn)
            size = 1
        size += run
    return starts


class Records:
    """The records of one file: which of its streams are in the first one, and its list.

    others is (bytes, bytes in the list) of what is in the first record besides the streams
    with clusters. Those are given as {path: (extents, where further records begin)}.
    """

    def __init__(self, size, others, streams, list_has_clusters):
        self.size = size
        self.others = others
        self.names = {path: len(stream_name(path)) for path in streams}
        self.extents = {path: extents for path, (extents, _) in streams.items()}
        self.starts = {path: starts for path, (_, starts) in streams.items()}
        # Bytes of extents, of the streams that can be in the first record
        self.contents = {path: extents_size(self.extents[path])
                         for path, starts in self.starts.items() if not starts}
        self.list_has_clusters = list_has_clusters

    @property
    def further(self):
        return sum(map(len, self.starts.values()))

    @property
    def list_bytes(self):
        return self.others[1] + sum(
            max(len(starts), 1) * entry_size(self.names[path])
            for path, starts in self.starts.items()
        )

    @property
    def _list_size(self):
        """How much of the first record the list takes."""
        if self.list_has_clusters:
            return extents_attribute_size(1)
        return resident_size(self.list_bytes) if self.further else 0

    def _inside(self):
        """Return {path: size} of the streams that are in the first record."""
        return {path: extents_attribute_size(self.contents[path], self.names[path])
                for path, starts in self.starts.items() if not starts}

    def room_in_first(self, path):
        """Return how many bytes of extents a stream that is in the first record can have."""
        used = self.others[0] + self._list_size + sum(
            size for other, size in self._inside().items() if other != path)
        return max(capacity(self.size) - used - extents_attribute_size(0, self.names[path]),
                   SMALLEST_ROOM)

    def make_room(self, list_stays=False):
        """Move the largest parts out of the first record until the rest fits in it.

        list_stays says that the list is known to have no clusters, or to have them.
        """
        while True:
            inside = self._inside()
            used = self.others[0] + self._list_size + sum(inside.values())
            if used <= capacity(self.size):
                return
            large = [path for path in inside if self.contents[path] > SMALLEST_ROOM]
            largest = max(large, key=inside.__getitem__, default=None)
            if self.further and not self.list_has_clusters and not list_stays and (
                largest is None or self._list_size >= inside[largest]
            ):
                self.list_has_clusters = True
            elif largest is None:
                return
            else:
                self.starts[largest] = pack(
                    self.extents[largest], room_for_extents(self.size, self.names[largest]))

    def split_full(self, path, changed):
        """Split the further records of a stream that have become too full.

        changed has the VCNs around which its extents are different now.
        """
        starts = self.starts[path]
        room = room_for_extents(self.size, self.names[path])
        for vcn in changed if starts else ():
            i = bisect_right(starts, vcn) - 1
            while middle := split(extents_in_record(self.extents[path], starts, i), room):
                i += 1
                if i < len(starts) and extents_size(extents_in_record(
                    self.extents[path], [*starts[:i], middle, *starts[i + 1:]], i
                )) <= room:
                    starts[i] = middle
                    break
                starts.insert(i, middle)


def extents_in_record(extents, starts, number):
    """Return the extents, or parts of them, that are in one of the further records."""
    start, end = [*starts[number:number + 2], extents[-1][0] + extents[-1][2]][:2]
    first = bisect_left(extents, (start + 1,)) - 1
    last = bisect_left(extents, (end,))
    return [
        (max(vcn, start), lcn + max(start - vcn, 0), min(vcn + count, end) - max(vcn, start))
        for vcn, lcn, count in extents[max(first, 0):last]
    ]
