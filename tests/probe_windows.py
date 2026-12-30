# pyrefly: ignore-errors
"""Temporary: records where NTFS puts the files of made-up disks, to compare it with Disk.

Formats the drive again and again. Has the same requirements as test_windows.py.
"""

import base64
import ctypes
import gzip
import json
import lzma
import msvcrt
import os
import random
import struct
import sys
import textwrap
import time
import traceback
from ctypes import wintypes
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]

import test_windows as tw

import diskmap
import volumes
from simulator.generate import PROFILES, Usage

DRIVE = tw.DRIVE
K32 = volumes.load_kernel32()
GET_POINTERS = 0x00090073
OUT = Path("traces")


def check_label():
    assert "DEFRAGTEST" in tw.run("cmd", "/c", "vol", DRIVE).stdout, "not the test drive"


def reformat():
    check_label()
    result = tw.run("format.com", DRIVE, "/FS:NTFS", "/Q", "/V:DEFRAGTEST", "/Y", "/X")
    assert not result.returncode, result.stdout + result.stderr


def flush():
    tw.run("fsutil", "volume", "flush", DRIVE)


def take_map():
    flush()
    with volumes.open_volume(K32, DRIVE) as volume:
        entries = list(diskmap.read_layout(K32, volume))
        free, clusters = volumes.scan_volume(K32, volume)
    files = diskmap.list_files(entries, True)
    return diskmap.make_consistent(files, free, clusters, volumes.get_cluster_size(K32, DRIVE))[0]


def volume_data(volume):
    out = ctypes.create_string_buffer(96)
    error, _ = volumes.device_control(
        K32, volume, volumes.FSCTL_GET_NTFS_VOLUME_DATA, (ctypes.c_char * 0)(), out)
    assert not error
    fields = struct.unpack("<5q4I5q", out.raw)
    return {"clusters": fields[2], "free": fields[3], "reserved": fields[4],
            "mft_valid": fields[9], "zone": fields[12:14]}


def extents_of(fd):
    """Return [[lcn, count], ...] of an open file."""
    handle = msvcrt.get_osfhandle(fd)
    result, vcn = [], 0
    out = ctypes.create_string_buffer(65536)
    while True:
        error, _ = volumes.device_control(
            K32, handle, GET_POINTERS, ctypes.c_longlong(vcn), out)
        if error == 38:
            return result
        assert error in (0, volumes.ERROR_MORE_DATA), error
        count, vcn = struct.unpack_from("<I4xq", out)
        for next_vcn, lcn in struct.iter_unpack("<qq", out.raw[16:16 + 16 * count]):
            result.append([lcn, next_vcn - vcn])
            vcn = next_vcn
        if not error:
            return result


def bitmap(volume):
    return b"".join(piece[2] for piece in volumes.read_bitmap(K32, volume))


def runs_of(value, base):
    """Return [[first, count], ...] for the set bits in a number."""
    runs = []
    while value:
        skip = (value & -value).bit_length() - 1
        value >>= skip
        length = (~value & (value + 1)).bit_length() - 1
        runs.append([base + skip, length])
        value >>= length
        base += skip + length
    return runs


def changes(old, new):
    """Return (runs that were taken, runs that were freed)."""
    if old == new:
        return [], []
    a, b = int.from_bytes(old, "little"), int.from_bytes(new, "little")
    return runs_of(b & ~a, 0), runs_of(a & ~b, 0)


def operations_of(name, disk, seed, most_full):
    """Return the operations of a made-up disk."""
    log, inside = [], []
    create, extend, delete = disk.create, disk.extend, disk.delete

    def new_create(path, count, *times):
        log.append(("create", path, count))
        inside.append(1)
        file = create(path, count, *times)
        inside.pop()
        return file

    def new_extend(file, count):
        if not inside:
            log.append(("extend", file.path, count))
        extend(file, count)

    def new_delete(file):
        log.append(("delete", file.path, 0))
        delete(file)

    disk.create, disk.extend, disk.delete = new_create, new_extend, new_delete
    profile = PROFILES[name]
    usage = Usage(disk, profile, random.Random(seed))
    used = int(disk.clusters * min(profile.full, most_full))
    usage.fill(used)
    while usage.files and usage.written < used * (1 + profile.turnover):
        log.append(("clean", "", 0))
        usage.clean_up(int(used * 0.85))
        log.append(("cleaned", "", 0))
        usage.fill(used)
    return log


def set_end(fd, size):
    """Change the size like most programs do. os.ftruncate writes zeros instead."""
    handle = msvcrt.get_osfhandle(fd)
    assert K32.SetFilePointerEx(wintypes.HANDLE(handle), ctypes.c_longlong(size), None, 0)
    assert K32.SetEndOfFile(wintypes.HANDLE(handle))


def write(fd, count, style):
    size = count * tw.CLUSTER
    start = os.fstat(fd).st_size
    if style in ("setend", "prealloc"):
        set_end(fd, start + size)
        if style == "setend":
            return
    os.lseek(fd, start, os.SEEK_SET)
    step = {"chunks4": 4096, "chunks64": 65536}.get(style, size)
    block = bytes(step)
    for at in range(0, size, step):
        os.write(fd, block[:size - at])
    if style == "fsync":
        os.fsync(fd)


def holes_log(seed, files=400, largest=64):
    """Return operations that make holes and then write files, again and again."""
    rng = random.Random(seed)
    log, names, number = [], [], 0
    for count in files, 60, 60, 60:
        for _ in range(count):
            number += 1
            names.append(f"\\{number}.bin")
            log.append(("create", names[-1], rng.randint(1, largest)))
        log.append(("clean", "", 0))
        rng.shuffle(names)
        for _ in range(files // 2 if count == files else 60):
            log.append(("delete", names.pop(), 0))
        log.append(("cleaned", "", 0))
    return log


def record(name, style, settle, seed=0, observe=True, seconds=6):
    reformat()
    base = Path(f"{DRIVE}\\u")
    base.mkdir()
    disk = take_map()
    if name == "holes":
        log = holes_log(seed)
    else:
        log = operations_of(name, disk.copy(), seed, 0.97)
    title = f"{disk.clusters}-{name}-{style}-{settle}-{seed}{'' if observe else '-blind'}"
    began = time.perf_counter()
    failed = 0
    volume_context = volumes.open_volume(K32, DRIVE)
    volume = volume_context.__enter__()
    out = gzip.open(OUT / f"{title}.jsonl.gz", "wt", encoding="ascii")

    def put(entry):
        out.write(json.dumps(entry, separators=(",", ":")) + "\n")

    put({**volume_data(volume), "files": [
        [file.path, [extent[1:] for extent in file.extents], file.fixed]
        for file in disk.files]})
    last = bitmap(volume)
    for kind, path, count in log:
        target = Path(f"{base}{path}")
        opened = closed = []
        zone = 0
        try:
            if kind == "cleaned":
                if settle in ("flush", "remount"):
                    flush()
                if settle == "sleep":
                    time.sleep(seconds)
                if settle == "remount":
                    volume_context.__exit__(None, None, None)
                    result = tw.run("fsutil", "volume", "dismount", DRIVE)
                    assert not result.returncode, result.stdout + result.stderr
                    check_label()
                    volume_context = volumes.open_volume(K32, DRIVE)
                    volume = volume_context.__enter__()
                zone = volume_data(volume)["zone"]
            elif kind == "clean":
                pass
            elif path.endswith("\\"):
                if kind == "create":
                    target.mkdir(parents=True, exist_ok=True)
            elif kind == "delete":
                target.unlink()
            elif style == "copy" and kind == "create":
                template = Path("template.bin")
                with template.open("wb") as file:
                    file.truncate(count * tw.CLUSTER)
                assert K32.CopyFileW(str(template), str(target), True)
            else:
                flags = os.O_RDWR | os.O_BINARY
                if kind == "create":
                    flags |= os.O_CREAT | os.O_EXCL
                fd = os.open(target, flags)
                try:
                    write(fd, count, style)
                    if observe:
                        opened = extents_of(fd)
                finally:
                    os.close(fd)
            if observe and kind in ("create", "extend") and not path.endswith("\\"):
                fd = os.open(target, os.O_RDONLY | os.O_BINARY)
                closed = extents_of(fd)
                os.close(fd)
        except OSError as exc:
            failed += 1
            if failed < 5:
                print("   ", kind, path, count, exc)
        taken = freed = []
        if observe:
            now = bitmap(volume)
            taken, freed = changes(last, now)
            last = now
        put([kind, path, count, opened if opened != closed else 0, closed, taken, freed,
             round(time.perf_counter() - began, 3), zone])
    seconds = time.perf_counter() - began
    after = take_map()
    put({**volume_data(volume), "files": [
        [file.path, [extent[1:] for extent in file.extents], file.fixed]
        for file in after.files]})
    out.close()
    volume_context.__exit__(None, None, None)
    pieces = [file.fragments for file in after.files
              if file.movable and not file.path.endswith("\\") and file.path.startswith("\\u\\")]
    print(f"{title}: {len(log)} operations in {seconds:.0f} s, {failed} failed; {len(pieces)} "
          f"files, {sum(p > 1 for p in pieces)} fragmented, {sum(pieces) - len(pieces)} extra "
          f"pieces, {len(after.gaps())} gaps, largest {after.largest_gap()[1]}, "
          f"{after.free} free", flush=True)


CASES = {
    "holes1": [("holes", "once", settle) for settle in ("none", "flush", "sleep", "remount")],
    "holes2": [("holes", "chunks4", settle) for settle in ("none", "flush", "sleep", "remount")],
    "holes3": [("holes", "setend", settle) for settle in ("none", "flush", "sleep", "remount")]
              + [("holes", "copy", "remount"), ("holes", "prealloc", "remount")],
    "usage1": [("system", "once", "remount"), ("busy", "once", "remount"),
               ("system", "chunks4", "remount"), ("busy", "chunks4", "remount")],
    "usage2": [("system", "setend", "remount"), ("busy", "setend", "remount"),
               ("system", "copy", "remount"), ("busy", "chunks64", "remount")],
    "usage3": [("system", "chunks4", "remount", 0, False), ("busy", "chunks4", "remount", 0, False),
               ("system", "once", "remount", 0, False), ("busy", "once", "remount", 0, False),
               ("full", "chunks4", "remount"), ("media", "chunks4", "remount")],
    "usage4": [("system", "once", "sleep"), ("busy", "chunks4", "sleep")],
    "large": [("holes", "once", "remount"), ("holes", "chunks4", "remount"),
              ("holes", "chunks4", "sleep")],
}


def main():
    check_label()
    OUT.mkdir(exist_ok=True)
    failed = False
    for case in CASES[sys.argv[1]]:
        try:
            record(*case)
        except Exception:  # noqa: BLE001
            traceback.print_exc(file=sys.stdout)
            failed = True
    for path in sorted(OUT.iterdir()):
        text = base64.b64encode(lzma.compress(gzip.decompress(path.read_bytes()), preset=9))
        print("TRACE", path.name, *textwrap.wrap(text.decode(), 8000), "END", sep="\n")
    sys.exit(failed)


main()
