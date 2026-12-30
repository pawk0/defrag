"""Runs diskmap.py on a real NTFS volume, and carries out moves of the simulator there.

Fills, fragments and rearranges the volume, so it only runs on a drive that is
named in DEFRAG_TEST_DRIVE and labelled DEFRAGTEST. Needs an elevated prompt. File
locations are checked with fsutil rather than with diskmap.py itself.
"""

import ctypes
import hashlib
import os
import random
import re
import shutil
import subprocess
import sys
import time
from contextlib import suppress
from ctypes import wintypes
from itertools import islice
from pathlib import Path

import pytest

import simulate
import volumes
from simulator.disk import MoveError, merge_extents
from simulator.generate import PROFILES, use
from simulator.maps import read_map
from simulator.ntfs import Ntfs
from simulator.records import LIST, MFT, extents_in_record, extents_size

if sys.platform == "win32":
    import msvcrt

DRIVE = os.environ.get("DEFRAG_TEST_DRIVE", "")
MAP_SCRIPT = Path(__file__).resolve().parent.parent / "diskmap.py"
CLUSTER = 4096

FILE_READ_ATTRIBUTES = 0x80
SYNCHRONIZE = 0x100000
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000  # needed to open directories
FSCTL_MOVE_FILE = 0x00090074

pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or not DRIVE, reason="needs DEFRAG_TEST_DRIVE on Windows",
)


def run(*command):
    return subprocess.run(
        command, capture_output=True, check=False, encoding="utf-8", errors="replace",
    )


class MoveFileData(ctypes.Structure):
    """MOVE_FILE_DATA"""

    _fields_ = [
        ("FileHandle", wintypes.HANDLE),
        ("StartingVcn", ctypes.c_longlong),
        ("StartingLcn", ctypes.c_longlong),
        ("ClusterCount", wintypes.DWORD),
    ]


def windows_move(path, lcn, vcn, count):
    """Move part of a file, as the simulator does with Disk.move."""
    k32 = volumes.load_kernel32()
    with volumes.open_volume(k32, DRIVE) as volume, volumes.open_handle(
        k32, str(path), FILE_READ_ATTRIBUTES | SYNCHRONIZE, FILE_FLAG_BACKUP_SEMANTICS,
    ) as handle:
        data = MoveFileData(handle, vcn, lcn, count)
        error, _ = volumes.device_control(k32, volume, FSCTL_MOVE_FILE, data)
        if error:
            raise ctypes.WinError(error)


def create_files(folder, numbers):
    """Create empty files, which only need records in the MFT."""
    for number in numbers:
        try:
            (folder / f"{number}").touch()
        except OSError:  # happened once in thousands of times, perhaps as the MFT was growing
            time.sleep(0.2)
            (folder / f"{number}").touch()


def patient_move(path, lcn, vcn, count):
    """Move part of a file to clusters that may have belonged to another one until just now.

    Windows can refuse those for a moment, although they are free in the bitmap.
    """
    for _ in range(10):
        with suppress(PermissionError):
            return windows_move(path, lcn, vcn, count)
        time.sleep(0.2)
    return windows_move(path, lcn, vcn, count)


def remount():
    """Mount the test drive again, so that nothing is waiting to be freed any more."""
    run("fsutil", "volume", "flush", DRIVE)
    result = run("fsutil", "volume", "dismount", DRIVE)
    assert result.returncode == 0, result.stdout + result.stderr


def sha256(path):
    """Files are compared by hash, as pytest is very slow to show how large ones differ."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fsutil_extents(path):
    """Return [(vcn, lcn, clusters), ...] according to Windows."""
    result = run("fsutil", "file", "queryextents", str(path))
    assert result.returncode == 0, result.stdout + result.stderr
    return [
        tuple(int(value, 16) for value in match)[0::2] + (int(match[1], 16),)
        for match in re.findall(
            r"VCN: 0x([0-9a-f]+)\s+Clusters: 0x([0-9a-f]+)\s+LCN: 0x([0-9a-f]+)",
            result.stdout, re.IGNORECASE,
        )
    ]


def assert_at(path, lcn, clusters):
    assert fsutil_extents(path) == [(0, lcn, clusters)]


def list_gaps():
    """Return [(first cluster, cluster count), ...] according to the volume bitmap."""
    # Freed clusters become available once the volume is flushed.
    run("fsutil", "volume", "flush", DRIVE)
    k32 = volumes.load_kernel32()
    with volumes.open_volume(k32, DRIVE) as volume:
        return volumes.scan_volume(k32, volume)[0]


class Workspace:
    """A folder on the test drive and the files that a test puts there."""

    def __init__(self, folder):
        self.dir = folder
        self.hashes = {}  # of the files whose contents must not change

    def write(self, name, clusters):
        path = self.dir / name
        data = os.urandom(clusters * CLUSTER)
        with path.open("wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        self.hashes[path] = hashlib.sha256(data).hexdigest()
        return path

    def make_gap(self, clusters):
        """Make a gap that has a file on both sides."""
        left = self.write("left \u0416.bin", 50)
        middle = self.write("middle.bin", clusters)
        right = self.write("right.bin", 50)
        # Windows chooses where new files go, so put them next to each other.
        start, _ = max(list_gaps(), key=lambda gap: gap[1])
        lcn = start
        for path, size in (left, 50), (middle, clusters), (right, 50):
            windows_move(path, lcn, 0, size)
            assert_at(path, lcn, size)
            lcn += size
        middle.unlink()
        del self.hashes[middle]
        assert (start + 50, clusters) in list_gaps()

    def make_fragmented(self, name, pieces=5, clusters=10):
        path, other = self.dir / name, self.dir / "spacer.bin"
        data = b""
        for _ in range(pieces):
            for target in (path, other):
                piece = os.urandom(clusters * CLUSTER)
                with target.open("ab") as file:
                    file.write(piece)
                    file.flush()
                    os.fsync(file.fileno())
                if target == path:
                    data += piece
        self.hashes[path] = hashlib.sha256(data).hexdigest()
        assert len(fsutil_extents(path)) > 1, "file is not fragmented"
        return path

    def spare_records(self, count=400):
        """Make sure that the MFT has free records, so that it does not grow during moves.

        NTFS often puts it right where the next move should go.
        """
        folder = self.dir / "spare"
        folder.mkdir()
        create_files(folder, range(count))
        shutil.rmtree(folder)

    def remove(self, path):
        """Check and delete a file, so that its tiny gaps are not left for the next test."""
        assert sha256(path) == self.hashes.pop(path)
        path.unlink()
        run("fsutil", "volume", "flush", DRIVE)
        time.sleep(1)  # see patient_move


@pytest.fixture(scope="module", autouse=True)
def check_label():
    if "DEFRAGTEST" not in run("cmd", "/c", "vol", DRIVE).stdout:
        raise RuntimeError(f"{DRIVE} is not labelled DEFRAGTEST, refusing to touch it")


@pytest.fixture
def work(request):
    """A folder named after the test, whose files are checked for damage at the end."""
    workspace = Workspace(Path(f"{DRIVE}\\{request.node.name}"))
    workspace.dir.mkdir()
    yield workspace
    for path, digest in workspace.hashes.items():
        if path.exists():
            assert sha256(path) == digest, path


@pytest.fixture
def map_disk(tmp_path):
    """Return a function that maps the test drive and returns the disk and the output."""

    def make(*args):
        path = tmp_path / f"{len(list(tmp_path.iterdir()))}.map.gz"
        run("fsutil", "volume", "flush", DRIVE)
        result = run(sys.executable, str(MAP_SCRIPT), DRIVE, str(path), *args)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "unknown" not in result.stdout  # nothing else uses this drive
        disk = read_map(path)
        # This is in a path if Windows did not tell the name of a folder.
        assert not any("(record" in file.path for file in disk.files)
        return disk, result.stdout

    return make


def path_in_map(path):
    return str(path)[len(DRIVE):]


def test_map(work, map_disk):
    work.make_gap(200)
    fragmented = work.make_fragmented("Fragmented \u0416.bin")
    with Path(f"{fragmented}:stream").open("wb") as stream:
        stream.write(os.urandom(3 * CLUSTER))
    folder = work.dir / "folder"
    folder.mkdir()
    for i in range(100):  # enough for an index with clusters of its own
        (folder / f"{i:03} with a long name to fill the index.txt").touch()
    compressed = work.dir / "compressed.bin"
    compressed.write_bytes(b"abcd" * CLUSTER * 16)
    assert run("compact", "/c", str(compressed)).returncode == 0
    sparse = work.dir / "sparse.bin"
    sparse.touch()
    assert run("fsutil", "sparse", "setflag", str(sparse)).returncode == 0
    with sparse.open("r+b") as file:
        file.seek(100 * CLUSTER)
        file.write(os.urandom(CLUSTER))
    without_holes = work.write("without holes.bin", 10)
    assert run("fsutil", "sparse", "setflag", str(without_holes)).returncode == 0
    (work.dir / "small.txt").write_text("fits in the MFT")
    os.link(fragmented, folder / "another name")

    disk, output = map_disk("--names")
    assert "contains file names" in output
    assert disk.cluster_size == CLUSTER
    info = run("fsutil", "fsinfo", "ntfsinfo", DRIVE).stdout
    reserved = re.search(r"Total Reserved Clusters\s*:\s*([\d,]+)", info)
    assert reserved and disk.reserved == int(reserved[1].replace(",", "")) > 0
    assert re.search(rf"Bytes Per FileRecord Segment\s*:\s*{disk.record_size}\b", info)
    for i in range(10):
        (folder / f"{i}").touch()
    assert map_disk()[0].free_records == disk.free_records - 10
    for i in range(10):
        (folder / f"{i}").unlink()
    disk, _ = map_disk("--names")
    assert disk.gaps() == list_gaps()
    paths = [path for path in work.dir.iterdir() if path.is_file() and path.name != "small.txt"]
    assert len(paths) == 7
    for path in paths:
        # fsutil lists holes with a location that does not exist.
        expected = [extent for extent in fsutil_extents(path) if extent[1] < disk.clusters]
        names = {path_in_map(path)}
        if path == fragmented:
            names.add(path_in_map(folder / "another name"))
        file, = [file for file in disk.files if file.path in names]
        assert file.extents == expected
        assert file.modified == int(path.stat().st_mtime)
        assert file.movable == (path not in (compressed, sparse, without_holes)), file.fixed
    index = disk.file(path_in_map(folder) + "\\")
    assert index.extents == fsutil_extents(folder)
    assert index.movable
    streams = [file for file in disk.files if file.path.endswith(":stream")]
    assert [stream.clusters for stream in streams] == [3]
    assert not any("small.txt" in file.path for file in disk.files)
    for name in ("$MFT", "$LogFile", "$Bitmap", "$Boot"):
        assert disk.file(f"\\{name}").fixed == "system file"

    hidden, output = map_disk()
    assert "replaced by numbers" in output
    assert hidden.gaps() == disk.gaps()
    assert sorted(file.extents for file in hidden.files) == sorted(
        file.extents for file in disk.files)
    for file in hidden.files:
        assert not re.search("fragmented|folder|stream|long name|compressed", file.path,
                             re.IGNORECASE)


def test_map_is_not_overwritten(tmp_path):
    path = tmp_path / "precious.map.gz"
    path.write_text("precious")
    result = run(sys.executable, str(MAP_SCRIPT), DRIVE, str(path))
    assert result.returncode == 1
    assert "already exists" in result.stderr
    assert path.read_text() == "precious"


@pytest.mark.parametrize("name", simulate.algorithm_names())
def test_windows_moves_files_like_the_simulator(work, map_disk, name):
    work.make_gap(30)
    for i in range(3):
        work.make_fragmented(f"fragmented {i}.bin", pieces=3 + i, clusters=7)
        work.write(f"{i}.bin", 20)
    (work.dir / "middle").mkdir()
    for i in range(40):  # so that the folder has an index with clusters of its own
        (work.dir / "middle" / f"{i:03} with a long name to fill the index.txt").touch()

    disk, _ = map_disk("--names")
    own = path_in_map(work.dir) + "\\"
    for file in disk.files:
        if not file.path.startswith(own) and file.movable:
            file.fixed = "not part of this test"
    moves = []
    disk.on_move = lambda file, vcn, sources, lcn: moves.append(
        (file.path, lcn, vcn, sum(count for _, count in sources)))
    simulate.load_algorithm(name).run(disk)
    assert moves

    for path, *move in moves:
        windows_move(Path(DRIVE + path), *move)
    after, _ = map_disk("--names")
    assert {file.path: file.extents for file in after.files if file.path.startswith(own)} == {
        file.path: file.extents for file in disk.files if file.path.startswith(own)}
    assert after.free_records == disk.free_records
    assert after.file(MFT).extents == disk.file(MFT).extents


def test_windows_refuses_the_same_moves_as_the_simulator(work, map_disk):
    path = work.write("a.bin", 20)
    other = work.write("b.bin", 20)
    disk, _ = map_disk("--names")
    file = disk.file(path_in_map(path))
    start = file.start
    for lcn, vcn, count in [
        (disk.file(path_in_map(other)).start, 0, 20),  # onto another file
        (start + 1, 0, 20),  # onto itself
        (start, 0, 20),  # to where it is already
        (disk.clusters - 10, 0, 20),  # past the end of the volume
    ]:
        with pytest.raises(MoveError):
            disk.move(file, lcn, vcn, count)
        with pytest.raises(OSError, match="WinError"):
            windows_move(path, lcn, vcn, count)
    assert_at(path, start, 20)


def move_on_both(disk, path, lcn, vcn=0, count=None):
    """Make a move in the simulator and on Windows, and compare what becomes of the file.

    Returns whether it was accepted. Even if not, a part of the file may have been moved.
    """
    file = disk.file(path_in_map(path))
    count = file.clusters - vcn if count is None else count
    simulated = windows = None
    try:
        disk.move(file, lcn, vcn, count)
    except MoveError as exc:
        simulated = exc
    try:
        windows_move(path, lcn, vcn, count)
    except OSError as exc:
        windows = exc
    assert bool(simulated) == bool(windows), (simulated, windows)
    assert file.extents == merge_extents(fsutil_extents(path)), (simulated, windows)
    return not windows


def test_large_files_are_moved_in_pieces(work, map_disk):
    path = work.write("a.bin", 3000)
    fragmented = work.make_fragmented("fragmented.bin", pieces=4, clusters=300)
    blocker = work.write("blocker.bin", 1)
    disk, _ = map_disk("--names")
    gap, length = disk.largest_gap()
    start, elsewhere = gap + 1000, gap + 10000
    assert length > 100000
    for distance, accepted in [
        (100, False),
        (255, False),
        (512, True),
        (1000, True),
        (-300, False),
        (-2999, False),
    ]:
        assert move_on_both(disk, path, elsewhere)
        assert move_on_both(disk, path, start)
        assert move_on_both(disk, path, start - distance) == accepted, distance

    # Here each piece has to wait for clusters that the one before has freed, and Windows gives
    # up after most of them. What else NTFS does at that moment can make it stop a piece
    # earlier, or let it finish.
    file = disk.file(path_in_map(path))
    for distance in 256, 300:
        assert move_on_both(disk, path, elsewhere)
        assert move_on_both(disk, path, start)
        with pytest.raises(MoveError, match="by too much"):
            disk.move(file, start - distance)
        with suppress(PermissionError):
            windows_move(path, start - distance, 0, 3000)
        moved = file.extents[0][2]
        assert merge_extents(fsutil_extents(path))[0] == (
            0, start - distance, pytest.approx(moved, abs=256)), distance

    for distance, accepted in (512, True), (1000, True), (-1000, False):
        assert move_on_both(disk, path, elsewhere)  # after the last one, only a part may be there
        assert move_on_both(disk, path, start)
        for vcn, count in (300, 40), (900, 500), (2000, 1):
            assert move_on_both(disk, path, elsewhere + 50000 + vcn, vcn, count)
        assert move_on_both(disk, path, start - distance) == accepted, distance

    for own in path, fragmented:
        for offset in 0, 255, 256, 700, 1199:
            elsewhere += 5000
            assert move_on_both(disk, own, elsewhere)
            assert move_on_both(disk, blocker, start + offset)
            assert not move_on_both(disk, own, start), offset
        elsewhere += 5000
        assert move_on_both(disk, own, elsewhere)
    # Past the end of the volume
    assert not move_on_both(disk, path, disk.clusters - 1000)


def test_space_that_windows_keeps(work, map_disk):
    path = work.write("a.bin", 300)
    fragmented = work.make_fragmented("fragmented.bin", pieces=5, clusters=7)
    more = work.write("more.bin", 240)
    filler = work.dir / "filler.bin"
    disk, _ = map_disk("--names")
    try:
        size = (disk.available - 20) * CLUSTER
        assert run("fsutil", "file", "createnew", str(filler), str(size)).returncode == 0
        disk, _ = map_disk("--names")
        assert disk.available == 20
        gap, length = disk.largest_gap()
        assert length > 300
        assert not move_on_both(disk, path, gap)
        assert not move_on_both(disk, path, gap, 0, 21)
        assert move_on_both(disk, path, gap, 0, 20)
        assert move_on_both(disk, fragmented, gap + 50)  # 35 clusters, but only 7 at once

        more.unlink()
        disk, _ = map_disk("--names")
        assert disk.available == 260
        gap, length = disk.largest_gap()
        assert length > 300
        assert move_on_both(disk, path, gap)  # 1 MiB is enough for a move of any size
    finally:
        filler.unlink(missing_ok=True)


def split_up(disk, path, start):
    """Bring every other cluster of a file elsewhere in the simulator.

    Returns the moves, for windows_move, and after how many of them NTFS took clusters.
    """
    file = disk.file(path_in_map(path))
    moves = []
    taken = []
    disk.on_take = lambda file, *_: taken.append((file.path, len(moves) + 1))
    for vcn in range(0, file.clusters, 2):
        disk.move(file, start + vcn, vcn, 1)
        moves.append((path, start + vcn, vcn, 1))
    return moves, taken


@pytest.mark.parametrize("name_length", [5, 150])
def test_list_of_a_file_in_many_pieces(work, map_disk, name_length):
    work.spare_records()
    path = work.write("a" * name_length, 7000)
    own = path_in_map(path) + LIST
    disk, _ = map_disk("--names")
    hidden, _ = map_disk()
    extents = disk.file(path_in_map(path)).extents[:]
    start, length = disk.largest_gap()
    start += length // 2  # far from where Windows will put the list
    moves, taken = split_up(disk, path, start)
    (when,) = [count for name, count in taken if name == own]
    # A map without names knows how long they are.
    file, = [file for file in hidden.files if file.extents == extents]
    without_name = []
    hidden.on_take = lambda file, *_: without_name.append((file.path[-len(LIST):], vcn // 2 + 1))
    for _, lcn, vcn, count in moves:
        hidden.move(file, lcn, vcn, count)
    assert (LIST, when) in without_name

    early, late = when - 10, when + 10
    for move in moves[:early]:
        patient_move(*move)
    assert own not in {file.path for file in map_disk("--names")[0].files}
    for move in moves[early:late]:
        patient_move(*move)
    assert map_disk("--names")[0].file(own).clusters == 1
    for move in moves[late:]:
        patient_move(*move)
    after, _ = map_disk("--names")
    assert after.file(path_in_map(path)).extents == disk.file(path_in_map(path)).extents
    assert after.file(own).clusters == disk.file(own).clusters
    assert after.free_records == pytest.approx(disk.free_records, abs=1)
    assert disk.free == pytest.approx(after.free, abs=2)

    # It can be moved, and stays when the file is in one piece.
    disk = after
    assert disk.file(own).movable
    windows_move(Path(f"{path}{LIST}"), start + 20000, 0, 1)
    disk.move(disk.file(own), start + 20000)
    assert move_on_both(disk, path, start + 10000)
    after, _ = map_disk("--names")
    assert after.file(own).extents == disk.file(own).extents == [(0, start + 20000, 1)]
    assert after.free_records == disk.free_records
    work.remove(path)


def test_streams_of_a_file_share_its_list(work, map_disk):
    work.spare_records()
    path = work.write("a.bin", 7000)
    stream = Path(f"{path}:stream")
    stream.write_bytes(bytes(7000 * CLUSTER))
    own = path_in_map(path) + LIST
    disk, _ = map_disk("--names")
    start, length = disk.largest_gap()
    moves = []
    taken = []
    disk.on_take = lambda file, *_: taken.append((file.path, len(moves) + 1))
    for vcn in range(0, 7000, 2):
        for part, lcn in (path, start + length // 2), (stream, start + length // 2 + 8000):
            disk.move(disk.file(path_in_map(part)), lcn + vcn, vcn, 1)
            moves.append((part, lcn + vcn, vcn, 1))
    assert [name for name, _ in taken] == [own, own]  # it needs a second cluster later
    before = 0
    for clusters, (_, when) in enumerate(taken):
        for move in moves[before:when - 10]:
            patient_move(*move)
        before = when - 10
        lists = [file.clusters for file in map_disk("--names")[0].files if file.path == own]
        assert sum(lists) == clusters
    for move in moves[before:]:
        patient_move(*move)
    after, _ = map_disk("--names")
    assert after.file(own).clusters == disk.file(own).clusters == 2
    assert after.free_records == pytest.approx(disk.free_records, abs=1)
    work.remove(path)


def find_move_that_needs_a_record(disk, file, lcn):
    """Return (vcn, count) of several pieces that need another record once they are together.

    None if there is nothing like that at the moment.
    """
    begin = file.records or []
    for i in range(len(begin)):
        extents = extents_in_record(file.extents, begin, i)
        if extents_size(extents) < 885:  # of 888
            continue
        for first, last in zip(extents[10:-41], extents[50:], strict=False):
            copy = disk.copy()
            own = copy.file(file.path)
            copy.move(own, lcn, first[0], last[0] - first[0])
            if len(own.records) > len(begin):
                return first[0], last[0] - first[0]
    return None


def test_moves_need_records_only_for_a_while(work, map_disk):
    """While the pieces of a file are brought together, there can be more of them at first."""
    work.spare_records()
    path = work.write("a.bin", 5000)
    disk, _ = map_disk("--names")
    file = disk.file(path_in_map(path))
    start, length = disk.largest_gap()
    assert length > 200_000
    disk.move(file, start)  # Pieces that are close to each other need fewer bytes,
    patient_move(path, start, 0, 5000)
    rng = random.Random(0)
    found = 0
    for vcn in range(0, 5000, 2):
        # and with different distances, the records are not always full to the same byte.
        lcn = start + rng.choice([5000, 60_000]) + vcn
        disk.move(file, lcn, vcn, 1)
        patient_move(path, lcn, vcn, 1)
        lcn = start + 120_000 + 5000 * found
        if several := find_move_that_needs_a_record(disk, file, lcn):
            before = disk.free_records
            disk.move(file, lcn, *several)
            patient_move(path, lcn, *several)
            after, _ = map_disk("--names")
            assert after.free_records == disk.free_records == before - 1
            found += 1
            if found == 3:
                break
    assert found == 3
    assert merge_extents(fsutil_extents(path)) == file.extents
    work.remove(path)


def test_mft_grows_during_moves(work, map_disk):
    path = work.write("a.bin", 1400)
    small = work.dir / "small"
    small.mkdir()
    disk, _ = map_disk("--names")
    for i in range(disk.free_records - 5):
        (small / f"{i}").touch()
    disk, _ = map_disk("--names")
    assert disk.free_records == 5
    before = disk.file("\\$MFT").clusters
    end = sum(disk.file("\\$MFT").extents[-1][1:])
    space_behind_it = disk.is_free(end, 64)
    start, length = disk.largest_gap()
    moves, taken = split_up(disk, path, start + length // 2)
    assert {name for name, _ in taken} == {"\\$MFT"}
    elsewhere = 0
    for path, lcn, vcn, count in moves:
        try:
            patient_move(path, lcn + elsewhere, vcn, count)
        except PermissionError:
            # Without space behind the MFT, NTFS often continues it right after the last piece
            # that was moved, where the next one should go.
            assert not space_behind_it
            assert map_disk("--names")[0].next_extent(lcn)[0].path == "\\$MFT"
            elsewhere = -(length // 4)
            patient_move(path, lcn + elsewhere, vcn, count)
    after, _ = map_disk("--names")
    assert after.file("\\$MFT").clusters == disk.file("\\$MFT").clusters == before + 64
    if space_behind_it:  # otherwise the simulator can only guess where the rest goes
        assert after.file("\\$MFT").extents == disk.file("\\$MFT").extents
    assert after.free_records == pytest.approx(disk.free_records, abs=3)
    # Do not leave hundreds of tiny gaps for the next test.
    assert sha256(path) == work.hashes.pop(path)
    path.unlink()


def test_move_is_refused_if_the_mft_cannot_grow(work, map_disk):
    path = work.write("a.bin", 1400)
    small = work.dir / "small"
    small.mkdir()
    disk, _ = map_disk("--names")
    for i in range(disk.free_records - 5):
        (small / f"{i}").touch()
    filler = work.dir / "filler.bin"
    disk, _ = map_disk("--names")
    try:
        size = (disk.available - 40) * CLUSTER
        assert run("fsutil", "file", "createnew", str(filler), str(size)).returncode == 0
        disk, _ = map_disk("--names")
        assert disk.available == 40
        refused = {}
        for name, move in ("simulator", simulated_move(disk)), ("Windows", windows_move):
            # Always onto a cluster that is free, as each move frees another one
            now, _ = map_disk("--names")
            old = {vcn + i: lcn + i for vcn, lcn, count in now.file(path_in_map(path)).extents
                   for i in range(count)}
            free = [lcn + i for lcn, count in now.gaps() for i in range(count)]
            for vcn in range(1, 1400, 2):
                try:
                    move(path, free[0], vcn, 1)
                except (MoveError, OSError) as exc:
                    refused[name] = vcn, str(exc)
                    break
                free = [*free[1:], old[vcn]]
        assert "the MFT is full" in refused["simulator"][1]
        assert "WinError 112" in refused["Windows"][1]
        assert refused["simulator"][0] == pytest.approx(refused["Windows"][0], rel=0.1)
        after, _ = map_disk("--names")
        assert after.free_records == disk.free_records == 0
        assert after.free == disk.free
    finally:
        filler.unlink(missing_ok=True)


def set_size(path, clusters):
    """Change the size of a file without writing anything. Python would write zeros."""
    with path.open("r+b", buffering=0) as stream:
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(stream.fileno()))
        k32 = volumes.load_kernel32()
        assert k32.SetFilePointerEx(handle, ctypes.c_longlong(clusters * CLUSTER), None, 0)
        assert k32.SetEndOfFile(handle)


def leave_free(filler, clusters):
    """Make a file so large that exactly this many clusters are free."""
    for _ in range(10):
        missing = sum(count for _, count in list_gaps()) - clusters
        if not missing:
            return
        set_size(filler, filler.stat().st_size // CLUSTER + missing)
    pytest.fail(f"there are {missing} clusters too many")


@pytest.mark.parametrize(("available", "accepted"), [(64, False), (65, True)])
def test_space_for_the_mft_and_a_list(work, map_disk, available, accepted):
    """In one move, the MFT has to grow by 64 clusters and the list of a file needs one."""
    # Without this, Windows needed the record one move earlier in a quarter of the runs, but only
    # after another test had just deleted a file that filled the volume. It is not known why.
    remount()
    work.spare_records()
    path = work.write("a.bin", 7000)
    own = path_in_map(path)
    small = work.dir / "small"
    small.mkdir()
    filler = work.dir / "filler.bin"
    filler.touch()
    try:
        disk, _ = map_disk("--names")
        start, length = disk.largest_gap()
        moves, taken = split_up(disk.copy(), path, start + length // 2)
        (when,) = [count for name, count in taken if name == own + LIST]
        for _, *move in moves[:when - 10]:
            patient_move(path, *move)
            disk.move(disk.file(own), *move)
        begin = disk.file(own).records

        # The filler can need records and the folder clusters, so this takes a few attempts.
        numbers = iter(range(10_000))
        for _ in range(8):
            leave_free(filler, disk.reserved + available)
            disk, _ = map_disk("--names")
            if not disk.free_records:
                break
            create_files(small, islice(numbers, disk.free_records))
        assert (disk.available, disk.free_records) == (available, 0)
        remount()
        disk.file(own).records = begin[:]
        size = disk.file(MFT).clusters

        after, result, lcn = disk, None, 0
        spots = iter([lcn + i for lcn, count in disk.gaps() for i in range(count)])
        for i in range(when - 10, when + 10):
            vcn = moves[i][2]
            result = None
            refused = 0
            while result is None:
                lcn = lcn if refused else next(spots)
                try:
                    windows_move(path, lcn, vcn, 1)
                    result = True
                except PermissionError:
                    refused = 0  # a cluster that has just been freed, or that NTFS has taken
                except OSError as exc:
                    assert exc.winerror == 112  # not enough space
                    refused += 1
                    # What the last moves have freed might not count yet.
                    run("fsutil", "volume", "flush", DRIVE)
                    if refused > 1:
                        result = False
            try:
                disk.move(disk.file(own), lcn, vcn, 1)
                assert result, i
            except MoveError:
                assert not result, i
            after, _ = map_disk("--names")
            assert after.file(MFT).clusters == disk.file(MFT).clusters
            if after.file(MFT).clusters > size:
                break
        assert result == accepted
        assert after.file(MFT).clusters == size + 64
        assert any(file.path == own + LIST for file in after.files) == accepted
        assert after.free_records == disk.free_records
        assert disk.available == 0
        assert after.available <= 1  # something else can have freed a cluster
        assert after.file(own).extents == disk.file(own).extents
        work.remove(path)
    finally:
        filler.unlink(missing_ok=True)


def simulated_move(disk):
    return lambda path, *move: disk.move(disk.file(path_in_map(path)), *move)


class RealNtfs(Ntfs):
    """Writes the same files to a folder on the test drive as to the simulated volume."""

    def __init__(self, disk, folder):
        self.dir = folder
        super().__init__(disk)

    def restart(self):
        super().restart()
        remount()

    def extend(self, file, count, bit_by_bit=False):
        super().extend(file, count, bit_by_bit)
        path = Path(f"{self.dir}{file.path}")
        if file.path.endswith("\\"):
            path.mkdir(exist_ok=True)  # the index grows by itself
            return
        with path.open("ab", buffering=0) as stream:
            for _ in range(count if bit_by_bit else 0):
                stream.write(bytes(CLUSTER))
        if bit_by_bit:
            return
        # Like programs that say how large a file will be, such as Explorer
        set_size(path, file.clusters)

    def delete(self, file):
        super().delete(file)
        Path(f"{self.dir}{file.path}").unlink()


def fragmentation(disk, folder=""):
    """Return (fragmented files, extra pieces, gaps) without what NTFS itself has."""
    pieces = [file.fragments for file in disk.files
              if file.movable and file.path.startswith(folder) and not file.path.endswith("\\")]
    return sum(count > 1 for count in pieces), sum(pieces) - len(pieces), len(disk.gaps())


# This leaves many files and tiny gaps, so it comes last.
@pytest.mark.parametrize("name", ["system", "busy"])
def test_made_up_disks_are_as_fragmented_as_real_ones(work, map_disk, name):
    disk, _ = map_disk("--names")
    for file in disk.files:
        file.fixed = "not part of this test"
    used = disk.clusters - disk.free + 2 ** 17  # 512 MiB more
    use(RealNtfs(disk, work.dir), PROFILES[name], used)
    *pieces, gaps = fragmentation(disk)
    *real_pieces, real_gaps = fragmentation(
        map_disk("--names")[0], path_in_map(work.dir) + "\\")
    # Single files end up elsewhere, as NTFS also needs space for itself in between. That
    # changes the number of gaps by up to 40% on a single disk, but hardly on average.
    assert pieces == pytest.approx(real_pieces, rel=0.2)
    assert gaps == pytest.approx(real_gaps, rel=0.6)
