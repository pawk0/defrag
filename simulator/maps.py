"""Reads and writes disk maps: what is where on a volume, without the contents.

A map is gzipped text. The first line describes the volume and each further line one
file, folder index or other NTFS stream that has clusters, all as JSON:

    {"format": "defrag map", "version": 1, "cluster_size": 4096, "clusters": 1000,
     "reserved": 100, "record_size": 1024, "free_records": 50}
    {"path": "\\\\a.txt", "extents": [[500, 8], [120, 3]], "modified": 1700000000}
    {"path": "\\\\b.txt", "extents": [[600, 90]], "others": [344, 96]}
    {"path": "\\\\$Boot", "extents": [[0, 2]], "fixed": "system file"}

Extents are [first cluster, cluster count] in file order. The first cluster is -1 for a
hole in a compressed or sparse file. "fixed" says why something cannot be moved. The
clusters that nothing in the map claims are free. Windows keeps as many of them as
"reserved" says to itself. "free_records" of "record_size" bytes each can be used in the
MFT before it has to grow. In older maps these three are missing, and Disk assumes the usual.

"others" says how many bytes there are in the first record of the file in the MFT besides
its streams with clusters, such as its real names, and how many of the list that a file in
many pieces has, see records.py. It is missing if the file is too small to ever need such a
list, and in older maps.
"""

import gzip
import json
import zlib

from simulator.disk import Disk, DiskError, File
from simulator.records import USUAL_SIZE

HEADER = {"format": "defrag map", "version": 1}
HOLE = -1


class MapError(Exception):
    """A file that is not a usable disk map."""


def write_map(path, disk):
    """Write a map. Refuses to overwrite an existing file."""
    with gzip.open(path, "xt", encoding="utf-8", newline="\n") as out:
        header = {**HEADER, "cluster_size": disk.cluster_size, "clusters": disk.clusters,
                  "reserved": disk.reserved, "record_size": disk.record_size,
                  "free_records": disk.free_records}
        out.write(json.dumps(header) + "\n")
        for file in disk.files:
            extents = []
            end = 0
            for vcn, lcn, count in file.extents:
                if vcn > end:
                    extents.append((HOLE, vcn - end))
                extents.append((lcn, count))
                end = vcn + count
            entry = {"path": file.path, "extents": extents}
            for key in "fixed", "modified", "accessed", "others":
                if value := getattr(file, key):
                    entry[key] = value
            # This escapes everything but ASCII, which also takes care of halves of
            # characters. Windows allows those in file names, but UTF-8 has none.
            out.write(json.dumps(entry, separators=(",", ":")) + "\n")


def read_file(entry):
    extents = []
    vcn = 0
    for lcn, count in entry["extents"]:
        if lcn != HOLE:
            extents.append((vcn, lcn, count))
        vcn += count
    others = entry.get("others")
    if others is not None:
        in_record, in_list = others
        others = int(in_record), int(in_list)
    return File(entry["path"], extents, entry.get("fixed"),
                entry.get("modified", 0), entry.get("accessed", 0), others)


def read_map(path):
    """Return the Disk described by a map."""
    try:
        with gzip.open(path, "rt", encoding="utf-8") as lines:
            header = json.loads(next(lines, "null"))
            if not isinstance(header, dict) or header.get("format") != HEADER["format"]:
                raise MapError(f"{path} is not a disk map")
            if header["version"] != HEADER["version"]:
                raise MapError(f"{path} is a disk map of version {header['version']}, but "
                               f"only version {HEADER['version']} is supported")
            return Disk(header["clusters"], [read_file(json.loads(line)) for line in lines],
                        header["cluster_size"], header.get("reserved"),
                        header.get("record_size", USUAL_SIZE), header.get("free_records"))
    except (gzip.BadGzipFile, zlib.error, EOFError, ValueError, KeyError, TypeError) as exc:
        raise MapError(f"{path} is not a disk map, or it is damaged: {exc!r}") from exc
    except DiskError as exc:
        raise MapError(f"{path} contradicts itself: {exc}") from exc
