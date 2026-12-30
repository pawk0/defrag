# pyrefly: ignore-errors
"""Temporary: why does Windows sometimes refuse a move to clusters that are free?

Has the same requirements as test_windows.py.
"""

import collections
import os
import sys
import time
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]

import pytest
import test_windows as tw

import volumes

DRIVE = tw.DRIVE
K32 = volumes.load_kernel32()
SECONDS = 60
began = time.perf_counter()
moves = 0
freed_at = {}  # {cluster: when}
last_delete = 0.0
refusals = []


def flush():
    tw.run("fsutil", "volume", "flush", DRIVE)


def is_free(lcn, count):
    """According to the bitmap, without flushing before"""
    with volumes.open_volume(K32, DRIVE) as volume:
        gaps = volumes.scan_volume(K32, volume)[0]
    return any(start <= lcn and lcn + count <= start + length for start, length in gaps)


def attempt(path, lcn, vcn, count):
    with volumes.open_volume(K32, DRIVE) as volume, volumes.open_handle(
        K32, str(path), tw.FILE_READ_ATTRIBUTES | tw.SYNCHRONIZE, tw.FILE_FLAG_BACKUP_SEMANTICS,
    ) as handle:
        data = tw.MoveFileData(handle, vcn, lcn, count)
        return volumes.device_control(K32, volume, tw.FSCTL_MOVE_FILE, data)[0]


def patient_move(path, lcn, vcn, count):
    global moves
    moves += 1
    error = attempt(path, lcn, vcn, count)
    if not error:
        return
    start = time.perf_counter()
    first = error
    states = [is_free(lcn, count)]
    looked = time.perf_counter() - start
    tries = 0
    while error and time.perf_counter() - start < 3:
        tries += 1
        error = attempt(path, lcn, vcn, count)
        if error and tries < 30:
            states.append(is_free(lcn, count))
    lasted = time.perf_counter() - start
    freed = freed_at.get(lcn)
    refusals.append((first, error, states[0]))
    print(f"  move {moves}, vcn {vcn} to {lcn}+{count}: error {first}, free in the bitmap "
          f"{states[:6]} (took {looked * 1000:.1f} ms), then error {error} after {tries} more, "
          f"{lasted * 1000:.1f} ms; target freed "
          f"{'never' if freed is None else f'{start - freed:.2f} s'} before, last deletion "
          f"{start - last_delete:.2f} s before", flush=True)


def rounds(same, delete, wait=0.0, flushes=True):
    """Split up files, as in test_mft_grows_during_moves."""
    global last_delete
    base = Path(f"{DRIVE}\\rounds")
    base.mkdir()
    with volumes.open_volume(K32, DRIVE) as volume:
        start, length = max(volumes.scan_volume(K32, volume)[0], key=lambda gap: gap[1])
    place = start + length // 2
    number = 0
    while time.perf_counter() - began < SECONDS:
        path = base / f"{number}.bin"
        with path.open("wb") as file:
            file.write(os.urandom(1400 * tw.CLUSTER))
            file.flush()
            os.fsync(file.fileno())
        if flushes:
            flush()
        time.sleep(wait)
        for vcn in range(0, 1400, 2):
            patient_move(path, place + vcn, vcn, 1)
        if delete:
            path.unlink()
            last_delete = time.perf_counter()
            for vcn in range(0, 1400, 2):
                freed_at[place + vcn] = last_delete
        if not same:
            place += 1500
        number += 1
    print(f"  {number} rounds")


def largest_middle():
    with volumes.open_volume(K32, DRIVE) as volume:
        start, length = max(volumes.scan_volume(K32, volume)[0], key=lambda gap: gap[1])
    return start + length // 2


def write(path, clusters):
    with path.open("wb") as file:
        file.write(os.urandom(clusters * tw.CLUSTER))
        file.flush()
        os.fsync(file.fileno())
    return path


def probe_minimal():
    """How little is enough for a refusal? Without any other try, 40 times each"""
    base = Path(f"{DRIVE}\\minimal")
    base.mkdir()
    place = largest_middle()
    second = write(base / "second.bin", 20)
    home = place + 100000
    for size in 1, 20, 1400:
        for how in "deleted", "moved away":
            errors = collections.Counter()
            tries = collections.Counter()
            for i in range(40):
                first = write(base / "first.bin", size)
                assert not tw.windows_move(first, place, 0, size)
                if how == "deleted":
                    first.unlink()
                else:
                    tw.windows_move(first, home, 0, size)
                error = attempt(second, place, 0, 1)
                errors[error] += 1
                n = 1
                while error and n < 1000:
                    error = attempt(second, place, 0, 1)
                    n += 1
                tries[n] += 1
                if first.exists():
                    first.unlink()
                tw.windows_move(second, home + 5000, 0, 20)
                place += 1500
                home += 1500
            print(f"  {size} clusters {how}: first answers {dict(errors)}, "
                  f"tries needed {dict(tries)}", flush=True)


def probe_suite():
    """Which moves of the tests are refused, now that they try again?"""
    once = tw.try_to_move
    log = Path("probe.log").open("w", encoding="utf-8")  # noqa: SIM115

    def try_to_move(path, lcn, vcn, count):
        global moves
        moves += 1
        error = once(path, lcn, vcn, count)
        if error:
            free = is_free(lcn, count)
            refusals.append((error, free))
            print(f"  {time.perf_counter() - began:.2f} s: {Path(path).parent.name}, vcn {vcn} "
                  f"to {lcn}+{count}: error {error}, free in the bitmap: {free}", file=log,
                  flush=True)
        return error

    tw.try_to_move = try_to_move
    results = collections.Counter()
    while time.perf_counter() - began < SECONDS:
        code = pytest.main(["-q", "--tb=short", "-p", "no:cacheprovider", tw.__file__,
                            "-k", "not made_up and not (test_map and not overwritten)"])
        results[int(code)] += 1
        for folder in Path(f"{DRIVE}\\").iterdir():
            if folder.name.startswith("test_"):
                tw.run("cmd", "/c", "rd", "/s", "/q", str(folder))
    print("  exit codes of pytest", dict(results))
    print(Path("probe.log").read_text(encoding="utf-8"))


assert "DEFRAGTEST" in tw.run("cmd", "/c", "vol", DRIVE).stdout
print(f"== {sys.argv[1]}", flush=True)
globals()[f"probe_{sys.argv[1]}"]()
print(f"== {sys.argv[1]}: {moves} moves, refused (first error, last error, free in the bitmap): "
      f"{dict(collections.Counter(refusals))}, {time.perf_counter() - began:.0f} s")
