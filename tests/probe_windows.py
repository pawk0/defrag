# ruff: noqa
# pyrefly: ignore-errors
"""Temporary: writes the files of made-up disks to a real volume as well, and compares.

Formats the drive again and again. Has the same requirements as test_windows.py.
"""

import statistics
import sys
import time
import traceback
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]

import test_windows as tw

import diskmap
import volumes
from simulator.generate import PROFILES, use

K32 = volumes.load_kernel32()


def reformat():
    assert "DEFRAGTEST" in tw.run("cmd", "/c", "vol", tw.DRIVE).stdout, "not the test drive"
    result = tw.run("format.com", tw.DRIVE, "/FS:NTFS", "/Q", "/V:DEFRAGTEST", "/Y", "/X")
    assert not result.returncode, result.stdout + result.stderr


def take_map():
    tw.run("fsutil", "volume", "flush", tw.DRIVE)
    with volumes.open_volume(K32, tw.DRIVE) as volume:
        entries = list(diskmap.read_layout(K32, volume))
        free, clusters = volumes.scan_volume(K32, volume)
    files = diskmap.list_files(entries, True)
    return diskmap.make_consistent(files, free, clusters, 4096)[0]


def describe(disk, folder, zone):
    lengths = sorted((min(sum(gap), end) - max(gap[0], start) for gap in disk.gaps()
                      for start, end in ((0, zone[0]), (zone[1], disk.clusters))
                      if min(sum(gap), end) > max(gap[0], start)), reverse=True)
    return (*tw.fragmentation(disk, folder), sum(n < 16 for n in lengths), lengths[0],
            sum(lengths[:10]))


def compare(name, seed):
    reformat()
    base = Path(f"{tw.DRIVE}\\u")
    base.mkdir()
    disk = take_map()
    for file in disk.files:
        file.fixed = "was there before"
    disk.reserved += 500  # for the MFT, which grows in the meantime
    began = time.perf_counter()
    volume = tw.RealNtfs(disk, base)
    profile = PROFILES[name]
    use(volume, profile, int(disk.clusters * profile.full), seed)
    seconds = time.perf_counter() - began
    zone = volume._whole_zone
    rows = describe(disk, "", zone), describe(take_map(), "\\u\\", zone)
    print(f"RESULT {disk.clusters} {name} {seed} {len(disk.files)} files {seconds:.0f} s | "
          f"simulated {rows[0]} | windows {rows[1]}", flush=True)
    return rows


def main():
    failed = False
    name, *seeds = sys.argv[1:]
    if name == "test":  # does it always pass? Each time on a new volume
        import os
        import subprocess
        code = Path(os.environ["CODE_DIR"])
        script = code / "tests" / "test_windows.py"
        text = script.read_text(encoding="utf-8")
        line = "    assert gaps == pytest.approx(real_gaps, rel=0.6)"
        assert line in text
        script.write_text(text.replace(line, "    with open(os.environ['GAPS_LOG'], 'a') as log:\n"
                                       "        print('GAPS', name, gaps, real_gaps, file=log)\n" + line),
                          encoding="utf-8")
        os.environ["GAPS_LOG"] = str(Path("gaps.txt").resolve())
        began = time.perf_counter()
        results = []
        while time.perf_counter() - began < 480:
            reformat()
            output = subprocess.run([sys.executable, "-m", "pytest", "-q", "tests/test_windows.py", *seeds],
                                    cwd=code, capture_output=True, encoding="utf-8", errors="replace").stdout
            results.append(output.strip().splitlines()[-1])
            print("RESULT", results[-1], flush=True)
            if "failed" in results[-1]:
                print(output[-6000:], flush=True)
        print(Path("gaps.txt").read_text() if Path("gaps.txt").exists() else "")
        return
    rows = []
    for seed in seeds:
        try:
            rows.append(compare(name, int(seed)))
        except Exception:  # noqa: BLE001
            traceback.print_exc(file=sys.stdout)
            failed = True
    for i, title in enumerate(["fragmented", "extra", "gaps", "tiny", "largest", "top 10"]):
        if rows:
            means = [statistics.mean(row[side][i] for row in rows) for side in (0, 1)]
            print(f"MEAN {name} {title}: simulated {means[0]:.0f}, windows {means[1]:.0f}")
    sys.exit(failed)


main()
