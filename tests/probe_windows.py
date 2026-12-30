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


def probe_pieces():
    rng = random.Random(4)
    base = folder("pieces")
    table = {"whole": collections.Counter(), "part": collections.Counter()}
    same = collections.Counter()
    began = time.perf_counter()
    for trial in range(80):
        if time.perf_counter() - began > 240:
            break
        path = base / f"{trial}.bin"
        write_in_pieces(path, base / f"{trial} spacer.bin", rng.randint(240, 900), rng)
        with handles(path) as move:
            for step in range(6):
                before = starts(path)
                disk = take()
                file = disk.file(in_map(path))
                size = file.clusters
                if step == 0 and trial < 3:
                    counts = [sum(s <= v < e for v, _, _ in file.extents)
                              for s, e in zip(before, [*before[1:], size])]
                    print(f"    {len(file.extents)} pieces, in the records: {counts}, "
                          f"guess {records.pack(file.extents, records.room_for_extents(1024, 5), records.room_for_extents(1024))[:9]}, real {before[:9]}")
                gap = disk.largest_gap()[0]
                # Look for a move about which the two ways of the simulator disagree
                for attempt in range(60):
                    lcn = gap + rng.randint(0, 5000)
                    vcn, count = 0, size
                    if trial % 3:
                        vcn = rng.randrange(size)
                        count = rng.randint(1, min(700, size - vcn))
                    results = {}
                    for how in "fast", "in pieces":
                        copy = disk.copy()
                        own = copy.file(in_map(path))
                        own.records = before[:]
                        if how == "in pieces":
                            copy._records_to_spare = lambda: False
                        copy.move(own, lcn, vcn, count)
                        results[how] = own.records
                    if results["fast"] != results["in pieces"]:
                        break
                error = move(lcn, vcn, count)
                after = starts(path)
                kind = "part" if trial % 3 else "whole"
                table[kind][error, len(after) - len(results["fast"]),
                            len(after) - len(results["in pieces"])] += 1
                for how, own in results.items():
                    same[kind, how, results["fast"] != results["in pieces"]] += own == after
                if kind == "whole":
                    break
        path.unlink()
        (base / f"{trial} spacer.bin").unlink()
        flush()
    for kind, counts in table.items():
        print(f"  {kind}: (error, Windows minus fast, Windows minus in pieces): {dict(counts)}")
    print("  same VCNs (kind, way, the two disagree):", dict(same))
    cleanup(base)


# 2 and 3: what leaves the first record when it is full

def probe_base():
    for case in range(6):
        base = folder("base")
        path = write(base / "x.bin", 3000)
        other = write(Path(f"{path}:s"), 3000)
        disk = take()
        start, length = disk.largest_gap()
        target = start + length // 3
        plan = [[(other, 0)], [(path, 75), (other, 0)], [(other, 75), (path, 0)],
                [(path, 40), (other, 40), (path, 0)], [(path, 40), (other, 40), (other, 0)],
                [(path, 60), (other, 30), (other, 0)]][case]
        print(f"  case {case}: {[(str(own)[-5:], count) for own, count in plan]}")
        done = collections.Counter()
        last = None
        with handles(path) as first, handles(other) as second:
            for own, count in plan:
                for i in range(count or 1100):
                    vcn = 2 * done[own]
                    if vcn >= 3000:
                        break
                    done[own] += 1
                    error = (first if own == path else second)(
                        target + vcn + (4000 if own == other else 0), vcn, 1)
                    if error:
                        print("    error", error)
                    state, others = parts(path)
                    now = ([(a.kind, a.name, a.resident) for a in state], len(others))
                    if now != last and len(others) < 26:
                        shape = collections.Counter(
                            (hex(a.kind), a.name, a.runs if len(others) < 4 else "") for o in others for a in o)
                        print(f"    {done[path]}+{done[other]}: used {used_bytes(path)}, first "
                              f"{[(hex(a.kind), a.name, a.resident, a.length, a.runs) for a in state if a.kind > 0x10]}, "
                              f"further {dict(shape)}")
                    last = now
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
    for direction in "back", "forward":
        base = folder("zone")
        print(" ", direction)
        disk = show_zone("at first")
        extents = disk.file(records.MFT).extents
        highest = max(lcn + count for _, lcn, count in extents)
        blocker = write(base / "blocker.bin", 3000)
        with handles(blocker) as move:
            print("    blocker", move(sum(extents[-1][1:]), 0, 3000))
        room = write(base / "room.bin", 3000)
        disk = take()
        gap = [g for g in disk.gaps() if g[1] >= 4000
               and (g[0] + 3000 < extents[0][1] if direction == "back" else sum(g) > highest + 24000)]
        print("    room", gap[:1], end=" ")
        if gap:
            with handles(room) as move:
                print(move(gap[0][0] if direction == "back" else sum(gap[-1]) - 3500, 0, 3000))
        filler = base / "filler.bin"
        filler.touch()
        for i in range(5):
            (base / f"new{i}").touch()
        small = base / "small"
        small.mkdir()
        i = 0
        while free_records() > 2:
            (small / f"{i}").touch()
            i += 1
        print("    free", leave_free(filler, disk.reserved + 5))
        room.unlink()
        remount()
        show_zone("before it grows")
        for i in range(40):
            (small / f"more {i}").touch()
        show_zone("after")
        filler.unlink()
        flush()
        show_zone("with free space")
        remount()
        disk = show_zone("mounted again")
        for i in range(5):
            set_size(base / f"new{i}", 200)
        now = take()
        print("    new files at", [now.file(in_map(base / f"new{i}")).extents for i in range(5)])
        volume = ntfs.Ntfs(disk)
        print("    simulator", [volume.create(f"\\new{i}", 200).extents for i in range(5)])
        cleanup(base)
        remount()


def probe_gaps():
    for repeat in range(3):
        base = folder("gaps")
        rng = random.Random(repeat)
        sizes = list(range(1, 151))
        rng.shuffle(sizes)
        lcn = 98304 + 50
        doomed = []
        for size in sizes:
            for name, count in (f"g{size}", size), (f"s{size}", 1):
                path = write(base / name, count)
                with handles(path) as move:
                    error = move(lcn, 0, count)
                    if error:  # perhaps it is there itself
                        move(70000, 0, count)
                        error = move(lcn, 0, count)
                    if error:
                        print("    error", error, lcn, count)
                lcn += count
            doomed.append(base / f"g{size}")
        files = [base / f"new{i}" for i in range(40)]
        for path in files:
            path.touch()
        filler = base / "filler.bin"
        filler.touch()
        disk = take()
        print("  free", leave_free(filler, disk.reserved))
        rest = take().gaps()
        for path in doomed:
            path.unlink()
        remount()
        disk = take()
        gaps = disk.gaps()
        known = ntfs.Ntfs(disk)._known
        print(f"  {len(gaps)} gaps, before that {rest[:5]} {len(rest)}; simulator knows {len(list(known))}: "
              f"{sorted(count for _, count in known)[:5]}...")
        wanted = [1, 1, sum(count for _, count in known) - 2] + [100] * 25 + [1] * 12
        print("    sizes", wanted, "available", disk.available)
        results = {}
        for path, count in zip(files, wanted):
            try:
                set_size(path, count)
            except OSError as exc:
                print("    ", path.name, exc)
        now = take()

        def gap_sizes(extents):
            found = [next((g[1] for g in gaps if g[0] <= e[1] < sum(g)), 0) for e in extents]
            return found if len(found) < 5 else f"{len(found)} from {min(found)} to {max(found)}"
        results["Windows"] = [gap_sizes(now.file(in_map(path)).extents)
                              if in_map(path) in now._files else None for path in files]
        for how in "all gaps", "64 for each page":
            volume = ntfs.Ntfs(disk.copy())
            if how != "all gaps":
                more = volume._look_for_more

                def capped(volume=volume, more=more):
                    more()
                    pages, kept = collections.Counter(), []
                    for gap in sorted(volume._known, key=lambda g: -g[1]):
                        pages[gap[0] // ntfs.PAGE] += 1
                        if pages[gap[0] // ntfs.PAGE] <= 64:
                            kept.append(gap)
                    volume._known = Gaps(sorted(kept))
                volume._look_for_more = capped
            results[how] = [gap_sizes(volume.create(f"\\n{i}", count).extents)
                            for i, count in enumerate(wanted)]
        for how, own in results.items():
            print(f"    {how}: {own}")
        print("    gaps left", sorted(count for _, count in now.gaps())[:12])
        cleanup(base)
        remount()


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
    print(tw.run("fltmc", "instances").stdout)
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
