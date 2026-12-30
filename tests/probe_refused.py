# ruff: noqa
# pyrefly: ignore-errors
"""Temporary: checks on Windows what a review of the simulator claims.

Has the same requirements as test_windows.py.
"""

import collections
import contextlib
import ctypes
import os
import random
import struct
import sys
import time
import traceback
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]

import test_windows as tw

import diskmap
import volumes
from simulator import ntfs, records
from simulator.disk import Disk, MoveError
from simulator.runs import Gaps

DRIVE = tw.DRIVE
K32 = volumes.load_kernel32() if sys.platform == "win32" else None
GET_RECORD = 0x00090068
LIST = records.LIST


# Looking at NTFS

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


@contextlib.contextmanager
def open_mft(drive=DRIVE):
    with volumes.open_volume(K32, drive) as volume:
        yield Mft(volume)


Attribute = collections.namedtuple("Attribute", "kind name resident length content runs first")


def attributes(data):
    """Yield what is in a record; content is in bytes, of the runs if it has clusters."""
    offset, = struct.unpack_from("<H", data, 0x14)
    while offset + 8 <= len(data):
        kind, length = struct.unpack_from("<II", data, offset)
        if kind == 0xFFFFFFFF or not length:
            return
        name_length, name_offset = data[offset + 9], struct.unpack_from("<H", data, offset + 10)[0]
        name = data[offset + name_offset:offset + name_offset + 2 * name_length].decode("utf-16-le")
        if data[offset + 8]:
            first, _, start = struct.unpack_from("<qqH", data, offset + 16)
            position = offset + start
            runs = 0
            while data[position]:
                position += 1 + (data[position] & 15) + (data[position] >> 4)
                runs += 1
            yield Attribute(kind, name, False, length, position + 1 - offset - start, runs, first)
        else:
            content, = struct.unpack_from("<I", data, offset + 16)
            yield Attribute(kind, name, True, length, content, 0, 0)
        offset += length


def number_of(path):
    return os.stat(path).st_ino & diskmap.RECORD_MASK


def list_state(path):
    """Return "none", "resident" or "clusters". Cheap."""
    with open_mft() as mft:
        _, data = mft.record(number_of(path))
        for attribute in attributes(data):
            if attribute.kind == 0x20:
                return "resident" if attribute.resident else "clusters"
    return "none"


def parts(path):
    """Return ([attributes of the first record], [[attributes], ...] of the further ones)."""
    with open_mft() as mft:
        base = number_of(path)
        others = [number for number, first in mft.in_use().items() if first == base]
        return (list(attributes(mft.record(base)[1])),
                [list(attributes(mft.record(number)[1])) for number in sorted(others)])


def starts(path, name=""):
    """Return File.records of a file, as they really are."""
    _, others = parts(path)
    return sorted(a.first for own in others for a in own
                  if a.kind == 0x80 and a.name == name and not a.resident)


def used_bytes(path):
    with open_mft() as mft:
        return struct.unpack_from("<I", mft.record(number_of(path))[1], 0x18)[0]


def free_records():
    with open_mft() as mft:
        return mft.records - 24 - sum(number >= 24 for number in mft.in_use())


def flush():
    tw.run("fsutil", "volume", "flush", DRIVE)


def remount():
    flush()
    result = tw.run("fsutil", "volume", "dismount", DRIVE)
    assert result.returncode == 0, result.stdout + result.stderr


def take(names=True):
    """Return the Disk that diskmap.py would save."""
    with volumes.open_volume(K32, DRIVE) as volume:
        entries = list(diskmap.read_layout(K32, volume))
        free, clusters = volumes.scan_volume(K32, volume)
        mft = Mft(volume)
        usable = mft.records - 24 - sum(number >= 24 for number in mft.in_use())
    disk = diskmap.make_consistent(
        diskmap.list_files(entries, names), free, clusters, mft.cluster)[0]
    return Disk(clusters, disk.files, mft.cluster, mft.reserved, mft.record_size, max(usable, 0))


def free_now():
    with volumes.open_volume(K32, DRIVE) as volume:
        return sum(count for _, count in volumes.scan_volume(K32, volume)[0])


def in_map(path):
    return str(path)[len(DRIVE):]


# Changing the volume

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
    with open(path, "wb") as file:
        file.write(os.urandom(clusters * volumes.get_cluster_size(K32, DRIVE)))
        file.flush()
        os.fsync(file.fileno())
    return path


def set_size(path, clusters):
    """Change the size without writing anything."""
    import msvcrt
    with open(path, "r+b", buffering=0) as stream:
        handle = tw.wintypes.HANDLE(msvcrt.get_osfhandle(stream.fileno()))
        size = ctypes.c_longlong(clusters * volumes.get_cluster_size(K32, DRIVE))
        if not (K32.SetFilePointerEx(handle, size, None, 0) and K32.SetEndOfFile(handle)):
            raise ctypes.WinError(ctypes.get_last_error())


def leave_free(filler, wanted):
    """Make a file so large that this many clusters are free. Returns how many are."""
    for _ in range(12):
        flush()
        free = free_now()
        if free == wanted:
            break
        size = filler.stat().st_size // volumes.get_cluster_size(K32, DRIVE)
        set_size(filler, max(size + free - wanted, 0))
    return free


def cleanup(path):
    tw.run("cmd", "/c", "rd", "/s", "/q", str(path))
    flush()


def simulate_attempts(disk, path, attempts):
    """Return [(attempt, what happened in the simulator), ...]"""
    file = disk.file(in_map(path))
    events = []
    disk.on_take = lambda own, vcn, lcn, count: events.append(
        (i, f"{own.path[-20:]} takes {count} at {lcn}, free {disk.free}"))
    refused = 0
    for i, (lcn, vcn) in enumerate(attempts):
        try:
            disk.move(file, lcn, vcn, 1)
        except MoveError as exc:
            refused += 1
            if refused <= 2:
                events.append((i, f"refused, {str(exc)[-75:]}, free {disk.free}"))
    return events, refused


# 1: the list and the space that Windows keeps

def space_case(fill_mft, spare):
    base = folder("space")
    path = write(base / "a.bin", 7000)
    filler = base / "filler.bin"
    filler.touch()
    small = base / "small"
    small.mkdir()
    disk = take()
    start, length = disk.largest_gap()
    target = start + length // 2
    vcn = 1
    with handles(path) as move:
        while len(parts(path)[1]) < 21 and vcn < 6000:
            for _ in range(5):
                move(target + vcn, vcn, 1)
                vcn += 2
    if fill_mft:
        print("    first", leave_free(filler, disk.reserved + spare + 60), free_records())
        i = 0
        while free_records() > 0:
            (small / f"{i}").touch()
            i += 1
    free = leave_free(filler, disk.reserved + spare)
    disk = take()
    file = disk.file(in_map(path))
    file.records = starts(path)
    print(f"  spare {spare}, MFT full {fill_mft}: free {free}, reserved {disk.reserved}, available "
          f"{disk.available}, {len(file.records)} further records, list {list_state(path)}, "
          f"free records {disk.free_records}")
    spots = [lcn + i for lcn, count in disk.gaps() for i in range(count)]
    random.Random(1).shuffle(spots)
    old = {v + i: lcn + i for v, lcn, count in file.extents for i in range(count)}
    attempts, errors, after, lowest = [], collections.Counter(), 0, free
    with handles(path) as move:
        for vcn in range(vcn, 7000, 2):
            spot = spots.pop(0)
            error = move(spot, vcn, 1)
            attempts.append((spot, vcn))
            errors[error] += 1
            if not error:
                spots.append(old[vcn])
            now = free_now()
            lowest = min(lowest, now)
            if now != free or (error and errors[error] <= 2):
                print(f"    attempt {len(attempts) - 1}: error {error}, free {free} -> {now}, "
                      f"list {list_state(path)}, {len(parts(path)[1])} further, "
                      f"free records {free_records()}")
                free = now
            after += list_state(path) == "clusters"
            if errors[112] > 15 or after > 40:
                break
    now = take()
    print(f"    Windows: {dict(errors)}, lowest free {lowest} (reserved {disk.reserved}), "
          f"$MFT {disk.file(records.MFT).clusters} -> {now.file(records.MFT).clusters}, list "
          f"{[f.extents for f in now.files if f.path == in_map(path) + LIST]}, "
          f"{len(starts(path))} further")
    events, refused = simulate_attempts(disk, path, attempts)
    print(f"    simulator: {refused} of {len(attempts)} refused, free {disk.free}, "
          f"{len(file.records)} further, {events[:6]}")
    cleanup(base)


def probe_space():
    with open_mft() as mft:
        step = 256 * mft.record_size // mft.cluster
        print("  cluster", mft.cluster, "MFT step", step)
        small = mft.cluster < 4096
    for spare in (1, 2, 3, 1) if small else (1,):
        space_case(False, spare)
    for spare in step, step + 1, step, step + 2, step - 1, step:
        try:
            space_case(True, spare)
        except Exception:
            traceback.print_exc(file=sys.stdout)
            cleanup(Path(f"{DRIVE}\\space"))


# 3: several streams

def summary(path):
    base, others = parts(path)
    held = [sorted({a.name for a in own if a.kind == 0x80}) for own in others]
    lists = [(a.resident, a.content) for a in base if a.kind == 0x20]
    disk = take()
    size = [f.clusters for f in disk.files if f.path == in_map(path) + LIST]
    kinds = collections.Counter(hex(a.kind) for own in others for a in own)
    return (f"{len(others)} further {dict(collections.Counter(map(str, held)))} {dict(kinds)}, "
            f"first record has {[(hex(a.kind), a.name, a.resident, a.length, a.runs) for a in base]}, "
            f"list (resident, bytes) {lists}, clusters of the list {size}")


def list_bytes_of(path):
    """Read the list itself, if it has clusters."""
    disk = take()
    own = disk._files.get(in_map(path) + LIST)
    if not own:
        return None
    data = volumes.read_clusters(DRIVE, own.extents, disk.cluster_size)
    offset = 0
    entries = []
    while offset + 26 <= len(data):
        kind, length = struct.unpack_from("<IH", data, offset)
        if not length or kind in (0, 0xFFFFFFFF):
            break
        entries.append((hex(kind), length))
        offset += length
    return offset, dict(collections.Counter(entries))


# 4: do moves of many pieces need more records than their result?

def write_in_pieces(path, spacer, pieces, rng):
    """Append to two files in turns, so that the records of both are filled one by one."""
    for own in path, spacer:
        own.touch()
    for _ in range(pieces):
        for own in path, spacer:
            with open(own, "ab", buffering=0) as file:
                file.write(bytes(4096 * rng.choice([1, 1, 2, 3])))
    flush()


OLD_ROOM, OLD_SPLIT = records.room_for_extents, records.split


def new_split(extents, room):
    size = records.extents_size(extents)
    if len(extents) == 1 or size <= room:
        return None
    total = 1
    for i, run in enumerate(records.run_sizes(extents)):
        total += run
        if total > size // 2 and i:
            return extents[i][0]
    return extents[-1][0]


@contextlib.contextmanager
def model(first, further, split):
    """Change how much room the simulator assumes."""
    records.room_for_extents = lambda size, name=None: OLD_ROOM(size, name) + (
        further if name is None else first)
    records.split = split
    try:
        yield
    finally:
        records.room_for_extents, records.split = OLD_ROOM, OLD_SPLIT


MODELS = {"now": (0, 0, OLD_SPLIT), "further -8": (0, -8, new_split), "both -8": (-8, -8, new_split)}


def probe_pieces():
    rng = random.Random(4)
    base = folder("pieces")
    table = collections.defaultdict(collections.Counter)
    began = time.perf_counter()
    for trial in range(200):
        if time.perf_counter() - began > 200:
            break
        path = base / f"{trial}.bin"
        write_in_pieces(path, base / f"{trial} spacer.bin", rng.randint(100, 900), rng)
        with handles(path) as move:
            for step in range(6):
                before = starts(path)
                disk = take()
                size = disk.file(in_map(path)).clusters
                lcn = disk.largest_gap()[0] + rng.randint(0, 5000)
                vcn, count = 0, size
                if trial % 3:
                    vcn = rng.randrange(size)
                    count = rng.randint(1, min(700, size - vcn))
                results = {}
                for name, assumed in MODELS.items():
                    for how in "fast", "in pieces":
                        copy = disk.copy()
                        own = copy.file(in_map(path))
                        own.records = before[:]
                        if how == "in pieces":
                            copy._records_to_spare = lambda: False
                        with model(*assumed):
                            copy.move(own, lcn, vcn, count)
                        results[name, how] = own.records
                error = move(lcn, vcn, count)
                after = starts(path)
                kind = "part" if trial % 3 else "whole"
                if error:
                    table[kind, "errors"][error] += 1
                    continue
                for how, own in results.items():
                    table[kind, *how][len(after) - len(own), own == after] += 1
                if kind == "whole":
                    break
        path.unlink()
        (base / f"{trial} spacer.bin").unlink()
        flush()
    for key, counts in sorted(table.items()):
        print(f"  {key}: (Windows minus simulator, same VCNs): {dict(counts)}")
    cleanup(base)


def probe_room():
    """How many bytes of extents fit exactly, and where is a record split?"""
    rng = random.Random(9)
    base = folder("room")
    fits, too_much = collections.defaultdict(int), collections.defaultdict(lambda: 10 ** 9)
    halves = collections.Counter()
    began = time.perf_counter()
    for trial in range(60):
        if time.perf_counter() - began > 200:
            break
        name = "abcdefghijklmnopqrstuvwxyz0123456789"[:rng.randint(1, 30)]
        path = write(base / name, 4000)
        disk = take()
        file = disk.file(in_map(path))
        start, length = disk.largest_gap()
        spots = {}
        real = []
        with handles(path) as move:
            for _ in range(500):
                vcn = rng.randrange(4000)
                lcn = start + rng.choice([40, 3000, 60000]) + rng.randrange(20000)
                if not disk.is_free(lcn, 1):
                    continue
                if move(lcn, vcn, 1):
                    break
                disk.move(file, lcn, vcn, 1)
                now = starts(path)
                sizes = {}
                for s, e in zip(now or [0], [*now[1:], 10 ** 9]):
                    own = Disk._extents_in_record(file, [s, e], 0) if e < 10 ** 9 else (
                        Disk._extents_in_record(file, [s], 0))
                    size = records.extents_size(own)
                    where = "further" if now else f"first, room {OLD_ROOM(1024, len(name))}"
                    fits[where] = max(fits[where], size)
                if len(now) > len(real):
                    new = [v for v in now if v not in real]
                    if not real:
                        size = records.extents_size(file.extents)
                        where = f"first, room {OLD_ROOM(1024, len(name))}"
                        too_much[where] = min(too_much[where], size)
                        if len(now) == 2:
                            new = [v for v in now if v]
                    for v in new:
                        if not v:
                            continue
                        i = now.index(v)
                        s, e = now[i - 1], now[i + 1] if i + 1 < len(now) else file.clusters
                        both = [x for x in Disk._extents_in_record(file, [s, e], 0)] if i + 1 < len(now) else (
                            Disk._extents_in_record(file, [s], 0))
                        size = records.extents_size(both)
                        too_much["further"] = min(too_much["further"], size)
                        halves["half of what there is", new_split(both, 100) == v] += 1
                        halves["half of the room", OLD_SPLIT(both, 896) == v if size > 896 else None] += 1
                real = now
        same = take().file(in_map(path)).extents == file.extents
        if not same:
            print("    not the same extents")
        path.unlink()
        flush()
    for where in sorted(fits):
        print(f"  {where}: up to {fits[where]} bytes fit, {too_much[where]} did not")
    print("  split at", dict(halves))
    # The bytes in the records themselves
    cleanup(base)


# 6: the zone behind the MFT, and which gaps are known after the first ones are used up

def show_zone(when):
    with open_mft() as mft:
        zone = mft.zone, mft.zone_end
    disk = take()
    print(f"    {when}: zone {zone[0]}-{zone[1]}, $MFT {disk.file(records.MFT).extents}, "
          f"simulator {ntfs.Ntfs(disk)._whole_zone}, {disk.free} free")
    return disk


def probe_zone():
    base = folder("zone")
    small = base / "small"
    small.mkdir()
    made = 0
    show_zone("at first")
    for trial in range(8):
        path = write(base / f"{trial}.bin", 1400)
        blocker = write(base / f"blocker{trial}.bin", 2)
        end = sum(take().file(records.MFT).extents[-1][1:])
        with handles(blocker) as move:
            blocked = move(end, 0, 2)
        while free_records() > 1:
            (small / f"{made}").touch()
            made += 1
        disk = take()
        gaps = [g for g in disk.gaps() if g[1] > 5000]
        lcn = gaps[0][0] + 1000 if trial % 2 else sum(gaps[-1]) - 4000
        with handles(path) as move:
            for vcn in range(0, 1400, 2):
                move(lcn + vcn, vcn, 1)
                with open_mft() as mft:
                    if mft.valid > disk.file(records.MFT).clusters * mft.cluster:
                        break
        print(f"  {trial}: blocked {blocked}, moving to {lcn}")
        show_zone("after")
        remount()
        disk = show_zone("mounted again")
        new = [base / f"new{trial} {i}" for i in range(4)]
        for own in new:
            own.touch()
        volume = ntfs.Ntfs(disk)
        for own in new:
            set_size(own, 300)
        now = take()
        print("    new files at", [now.file(in_map(own)).extents for own in new])
        print("    simulator   ", [volume.create(f"\\new{i}", 300).extents for i in range(4)])
    cleanup(base)


# 7: maps

def streams_of(path):
    with volumes.open_volume(K32, DRIVE) as volume:
        return [s.identifier for entry in diskmap.read_layout(K32, volume)
                if entry.record == number_of(path) for s in entry.streams]


def set_backing(path, algorithm):
    """FSCTL_SET_EXTERNAL_BACKING with WOF_EXTERNAL_INFO and FILE_PROVIDER_EXTERNAL_INFO_V1"""
    request = struct.pack("<5I", 1, 2, 1, algorithm, 0)
    data = (ctypes.c_char * len(request)).from_buffer_copy(request)
    with volumes.open_handle(K32, str(path), 0x80000000 | 0x40000000) as handle:
        return volumes.device_control(K32, handle, 0x0009030C, data)[0]


def probe_map():
    seen = {}
    original = diskmap.parse_stream

    def spy(buffer, start, fields):
        stream = original(buffer, start, fields)
        header = None
        if fields[3]:
            offset = start + fields[3] + diskmap.EXTENT_ENTRY.size
            header = diskmap.EXTENTS_HEADER.unpack_from(buffer, offset)
            if header[0]:
                header += (diskmap.EXTENT.unpack_from(buffer, offset + diskmap.EXTENTS_HEADER.size),)
        seen.setdefault(len(seen), (stream, header))
        return stream
    diskmap.parse_stream = spy

    def show(path):
        seen.clear()
        with volumes.open_volume(K32, DRIVE) as volume:
            entries = list(diskmap.read_layout(K32, volume))
        own = {id(s): header for s, header in seen.values()}
        paths = diskmap.Paths(entries, True)
        for entry in entries:
            if entry.record == number_of(path):
                for s in entry.streams:
                    print(f"    {s.identifier!r} 0x{s.type:x} flags {s.flags:#x} attributes "
                          f"{s.attribute_flags:#x} (extents, StartingVcn, first NextVcn+Lcn) {own[id(s)]}, "
                          f"holes {s.has_holes}, fixed {diskmap.why_fixed(paths, entry.record, s)}, "
                          f"{s.extents[:3]}")

    base = folder("map")
    print("  attach", tw.run("fltmc", "attach", "Wof", DRIVE).stdout.strip())
    for kind in "xpress4k", "lzx":
        path = base / f"{kind}.exe"
        data = b"".join(b"%d compressible " % (i // 9) for i in range(200_000))
        path.write_bytes(data)
        result = tw.run("compact", "/c", f"/exe:{kind}", str(path))
        flush()
        print(f"  compact /exe:{kind}", result.returncode, " / ".join(result.stdout.split("\n")), result.stderr)
        if ":WofCompressedData" not in str(streams_of(path)):
            print("  external backing: error", set_backing(path, 0 if kind == "xpress4k" else 1))
            flush()
        show(path)
        disk = take()
        for name in str(path), f"{path}:WofCompressedData":
            own = disk._files.get(in_map(name))
            try:
                with handles(name) as move:
                    count = own.clusters if own else 5
                    error = move(disk.largest_gap()[0] + 20000, 0, count)
                    print(f"    moving {name[-24:]} ({own}): error {error}")
            except OSError as exc:
                print(f"    opening {name[-24:]}: {exc}")
            now = take()._files.get(in_map(name))
            print("      now", now, "unchanged:", path.read_bytes() == data)
    cleanup(base)


# 4: everything that is needed to find the rule, for replaying it elsewhere

def dump(kind, name, extents, begins, moves):
    import json
    print("TRACE", json.dumps([kind, name, extents, begins], separators=(",", ":")))
    for at in range(0, len(moves), 60):
        print("MOVES", json.dumps(moves[at:at + 60], separators=(",", ":")))


def probe_trace():
    rng = random.Random(11)
    base = folder("trace")
    began = time.perf_counter()
    for trial in range(48):
        if time.perf_counter() - began > 240:
            break
        kind = ("random", "by hand", "whole", "random parts")[trial % 4]
        path = base / f"{trial}.bin"
        if kind.startswith("random"):
            write(path, 5000)
        else:
            write_in_pieces(path, base / f"{trial} spacer.bin", rng.randint(250, 900), rng)
        disk = take()
        file = disk.file(in_map(path))
        extents = file.extents[:]
        begins = last = starts(path)
        start = disk.largest_gap()[0]
        moves = []
        with handles(path) as move:
            if kind == "whole":
                plan = [(start + 20, 0, file.clusters)]
            elif kind == "by hand":
                plan = [(start + 20 + vcn, vcn, count) for vcn, _, count in extents]
            else:
                plan = []
                for _ in range(700):
                    count = 1 if kind == "random" else rng.choice([1, 1, 2, 5, 40])
                    plan.append((start + rng.choice([20, 3000, 90000]) + rng.randrange(25000),
                                 rng.randrange(5000 - count), count))
            for lcn, vcn, count in plan:
                error = move(lcn, vcn, count)
                now = starts(path)
                moves.append([lcn, vcn, count, error] + ([now] if now != last else []))
                last = now
        dump(kind, path.name, extents, begins, moves)
        with open_mft() as mft:
            used = [(struct.unpack_from("<I", mft.record(number)[1], 0x18)[0],
                     [(a.first, a.length, a.content, a.runs) for a in attributes(mft.record(number)[1])])
                    for number, first in mft.in_use().items() if first == number_of(path)]
        print("USED", used[:8])
        print("END", take().file(in_map(path)).extents == [] or len(take().file(in_map(path)).extents))
        path.unlink()
        with contextlib.suppress(FileNotFoundError):
            (base / f"{trial} spacer.bin").unlink()
        flush()
    cleanup(base)


# 2 and 3: is the size of the first record what the layout says? C: is only read.

def probe_system():
    sizes = {}
    original = diskmap.parse_stream

    def spy(buffer, start, fields):
        stream = original(buffer, start, fields)
        stream.size = fields[5]
        return stream
    diskmap.parse_stream = spy
    differences = collections.Counter()
    examples = collections.defaultdict(list)
    checked = 0

    def up(value):
        return -(-value // 8) * 8
    with volumes.open_volume(K32, "C:") as volume:
        mft = Mft(volume)
        for position, entry in enumerate(diskmap.read_layout(K32, volume)):
            if position % 5 or entry.record < 24:
                continue
            number, data = mft.record(entry.record)
            if number != entry.record:
                continue
            real = list(attributes(data))
            if any(a.kind == 0x20 for a in real):
                continue
            size = 56 + 8
            odd = []
            for _, name, _ in entry.names:
                size += up(24 + 66 + 2 * len(name))
            for s in entry.streams:
                if s.type in (0x30,):
                    continue
                name = (s.identifier + "::").split(":")[1]
                named = up(2 * len(name))
                if s.extents or s.has_holes:
                    head = 72 if s.attribute_flags & diskmap.COMPRESSED_OR_SPARSE else 64
                    size += head + named + up(records.extents_size(s.extents))
                else:
                    size += up(24 + named + s.size)
                odd.append((hex(s.type), len(name), s.size, len(s.extents), s.attribute_flags))
            used = struct.unpack_from("<I", data, 0x18)[0]
            checked += 1
            difference = used - size
            differences[difference] += 1
            if difference and len(examples[difference]) < 2:
                examples[difference].append((used, size, [len(n[1]) for n in entry.names], odd,
                                             [(hex(a.kind), a.resident, a.length, a.content) for a in real]))
    print(f"  {checked} records checked, real minus computed: {differences.most_common(12)}")
    for difference, _ in differences.most_common(9):
        for example in examples[difference]:
            print("   ", difference, example)


def probe_refused():
    """Do refused moves change the records? The same moves, with refused ones in between."""
    for trial in range(12):
        kind = ("none", "in use", "just freed")[trial % 3]
        base = folder("refused")
        path = write(base / "a.bin", 5000)
        blocker = write(base / "blocker.bin", 1)
        freed = write(base / "freed.bin", 3000)
        disk = take()
        file = disk.file(in_map(path))
        extents = file.extents[:]
        used = disk.file(in_map(blocker)).start
        waiting = disk.file(in_map(freed)).start
        target = disk.largest_gap()[0] + 40_000 + 137 * (trial // 3)
        if kind == "just freed":
            freed.unlink()
        errors = collections.Counter()
        moves = []
        last = []
        with handles(path) as move:
            for vcn in range(0, 5000, 2):
                if kind != "none":
                    errors[move(used if kind == "in use" else waiting + vcn // 2, vcn, 1)] += 1
                    if kind == "just freed" and not errors[5]:
                        moves.append([waiting + vcn // 2, vcn, 1, 0])
                error = move(target + vcn, vcn, 1)
                now = starts(path)
                moves.append([target + vcn, vcn, 1, error] + ([now] if now != last else []))
                last = now
        print("REFUSED", kind, dict(errors))
        dump("random", f"{kind} {trial}", extents, [], moves)
        cleanup(base)


def main():
    if sys.argv[1] != "system":
        assert "DEFRAGTEST" in tw.run("cmd", "/c", "vol", DRIVE).stdout
    for name in sys.argv[1:]:
        print(f"== {name}", flush=True)
        began = time.perf_counter()
        try:
            globals()[f"probe_{name}"]()
        except Exception:
            traceback.print_exc(file=sys.stdout)
        print(f"== {name}: {time.perf_counter() - began:.0f} s", flush=True)


if __name__ == "__main__":
    main()
