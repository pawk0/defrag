# pyrefly: ignore-errors
"""Temporary: compares the simulator with a real volume where the tests do not look.

Prints what differs instead of failing. Has the same requirements as test_windows.py.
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
from ctypes import wintypes
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]

import test_windows as tw

import diskmap
import simulate
import volumes
from simulator.disk import MoveError
from simulator.generate import PROFILES, Usage

DRIVE = tw.DRIVE
K32 = volumes.load_kernel32() if sys.platform == "win32" else None
OPEN_REPARSE_POINT = 0x00200000
extent_flags = collections.Counter()


def parse_stream(buffer, start, fields, original=diskmap.parse_stream):
    if fields[3]:
        extent_flags[struct.unpack_from("<I", buffer, start + fields[3])[0]] += 1
    return original(buffer, start, fields)


diskmap.parse_stream = parse_stream


def flush():
    tw.run("fsutil", "volume", "flush", DRIVE)


def take_map(flushed=True):
    """What diskmap.py does, but returns the disk and the number of unknown clusters."""
    if flushed:
        flush()
    with volumes.open_volume(K32, DRIVE) as volume:
        entries = list(diskmap.read_layout(K32, volume))
        free, clusters = volumes.scan_volume(K32, volume)
    files = diskmap.list_files(entries, True)
    return diskmap.make_consistent(files, free, clusters, volumes.get_cluster_size(K32, DRIVE))


def gaps_now():
    with volumes.open_volume(K32, DRIVE) as volume:
        return volumes.scan_volume(K32, volume)[0]


def is_free(gaps, lcn, count):
    return any(start <= lcn and lcn + count <= start + length for start, length in gaps)


@contextlib.contextmanager
def handles(path):
    with volumes.open_volume(K32, DRIVE) as volume, volumes.open_handle(
        K32, str(path), tw.FILE_READ_ATTRIBUTES | tw.SYNCHRONIZE,
        tw.FILE_FLAG_BACKUP_SEMANTICS | OPEN_REPARSE_POINT,
    ) as handle:
        yield volume, handle


def move(path, lcn, vcn, count):
    """Return None, or the error as text."""
    try:
        with handles(path) as (volume, handle):
            data = tw.MoveFileData(handle, vcn, lcn, count)
            error, _ = volumes.device_control(K32, volume, tw.FSCTL_MOVE_FILE, data)
    except OSError as exc:
        return f"cannot open: {exc}"
    return f"{error} {ctypes.FormatError(error)}" if error else None


def real(file):
    path = DRIVE + file.path
    return path.removesuffix("\\")


def in_map(path):
    return str(path)[len(DRIVE):]


def short(extents, most=6):
    text = " ".join(f"{vcn}@{lcn}+{count}" for vcn, lcn, count in extents[:most])
    return text + (f" ... ({len(extents)} extents)" if len(extents) > most else "")


def compare(title, simulated, other=None):
    """Print how the simulated disk differs from the real one."""
    disk = other or take_map()[0]
    a = {file.path: file.extents for file in simulated.files}
    b = {file.path: file.extents for file in disk.files}
    different = [path for path in a.keys() | b.keys() if a.get(path) != b.get(path)]
    free_a = {i for lcn, count in simulated.gaps() for i in range(lcn, lcn + count)}
    free_b = {i for lcn, count in disk.gaps() for i in range(lcn, lcn + count)}
    print(f"  {title}: {len(different)} files differ; {len(free_a - free_b)} clusters free only "
          f"in the simulation, {len(free_b - free_a)} only on Windows")
    for path in sorted(different)[:8]:
        print(f"    {path}\n      simulated {short(a.get(path, []))}\n"
              f"      windows   {short(b.get(path, []))}")
    return disk


def folder(name):
    path = Path(f"{DRIVE}\\{name}")
    path.mkdir()
    return path


def write(path, clusters, size=None):
    with path.open("wb") as file:
        file.write(os.urandom(size or clusters * tw.CLUSTER))
        file.flush()
        os.fsync(file.fileno())
    return path


def cleanup(path):
    tw.run("cmd", "/c", "rd", "/s", "/q", str(path))
    flush()


# Probes

def probe_freed_clusters():
    """Are clusters free right after what was in them has moved?"""
    base = folder("freed")
    path = write(base / "a.bin", 20)
    disk, _ = take_map()
    start = disk.file(in_map(path)).start
    target = max(disk.gaps(), key=lambda gap: gap[1])[0] + 1000
    print("  move:", move(path, target, 0, 20))
    began = time.perf_counter()
    if is_free(gaps_now(), start, 20):
        print("  bitmap shows the old place as free at once")
    else:
        while time.perf_counter() - began < 40 and not is_free(gaps_now(), start, 20):
            time.sleep(0.05)
        print(f"  bitmap shows the old place as free after {time.perf_counter() - began:.1f} s, "
              f"free then: {is_free(gaps_now(), start, 20)}")
    print("  move back at once twice:", move(path, target + 100, 0, 20), move(path, target, 0, 20))

    # A map that is made right after a file was deleted or moved, without a flush
    move(path, target + 200, 0, 20)
    disk, unknown = take_map(flushed=False)
    print(f"  map without a flush after a move: {unknown} unknown clusters, "
          f"{disk.file('(unknown)').extents if unknown else ''}")
    big = write(base / "big.bin", 5000)
    flush()
    big.unlink()
    disk, unknown = take_map(flushed=False)
    print(f"  map without a flush after deleting 5000 clusters: {unknown} unknown clusters")
    cleanup(base)


def probe_time_of_reuse():
    """How long moves take that need the clusters freed by the one before."""
    base = folder("reuse")
    path = write(base / "a.bin", 1)
    disk, _ = take_map()
    place = max(disk.gaps(), key=lambda gap: gap[1])[0] + 2000
    with handles(path) as (volume, handle):
        def go(lcn):
            data = tw.MoveFileData(handle, 0, lcn, 1)
            return volumes.device_control(K32, volume, tw.FSCTL_MOVE_FILE, data)[0]

        go(place)
        for title, targets in [
            ("fresh clusters", [place + 1 + i for i in range(400)]),
            ("clusters freed by the move before", [place + 1000 + i % 2 for i in range(400)]),
            ("fresh clusters again", [place + 2000 + i for i in range(400)]),
        ]:
            began = time.perf_counter()
            errors = collections.Counter(go(lcn) for lcn in targets)
            print(f"  {title}: {(time.perf_counter() - began) / 400 * 1000:.3f} ms per move, "
                  f"results {dict(errors)}")
    cleanup(base)


def probe_arguments():
    """Moves that name clusters which the file does not have, and other odd ones."""
    base = folder("arguments")
    path = write(base / "a.bin", 20)
    space = max(take_map()[0].gaps(), key=lambda gap: gap[1])[0] + 3000
    for title, offset, vcn, count in [
        ("no clusters", 0, 0, 0),
        ("past the end of the file", 100, 10, 20),
        ("only past the end", 200, 20, 5),
        ("far past the end", 300, 1000, 5),
        ("negative vcn", 400, -1, 5),
        ("more than the whole file", 500, 0, 1000),
    ]:
        disk, _ = take_map()
        file = disk.file(in_map(path))
        try:
            disk.move(file, space + offset, vcn, count)
            simulated = "accepted"
        except MoveError:
            simulated = "refused"
        result = move(path, space + offset, vcn, count)
        after = take_map()[0].file(in_map(path))
        print(f"  {title}: simulator {simulated}, Windows {result or 'accepted'}; "
              f"now {short(after.extents)}")
    print("  negative lcn:", move(path, -1, 0, 5))
    # A target that is only partly free
    other = write(base / "b.bin", 5)
    print("  put b:", move(other, space + 5000, 0, 5))
    before = take_map()[0].file(in_map(path)).extents
    print("  target half taken:", move(path, space + 4990, 0, 20),
          "changed" if take_map()[0].file(in_map(path)).extents != before else "nothing moved")
    cleanup(base)


def probe_places():
    """The end of the volume and the zone that is reserved for the MFT."""
    base = folder("places")
    path = write(base / "a.bin", 10)
    disk, _ = take_map()
    last = disk.gaps()[-1]
    print(f"  {disk.clusters} clusters, last gap {last}")
    print("  to the very end:", move(path, sum(last) - 10, 0, 10))
    info = tw.run("fsutil", "fsinfo", "ntfsinfo", DRIVE).stdout
    zone = [int(value, 16) for value in re.findall(r"Mft Zone \w+\s*:\s*0x([0-9a-f]+)", info,
                                                   re.IGNORECASE)]
    print("  MFT zone:", zone, "MFT:", short(disk.file("\\$MFT").extents))
    if len(zone) == 2:
        inside = [
            (max(lcn, zone[0]), min(lcn + count, zone[1])) for lcn, count in disk.gaps()
            if max(lcn, zone[0]) + 20 < min(lcn + count, zone[1])
        ]
        print("  free in the zone:", inside[:5], sum(b - a for a, b in inside), "clusters")
        for start, end in inside[:1]:
            for lcn in (start, (start + end) // 2, end - 10):
                print(f"  to {lcn} in the zone:", move(path, lcn, 0, 10))
            # Does Windows itself put files there?
            own = write(base / "own.bin", 300)
            at = take_map()[0].file(in_map(own)).start
            print(f"  Windows puts a new file at {at}, in the zone: {zone[0] <= at < zone[1]}")
            created = disk.create("\\new", 300)
            print(f"  the simulator puts it at {created.start}, in the zone: "
                  f"{zone[0] <= created.start < zone[1]}")
    cleanup(base)


def probe_huge_move():
    base = folder("huge")
    path = base / "a.bin"
    piece = os.urandom(2 ** 20)
    with path.open("wb") as file:
        for i in range(1024):
            file.write(struct.pack("<Q", i) + piece[8:])
        file.flush()
        os.fsync(file.fileno())
    digest = tw.sha256(path)
    disk, _ = take_map()
    file = disk.file(in_map(path))
    print(f"  1 GiB in {short(file.extents)}")
    gap = disk.largest_gap()
    if gap[1] >= file.clusters:
        lcn = sum(gap) - file.clusters
        began = time.perf_counter()
        error = move(path, lcn, 0, file.clusters)
        print(f"  in one move: {error or 'accepted'}, {time.perf_counter() - began:.2f} s")
        disk.move(file, lcn)
        compare("afterwards", disk)
        print("  same contents:", tw.sha256(path) == digest)
    cleanup(base)


def probe_many_fragments():
    """A list of extents that does not fit in the MFT record needs clusters as well."""
    base = folder("fragments")
    for pieces in 100, 1000, 10000:
        path = write(base / f"{pieces}.bin", pieces)
        disk, _ = take_map()
        file = disk.file(in_map(path))
        space = max(disk.gaps(), key=lambda gap: gap[1])[0] + 5000
        began = time.perf_counter()
        errors = collections.Counter()
        with handles(path) as (volume, handle):
            for vcn in range(pieces):
                lcn = space + 2 * vcn
                disk.move(file, lcn, vcn, 1)
                data = tw.MoveFileData(handle, vcn, lcn, 1)
                errors[volumes.device_control(K32, volume, tw.FSCTL_MOVE_FILE, data)[0]] += 1
        print(f"  {pieces} moves in {time.perf_counter() - began:.1f} s, errors {dict(errors)}")
        real_disk = compare(f"in {pieces} pieces", disk)
        extents = [e for e in tw.fsutil_extents(path) if e[1] < disk.clusters]
        print("  map agrees with fsutil:", extents == real_disk.file(in_map(path)).extents)
        lists = [f for f in real_disk.files if "ATTRIBUTE_LIST" in f.path]
        for own in lists[:3]:
            target = real_disk.best_gap(own.clusters)[0]
            print(f"  {own.path} fixed={own.fixed}: move {move(real(own), target, 0, own.clusters)}")
        # Back into one piece
        disk, _ = take_map()
        file = disk.file(in_map(path))
        lcn = disk.largest_gap()
        lcn = sum(lcn) - pieces
        began = time.perf_counter()
        print(f"  into one piece: {move(path, lcn, 0, pieces) or 'accepted'}, "
              f"{time.perf_counter() - began:.2f} s")
        disk.move(file, lcn)
        compare("in one piece again", disk)
    cleanup(base)


def set_ea(path, length):
    with volumes.open_handle(K32, str(path), 0x10 | tw.SYNCHRONIZE) as handle:
        name = b"PROBE"
        value = os.urandom(length)
        data = struct.pack("<IBBH", 0, 0, len(name), length) + name + b"\0" + value
        buffer = ctypes.create_string_buffer(data, len(data))
        status = (ctypes.c_void_p * 2)()
        function = ctypes.WinDLL("ntdll").NtSetEaFile
        function.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, wintypes.ULONG]
        return hex(function(handle, status, buffer, len(data)) & 0xFFFFFFFF)


def set_reparse_point(path, length):
    with volumes.open_handle(K32, str(path), 0x40000000, OPEN_REPARSE_POINT) as handle:
        data = struct.pack("<IHH", 0x00000123, length, 0) + bytes(range(16)) + os.urandom(length)
        buffer = (ctypes.c_char * len(data)).from_buffer_copy(data)
        return volumes.device_control(K32, handle, 0x000900A4, buffer)[0]


def probe_kinds_of_streams():
    """Can everything be moved that the map says can be?"""
    base = folder("kinds")
    for title, action in [
        ("ea", lambda: set_ea(write(base / "ea.bin", 1), 12000)),
        ("reparse", lambda: set_reparse_point(write(base / "reparse.bin", 1), 12000)),
        ("encrypt", lambda: tw.run("cipher", "/e", "/a",
                                   str(write(base / "encrypted.bin", 20))).stdout[-200:]),
        ("stream", lambda: Path(f"{base / 'ea.bin'}:other").write_bytes(os.urandom(40000))),
        ("not written", lambda: tw.run("fsutil", "file", "createnew", str(base / "new.bin"),
                                       str(50 * tw.CLUSTER)).stdout),
    ]:
        try:
            print(f"  make {title}: {action()!r}")
        except OSError as exc:
            print(f"  make {title}: {exc}")
    # More clusters than the size of the file needs
    path = write(base / "allocated.bin", 10)
    with volumes.open_handle(K32, str(path), 0x40000000) as handle:
        size = ctypes.c_longlong(100 * tw.CLUSTER)
        print("  allocate:", K32.SetFileInformationByHandle(
            wintypes.HANDLE(handle), 5, ctypes.byref(size), 8))
    # A large folder, whose $BITMAP has clusters of its own
    large = base / "large"
    large.mkdir()
    for i in range(int(os.environ.get("PROBE_FILES", "40000"))):
        (large / f"{i:05}{'x' * 180}").touch()
    compare_all_movable("each stream", base)
    cleanup(base)


def compare_all_movable(title, base):
    disk, _ = take_map()
    own = in_map(base) + "\\"
    outcomes = collections.Counter()
    for file in sorted(disk.files, key=lambda file: file.path):
        if not file.movable or not file.path.startswith(own):
            if not file.movable and not file.path.startswith("\\$"):
                print(f"  fixed: {file.path}: {file.fixed}")
            continue
        parts = [(0, file.clusters)]
        if file.clusters > 2:
            third = file.clusters // 3
            parts = [(third, third or 1), (0, file.clusters)]
        for vcn, count in parts:
            lcn = sum(disk.largest_gap()) - count - 7
            error = move(real(file), lcn, vcn, count)
            outcomes[error or "accepted"] += 1
            if error or "$" in file.path or outcomes.total() < 30:
                print(f"  {file.path} ({file.clusters}) from {vcn}, {count} clusters: "
                      f"{error or 'accepted'}")
            if not error:
                disk.move(file, lcn, vcn, count)
    print(f"  {title}: {dict(outcomes)}")
    compare("after moving each stream", disk)


def make_random_files(base, rng, files):
    paths = []
    for i in range(files):
        path = base / f"{i}.bin"
        paths.append(path)
        path.touch()
    for _ in range(4):  # so that they are fragmented
        for path in rng.sample(paths, len(paths)):
            with path.open("ab") as file:
                file.write(os.urandom(rng.randint(1, 12) * tw.CLUSTER - rng.randint(0, 50)))
                file.flush()
                os.fsync(file.fileno())
    for path in paths[::5]:
        path.unlink()
    sub = base / "sub"
    sub.mkdir()
    for i in range(300):
        (sub / f"{i:03} with a long name to fill the index.txt").touch()
    return paths


def probe_random_moves(full=False):
    """The same random moves in the simulator and on Windows."""
    rng = random.Random(1)
    base = folder("random")
    make_random_files(base, rng, 25)
    if full:
        fill(base, 60)
    disk, _ = take_map()
    print(f"  cluster size {disk.cluster_size}, {disk.clusters} clusters, {disk.free} free")
    own = in_map(base) + "\\"
    files = [f for f in disk.files
             if f.movable and f.path.startswith(own) and "filler" not in f.path]
    results = collections.Counter()
    examples = {}
    for _ in range(400):
        file = rng.choice(files)
        start, length = rng.choice(disk.gaps())
        vcn = rng.randrange(file.clusters)
        count = rng.randint(1, min(file.clusters - vcn, length))
        lcn = start + rng.randint(0, length - count)
        error = move(real(file), lcn, vcn, count)
        kind = "folder" if file.path.endswith("\\") else "file"
        results[kind, error or "accepted"] += 1
        if error:
            examples.setdefault((kind, error), []).append(
                f"{file.path} vcn {vcn} count {count} to {lcn}, of {file.clusters}")
            if len(examples[kind, error]) == 1:
                # Was that because of a cluster that was only just freed?
                flush()
                print(f"  after a flush: {move(real(file), lcn, vcn, count) or 'accepted'}")
                now = take_map()[0].file(file.path)
                if now.extents != file.extents:
                    disk.move(file, lcn, vcn, count)
        else:
            disk.move(file, lcn, vcn, count)
    print(f"  {dict(results)}")
    for key, texts in examples.items():
        print(f"    {key}: {texts[:6]}")
    compare("after random moves", disk)
    cleanup(base)


def fill(base, leave):
    """Take all space but a few clusters."""
    disk, _ = take_map()
    size = disk.free - leave
    number = 0
    while size > 0:
        path = base / f"filler{number}"
        result = tw.run("fsutil", "file", "createnew", str(path), str(size * tw.CLUSTER))
        if result.returncode:
            path.unlink(missing_ok=True)
            size //= 2
            continue
        number += 1
        flush()
        size = min(size, sum(count for _, count in gaps_now()) - leave)
    disk, _ = take_map()
    info = tw.run("fsutil", "fsinfo", "ntfsinfo", DRIVE).stdout
    print(f"  filled with {number} files, bitmap has {disk.free} free;",
          "; ".join(re.findall(r"(?:Free Clusters|Total Reserved|Reserved For)[^\n]*", info)))


def probe_full_volume():
    probe_random_moves(full=True)


def probe_algorithms_on_a_full_volume():
    for name in "compact", "by_folder":
        rng = random.Random(2)
        base = folder(name)
        make_random_files(base, rng, 25)
        fill(base, 40)
        disk, _ = take_map()
        own = in_map(base) + "\\"
        for file in disk.files:
            if file.movable and (not file.path.startswith(own) or "filler" in file.path):
                file.fixed = "not part of this probe"
        moves = []
        disk.on_move = lambda file, vcn, sources, lcn, moves=moves: moves.append(
            (real(file), lcn, vcn, sum(count for _, count in sources)))
        print(f"  {name}: {disk.free} free, gaps {disk.gaps()[:6]}")
        try:
            simulate.load_algorithm(name).run(disk)
        except Exception as exc:  # noqa: BLE001
            print("  simulator:", repr(exc))
        results = collections.Counter(move(*args) or "accepted" for args in moves)
        print(f"  {name}: {len(moves)} moves: {dict(results)}")
        compare(f"after {name}", disk)
        cleanup(base)


def mft_zone():
    info = tw.run("fsutil", "fsinfo", "ntfsinfo", DRIVE).stdout
    return [int(value, 16) for value in re.findall(
        r"Mft Zone \w+\s*:\s*0x([0-9a-f]+)", info, re.IGNORECASE)]


def probe_new_files():
    """Where new files go, compared with Disk.create and Disk.extend."""
    rng = random.Random(3)
    base = folder("allocation")
    paths = [write(base / f"{i}.bin", rng.choice([3, 10, 20, 40, 100])) for i in range(80)]
    disk, _ = take_map()
    zone = mft_zone()
    lcn = max((gap for gap in disk.gaps() if gap[0] + gap[1] <= zone[0]),
              key=lambda gap: gap[1])[0] + 100
    print("  zone", zone, "holes from", lcn)
    for path in paths:
        count = disk.file(in_map(path)).clusters
        assert not move(path, lcn, 0, count)
        lcn += count
    for path in paths[::2]:
        path.unlink()
    same = collections.Counter()
    for i in range(40):
        count = rng.randint(1, 60)
        path = base / f"new {i}.bin"
        path.touch()
        disk, _ = take_map()
        best = disk.create("\\guess", count)
        gaps = dict(take_map()[0].gaps())
        write(path, count)
        actual = take_map()[0].file(in_map(path)).extents
        size = next((n for g, n in gaps.items() if g <= actual[0][1] < g + n), 0)
        same["create", actual == best.extents] += 1
        if i < 12:
            print(f"  {count} clusters: simulated {short(best.extents)}, windows "
                  f"{short(actual)} (in a gap of {size})")
    for i in range(40):
        path = base / f"new {i}.bin"
        disk, _ = take_map()
        file = disk.file(in_map(path))
        before = list(file.extents)
        count = rng.randint(1, 30)
        disk.extend(file, count)
        with path.open("ab") as stream:
            stream.write(os.urandom(count * tw.CLUSTER))
            stream.flush()
            os.fsync(stream.fileno())
        actual = take_map()[0].file(in_map(path)).extents
        same["extend", actual == file.extents] += 1
        if i < 8:
            print(f"  {count} more after {short(before)}: simulated {short(file.extents)}, "
                  f"windows {short(actual)}")
    print(f"  same place: {dict(same)}")
    cleanup(base)


def probe_usage():
    """Write, extend and delete the same files as a made-up disk has, on a real volume."""
    for name, keep_open in ("busy", False), ("busy", True), ("system", False):
        base = folder("usage")
        disk, _ = take_map()
        operations = []
        create, extend, delete = disk.create, disk.extend, disk.delete
        inside = []

        def new_create(path, count, *times, create=create, inside=inside, log=operations):
            log.append(("create", path, count))
            inside.append(1)
            file = create(path, count, *times)
            inside.pop()
            return file

        def new_extend(file, count, extend=extend, inside=inside, log=operations):
            if not inside:
                log.append(("extend", file.path, count))
            extend(file, count)

        def new_delete(file, delete=delete, log=operations):
            log.append(("delete", file.path, 0))
            delete(file)

        disk.create, disk.extend, disk.delete = new_create, new_extend, new_delete
        profile = PROFILES[name]
        usage = Usage(disk, profile, random.Random(0))
        used = int(disk.clusters * min(profile.full, 0.75))
        usage.fill(used)
        while usage.files and usage.written < used * 2:
            usage.clean_up(int(used * 0.85))
            usage.fill(used)
        began = time.perf_counter()
        handles_open = {}
        failed = collections.Counter()
        zeros = bytes(tw.CLUSTER * 256)
        for kind, path, count in operations:
            target = Path(f"{base}{path}")
            try:
                if path.endswith("\\"):
                    if kind == "create":
                        target.mkdir(parents=True, exist_ok=True)
                    continue
                if kind == "delete":
                    if target in handles_open:
                        handles_open.pop(target).close()
                    target.unlink(missing_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                file = handles_open.pop(target, None) or target.open("ab")
                for at in range(0, count, 256):
                    file.write(zeros[:min(count - at, 256) * tw.CLUSTER])
                file.flush()
                if keep_open:
                    handles_open[target] = file
                    if len(handles_open) > 6:
                        handles_open.pop(next(iter(handles_open))).close()
                else:
                    os.fsync(file.fileno())
                    file.close()
            except OSError as exc:
                failed[str(exc)[:40]] += 1
        for file in handles_open.values():
            file.close()
        actual, _ = take_map()
        own = in_map(base) + "\\"
        print(f"  {name}, files {'kept open' if keep_open else 'closed after each write'}: "
              f"{len(operations)} operations in {time.perf_counter() - began:.0f} s, "
              f"failed {dict(failed)}")
        for title, which, files in [
            ("simulated", disk, [f for f in disk.files if f.movable]),
            ("windows  ", actual, [f for f in actual.files
                                   if f.movable and f.path.startswith(own)]),
        ]:
            pieces = [f.fragments for f in files if not f.path.endswith("\\")]
            gaps = which.gaps()
            print(f"    {title}: {len(pieces)} files, {sum(p > 1 for p in pieces)} fragmented, "
                  f"{sum(pieces) - len(pieces)} extra pieces, {len(gaps)} gaps, "
                  f"{sum(n < 16 for _, n in gaps)} of them under 16 clusters, "
                  f"largest {which.largest_gap()[1]}, {which.free} free")
        cleanup(base)


def probe_big_refused():
    """Is a large move that fails near its end refused as a whole?"""
    base = folder("refused")
    blocker = write(base / "blocker.bin", 1)
    path = write(base / "a.bin", 50000)
    pieces = write(base / "pieces.bin", 6000)
    disk, _ = take_map()
    space = max(disk.gaps(), key=lambda gap: gap[1])[0] + 2000
    file = disk.file(in_map(pieces))
    for vcn in range(6000):
        assert not move(pieces, space + 2 * vcn, vcn, 1)
    space += 20000
    for own, count in (path, 50000), (pieces, 6000):
        print("  blocker:", move(blocker, space + count - 5, 0, 1))
        before = take_map()[0].file(in_map(own)).extents
        result = move(own, space, 0, count)
        after, _ = take_map()
        file = after.file(in_map(own))
        moved = sum(n for _, lcn, n in file.extents if space <= lcn < space + count)
        print(f"  {count} clusters in {len(before)} extents, last ones not free: {result}; "
              f"{moved} clusters were moved anyway")
        # and with a target that ends after the volume
        end = after.clusters
        result = move(own, end - count + 5, 0, count)
        file = take_map()[0].file(in_map(own))
        moved = sum(n for _, lcn, n in file.extents if lcn >= end - count + 5)
        print(f"  past the end of the volume: {result}; {moved} clusters were moved anyway")
    cleanup(base)


def reserved():
    info = tw.run("fsutil", "fsinfo", "ntfsinfo", DRIVE).stdout
    return "; ".join(" ".join(text.split()) for text in re.findall(
        r"(?:Free Clusters|Total Reserved|Reserved For)[^\n]*", info))


def probe_reserved():
    """How much space has to be left for a move of a certain size?"""
    base = folder("reserved")
    path = write(base / "a.bin", 700)
    sizes = [1, 2, 4, 8, 16, 32, 64, 128, 256, 512]
    small = [write(base / f"release{n}.bin", n) for n in sizes]
    fill(base, 0)
    held = take_map()[0].free
    available = 0
    for i in range(len(sizes) + 1):
        if i:
            small[i - 1].unlink()
            flush()
            available += sizes[i - 1]
        disk, _ = take_map()
        home = disk.file(in_map(path)).start
        results = []
        for count in sorted({1, 2, available - 1, available, available + 1, 2 * available, 600}):
            gap = disk.largest_gap()
            if count < 1 or count > min(gap[1], 700):
                continue
            error = move(path, gap[0], 0, count)
            now = take_map()[0].file(in_map(path)).extents
            moved = sum(n for _, lcn, n in now if gap[0] <= lcn < sum(gap))
            results.append(f"{count}:{'ok' if not error else error[:3] + f'({moved} moved)'}")
            if moved:
                back = move(path, home, 0, moved)
                if back:
                    results.append(f"back:{back[:3]}")
                    break
        print(f"  {disk.free} free in the bitmap, {disk.free - held} more than when full, "
              f"largest gap {disk.largest_gap()[1]}: {' '.join(results)}")
    print("  ", reserved())
    cleanup(base)


def probe_overlap():
    """Can a file be moved by less than its size?"""
    base = folder("overlap")
    size = 3000
    path = write(base / "a.bin", size)
    disk, _ = take_map()
    place = max(disk.gaps(), key=lambda gap: gap[1])[0] + 500
    far = place + 2 * size + 100
    for shift in 1, 16, 17, 64, 100, 128, 129, 255, 256, 257, 512, 1000, 2047, 2048, 2999:
        texts = []
        for start, target in (place + shift, place), (place, place + shift):
            assert not move(path, far, 0, size)
            assert not move(path, start, 0, size)
            error = move(path, target, 0, size)
            now = take_map()[0].file(in_map(path)).extents
            moved = sum(n for vcn, lcn, n in now if lcn - vcn == target)
            texts.append(f"{error[:20] if error else 'accepted'}, {moved} of {size} moved")
        print(f"  by {shift}: down {texts[0]}; up {texts[1]}")
    # In pieces of 10, with a cluster between them. The first one is where it should be.
    assert not move(path, far, 0, size)
    for vcn in range(0, 300, 10):
        assert not move(path, place + vcn // 10 * 11, vcn, 10)
    for title, args in [("all", (place, 0, 300)), ("all but the first", (place + 10, 10, 290))]:
        error = move(path, *args)
        now = take_map()[0].file(in_map(path)).extents
        print(f"  pieces pushed together, {title}: {error or 'accepted'}; {short(now)}")
    cleanup(base)


def probe_chunks():
    """How much was moved before a move is refused?"""
    base = folder("chunks")
    blocker = write(base / "blocker.bin", 1)
    path = write(base / "a.bin", 3000)
    disk, _ = take_map()
    place = max(disk.gaps(), key=lambda gap: gap[1])[0] + 500
    assert not move(path, place, 0, 3000)
    target = place + 5000
    for offset in 0, 1, 15, 16, 17, 63, 64, 65, 127, 128, 129, 255, 256, 257, 511, 512, 513, \
            1023, 1024, 1025, 2047, 2048, 2049, 2999:
        assert not move(blocker, target + offset, 0, 1)
        error = move(path, target, 0, 3000)
        now = take_map()[0].file(in_map(path)).extents
        moved = sum(n for vcn, lcn, n in now if lcn - vcn == target)
        print(f"  target free up to {offset}: {error or 'accepted'}, {moved} moved")
        if moved:
            assert not move(path, place, 0, moved)
    cleanup(base)


def predict(disk, file, lcn, vcn, count, held):
    """What Windows should do with a move: (accepted, clusters moved). Changes the disk."""
    count = min(count, file.clusters - vcn)
    piece = 2 ** 20 // disk.cluster_size
    fresh = set()  # clusters freed by this call that need another attempt to be usable
    attempts = moved = 0
    while moved < count:
        _, _, length = next(e for e in file.extents if e[0] <= vcn + moved < e[0] + e[2])
        first = next(e[0] for e in file.extents if e[0] <= vcn + moved < e[0] + e[2])
        n = min(piece, count - moved, first + length - vcn - moved)
        target = lcn + moved
        if disk.free - held < n or not disk.is_free(target, n):
            return False, moved
        if not fresh.isdisjoint(range(target, target + n)):
            attempts += 1
            fresh.clear()
            if attempts > 10:
                return False, moved
        source = next(e[1] for e in file.extents if e[0] == first) + vcn + moved - first
        disk.move(file, target, vcn + moved, n)
        fresh.update(range(source, source + n))
        moved += n
    return True, moved


def probe_model():
    """Random moves, many of them refused by the simulator, compared with predict()."""
    rng = random.Random(4)
    base = folder("model")
    paths = [write(base / f"{i}.bin", rng.choice([5, 200, 700, 1500, 5000])) for i in range(12)]
    held = 2 ** 22 // tw.CLUSTER
    outcomes = collections.Counter()
    for i in range(350):
        if i == 250:
            fill(base, held + 300)  # little more than what Windows keeps for itself
        disk, _ = take_map()
        file = disk.file(in_map(rng.choice(paths)))
        vcn = rng.choice([0, 0, rng.randrange(file.clusters)])
        count = rng.choice([file.clusters - vcn, rng.randint(1, file.clusters - vcn)])
        kind = rng.choice(["gap", "down", "down", "anywhere", "beyond"])
        start, length = rng.choice(disk.gaps())
        lcn = start + rng.randrange(length)
        if kind == "down":
            lcn = max(file.start + vcn - rng.choice([1, 100, 255, 256, 300, 600, 1000]), 0)
        elif kind == "anywhere":
            lcn = rng.randrange(disk.clusters)
        elif kind == "beyond":
            count += rng.randint(1, 500)
        before = list(file.extents)
        try:
            copy = disk.copy()
            copy.move(copy.file(file.path), lcn, vcn, count)
            simulator = "simulator accepts"
        except MoveError:
            simulator = "simulator refuses"
        accepted, moved = predict(disk, file, lcn, vcn, count, held)
        error = move(real(file), lcn, vcn, count)
        actual = take_map()[0].file(file.path).extents
        right = (error is None) == accepted and actual == file.extents
        windows = "Windows accepts" if not error else (
            f"Windows refuses ({error[:3].strip()})" + (" after moving a part" if actual != before else ""))
        outcomes[simulator, windows, "as predicted" if right else "NOT as predicted"] += 1
        if not right:
            print(f"  {i} {kind} {short(before)} vcn {vcn} count {count} to {lcn}: predicted "
                  f"{accepted} {moved} {short(file.extents)}, Windows {error} {short(actual)}")
    for key, count in sorted(outcomes.items()):
        print(f"  {count:4} {', '.join(key)}")
    cleanup(base)


def probe_metadata():
    """When do lists of extents take clusters, and does the MFT grow?"""
    base = folder("metadata")
    path = write(base / "a.bin", 6000)
    disk, _ = take_map()
    file = disk.file(in_map(path))
    space = max(disk.gaps(), key=lambda gap: gap[1])[0] + 5000
    for vcn in range(6000):
        assert not move(path, space + 2 * vcn, vcn, 1)
        disk.move(file, space + 2 * vcn, vcn, 1)
        if vcn % 500 == 499:
            now, _ = take_map()
            lists = [f.clusters for f in now.files if "ATTRIBUTE_LIST" in f.path]
            print(f"  {vcn + 1} pieces: clusters of the list {lists}, MFT "
                  f"{now.file(chr(92) + '$MFT').clusters}")
    compare("one file in 6000 pieces", disk)
    paths = [write(base / f"many{i}.bin", 1500) for i in range(20)]
    disk, _ = take_map()
    space += 15000
    for i, path in enumerate(paths):
        file = disk.file(in_map(path))
        with handles(path) as (volume, handle):
            for vcn in range(1500):
                lcn = space + 3000 * i + 2 * vcn
                disk.move(file, lcn, vcn, 1)
                data = tw.MoveFileData(handle, vcn, lcn, 1)
                assert not volumes.device_control(K32, volume, tw.FSCTL_MOVE_FILE, data)[0]
    compare("20 files in 1500 pieces each", disk)
    cleanup(base)


def probe_journal():
    print("  ", tw.run("fsutil", "usn", "createjournal", "m=1000000", "a=100000", DRIVE).stdout)
    probe_random_moves()


def probe_wof():
    """Files compressed by compact /exe, as those of Windows can be."""
    base = folder("wof")
    path = base / "program.exe"
    path.write_bytes(b"".join(os.urandom(100) + bytes(400) for _ in range(2000)))
    flush()
    for command in ["/c", "/exe:xpress4k"], ["/c", "/f", "/exe:lzx"]:
        result = tw.run("compact", *command, str(path))
        print("  ", " ".join((result.stdout + result.stderr).split()))
    disk, _ = take_map()
    for file in disk.files:
        if file.path.startswith("\\wof"):
            lcn = max(disk.gaps(), key=lambda gap: gap[1])[0] + 500
            print(f"  {file.path} {short(file.extents)} fixed={file.fixed}: "
                  f"move {move(real(file), lcn, 0, file.clusters) or 'accepted'}")
    cleanup(base)


def probe_snapshot():
    """A volume with a shadow copy, as system drives have for restore points."""
    base = folder("snapshot")
    paths = [write(base / f"{i}.bin", 2000) for i in range(20)]
    flush()
    result = tw.run("vssadmin", "create", "shadow", f"/for={DRIVE}")
    print("  ", " ".join(result.stdout.split())[-200:])
    disk, _ = take_map()
    for file in disk.files:
        if "System Volume Information" in file.path:
            print(f"  {file.path}: {file.clusters} clusters, fixed={file.fixed}")
    enable_privilege("SeBackupPrivilege")
    for file in list(disk.files):
        if "System Volume Information" in file.path and file.movable:
            lcn = sum(disk.largest_gap()) - file.clusters - 50
            error = move(real(file), lcn, 0, file.clusters)
            print(f"  move {file.path}: {error or 'accepted'}")
    disk, _ = take_map()
    space = sum(disk.largest_gap()) - 100000
    results = collections.Counter()
    for i in range(3):
        for j, path in enumerate(paths):
            lcn = space + (i * 20 + j) * 2003 % 90000
            file = disk.file(in_map(path))
            if not disk.is_free(lcn, 2000):
                continue
            error = move(path, lcn, 0, 2000)
            results[error or "accepted"] += 1
            if not error:
                disk.move(file, lcn)
    print("  moves:", dict(results))
    compare("after moving with a snapshot", disk)


def probe_times():
    """Do moves change the times that algorithms can read?"""
    base = folder("times")
    path = write(base / "a.bin", 10)
    before, _ = take_map()
    file = before.file(in_map(path))
    time.sleep(2.1)
    print("  move:", move(path, sum(before.largest_gap()) - 100, 0, 10))
    after = take_map()[0].file(in_map(path))
    print(f"  modified {file.modified} -> {after.modified}, accessed {file.accessed} -> "
          f"{after.accessed}")
    cleanup(base)


def enable_privilege(name):
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    K32.GetCurrentProcess.restype = wintypes.HANDLE
    token = wintypes.HANDLE()
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p]
    advapi.OpenProcessToken(K32.GetCurrentProcess(), 0x28, ctypes.byref(token))
    luid = ctypes.c_longlong()
    advapi.LookupPrivilegeValueW(None, name, ctypes.byref(luid))
    state = ctypes.create_string_buffer(struct.pack("<IqI", 1, luid.value, 2), 16)
    advapi.AdjustTokenPrivileges.argtypes = [
        wintypes.HANDLE, wintypes.BOOL, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
        ctypes.c_void_p]
    advapi.AdjustTokenPrivileges(token, False, state, 0, None, None)
    print("privilege:", ctypes.get_last_error())


def system_drive():
    """Which files of a system drive could not even be opened for a move? Only reads."""
    global DRIVE
    DRIVE = "C:"
    enable_privilege("SeBackupPrivilege")
    disk, unknown = take_map(flushed=False)
    print(f"{len(disk.files)} files, {unknown} unknown clusters, extent flags {dict(extent_flags)}")
    fixed = collections.Counter(file.fixed for file in disk.files if not file.movable)
    print("fixed:", dict(fixed))
    kinds = collections.Counter(
        file.path.rpartition(":")[2] for file in disk.files if ":$" in file.path)
    print("kinds of streams:", dict(kinds.most_common(12)))
    print(tw.run("fsutil", "fsinfo", "ntfsinfo", "C:").stdout)
    for file in disk.files:
        if not file.movable and file.fixed not in ("system file", "compressed or sparse"):
            print("  fixed:", file.path, file.clusters, file.fixed)
    errors = collections.Counter()
    clusters = collections.Counter()
    examples = {}
    began = time.perf_counter()
    rng = random.Random(0)
    files = [file for file in disk.files if ":" in file.path or file.path.count(chr(92)) < 3
             or "System Volume" in file.path or file.clusters > 5000 or rng.random() < 0.03]
    print(len(files), "files chosen")
    for file in files:
        if not file.movable or file.path == "(unknown)":
            continue
        path = "\\\\?\\" + real(file)
        handle = K32.CreateFileW(
            path, tw.FILE_READ_ATTRIBUTES | tw.SYNCHRONIZE, volumes.FILE_SHARE_ALL, None,
            volumes.OPEN_EXISTING, tw.FILE_FLAG_BACKUP_SEMANTICS | OPEN_REPARSE_POINT, None)
        if handle == volumes.INVALID_HANDLE_VALUE:
            error = ctypes.get_last_error()
            errors[error] += 1
            clusters[error] += file.clusters
            examples.setdefault(error, []).append((file.path, file.clusters))
        else:
            K32.CloseHandle(handle)
    print(f"opened in {time.perf_counter() - began:.0f} s")
    for error, count in errors.most_common():
        print(f"{error} {ctypes.FormatError(error)}: {count} files, {clusters[error]} clusters")
        for example in sorted(examples[error], key=lambda e: -e[1])[:12]:
            print("   ", example)


def main():
    if sys.argv[1:] == ["system"]:
        system_drive()
        return
    if "DEFRAGTEST" not in tw.run("cmd", "/c", "vol", DRIVE).stdout:
        sys.exit("not the test drive")
    tw.CLUSTER = volumes.get_cluster_size(K32, DRIVE)
    for name in sys.argv[1:]:
        print(f"\n== {name} on {DRIVE}, {tw.CLUSTER} bytes per cluster", flush=True)
        began = time.perf_counter()
        try:
            globals()[f"probe_{name}"]()
        except Exception:  # noqa: BLE001
            traceback.print_exc(file=sys.stdout)
        print(f"  ({time.perf_counter() - began:.0f} s)", flush=True)
    print("\nextent flags:", dict(extent_flags))


main()
