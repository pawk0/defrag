# pyrefly: ignore-errors
"""Temporary: measures which clusters NTFS takes for its own records while files are moved.

Has the same requirements as test_windows.py.
"""

import collections
import contextlib
import ctypes
import os
import random
import re
import struct
import sys
import time
import traceback
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]

import test_windows as tw

import diskmap
import volumes

DRIVE = tw.DRIVE
K32 = volumes.load_kernel32() if sys.platform == "win32" else None
GET_RECORD = 0x00090068


def flush():
    tw.run("fsutil", "volume", "flush", DRIVE)


def take_map(drive=DRIVE):
    with volumes.open_volume(K32, drive) as volume:
        entries = list(diskmap.read_layout(K32, volume))
        free, clusters = volumes.scan_volume(K32, volume)
    files = diskmap.list_files(entries, True)
    return diskmap.make_consistent(files, free, clusters, volumes.get_cluster_size(K32, drive))[0]


class Mft:
    def __init__(self, volume):
        self.volume = volume
        out = ctypes.create_string_buffer(96)
        error, _ = volumes.device_control(
            K32, volume, volumes.FSCTL_GET_NTFS_VOLUME_DATA, (ctypes.c_char * 0)(), out)
        assert not error
        (_, _, self.clusters, self.free, self.reserved, self.sector, self.cluster,
         self.record_size, _, self.valid, self.start, _, self.zone, self.zone_end,
         ) = struct.unpack("<5q4I5q", out.raw)
        self.records = self.valid // self.record_size
        self.out = ctypes.create_string_buffer(16 + self.record_size)

    def record(self, number):
        """Return (number, bytes) of the last record in use up to this one."""
        error, _ = volumes.device_control(
            K32, self.volume, GET_RECORD, ctypes.c_longlong(number), self.out)
        if error:
            raise ctypes.WinError(error)
        found, length = struct.unpack_from("<qI", self.out)
        return found & diskmap.RECORD_MASK, self.out.raw[12:12 + length]

    def in_use(self):
        """Return {record number: number of its base record or 0}"""
        found = {}
        number = self.records - 1
        while number >= 0:
            number, data = self.record(number)
            if number in found:
                break
            found[number] = struct.unpack_from("<Q", data, 0x20)[0] & diskmap.RECORD_MASK
            number -= 1
        return found


def attributes(data):
    """Yield (type, resident, attribute length, mapping bytes or content length, lowest vcn)."""
    offset, = struct.unpack_from("<H", data, 0x14)
    while offset + 8 <= len(data):
        kind, length = struct.unpack_from("<II", data, offset)
        if kind == 0xFFFFFFFF or not length:
            return
        if data[offset + 8]:
            first, last, start = struct.unpack_from("<qqH", data, offset + 16)
            position = offset + start
            runs = 0
            while data[position]:
                position += 1 + (data[position] & 15) + (data[position] >> 4)
                runs += 1
            yield kind, False, length, position + 1 - offset - start, runs, first
        else:
            yield kind, True, length, struct.unpack_from("<I", data, offset + 16)[0], 0, 0
        offset += length


def describe(path, detail=False):
    """Return (records beside the first, text) for how the extents of a file are stored."""
    with volumes.open_volume(K32, DRIVE) as volume:
        mft = Mft(volume)
        base = path.stat().st_ino & diskmap.RECORD_MASK
        number, data = mft.record(base)
        assert number == base
        used, size = struct.unpack_from("<II", data, 0x18)
        own = [(hex(kind), "resident" if resident else "clusters", length, content, runs)
               for kind, resident, length, content, runs, _ in attributes(data)]
        lists = [entry for entry in own if entry[0] == "0x20"]
        others = [number for number, first in mft.in_use().items() if first == base]
        parts = []
        for number in others:
            _, data = mft.record(number)
            for kind, _, length, content, runs, first in attributes(data):
                if kind == 0x80:
                    parts.append((first, runs, content, struct.unpack_from("<I", data, 0x18)[0]))
        parts.sort()
        text = f"base {used}/{size}, {len(others)} more, list {lists}"
        if detail:
            text += f"\n      base has {own}\n      (vcn, runs, bytes, used) {parts}"
        return len(others), text


@contextlib.contextmanager
def handles(path):
    with volumes.open_volume(K32, DRIVE) as volume, volumes.open_handle(
        K32, str(path), tw.FILE_READ_ATTRIBUTES | tw.SYNCHRONIZE, tw.FILE_FLAG_BACKUP_SEMANTICS,
    ) as handle:
        def move(lcn, vcn, count):
            data = tw.MoveFileData(handle, vcn, lcn, count)
            return volumes.device_control(K32, volume, tw.FSCTL_MOVE_FILE, data)[0]
        yield move


def folder(name):
    path = Path(f"{DRIVE}\\{name}")
    path.mkdir()
    return path


def write(path, clusters):
    with path.open("wb") as file:
        block = bytes(volumes.get_cluster_size(K32, DRIVE))
        for _ in range(clusters):
            file.write(block)
        file.flush()
        os.fsync(file.fileno())
    return path


def cleanup(path):
    tw.run("cmd", "/c", "rd", "/s", "/q", str(path))
    flush()


def in_map(path):
    return str(path)[len(DRIVE):]


def own_streams(disk):
    """What NTFS itself has: {path: extents}"""
    return {file.path: [extent[1:] for extent in file.extents] for file in disk.files
            if file.path.startswith("\\$") or "ATTRIBUTE_LIST" in file.path}


def report_changes(before, after):
    old, new = own_streams(before), own_streams(after)
    for path in old.keys() | new.keys():
        if old.get(path) != new.get(path):
            print(f"    {path}: {old.get(path)} -> {new.get(path)}")
            for lcn, count in new.get(path, []):
                if [lcn, count] not in [list(e) for e in old.get(path, [])]:
                    gap = [g for g in before.gaps() if g[0] <= lcn < sum(g)]
                    print(f"      in the gap {gap}, largest was {before.largest_gap()}, "
                          f"best {before.best_gap(count)}, first {before.first_gap(count)}")


def probe_info():
    with volumes.open_volume(K32, DRIVE) as volume:
        mft = Mft(volume)
        used = mft.in_use()
        print(f"  {mft.clusters} clusters of {mft.cluster}, record size {mft.record_size}, "
              f"valid {mft.valid} = {mft.records} records, {len(used)} in use, zone "
              f"{mft.zone}-{mft.zone_end}")
        print("  in use:", sorted(used))
    disk = take_map()
    for path, extents in own_streams(disk).items():
        print("   ", path, extents)
    print("  gaps", disk.gaps()[:10])


def probe_pieces():
    """When do further records and the list get clusters, for different ways to split a file?"""
    pieces = 6000
    for name, order, spread in [
        ("in order, near", "order", 2), ("backwards, near", "backwards", 2),
        ("at random, near", "random", 2), ("at random, far", "random", 0),
        ("in order, far", "order", 0),
    ]:
        base = folder("pieces")
        path = write(base / "a.bin", pieces)
        disk = take_map()
        space = disk.largest_gap()
        rng = random.Random(1)
        vcns = list(range(pieces))
        places = [space[0] + 100 + spread * i for i in vcns]
        if not spread:
            step = (space[1] - 200) // pieces
            places = [space[0] + 100 + step * i for i in vcns]
            rng.shuffle(places)
        if order == "random":
            rng.shuffle(vcns)
        if order == "backwards":
            vcns.reverse()
        print(f"  {name}, from {disk.file(in_map(path)).extents[:4]}")
        last = None
        errors = collections.Counter()
        with handles(path) as move:
            for i, vcn in enumerate(vcns, 1):
                errors[move(places[vcn], vcn, 1)] += 1
                if i % (20 if i < 1000 else 100) == 0:
                    records, text = describe(path)
                    kind = re.search(r"'(resident|clusters)'", text)
                    key = (records if records < 4 else records // 10, kind and kind[1])
                    if key != last or i == pieces:
                        now = take_map()
                        extents = now.file(in_map(path)).extents
                        print(f"    after {i} moves, {len(extents)} extents: {text}")
                        last = key
        print("   ", describe(path, True)[1][:3000])
        now = take_map()
        print("    errors", dict(errors))
        report_changes(disk, now)
        with volumes.open_volume(K32, DRIVE) as volume:
            print("    in use", len(Mft(volume).in_use()))
        # Back together, in steps
        lcn = sum(now.largest_gap()) - pieces - 10
        with handles(path) as move:
            for part in 0, 1, 2, 3:
                size = pieces // 4
                error = move(lcn + part * size, part * size, size)
                print(f"    {part + 1}/4 together again (error {error}):", describe(path)[1])
        report_changes(now, take_map())
        with volumes.open_volume(K32, DRIVE) as volume:
            print("    in use", len(Mft(volume).in_use()))
        print("   ", describe(path, True)[1])
        # How soon does it need more again?
        last = 0
        with handles(path) as move:
            for i in range(0, 2000):
                move(places[2 * i], 2 * i, 1)
                if i % 20 == 0:
                    records, text = describe(path)
                    if records != last and records < 5:
                        print(f"    split again with {2 * i} extents: {text}")
                        last = records
        cleanup(base)


def probe_mft():
    """Where and by how much does the MFT grow?"""
    for blocked in False, True:
        base = folder("mft")
        count = 1000
        paths = [write(base / f"{i}.bin", count) for i in range(16)]
        disk = take_map()
        end = sum(disk.file("\\$MFT").extents[-1][1:])
        print(f"  $MFT ends at {end}, next is {disk.next_extent(end)}")
        if blocked:
            blocker = write(base / "blocker.bin", 1)
            with handles(blocker) as move:
                print("  blocker to", end + 5, move(end + 5, 0, 1))
        for path in paths:
            disk = take_map()
            space = disk.largest_gap()[0] + 100
            with handles(path) as move:
                for vcn in range(count):
                    assert not move(space + 2 * vcn, vcn, 1)
            now = take_map()
            with volumes.open_volume(K32, DRIVE) as volume:
                mft = Mft(volume)
                print(f"  {path.name}: {describe(path)[1]}; {len(mft.in_use())} in use of "
                      f"{mft.records}, zone {mft.zone}-{mft.zone_end}")
            report_changes(disk, now)
        print("  all together again")
        for path in paths:
            disk = take_map()
            with handles(path) as move:
                assert not move(sum(disk.largest_gap()) - count, 0, count)
        with volumes.open_volume(K32, DRIVE) as volume:
            mft = Mft(volume)
            print(f"  {len(mft.in_use())} in use of {mft.records}; {describe(paths[0])[1]}")
        cleanup(base)


def probe_full():
    """What if there is no space left for the list or the MFT?"""
    base = folder("full")
    path = write(base / "a.bin", 6000)
    others = [write(base / f"other{i}.bin", 1000) for i in range(16)]
    holes = write(base / "holes.bin", 12100)
    small = write(base / "small.bin", 5)
    filler = base / "filler.bin"
    disk = take_map()
    with volumes.open_volume(K32, DRIVE) as volume:
        reserved = Mft(volume).reserved
    size = (disk.free - reserved) * disk.cluster_size
    print("  filler:", tw.run("fsutil", "file", "createnew", str(filler), str(size)).returncode)
    small.unlink()
    flush()
    disk = take_map()
    print(f"  {disk.free} free, {reserved} reserved, gaps {disk.gaps()[:8]}")
    start = disk.file(in_map(holes)).extents
    print("  holes:", start[:4])
    for own in [path, *others]:
        errors = collections.Counter()
        disk = take_map()
        space, length = disk.largest_gap()
        clusters = disk.file(in_map(own)).clusters
        with handles(own) as move:
            for vcn in range(0, clusters, 2):
                # Swap within the free space, a cluster at a time
                target = space + vcn % (length // 2) * 2
                error = move(target, vcn, 1)
                errors[error] += 1
                if error and errors[error] == 1:
                    now = take_map()
                    print(f"    first error {error} at vcn {vcn}, {now.free} free, "
                          f"{now.is_free(target, 1)}: {describe(own)[1]}")
        now = take_map()
        print(f"  {own.name}: errors {dict(errors)}, {now.free} free, "
              f"{len(now.file(in_map(own)).extents)} extents, {describe(own)[1]}")
        report_changes(disk, now)
    cleanup(base)


def probe_long_names():
    """A longer name leaves less room in the first record."""
    for name in "a", "x" * 60, "x" * 200:
        base = folder("names")
        path = write(base / f"{name}.bin", 6000)
        disk = take_map()
        space = disk.largest_gap()[0] + 100
        first = clusters = None
        with handles(path) as move:
            for vcn in range(6000):
                assert not move(space + 2 * vcn, vcn, 1)
                if vcn % 10 == 0 and (first is None or vcn % 100 == 0):
                    records, text = describe(path)
                    if records and first is None:
                        first = vcn
                        print("   ", text)
                    if "clusters" in text and clusters is None:
                        clusters = vcn
                        print("   ", text)
                        break
        print(f"  name of {len(name)}: more records from {first} pieces on, list has clusters "
              f"from {clusters} on")
        report_changes(disk, take_map())
        cleanup(base)


def probe_folders():
    """The index of a folder has a record like that of a file."""
    base = folder("folders")
    for i in range(6000):
        (base / f"{i:05}{'x' * 180}").touch()
    disk = take_map()
    index = disk.file(in_map(base) + "\\")
    print(f"  index with {index.clusters} clusters, {len(index.extents)} extents")
    space = disk.largest_gap()[0] + 100
    with handles(base) as move:
        errors = collections.Counter(move(space + 2 * vcn, vcn, 1)
                                     for vcn in range(index.clusters))
    print("  errors", dict(errors), describe(base)[1])
    report_changes(disk, take_map())
    cleanup(base)


def probe_system():
    """Count the free records of C: in two ways (read only)."""
    began = time.perf_counter()
    with volumes.open_volume(K32, "C:") as volume:
        mft = Mft(volume)
        used = mft.in_use()
        print(f"  {len(used)} of {mft.records} records in use, "
              f"{sum(map(bool, used.values()))} of them for others, "
              f"{time.perf_counter() - began:.1f} s")
        entries = list(diskmap.read_layout(K32, volume))
    print(f"  {len(entries)} entries")
    more = collections.Counter(base for base in used.values() if base)
    shown = collections.Counter()
    kinds = collections.Counter()
    for entry in entries:
        runs = max((len(s.extents) for s in entry.streams), default=0)
        total = sum(len(s.extents) for s in entry.streams)
        has = [s for s in entry.streams if s.type == 0x20]
        kind = ("none" if not has else "clusters" if has[0].extents else "resident")
        kinds[kind, bool(more[entry.record])] += 1
        bucket = (len(entry.streams), more[entry.record])
        if kind == "clusters" and shown["c"] < 40 or runs > 100 and shown["r"] < 40:
            shown["c" if kind == "clusters" else "r"] += 1
            print(f"    list {kind} {[e[1:] for e in has[0].extents] if has else ''}, "
                  f"{more[entry.record]} more records, {len(entry.streams)} streams, "
                  f"{len(entry.names)} names, {total} extents, most {runs}", bucket and "")
    print("  lists, more records:", dict(kinds))
    mft_entry = next(entry for entry in entries if entry.record == 0)
    for stream in mft_entry.streams:
        print(f"  $MFT {stream.identifier!r} 0x{stream.type:x}: {stream.extents[:20]}")
    bitmap = next(s for s in mft_entry.streams if s.type == 0xB0)
    began = time.perf_counter()
    data = b""
    with open(r"\\.\C:", "rb", buffering=0) as raw:
        for _, lcn, count in bitmap.extents:
            raw.seek(lcn * mft.cluster)
            data += raw.read(count * mft.cluster)
    data = data[:mft.records // 8]
    print(f"  bitmap: {sum(byte.bit_count() for byte in data)} in use, "
          f"{time.perf_counter() - began:.3f} s")


def main():
    if sys.argv[1] != "system":
        assert "DEFRAGTEST" in tw.run("cmd", "/c", "vol", DRIVE).stdout
    for name in sys.argv[1:]:
        print(f"== {name}", flush=True)
        began = time.perf_counter()
        try:
            globals()[f"probe_{name}"]()
        except Exception:  # noqa: BLE001
            traceback.print_exc(file=sys.stdout)
            if sys.argv[1] != "system":
                for left in Path(f"{DRIVE}\\").iterdir():
                    if left.is_dir() and left.name not in ("System Volume Information",
                                                           "$RECYCLE.BIN"):
                        cleanup(left)
        print(f"== {name}: {time.perf_counter() - began:.0f} s", flush=True)


main()
