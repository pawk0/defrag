#!/usr/bin/env python3
"""Save a map of a Windows volume, for trying out defragmentation in simulate.py.

    diskmap.py C: c.map.gz

The map says which clusters each file is in, when it was used, and what cannot be moved,
but contains nothing of what is in the files. Their names are replaced by numbers unless
--names is given. The volume is only read. Requires NTFS, Windows 8 or later and an
elevated (Administrator) prompt.

On a volume that is in use, files may change while the map is made. Whatever does not fit
together afterwards is marked as unknown and cannot be moved in the simulation.
"""

import argparse
import ctypes
import re
import stat
import struct
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import volumes
from simulator.disk import Disk, File
from simulator.maps import write_map
from simulator.records import (
    RESERVED_RECORDS,
    entry_size,
    extents_attribute_size,
    name_size,
    resident_size,
)
from simulator.sizes import format_size

FSCTL_QUERY_FILE_LAYOUT = 0x00090277
ERROR_INVALID_FUNCTION = 1
ERROR_ACCESS_DENIED = 5
ERROR_HANDLE_EOF = 38
ERROR_INSUFFICIENT_BUFFER = 122
LAYOUT_BUFFER_BYTES = 16 * 1024 * 1024
LAYOUT_BUFFER_LIMIT = 1024 * 1024 * 1024

# QUERY_FILE_LAYOUT_INPUT: DWORD FilterEntryCount, Flags, FilterType, Reserved, followed
# by room for one filter, which is not used
LAYOUT_INPUT = struct.Struct("<IIII16x")
RESTART = 0x1
INCLUDE_NAMES = 0x2
INCLUDE_STREAMS = 0x4
INCLUDE_EXTENTS = 0x8
INCLUDE_EXTRA_INFO = 0x10
INCLUDE_STREAMS_WITHOUT_CLUSTERS = 0x20

# QUERY_FILE_LAYOUT_OUTPUT: DWORD FileEntryCount, FirstFileOffset, Flags, Reserved
LAYOUT_OUTPUT = struct.Struct("<IIII")
# FILE_LAYOUT_ENTRY: DWORD Version, NextFileOffset, Flags, FileAttributes, DWORDLONG
# FileReferenceNumber, DWORD FirstNameOffset, FirstStreamOffset, ExtraInfoOffset,
# ExtraInfoLength. All offsets are from the start of the structure that has them.
FILE_ENTRY = struct.Struct("<IIIIQIIII")
# FILE_LAYOUT_NAME_ENTRY: DWORD NextNameOffset, Flags, DWORDLONG
# ParentFileReferenceNumber, DWORD FileNameLength, Reserved, followed by the name
NAME_ENTRY = struct.Struct("<IIQII")
NAME_IS_PRIMARY = 0x1
# FILE_LAYOUT_INFO_ENTRY: LARGE_INTEGER CreationTime, LastAccessTime, LastWriteTime, ...
INFO_ENTRY = struct.Struct("<qqq")
# STREAM_LAYOUT_ENTRY: DWORD Version, NextStreamOffset, Flags, ExtentInformationOffset,
# LARGE_INTEGER AllocationSize, EndOfFile, DWORD StreamInformationOffset,
# AttributeTypeCode, AttributeFlags, StreamIdentifierLength, followed by the identifier
STREAM_ENTRY = struct.Struct("<IIIIqqIIII")
STREAM_IS_IMMOVABLE = 0x1
STREAM_IS_PINNED = 0x2
# STREAM_EXTENT_ENTRY: DWORD Flags, followed by a RETRIEVAL_POINTERS_BUFFER
EXTENT_ENTRY = struct.Struct("<I4x")
# RETRIEVAL_POINTERS_BUFFER header: DWORD ExtentCount, LARGE_INTEGER StartingVcn
# followed by extents: LARGE_INTEGER NextVcn, Lcn
EXTENTS_HEADER = struct.Struct("<I4xq")
EXTENT = struct.Struct("<qq")

# AttributeFlags has the same values as the attributes of a file.
COMPRESSED_OR_SPARSE = stat.FILE_ATTRIBUTE_COMPRESSED | stat.FILE_ATTRIBUTE_SPARSE_FILE
# AttributeTypeCode
ATTRIBUTE_LIST = 0x20
FILE_NAME = 0x30
DATA = 0x80
INDEX_ALLOCATION = 0xA0
BITMAP = 0xB0
# The types of streams that Windows can move, according to "Defragmenting Files" in its
# documentation: $ATTRIBUTE_LIST, $DATA, $INDEX_ALLOCATION, $BITMAP, $REPARSE_POINT, $EA
# and $LOGGED_UTILITY_STREAM
MOVABLE_TYPES = {0x20, DATA, INDEX_ALLOCATION, BITMAP, 0xC0, 0xE0, 0x100}

RECORD_MASK = (1 << 48) - 1  # the rest of a file reference counts how often it was reused
MFT = 0
ROOT = 5
FIRST_USER_RECORD = 24  # those before it include the folder $Extend, full of system files
DEEPEST_FOLDER = 1000
WINDOWS_KEEPS_OPEN = {"pagefile.sys", "hiberfil.sys", "swapfile.sys"}

EPOCH = 11_644_473_600  # seconds from 1601, where Windows starts to count, to 1970
# An extension that few files have might really be part of a name, as in "John.Smith".
COMMON_EXTENSION = 20
# A file with this many clusters or fewer hardly ever needs a further record for its extents.
FEW_CLUSTERS = 16


class Failure(Exception):
    """An error to report to the user without a traceback."""


@dataclass
class Stream:
    identifier: str  # such as ":name:$DATA"; empty for the contents of files and folders
    type: int
    flags: int
    attribute_flags: int
    extents: list  # [(vcn, lcn, count), ...] without holes
    has_holes: bool
    size: int  # bytes


@dataclass
class Entry:
    """A file or folder with everything that is stored for it."""

    record: int  # in the MFT
    names: list  # [(record of the folder, name, is it the primary one), ...]
    streams: list
    modified: int
    accessed: int


def read_layout(k32, volume):
    """Yield an Entry for each file and folder on a volume, including system files."""
    size = LAYOUT_BUFFER_BYTES
    # Files without clusters are not of interest, but Windows would also leave out small
    # folders, whose names are needed for the paths of the files in them.
    flags = (RESTART | INCLUDE_NAMES | INCLUDE_STREAMS | INCLUDE_EXTENTS | INCLUDE_EXTRA_INFO
             | INCLUDE_STREAMS_WITHOUT_CLUSTERS)
    out = ctypes.create_string_buffer(size)
    while True:
        request = LAYOUT_INPUT.pack(0, flags, 0, 0)
        data = (ctypes.c_char * len(request)).from_buffer_copy(request)
        error, returned = volumes.device_control(
            k32, volume, FSCTL_QUERY_FILE_LAYOUT, data, out,
        )
        if error == ERROR_HANDLE_EOF:
            return
        if error in (volumes.ERROR_MORE_DATA, ERROR_INSUFFICIENT_BUFFER) and (
            size < LAYOUT_BUFFER_LIMIT
        ):
            size *= 2  # a single file can have a lot of extents
            out = ctypes.create_string_buffer(size)
            continue
        if error:
            raise ctypes.WinError(error)
        flags &= ~RESTART
        yield from parse_layout(out.raw[:returned])


def follow(buffer, layout, offset):
    """Yield (offset, fields) for a chain of structures.

    The second field is how far away the next one is, or the first if there is no version.
    """
    step_field = 0 if layout is NAME_ENTRY else 1
    while True:
        fields = layout.unpack_from(buffer, offset)
        yield offset, fields
        if not fields[step_field]:
            return
        offset += fields[step_field]


def parse_layout(buffer):
    """Yield an Entry for each file in the output of FSCTL_QUERY_FILE_LAYOUT."""
    count, first, _, _ = LAYOUT_OUTPUT.unpack_from(buffer)
    if not count:
        return
    for offset, fields in follow(buffer, FILE_ENTRY, first):
        _, _, _, _, reference, name_offset, stream_offset, info_offset, _ = fields
        names = []
        if name_offset:
            for start, name in follow(buffer, NAME_ENTRY, offset + name_offset):
                _, flags, parent, length, _ = name
                names.append((parent & RECORD_MASK,
                              read_text(buffer, start + NAME_ENTRY.size, length),
                              bool(flags & NAME_IS_PRIMARY)))
        streams = []
        if stream_offset:
            for start, stream in follow(buffer, STREAM_ENTRY, offset + stream_offset):
                streams.append(parse_stream(buffer, start, stream))
        modified = accessed = 0
        if info_offset:
            _, accessed, modified = INFO_ENTRY.unpack_from(buffer, offset + info_offset)
        yield Entry(reference & RECORD_MASK, names, streams, unix_time(modified),
                    unix_time(accessed))


def parse_stream(buffer, start, fields):
    _, _, flags, extents_offset, _, size, _, kind, attribute_flags, length = fields
    extents = []
    has_holes = False
    if extents_offset:
        offset = start + extents_offset + EXTENT_ENTRY.size
        count, vcn = EXTENTS_HEADER.unpack_from(buffer, offset)
        offset += EXTENTS_HEADER.size
        for next_vcn, lcn in EXTENT.iter_unpack(buffer[offset:offset + count * EXTENT.size]):
            if lcn >= 0:
                extents.append((vcn, lcn, next_vcn - vcn))
            else:
                has_holes = True
            vcn = next_vcn
    return Stream(read_text(buffer, start + STREAM_ENTRY.size, length), kind, flags,
                  attribute_flags, extents, has_holes, size)


def read_text(buffer, offset, length):
    return buffer[offset:offset + length].decode("utf-16-le", "surrogatepass")


def unix_time(filetime):
    return max(filetime // 10_000_000 - EPOCH, 0)


class Paths:
    """The paths of all files and folders, made from the names within their folders."""

    def __init__(self, entries, keep_names):
        self.folders = {ROOT: ROOT}  # {record: record of the folder it is in}
        self.names = {ROOT: ""}
        self.known = {ROOT: ""}
        for entry in entries:
            if entry.record != ROOT and entry.names:
                # A file can have several names, through hard links and as a short 8.3 name.
                parent, name, _ = max(entry.names, key=lambda name: name[2])
                self.folders[entry.record] = parent
                self.names[entry.record] = name
        if not keep_names:
            self.hide_names()

    def with_folders(self, record):
        """Yield a record, that of the folder it is in, and so on up to the root."""
        # There can be circles, if folders were moved while the volume was read.
        for _ in range(DEEPEST_FOLDER):
            yield record
            if record == ROOT:
                return
            record = self.folders.get(record, ROOT)

    def is_system_file(self, record):
        if record == ROOT:
            return True
        return any(own < FIRST_USER_RECORD for own in self.with_folders(record) if own != ROOT)

    def is_kept_open(self, record):
        return (self.folders.get(record) == ROOT
                and self.names[record].lower() in WINDOWS_KEEPS_OPEN)

    def hide_names(self):
        """Replace names by numbers in the same order, which algorithms may rely on."""
        extensions = Counter(Path(name).suffix.lower() for name in self.names.values())
        contents = {}
        for record, name in self.names.items():
            if not self.is_system_file(record) and not self.is_kept_open(record):
                contents.setdefault(self.folders.get(record, ROOT), []).append(
                    (name.upper(), record))
        hidden = {}
        for own in contents.values():
            own.sort()
            for number, (name, record) in enumerate(own, 1):
                extension = Path(name).suffix.lower()
                if extensions[extension] < COMMON_EXTENSION or not re.fullmatch(
                    r"\.[a-z0-9]{1,8}", extension
                ):
                    extension = ""
                hidden[record] = f"{number:0{len(str(len(own)))}}{extension}"
        self.names.update(hidden)

    def path(self, record):
        unknown = []
        path = ""
        for own in self.with_folders(record):
            if own in self.known:
                path = self.known[own]
                break
            unknown.append(own)
        for own in reversed(unknown):
            path = f"{path}\\{self.names.get(own, f'(record {own})')}"
            self.known[own] = path
        return path


def split_identifier(identifier):
    """Return (name, type) of a stream, from ":name:$DATA" for example."""
    _, name, kind = (identifier + "::").split(":")[:3]
    return name, kind


def stream_path(path, stream, number, keep_names):
    """Return the path of a stream, as in simulator.disk.File."""
    # Windows leaves the identifier empty for these two.
    if stream.type == DATA and stream.identifier in ("", "::$DATA"):
        return path
    if stream.type == INDEX_ALLOCATION and stream.identifier in ("", ":$I30:$INDEX_ALLOCATION"):
        return f"{path}\\"
    name, kind = split_identifier(stream.identifier)
    if name and not keep_names and name[0] != "$" and name != "WofCompressedData":
        name = str(number)
    return f"{path}:{name}" if kind == "$DATA" else f"{path}:{name}:{kind}"


def what_else(entry):
    """Return File.others: what is in the first record besides the streams with clusters.

    The size agrees with that of the real records of all but a few files on a system drive.
    """
    names = [len(name) for _, name, _ in entry.names]
    in_record = sum(map(name_size, names))
    in_list = entry_size() * len(names)
    for stream in entry.streams:
        if stream.extents or stream.type in (FILE_NAME, ATTRIBUTE_LIST):
            continue
        name = len(split_identifier(stream.identifier)[0])
        # A stream that consists of holes has the header of one with clusters, and 8 bytes more
        # as it is compressed or sparse.
        in_record += (extents_attribute_size(8, name) + 8 if stream.has_holes
                      else resident_size(stream.size, name))
        in_list += entry_size(name)
    return in_record, in_list


def why_fixed(paths, record, stream):
    """Return why a stream cannot be moved, or None.

    When in doubt it is treated as fixed, so that what works here also works for real.
    """
    if paths.is_system_file(record):
        return "system file"
    if paths.is_kept_open(record):
        return "kept open by Windows"
    if stream.flags & STREAM_IS_IMMOVABLE:
        return "marked as immovable by Windows"
    if stream.flags & STREAM_IS_PINNED:
        return "pinned to its place"
    if stream.has_holes or stream.attribute_flags & COMPRESSED_OR_SPARSE:
        return "compressed or sparse"  # can only be moved in units of 16 clusters
    if stream.type not in MOVABLE_TYPES:
        return f"stream of type 0x{stream.type:X}"
    return None


def list_files(entries, keep_names):
    """Return a File for each stream that has clusters."""
    paths = Paths(entries, keep_names)
    files = []
    for entry in entries:
        # Leave this out for files that cannot get into so many pieces that it matters.
        clusters = sum(count for stream in entry.streams for _, _, count in stream.extents)
        others = what_else(entry) if clusters > FEW_CLUSTERS else None
        files += [
            File(stream_path(paths.path(entry.record), stream, number, keep_names),
                 stream.extents, why_fixed(paths, entry.record, stream),
                 entry.modified, entry.accessed, others)
            for number, stream in enumerate(entry.streams, 1)
            if stream.extents
        ]
    return files


def count_free_records(bitmap, count):
    """Return how many of the records in the MFT can be used, given its bitmap."""
    used = int.from_bytes(bitmap, "little") & (1 << count) - 1
    return max(count - RESERVED_RECORDS - (used >> RESERVED_RECORDS).bit_count(), 0)


def make_consistent(files, free, clusters, cluster_size):
    """Return (Disk, clusters whose owner is unknown).

    free is the list of gaps according to the volume bitmap. It and the files were not
    read at the same moment. Two files can then claim the same cluster, or a cluster can be
    in use without belonging to a file.
    """
    extents = sorted(
        ((lcn, count, i) for i, file in enumerate(files) for _, lcn, count in file.extents),
    )
    doubtful = set()
    end = 0
    for lcn, count, i in extents:
        if lcn < end or lcn + count > clusters:
            doubtful.add(i)
        else:
            end = lcn + count
    kept = {}
    for i, file in enumerate(files):
        if i not in doubtful:
            kept.setdefault(file.path, file)

    disk = Disk(clusters, kept.values(), cluster_size)
    unknown = []
    used = invert(free, clusters)
    for start, count in intersect(disk.gaps(), used):
        vcn = unknown[-1][0] + unknown[-1][2] if unknown else 0
        unknown.append((vcn, start, count))
    if not unknown:
        return disk, 0
    rest = File("(unknown)", unknown, "changed while the map was made")
    return Disk(clusters, [*kept.values(), rest], cluster_size), rest.clusters


def invert(runs, clusters):
    """Return the stretches between the given ones."""
    others = []
    end = 0
    for start, count in [*runs, (clusters, 0)]:
        if start > end:
            others.append((end, start - end))
        end = start + count
    return others


def intersect(left, right):
    """Yield (start, count) for what is in both lists of stretches."""
    i = j = 0
    while i < len(left) and j < len(right):
        start = max(left[i][0], right[j][0])
        end = min(sum(left[i]), sum(right[j]))
        if start < end:
            yield start, end - start
        if sum(left[i]) < sum(right[j]):
            i += 1
        else:
            j += 1


def parse_drive(text):
    match = re.fullmatch(r"([A-Za-z])(?::[\\/]?)?", text)
    if not match:
        raise argparse.ArgumentTypeError(f"not a drive letter: {text!r}")
    return match.group(1).upper() + ":"


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Save a map of a Windows volume, for trying out defragmentation in "
                    "simulate.py: which clusters each file is in, but nothing of what is "
                    "in the files. The volume is only read. Run from an elevated "
                    "(Administrator) prompt.",
    )
    parser.add_argument("drive", type=parse_drive, help="drive to map, e.g. C:")
    parser.add_argument("file", type=Path, help="map to create, e.g. c.map.gz")
    parser.add_argument(
        "--names", action="store_true",
        help="include the names of files and folders, instead of numbers in the same "
             "order; consider who gets to see the map",
    )
    return parser.parse_args(argv)


def drive_failure(drive, exc):
    message = f"cannot read {drive} {exc}"
    if getattr(exc, "winerror", None) == ERROR_ACCESS_DENIED:
        message += "\nRun this from an elevated (Administrator) prompt."
    return Failure(message)


def save_map(args):
    if args.file.exists():
        raise Failure(f"{args.file} already exists")
    print("Reading where everything is, this can take a few minutes...", file=sys.stderr)
    try:
        k32 = volumes.load_kernel32()
        cluster_size = volumes.get_cluster_size(k32, args.drive)
        with volumes.open_volume(k32, args.drive) as volume:
            entries = list(read_layout(k32, volume))
            free, clusters = volumes.scan_volume(k32, volume)
            reserved, record_size, records = volumes.get_ntfs_data(k32, volume)
        extents = [extent for entry in entries if entry.record == MFT
                   for stream in entry.streams if stream.type == BITMAP
                   for extent in stream.extents]
        bitmap = volumes.read_clusters(args.drive, extents, cluster_size)
    except OSError as exc:
        if getattr(exc, "winerror", None) == ERROR_INVALID_FUNCTION:
            raise Failure(f"{args.drive} cannot be mapped; it has to be NTFS, and "
                          "Windows 8 or later") from exc
        raise drive_failure(args.drive, exc) from exc

    files = list_files(entries, args.names)
    disk, unknown = make_consistent(files, free, clusters, cluster_size)
    disk = Disk(clusters, disk.files, cluster_size, reserved, record_size,
                count_free_records(bitmap, records))
    write_map(args.file, disk)
    fixed = sum(not file.movable for file in disk.files)
    print(f"{args.file}: {format_size(clusters * cluster_size)}, "
          f"{len(disk.files)} files and other items with clusters, of which {fixed} "
          "cannot be moved")
    if unknown:
        print(f"{format_size(unknown * cluster_size)} changed in the meantime and "
              "are marked as unknown")
    print("The map contains file names." if args.names else
          "File names are replaced by numbers.")


def main(argv=None):
    args = parse_args(argv)
    if sys.platform != "win32":
        print("error: this script only works on Windows", file=sys.stderr)
        return 1
    try:
        save_map(args)
    except (Failure, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
