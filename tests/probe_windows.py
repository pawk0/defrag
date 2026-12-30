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


def mft_state():
    with volumes.open_volume(K32, DRIVE) as volume:
        mft = Mft(volume)
        return len(mft.in_use()), mft.records, (mft.zone, mft.zone_end)


def split(path, pieces=None, disk=None):
    """Bring every other cluster elsewhere. Returns the errors."""
    disk = disk or take_map()
    count = pieces or disk.file(in_map(path)).clusters
    space = disk.largest_gap()[0] + 100
    with handles(path) as move:
        return collections.Counter(move(space + vcn, vcn, 1) for vcn in range(0, count, 2))


def probe_mft():
    """Where and by how much does the MFT grow, and when exactly?"""
    for blocked in (0, 5, 0, 1):
        base = folder("mft")
        disk = take_map()
        if blocked:
            end = sum(disk.file("\\$MFT").extents[-1][1:])
            blocker = write(base / "blocker.bin", 1)
            with handles(blocker) as move:
                print("  MFT ends at", end, "blocker behind", blocked, "error",
                      move(end + blocked, 0, 1))
        # Fill the records with empty files, as that is the same and faster
        records = mft_state()[1]
        i = 0
        while mft_state()[0] < records - 24 - 12:
            (base / f"{i}").touch()
            i += 1
        print("  records", mft_state())
        for i in range(8):
            path = write(base / f"{i}.bin", 700)
            disk, before = take_map(), mft_state()
            errors = split(path, disk=disk)
            now, after = take_map(), mft_state()
            print(f"  {i}: {before} -> {after} {dict(errors)}")
            report_changes(disk, now)
        cleanup(base)
        print("  after deleting all of it:", mft_state())


def probe_list():
    """Can the list be moved, and what if it needs more than a cluster?"""
    base = folder("list")
    for pieces in 4000, 45000:
        path = write(base / f"{pieces}.bin", pieces * 2)
        disk = take_map()
        began = time.perf_counter()
        last = []
        space = disk.largest_gap()[0] + 100
        errors = collections.Counter()
        with handles(path) as move:
            for part in range(0, pieces * 2, 2000):
                errors += collections.Counter(move(space + vcn, vcn, 1)
                                              for vcn in range(part, part + 2000, 2))
                now = take_map()
                own = [f for f in now.files if "ATTRIBUTE_LIST" in f.path and path.name in f.path]
                if own and own[0].extents != last:
                    last = own[0].extents
                    print(f"    {part + 2000} extents: list {last}, {describe(path)[1]}")
        print(f"  {time.perf_counter() - began:.0f} s, errors {dict(errors)}, "
              f"in use {mft_state()}")
        report_changes(disk, now)
        lists = Path(f"{path}::$ATTRIBUTE_LIST")
        disk = take_map()
        file = disk.file(in_map(lists))
        print("  movable for us:", file.movable, file.fixed)
        target = sum(disk.largest_gap()) - 50
        with handles(lists) as move:
            print("  moving it:", move(target, 0, file.clusters))
        print("  now", take_map().file(in_map(lists)).extents, describe(path)[1])
        with handles(path) as move:
            print("  back together:", move(sum(disk.largest_gap()) - 100 - pieces * 2, 0,
                                           pieces * 2))
        print("  now", take_map().file(in_map(lists)).extents, describe(path)[1])
        path.unlink()
        flush()
        print("  after deleting it:", mft_state())
    cleanup(base)


def probe_full():
    """What if there is hardly any space for the MFT or the list?"""
    for spare in 40, 5, 2, 1:
        for what in "mft", "list":
            base = folder("full")
            path = write(base / "a.bin", 7000)
            hole = write(base / "hole.bin", 8000)
            filler = base / "filler.bin"
            if what == "mft":
                while mft_state()[0] < mft_state()[1] - 8 - 5:
                    (base / f"{mft_state()[0]}").touch()
            disk = take_map()
            size = (disk.free - 1024 - spare) * disk.cluster_size
            code = tw.run("fsutil", "file", "createnew", str(filler), str(size)).returncode
            disk = take_map()
            before = disk
            print(f"  {what}, {spare} to spare: filler {code}, {disk.free} free, "
                  f"gaps {disk.gaps()[-4:]}, {mft_state()}")
            errors = collections.Counter()
            free = disk.free
            spots = [lcn + i for lcn, count in disk.gaps() for i in range(count)]
            random.Random(1).shuffle(spots)
            old = {v + i: lcn + i for v, lcn, count in disk.file(in_map(path)).extents
                   for i in range(count)}
            with handles(path) as move:
                for vcn in range(1, 7000, 2):
                    spot = spots.pop(0)
                    error = move(spot, vcn, 1)
                    errors[error] += 1
                    if not error:
                        spots.append(old[vcn])
                    now_free = sum(count for _, count in gaps_now())
                    if now_free != free or error and errors[error] <= 2:
                        print(f"    move {vcn // 2} error {error}: {free} -> {now_free} free, "
                              f"{describe(path)[1]}, {mft_state()}")
                        free = now_free
                    if errors[error] > 20 and error:
                        break
            now = take_map()
            print(f"    {dict(errors)}, {now.free} free, {describe(path)[1]}, {mft_state()}")
            old, new = own_streams(before), own_streams(now)
            for name in old.keys() | new.keys():
                if old.get(name) != new.get(name):
                    print(f"    {name}: {str(old.get(name))[-60:]} -> {str(new.get(name))[-90:]}")
            cleanup(base)
            assert hole


def gaps_now():
    with volumes.open_volume(K32, DRIVE) as volume:
        return volumes.scan_volume(K32, volume)[0]


def probe_long_names():
    """A longer name leaves less room in the first record."""
    for name in "a", "x" * 60, "x" * 200:
        base = folder("names")
        path = write(base / f"{name}.bin", 7000)
        disk = take_map()
        space = disk.largest_gap()[0] + 100
        first = clusters = None
        errors = collections.Counter()
        with handles(path) as move:
            for vcn in range(0, 7000, 2):
                errors[move(space + vcn, vcn, 1)] += 1
                if vcn % 20 == 0:
                    records, text = describe(path)
                    if records and first is None:
                        first = vcn
                        print("   ", text)
                    if "clusters" in text and clusters is None:
                        clusters = vcn
                        print("   ", text)
                        break
        print(f"  name of {len(name) + 4}: more records from {first} pieces on, list has "
              f"clusters from {clusters} on, errors {dict(errors)}")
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
