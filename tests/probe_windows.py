# pyrefly: ignore-errors
"""Temporary: how often does the test of large moves fail?

    probe_windows.py test_windows.py|probe_old_test.py quiet|allocating|logging

Has the same requirements as test_windows.py.
"""

import collections
import contextlib
import importlib
import io
import os
import sys
import threading
import time
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]

import pytest

name, load = sys.argv[1:]
tw = importlib.import_module(name.removesuffix(".py"))
began = time.perf_counter()
results = collections.Counter()
once = tw.windows_move
base = Path(f"{tw.DRIVE}\\busy")
stop = threading.Event()
thread = None


def keep_busy():
    i = 0
    while not stop.is_set():
        if load == "allocating":
            other = base / f"other{i % 20}.bin"
            other.unlink(missing_ok=True)
            other.write_bytes(bytes(20 * tw.CLUSTER))
        else:  # Only write to clusters that a file has already, and to the log of NTFS
            with (base / "fixed.bin").open("r+b") as file:
                file.write(os.urandom(tw.CLUSTER))
                file.flush()
                os.fsync(file.fileno())
            (base / "empty").touch()
            (base / "empty").unlink()
        i += 1


def windows_move(*args):
    # Not earlier, as nothing may change while the test makes its map
    global thread
    if load != "quiet" and thread is None:
        thread = threading.Thread(target=keep_busy)
        thread.start()
    once(*args)


tw.windows_move = windows_move
assert "DEFRAGTEST" in tw.run("cmd", "/c", "vol", tw.DRIVE).stdout
while time.perf_counter() - began < 60:
    # This only ever formats what the check above has found to be the throwaway volume.
    result = tw.run("cmd", "/c", "format", tw.DRIVE, "/FS:NTFS", "/Q", "/V:DEFRAGTEST", "/Y", "/X")
    assert not result.returncode, result.stdout + result.stderr
    base.mkdir()
    (base / "fixed.bin").write_bytes(bytes(20 * tw.CLUSTER))
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = pytest.main(["-q", "--tb=short", "-p", "no:cacheprovider", tw.__file__,
                            "-k", "test_large_files"])
    if thread:
        stop.set()
        thread.join()
        stop.clear()
        thread = None
    results[int(code)] += 1
    if code:
        print("\n".join(line[:300] for line in output.getvalue().splitlines()
                        if line.startswith(("E  ", "tests"))), flush=True)
        end = 1048063 - 1000
        extents = {path.name: tw.fsutil_extents(path) for path in base.iterdir()}
        there = {name for name, own in extents.items() if any(lcn + n > end for _, lcn, n in own)}
        print(f"  at the end of the volume: {sorted(there)}")
print(f"== {name} {load}: exit codes {dict(results)}, {time.perf_counter() - began:.0f} s")
