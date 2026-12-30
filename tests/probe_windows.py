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


def probe_same():
    rounds(same=True, delete=True)


def probe_same_without_flush():
    rounds(same=True, delete=True, flushes=False)


def probe_same_later():
    rounds(same=True, delete=True, wait=3)


def probe_fresh():
    rounds(same=False, delete=True)


def probe_quiet():
    rounds(same=False, delete=False)


def probe_suite():
    """The two tests with the most moves"""
    tw.windows_move = patient_move
    results = collections.Counter()
    while time.perf_counter() - began < SECONDS:
        code = pytest.main(["-q", "--tb=line", "-p", "no:cacheprovider", tw.__file__,
                            "-k", "list_of_a_file or mft_grows"])
        results[int(code)] += 1
        for name in "test_list_of_a_file_in_many_pieces", "test_mft_grows_during_moves":
            tw.run("cmd", "/c", "rd", "/s", "/q", f"{DRIVE}\\{name}")
    print("  exit codes of pytest", dict(results))


assert "DEFRAGTEST" in tw.run("cmd", "/c", "vol", DRIVE).stdout
print(f"== {sys.argv[1]}", flush=True)
globals()[f"probe_{sys.argv[1]}"]()
print(f"== {sys.argv[1]}: {moves} moves, refused (first error, last error, free in the bitmap): "
      f"{dict(collections.Counter(refusals))}, {time.perf_counter() - began:.0f} s")
