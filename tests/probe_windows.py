# pyrefly: ignore-errors
"""Temporary: how much of a file that overlaps itself does Windows move before it refuses?

    probe_windows.py DISTANCE[,DISTANCE...] quiet|busy

Has the same requirements as test_windows.py.
"""

import collections
import os
import sys
import threading
import time
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]

import test_windows as tw

DISTANCES = [int(value) for value in sys.argv[1].split(",")]
BUSY = sys.argv[2] == "busy"
SECONDS = 60
SIZE = 3000

assert "DEFRAGTEST" in tw.run("cmd", "/c", "vol", tw.DRIVE).stdout
base = Path(f"{tw.DRIVE}\\probe")
base.mkdir()
path = base / "a.bin"
path.write_bytes(os.urandom(SIZE * tw.CLUSTER))
gap, _ = max(tw.list_gaps(), key=lambda gap: gap[1])
start, elsewhere = gap + 1000, gap + 10000
stop = False


def keep_busy():
    i = 0
    while not stop:
        other = base / f"other{i % 20}.bin"
        other.unlink(missing_ok=True)
        other.write_bytes(bytes(20 * tw.CLUSTER))
        i += 1


def attempt(lcn):
    """Return (error, clusters that are in their new place, milliseconds)."""
    began = time.perf_counter()
    try:
        tw.windows_move(path, lcn, 0, SIZE)
        error = 0
    except OSError as exc:
        error = exc.winerror
    took = (time.perf_counter() - began) * 1000
    moved = sum(count for vcn, at, count in tw.fsutil_extents(path) if at == lcn + vcn)
    return error, moved, took


thread = threading.Thread(target=keep_busy)
if BUSY:
    thread.start()
results = collections.defaultdict(collections.Counter)
times = collections.defaultdict(list)
began = time.perf_counter()
while time.perf_counter() - began < SECONDS:
    for distance in DISTANCES:
        for name, lcn in [("elsewhere", elsewhere), ("back", start), (distance, start - distance)]:
            for i in range(10):
                error, moved, took = attempt(lcn)
                results[name, "again" if i else "first"][error, moved] += 1
                times[name, error, moved].append(took)
                if name == distance or not error:
                    break
stop = True
if BUSY:
    thread.join()
for key, counts in results.items():
    print(f"== {sys.argv[1:]} {key}: (error, moved): {dict(counts.most_common())}")
for key, values in times.items():
    values.sort()
    print(f"  {key}: {len(values)} times, ms: {values[0]:.0f} to {values[-1]:.0f}, "
          f"median {values[len(values) // 2]:.0f}")
