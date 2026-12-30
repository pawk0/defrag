# pyrefly: ignore-errors
"""Temporary: how often do the Windows tests fail on a new volume?

    probe_windows.py test_windows.py|probe_old_test.py mft|blocked|all

Has the same requirements as test_windows.py.
"""

import collections
import contextlib
import importlib
import io
import sys
import time
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]

import pytest

name, what = sys.argv[1:]
tw = importlib.import_module(name.removesuffix(".py"))
SECONDS = 100 if what == "all" else 60
began = time.perf_counter()
results = collections.Counter()
once = tw.windows_move
refused = []


def windows_move(path, lcn, vcn, count):
    try:
        once(path, lcn, vcn, count)
    except OSError as exc:
        if Path(path).parent.name.startswith("test_mft_grows"):
            refused.append((vcn, exc.winerror))
        raise


def block(clusters):
    """Put a file directly behind the MFT."""
    k32 = tw.volumes.load_kernel32()
    path = Path(f"{tw.DRIVE}\\blocker.bin")
    path.write_bytes(bytes(tw.CLUSTER * clusters))
    lines = tw.run("fsutil", "file", "queryextents", f"{tw.DRIVE}\\$MFT").stdout
    assert k32
    disk = make_map()
    end = sum(disk.file("\\$MFT").extents[-1][1:])
    assert disk.is_free(end, clusters), lines
    once(path, end, 0, clusters)


def make_map():
    path = Path("probe.map.gz")
    path.unlink(missing_ok=True)
    tw.run("fsutil", "volume", "flush", tw.DRIVE)
    result = tw.run(sys.executable, str(tw.MAP_SCRIPT), tw.DRIVE, str(path), "--names")
    assert not result.returncode, result.stdout + result.stderr
    return tw.read_map(path)


tw.windows_move = windows_move
assert "DEFRAGTEST" in tw.run("cmd", "/c", "vol", tw.DRIVE).stdout
while time.perf_counter() - began < SECONDS:
    # This only ever formats what the check above has found to be the throwaway volume.
    result = tw.run("cmd", "/c", "format", tw.DRIVE, "/FS:NTFS", "/Q", "/V:DEFRAGTEST", "/Y", "/X")
    assert not result.returncode, result.stdout + result.stderr
    if what == "blocked":
        block(1)
    refused.clear()
    args = [] if what == "all" else ["-k", "list_of_a_file or mft_grows"]
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = pytest.main(["-q", "--tb=short", "-p", "no:cacheprovider", tw.__file__, *args])
    results[int(code), bool(refused)] += 1
    print(f"  exit code {int(code)}, refused in the MFT test: {refused[:3]}"
          f"{f' and {len(refused) - 3} more' if len(refused) > 3 else ''}", flush=True)
    if code:
        print(output.getvalue()[-2500:], flush=True)
print(f"== {name} {what}: (exit code, any move refused in the MFT test): {dict(results)}, "
      f"{time.perf_counter() - began:.0f} s")
