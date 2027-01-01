"""Tests the simulator, the algorithms and the parts of diskmap.py that need no Windows."""

import argparse
import csv
import gzip
import io
import random
import struct
from contextlib import suppress
from types import SimpleNamespace

import pytest

import diskmap
import simulate
from simulator import records, sizes
from simulator.disk import MFT, Disk, DiskError, File, MoveError
from simulator.drawing import draw, overview, parse_drawing
from simulator.drives import DRIVES, Clock, Drive, reading_time
from simulator.generate import PROFILES, make_disk, make_puzzle, system_files
from simulator.maps import MapError, read_map, write_map
from simulator.ntfs import Ntfs
from simulator.runs import Gaps
from simulator.trial import (
    check_puzzle,
    clusters_of,
    find_damage,
    measure,
    replay,
    run_trial,
)

HDD = DRIVES["hdd"]


def try_out(run, drawing):
    """Run a function as an algorithm on a drawing."""
    disk = parse_drawing(drawing)
    return run_trial(SimpleNamespace(run=run), disk, measure(disk, HDD), HDD)


# Runs

def test_gaps_like_a_simple_list(monkeypatch):
    monkeypatch.setattr(Gaps, "BLOCK", 4)  # to have many blocks
    rng = random.Random(0)
    simple = {}
    gaps = Gaps([])
    for _ in range(5000):
        if simple and rng.random() < 0.48:
            start = rng.choice(list(simple))
            del simple[start]
            gaps.remove(start)
        else:
            start, length = rng.randrange(1000), rng.randint(1, 9)
            if start in simple:
                continue
            simple[start] = length
            gaps.add(start, length)
        runs = sorted(simple.items())
        assert list(gaps) == runs
        assert len(gaps) == len(runs)
        lcn, length = rng.randrange(1000), rng.randint(0, 10)
        assert gaps.last_until(lcn) == max((run for run in runs if run[0] <= lcn), default=None)
        assert gaps.first_from(lcn, length) == next(
            (run for run in runs if run[0] >= lcn and run[1] >= length), None)
        by_length = sorted(runs, key=lambda run: (run[1], run[0]))
        assert gaps.best_fit(length) == next((r for r in by_length if r[1] >= length), None)
        longest = gaps.longest()
        assert (longest[1] if longest else 0) == max(simple.values(), default=0)


# Disk

def test_looking_around():
    disk = parse_drawing("AA..B...#.")
    assert disk.free == 6
    assert disk.gaps() == [(2, 2), (5, 3), (9, 1)]
    assert disk.first_gap() == (2, 2)
    assert disk.first_gap(3) == (5, 3)
    assert disk.first_gap(1, 3) == (3, 1)
    assert disk.first_gap(2, 3) == (5, 3)
    assert disk.first_gap(4) is None
    assert disk.best_gap(1) == (9, 1)
    assert disk.best_gap(4) is None
    assert disk.largest_gap() == (5, 3)
    assert disk.is_free(6, 2)
    assert not disk.is_free(6, 3)
    assert not disk.is_free(0, 1)
    assert disk.next_extent(1) == (disk.file("\\A"), 0, 0, 2)
    assert disk.next_extent(2) == (disk.file("\\B"), 0, 4, 1)
    assert disk.next_extent(9) is None


@pytest.mark.parametrize(("before", "move", "after", "extents"), [
    ("AAA...", (3,), "...AAA", [(0, 3, 3)]),
    # Part of a file: at its start, end and in the middle
    ("AAAA..", (4, 0, 1), ".AAAA.", [(0, 4, 1), (1, 1, 3)]),
    ("AAAA..", (5, 3, 1), "AAA..A", [(0, 0, 3), (3, 5, 1)]),
    ("AAAA..", (4, 1, 2), "A..AAA", [(0, 0, 1), (1, 4, 2), (3, 3, 1)]),
    # Several pieces at once, which join
    ("A.A.A...", (5,), ".....AAA", [(0, 5, 3)]),
    ("AABAA...", (5, 1, 2), "A.B.AAA.", [(0, 0, 1), (1, 5, 2), (3, 4, 1)]),
    # Back to where the rest of the file is
    ("AA.BA", (2, 2, 1), "AAAB.", [(0, 0, 3)]),
    ("A.BA.", (1, 1, 1), "AAB..", [(0, 0, 2)]),
    (".BAA.", (0, 0, 1), "AB.A.", [(0, 0, 1), (1, 3, 1)]),
])
def test_move(before, move, after, extents):
    disk = parse_drawing(before)
    file = disk.file("\\A")
    disk.move(file, *move)
    assert draw(disk) == after
    assert file.extents == extents
    assert disk.gaps() == parse_drawing(after).gaps()


@pytest.mark.parametrize(("move", "message"), [
    (("A", 4), "not all free"),
    (("A", 1), "not all free"),  # overlaps itself
    (("A", 3), "not all free"),  # only the first cluster is free
    (("A", 8), "not all free"),  # past the end of the disk
    (("A", -1), "not all free"),
    (("A", 7, 1, 2), "has 2 clusters"),
    (("A", 7, 0, 0), "has 2 clusters"),
    (("A", 7, -1, 1), "has 2 clusters"),
    (("#", 7), "cannot be moved: marked #"),
])
def test_move_is_refused(move, message):
    disk = parse_drawing("AA..B#...")
    name, *rest = move
    with pytest.raises(MoveError, match=message):
        disk.move(disk.file(f"\\{name}"), *rest)
    assert draw(disk) == "AA..B#..."


@pytest.mark.parametrize(("before", "lcn", "after"), [
    # Each piece frees clusters for the next one, so a file can overlap where it was.
    ("..AAAAA.", 0, "AAAAA..."),
    (".AAAA...", 0, None),  # but not by less than a piece
    ("AAAA....", 2, None),  # and not towards the end of the disk
    # The pieces before the one that is refused have been moved.
    ("AAAA..B.", 4, "..AAAAB."),
    ("AAAA...", 4, "..AAAA."),  # past the end of the disk
    ("A.A....B", 6, "..A...AB"),  # a piece also ends where the file continues elsewhere
])
def test_move_in_pieces(before, lcn, after):
    disk = parse_drawing(before)
    disk.cluster_size = 2 ** 19  # so that 1 MiB is 2 clusters
    moves = []
    disk.on_move = lambda file, *move: moves.append((file.path, *move))
    if after == "AAAAA...":
        disk.move(disk.file("\\A"), lcn)
    else:
        with pytest.raises(MoveError, match="have been moved" if after else "not all free$"):
            disk.move(disk.file("\\A"), lcn)
    assert draw(disk) == (after or before)
    assert disk.gaps() == parse_drawing(after or before).gaps()
    assert len(moves) == bool(after)
    assert replay(parse_drawing(before), moves) == clusters_of(disk)


def test_file_can_overlap_itself_by_only_so_much():
    disk = parse_drawing("." + "A" * 11 + "#." + "B" * 12)
    disk.cluster_size = 2 ** 20  # so that 1 MiB is 1 cluster
    disk.move(disk.file("\\A"), 0)
    with pytest.raises(MoveError, match="by too much; the first 11 have been moved"):
        disk.move(disk.file("\\B"), 13)
    assert draw(disk) == "A" * 11 + ".#" + "B" * 11 + ".B"


def test_space_that_windows_keeps():
    disk = parse_drawing("AAB.C.C...")
    assert disk.available == disk.free == 5
    disk.reserved = 4
    assert disk.copy().available == 1
    with pytest.raises(MoveError, match="Windows keeps 4 clusters free and there are only 5$"):
        disk.move(disk.file("\\A"), 7)
    assert draw(disk) == "AAB.C.C..."
    disk.move(disk.file("\\A"), 3, 1, 1)
    disk.move(disk.file("\\C"), 8)  # both pieces are small enough
    assert draw(disk) == "A.BA....CC"
    disk.reserved = 6
    assert disk.available == 0
    with pytest.raises(MoveError, match="Windows keeps 6"):
        disk.move(disk.file("\\B"), 1)

    disk = parse_drawing("AAA....")
    disk.cluster_size = 2 ** 20
    disk.reserved = 3
    disk.move(disk.file("\\A"), 4)  # there only has to be space for 1 MiB
    assert draw(disk) == "....AAA"


@pytest.mark.parametrize(("clusters", "cluster_size", "reserved"), [
    (2527, 4096, 0),
    (4063, 4096, 1024),
    (2 ** 28, 4096, 1024),
    (522111, 512, 8192),
    (2039, 2 ** 21, 2),
])
def test_usual_reserve(clusters, cluster_size, reserved):
    assert Disk(clusters, [], cluster_size).reserved == reserved


def test_move_of_a_file_from_another_disk_is_refused():
    disk = parse_drawing("A.")
    with pytest.raises(MoveError, match="not a file on this disk"):
        disk.copy().move(disk.file("\\A"), 1)


def test_random_moves_match_moving_single_clusters():
    rng = random.Random(0)
    for number in range(150):
        original = make_puzzle(number)
        original.cluster_size = 2 ** rng.choice([12, 18, 20])  # 1 MiB is 256, 4 or 1 clusters
        disk = original.copy()
        files = [file for file in disk.files if file.movable]
        moves = []
        disk.on_move = lambda file, *move, moves=moves: moves.append((file.path, *move))
        disk.on_take = lambda file, vcn, lcn, count, moves=moves: moves.append(
            (file.path, vcn, [(None, count)], lcn))
        for _ in range(60 if files and disk.free else 0):
            file = rng.choice(files)
            start, length = rng.choice(disk.gaps())
            vcn = rng.randrange(file.clusters)
            count = rng.randint(1, file.clusters - vcn)
            with suppress(MoveError):
                disk.move(file, start + rng.randrange(length), vcn, count)
            assert find_damage(original, disk) is None
        assert replay(original, moves) == clusters_of(disk)


def split_up(disk, file, start):
    """Move every other cluster of a file elsewhere. Return [(moves so far, what happened)]."""
    taken = []
    disk.on_take = lambda file, _vcn, lcn, count: taken.append((moves, file.path, lcn, count))
    for moves, vcn in enumerate(range(0, file.clusters, 2), 1):
        disk.move(file, start + vcn, vcn, 1)
    return taken


def files_with(names, streams=()):
    """Return a file of 7000 clusters with names of these lengths and [(stream, clusters), ...]."""
    others = (records.TIMES + sum(map(records.name_size, names)),
              records.entry_size() * (1 + len(names)))
    files = [File("\\a.bin", [(0, 2003, 7000)], others=others)]
    for i, (name, clusters) in enumerate(streams):
        files.append(File(f"\\a.bin:{name}", [(0, 10_003 + 7000 * i, clusters)], others=others))
    return files


def first_changes(disk, moves):
    """Return after which move there is a further record, and a list with clusters."""
    further = None
    for i, (file, vcn) in enumerate(moves):
        disk.move(file, (59_000 if ":" in file.path else 50_000) + vcn, vcn, 1)
        if further is None and any(own.records for own in disk.files):
            further = i
        if any(own.path.endswith(records.LIST) for own in disk.files):
            return further, i
    return further, None


# All numbers in the next tests are from Windows Server 2025.
@pytest.mark.parametrize(("names", "further", "with_clusters"), [
    ([5], 69, 968),
    ([24], 65, 880),
    ([64], 57, 792),
    ([204], 29, 396),
    ([24, 24], 51, 660),  # a hard link
    ([12, 24], 53, 704),  # a short 8.3 name
    ([12, 64], 45, 572),
])
def test_longer_and_more_names_leave_less_room(names, further, with_clusters):
    disk = Disk(130_799, files_with(names), reserved=0)
    file = disk.file("\\a.bin")
    moves = [(file, vcn) for vcn in range(0, 7000, 2)]
    assert first_changes(disk, moves) == (further, with_clusters)


@pytest.mark.parametrize(("in_turns", "streams", "further", "with_clusters"), [
    (False, [("s", 7000)], 61, 792),
    (True, [("s", 7000)], 62, 968),
    (False, [("small0", 2), ("small1", 2), ("small2", 2)], 43, 440),
])
def test_streams_share_the_first_record(in_turns, streams, further, with_clusters):
    disk = Disk(130_799, files_with([5], streams), reserved=0)
    files = [disk.file("\\a.bin"), disk.file(f"\\a.bin:{streams[0][0]}")]
    moves = [(file, vcn) for vcn in range(0, 7000, 2) for file in files[:1 + in_turns]]
    assert first_changes(disk, moves) == (further, with_clusters)


def test_streams_share_a_list():
    disk = Disk(130_799, files_with([5], [("s", 7000)]), reserved=0)
    for file in disk.file("\\a.bin"), disk.file("\\a.bin:s"):
        first_changes(disk, [(file, vcn) for vcn in range(0, 7000, 2)])
        for vcn in range(0, 7000, 2):
            disk.move(file, (90_000 if ":" in file.path else 80_000) + vcn, vcn, 1)
        assert len(file.records) == 79
    assert disk.file("\\a.bin::$ATTRIBUTE_LIST").clusters == 2
    assert disk.copy().gaps() == disk.gaps()


def test_the_largest_part_leaves_the_first_record():
    disk = Disk(130_799, files_with([5], [("s", 7000)]), reserved=0)
    contents, stream = disk.file("\\a.bin"), disk.file("\\a.bin:s")
    first_changes(disk, [(contents, vcn) for vcn in range(0, 80, 2)])
    assert contents.records == []
    first_changes(disk, [(stream, vcn) for vcn in range(0, 60, 2)])
    assert (contents.records, stream.records) == ([0], [])


def test_size_of_extents():
    # The first cluster relative to the one before, and the count, each with a sign
    assert records.extents_size([(0, 43764, 1)]) == 1 + 1 + 3 + 1
    assert records.extents_size([(0, 43764, 1), (1, 43766, 1)]) == 6 + 3
    assert records.extents_size([(0, 100, 127), (127, 50, 128)]) == 1 + 3 + 4
    in_a_row = [(i, 43764 + 2 * i, 1) for i in range(147)]
    assert records.extents_size(in_a_row) == 444


def test_records_are_split_in_half():
    in_a_row = [(i, 1000 + 2 * i, 1) for i in range(400)]
    room = records.room_for_extents(1024)
    assert room == 888
    assert records.extents_size(in_a_row[:295]) == 887  # the next one needs 3 bytes
    assert records.split(in_a_row[:295], room) is None
    assert records.split(in_a_row[:296], room) == 147
    assert records.split([(0, 1000, 1)], 1) is None
    assert records.pack(in_a_row, room) == [0, 295]
    assert records.pack(in_a_row[:20], room) == [0]
    assert records.room_for_extents(1024, len("s")) == 880


@pytest.mark.parametrize(("in_next", "expected"), [
    (146, [0, 147]),  # 887 bytes together
    (147, [0, 147, 296]),
])
def test_half_of_a_record_can_go_to_the_next(in_next, expected):
    extents = [(i, 1000 + 2 * i, 1) for i in range(296 + in_next)]
    own = records.Records(1024, records.usual_others(5), {"\\a": (extents, [0, 296])}, False)
    own.split_full("\\a", (5, 6))
    assert own.starts == {"\\a": expected}


def test_moves_that_are_simulated_at_once(monkeypatch):
    rng = random.Random(4)
    at_once = 0
    for number in range(40):
        extents = []
        lcn = 1000
        for _ in range(rng.choice([3, 40, 230, 300, 700])):
            count = rng.choice([1, 1, 2, 40])
            extents.append((sum(extents[-1][::2]) if extents else 0, lcn, count))
            lcn += count + rng.choice([1, 100, 300])
        others = rng.choice([None, (344, 96), (720, 224)])
        stream = [(2 * i, 500_000 + 5 * i, 2) for i in range(rng.choice([1, 200]))]
        files = [File("\\a", extents, others=others), File("\\a:s", stream, others=others)]
        disk = Disk(1_000_000, files[:rng.choice([1, 2])], free_records=100)
        in_pieces = disk.copy()
        with monkeypatch.context() as patch:
            patch.setattr(in_pieces, "_is_small", lambda _: False)
            patch.setattr(in_pieces, "_fits_in_records", lambda *_: False)
            for _ in range(20):
                file = rng.choice([own for own in disk.files if not own.path.endswith(records.LIST)])
                vcn = rng.randrange(file.clusters)
                count = min(rng.choice([1, 3, 500]), file.clusters - vcn)
                lcn = rng.randrange(600_000, 990_000)
                if disk.is_free(lcn, count):
                    at_once += disk._fits_in_records(file, vcn, vcn + count)
                    disk.move(file, lcn, vcn, count)
                    in_pieces.move(in_pieces.file(file.path), lcn, vcn, count)
        assert disk.gaps() == in_pieces.gaps(), number
        assert [(file.path, file.extents, file.records or []) for file in disk.files] == [
            (file.path, file.extents, file.records or []) for file in in_pieces.files], number
    assert at_once > 100


def test_a_move_is_like_moving_one_piece_after_the_other():
    rng = random.Random(3)
    further = 0
    for _ in range(12):
        extents = []
        lcn = 1000
        for _ in range(rng.randint(300, 900)):
            count = rng.choice([1, 1, 2, 3])
            extents.append((sum(extents[-1][::2]) if extents else 0, lcn, count))
            lcn += count + rng.randint(1, 100)
        at_once = Disk(600_000, [File("\\a.bin", extents)])
        by_hand = at_once.copy()
        for vcn, _, count in extents:
            by_hand.move(by_hand.file("\\a.bin"), 200_000 + vcn, vcn, count)
        file = at_once.file("\\a.bin")
        at_once.move(file, 200_000)
        assert file.records == by_hand.file("\\a.bin").records
        assert file.fragments == 1
        further += len(file.records) - len(records.pack(extents, records.room_for_extents(1024)))
    assert further > 0  # although the file is in one piece at the end


def test_owner_path():
    for path in "\\a\\b.txt", "\\a\\b.txt:stream", "\\a\\b.txt::$ATTRIBUTE_LIST", "\\a\\b.txt\\":
        assert records.owner_path(path) == "\\a\\b.txt"
    assert records.owner_path("\\a\\b:$I30:$BITMAP") == records.owner_path("\\a\\b\\")
    assert records.owner_path("\\") == records.owner_path(":$I30:$BITMAP") == ""


def test_stream_name():
    for path, name in {"\\a": "", "\\a:s": "s", "\\a\\": "$I30", "\\a:$I30:$BITMAP": "$I30",
                       "\\": "$I30", "\\a::$ATTRIBUTE_LIST": ""}.items():
        assert records.stream_name(path) == name


def test_list_needs_clusters():
    disk = Disk(130_799, [File("\\a.bin", [(0, 2003, 7000)], modified=5)])
    file = disk.file("\\a.bin")
    (moves, path, lcn, count), = split_up(disk, file, 43_764)
    assert 940 < moves < 1000  # 970 on Windows
    assert (path, count) == ("\\a.bin::$ATTRIBUTE_LIST", 1)
    own = disk.file(path)
    assert (own.extents, own.modified, own.movable) == ([(0, lcn, 1)], 5, True)
    assert disk.free == 130_799 - 7001
    assert disk.copy().gaps() == disk.gaps()
    further = len(file.records)
    assert further > 60
    # It stays, and is not needed a second time.
    disk.move(file, 80_000)
    assert file.extents == [(0, 80_000, 7000)]
    assert disk.copy().file("\\a.bin").records == file.records
    assert split_up(disk, file, 43_764) == []
    assert further == len(file.records)
    disk.move(own, 100)
    assert own.start == 100


def test_long_list():
    disk = Disk(524_015, [File("\\a.bin", [(0, 1417, 90_000)])])
    taken = split_up(disk, disk.file("\\a.bin"), 174_836)
    own = disk.file("\\a.bin::$ATTRIBUTE_LIST")
    assert own.clusters == len(taken) == 8  # for 1022 records on Windows
    assert disk.free == 524_015 - 90_008


def disk_with_mft(free_records, reserved=0, blocked=False):
    files = [File(MFT, [(0, 0, 64)], "system file"), File("\\a.bin", [(0, 1000, 700)])]
    if blocked:
        files.append(File("\\in the way", [(0, 69, 1)]))
    return Disk(10_000, files, reserved=reserved, free_records=free_records)


def test_mft_grows():
    disk = disk_with_mft(3)
    (_, path, lcn, count), = split_up(disk, disk.file("\\a.bin"), 5000)
    assert (path, lcn, count) == (MFT, 64, 64)
    assert disk.file(MFT).extents == [(0, 0, 128)]
    assert disk.free_records == 3 + 256 - len(disk.file("\\a.bin").records)

    disk = disk_with_mft(3, blocked=True)
    taken = split_up(disk, disk.file("\\a.bin"), 5000)
    assert taken[0][2:] == (64, 5)
    assert disk.file(MFT).clusters == 128

    disk = disk_with_mft(100)
    assert split_up(disk, disk.file("\\a.bin"), 5000) == []


def test_where_ntfs_takes_clusters():
    # The zone behind the MFT is from 164 to 1164, with something in the way at 169.
    files = [File(MFT, [(0, 100, 64)], "system file"), File("\\in the way", [(0, 169, 1)]),
             File("\\a.bin", [(0, 1300, 700)]), File("\\b.bin", [(0, 2080, 700)])]
    disk = Disk(8000, files, free_records=3)
    (_, path, *_), *_ = split_up(disk, disk.file("\\a.bin"), 5000)
    assert path == MFT
    # First what is directly behind it, then the smallest gap outside of the zone
    assert disk.file(MFT).extents == [(0, 100, 64 + 5), (69, 2000, 59)]
    # Now the zone is behind that, and the first cluster of b.bin has made room.
    disk = Disk(8000, disk.files, free_records=0)
    split_up(disk, disk.file("\\b.bin"), 6000)
    assert disk.file(MFT).extents[1] == (69, 2000, 59 + 22)


def test_move_is_refused_without_space_for_the_mft():
    disk = disk_with_mft(3)
    file = disk.file("\\a.bin")
    disk.reserved = disk.free - 63
    moves = []
    disk.on_move = lambda _, vcn, *_rest: moves.append(vcn)
    with pytest.raises(MoveError, match="the MFT is full"):
        split_up(disk, file, 5000)
    assert len(file.records) == 3 and disk.free_records == 0
    before = file.extents[:]
    assert max(vcn + count for vcn, _, count in before) == 700
    with pytest.raises(MoveError, match=r"only \d+$"):
        disk.move(file, 9000, moves[-1] + 2, 1)
    assert file.extents == before
    assert disk.copy().gaps() == disk.gaps()
    disk.reserved -= 1
    disk.move(file, 9000, moves[-1] + 2, 1)
    assert disk.file(MFT).clusters == 128
    assert disk.available == 0


def disk_before_a_list(available, free_records=None, cluster_size=4096):
    """Return a disk where the next record of a file means that its list needs clusters."""
    files = files_with([5])
    if free_records is not None:
        files.append(File(MFT, [(0, 0, 256 * 1024 // cluster_size)], "system file"))
    disk = Disk(130_799, files, cluster_size, 0, free_records=free_records)
    file = disk.file("\\a.bin")
    split_up_to = 968  # see above
    for vcn in range(0, 2 * split_up_to, 2):
        disk.move(file, 50_000 + vcn, vcn, 1)
    assert len(file.records) == 21
    disk.reserved = disk.free - available
    return disk, file, 2 * split_up_to


# How it is on Windows with exactly this many clusters
@pytest.mark.parametrize(("cluster_size", "for_mft", "for_list"), [(4096, 64, 1), (512, 512, 2)])
def test_no_space_for_the_list(cluster_size, for_mft, for_list):
    if for_list > 1:
        disk, file, vcn = disk_before_a_list(for_list - 1, None, cluster_size)
        free = disk.free
        with pytest.raises(MoveError, match="the list of its records needs space"):
            disk.move(file, 50_000 + vcn, vcn, 1)
        assert (len(file.records), disk.free) == (21, free)

    disk, file, vcn = disk_before_a_list(for_mft + for_list - 1, 21, cluster_size)
    assert disk.free_records == 0
    before = file.extents[:]
    with pytest.raises(MoveError, match="the list of its records needs space"):
        disk.move(file, 50_000 + vcn, vcn, 1)
    # The MFT has grown nevertheless.
    assert disk.file(MFT).clusters == 2 * for_mft
    assert (disk.available, disk.free_records) == (for_list - 1, 256)
    assert (len(file.records), file.extents) == (21, before)
    assert disk.copy().gaps() == disk.gaps()

    disk, file, vcn = disk_before_a_list(for_mft + for_list, 21, cluster_size)
    disk.move(file, 50_000 + vcn, vcn, 1)
    assert (disk.available, disk.free_records, len(file.records)) == (0, 255, 22)
    assert disk.file("\\a.bin::$ATTRIBUTE_LIST").clusters == for_list


def test_ntfs_does_not_take_what_a_move_has_just_freed():
    disk, file, vcn = disk_before_a_list(100)
    # The only gap of one cluster will be the one that the move leaves behind.
    disk = Disk(disk.clusters, [*disk.files, File("\\others", [
        (lcn, lcn, 1) for lcn, count in disk.gaps() if count == 1])], reserved=0)
    file.records = file.records[:]
    source = 2003 + vcn
    disk.move(file, 50_000 + vcn, vcn, 1)
    assert disk.is_free(source, 1)
    assert disk.file("\\a.bin::$ATTRIBUTE_LIST").start != source


def test_free_records_are_estimated():
    files = [File(MFT, [(0, 0, 64)], "system file"), File("\\a", [(0, 64, 1)]),
             File("\\a:stream", [(0, 65, 1)]),
             File("\\b", [(i, 100 + 2 * i, 1) for i in range(1000)])]
    disk = Disk(10_000, files)
    free = disk.free_records
    further = len(files[3].records or [])
    assert 3 <= further <= 5
    assert free == 256 - 24 - 3 - further
    assert Disk(10_000, files[1:]).free_records is None
    assert Disk(10_000, files[:2], record_size=4096).free_records == 64 - 24 - 2


@pytest.mark.parametrize(("files", "message"), [
    ([File("\\a", [(0, 0, 5)]), File("\\b", [(0, 4, 1)])], r"cluster 4 belongs to both \\a and \\b"),
    ([File("\\a", [(0, 8, 3)])], "not on a volume with 10 clusters"),
    ([File("\\a", [(0, 0, 1)]), File("\\a", [(0, 1, 1)])], "two files called"),
    ([File("\\a", [])], "no clusters"),
])
def test_impossible_disks(files, message):
    with pytest.raises(DiskError, match=message):
        Disk(10, files)


def test_files_written_by_programs():
    disk = Disk(100, [File("\\fixed", [(0, 20, 1), (1, 50, 1)], "in the way")])
    file = disk.create("\\a")
    disk.append(file, 0, 18)
    disk.append(file, 18, 2)
    disk.append(file, 21, 10)
    assert file.extents == [(0, 0, 20), (20, 21, 10)]
    assert (file.clusters, disk.free) == (30, 68)
    for lcn, count in [(18, 1), (49, 2), (99, 2), (60, 0)]:
        with pytest.raises(DiskError, match="not all free"):
            disk.append(file, lcn, count)
    with pytest.raises(DiskError, match="already a file"):
        disk.create("\\a")
    file.records = [0, 20]
    disk.truncate(file, 25)
    assert file.extents == [(0, 0, 20), (20, 21, 5)]
    assert file.records is None  # where they begin now has to be guessed
    file.records = [0, 20]
    disk.append(file, 26, 1)
    assert file.records is None
    disk.truncate(file, 7)
    assert file.extents == [(0, 0, 7)]
    assert (file.clusters, disk.free) == (7, 91)
    assert disk.gaps() == [(7, 13), (21, 29), (51, 49)]
    disk.delete(file)
    assert disk.gaps() == [(0, 20), (21, 29), (51, 49)]
    assert disk.next_extent(0) == (disk.file("\\fixed"), 0, 20, 1)


def test_fragments():
    # Windows can list a file in several extents that follow each other.
    assert File("\\a", [(0, 5, 2), (2, 7, 3)]).extents == [(0, 5, 5)]
    assert File("\\a", [(0, 5, 2), (2, 8, 3)]).fragments == 2
    # The hole in a sparse file takes no space, so the parts can still be together.
    assert File("\\a", [(0, 5, 2), (10, 7, 3)]).fragments == 1


# Writing files like NTFS

def make_volume(clusters, *gaps):
    """Return an Ntfs volume with only these gaps. The $MFT is at the end."""
    files = []
    end = 0
    for lcn, count in [*gaps, (clusters, 0)]:
        files.append(File("\\$MFT" if lcn == clusters else f"\\{end}", [(0, end, lcn - end)],
                          "in the way"))
        end = lcn + count
    return Ntfs(Disk(clusters, files))


def test_new_files_go_to_the_smallest_known_gap():
    volume = make_volume(200, (1, 30), (40, 10), (60, 3), (70, 12))
    assert volume.create("\\a", 10).extents == [(0, 40, 10)]
    file = volume.create("\\b", 5)
    assert file.extents == [(0, 70, 5)]
    volume.extend(file, 4)
    assert file.extents == [(0, 70, 9)]  # directly behind its end if there is space
    volume.extend(file, 8)
    assert file.extents == [(0, 70, 12), (12, 1, 5)]
    # In several pieces if no gap is large enough
    assert volume.create("\\c", 27).extents == [(0, 6, 25), (25, 60, 2)]
    with pytest.raises(ValueError, match="cannot add 2 clusters with 1 available"):
        volume.extend(file, 2)


def test_freed_space_is_not_known_at_once():
    volume = make_volume(200, (10, 20), (100, 50))
    volume.create("\\a", 20)
    volume.delete(volume.disk.file("\\a"))
    assert volume.create("\\b", 5).extents == [(0, 100, 5)]
    volume.restart()
    assert volume.create("\\c", 5).extents == [(0, 10, 5)]
    # Without a restart it has to run out of known gaps first.
    volume.delete(volume.disk.file("\\b"))
    assert volume.create("\\d", 60).extents == [(0, 105, 45), (45, 15, 15)]
    assert volume.create("\\e", 1).extents == [(0, 100, 1)]


def test_new_files_stay_away_from_where_others_were_moved():
    disk = Disk(100, [File("\\a", [(0, 0, 10)]), File("\\b", [(0, 50, 50)])])
    volumes = Ntfs(disk), Ntfs(disk)
    disk.move(disk.file("\\a"), 10)
    assert volumes[0].create("\\c", 5).extents == [(0, 20, 5)]
    assert volumes[1].create("\\d", 5).extents == [(0, 25, 5)]
    # What the move has freed is only used when there is nothing else.
    assert volumes[0].create("\\e", 21).extents == [(0, 30, 20), (20, 0, 1)]


def test_new_files_stay_away_from_what_ntfs_took_during_moves():
    disk = disk_with_mft(3)
    volume = Ntfs(disk)
    volume._look_for_more()  # so that the space behind the MFT is known
    volume._look_for_more()
    taken = split_up(disk, disk.file("\\a.bin"), 5000)
    assert [path for _, path, *_ in taken] == [MFT]
    volume.create("\\b.bin", disk.available)
    assert disk.free == 0


def test_writing_files_between_random_moves():
    taken = 0

    def count_taken(*_):
        nonlocal taken
        taken += 1

    for number in range(300):
        disk = make_puzzle(number)
        disk.record_size = 1
        disk = disk.copy()  # as record_size is only looked at in the beginning
        disk.on_take = count_taken
        volume = Ntfs(disk)
        rng = random.Random(number)
        for i in range(30):
            if disk.available and rng.random() < 0.3:
                volume.create(f"\\new {i}", rng.randint(1, min(disk.available, 10)))
            files = [file for file in disk.files if file.movable]
            if not files or not disk.free:
                break
            file = rng.choice(files)
            vcn = rng.randrange(file.clusters)
            lcn, space = rng.choice(disk.gaps())
            with suppress(MoveError):
                disk.move(file, lcn, vcn, rng.randint(1, min(file.clusters - vcn, space)))
        volume.restart()
        if disk.available:
            volume.create("\\last", disk.available)
        assert disk.free <= disk.reserved
        Disk(disk.clusters, disk.files)  # raises an error if files overlap
    assert taken > 100


def test_only_the_longest_gaps_are_known():
    # 70 gaps of 1 to 70 clusters in one page of the bitmap, and a tiny one in the next
    gaps = [(100 * count, count) for count in range(1, 71)]
    volume = make_volume(80000, *gaps, (40000, 2))
    assert volume.create("\\a", 1).extents == [(0, 40000, 1)]
    assert volume.create("\\b", 2).extents == [(0, 700, 2)]
    assert volume.create("\\c", 70).extents == [(0, 7000, 70)]


def test_only_the_longest_gaps_are_known_later_too():
    # The same gaps on Windows: from 1 to 150 clusters in one page of the bitmap
    volume = make_volume(32768, *((200 * count, count) for count in range(1, 151)))

    def sizes(count):
        name = f"\\{len(volume.disk.files)}"
        return [lcn // 200 for _, lcn, _ in volume.create(name, count).extents]

    assert sizes(1) == [87]
    assert sorted(sizes(sum(range(87, 151)) - 1)) == list(range(87, 151))
    assert [sizes(100) for _ in range(5)] == [[86, 23], [85, 24], [84, 25], [83, 26], [82, 27]]
    assert sizes(1) == [23]  # what is left of it, and not one of the smaller ones


def test_the_mft_grows_into_space_that_is_known():
    volume = Ntfs(Disk(800, [File("\\$MFT", [(0, 100, 10)], "system file")]))
    volume.create("\\a", 690)
    volume.create("\\b", 10)  # half of the zone is given up for this
    volume.create("\\c", 41)  # and then the rest
    mft = volume.disk.file("\\$MFT")
    volume.disk.delete(volume.disk.file("\\b"))
    volume.disk.delete(volume.disk.file("\\c"))
    volume._look_for_more()
    start = sum(mft.extents[-1][1:])
    volume.place(mft, 5)
    assert mft.extents == [(0, 100, 15)]
    assert volume.create("\\d", volume.disk.free).extents[0][1] >= start + 5
    assert volume.disk.free == 0


def test_files_written_bit_by_bit():
    volume = make_volume(1000, (10, 1), (20, 3), (30, 4), (40, 100))
    file = volume.create("\\a", 6, bit_by_bit=True)
    # It takes 1, then 3 and then 4 clusters, and gives back the last 2 when it is closed.
    assert file.extents == [(0, 10, 1), (1, 20, 3), (4, 30, 2)]
    assert volume.disk.gaps() == [(32, 2), (40, 100)]
    # These are not known to be free, so the file cannot go on there.
    volume.extend(file, 1, bit_by_bit=True)
    assert file.extents[2:] == [(4, 30, 2), (6, 40, 1)]
    other = volume.create("\\b", 33, bit_by_bit=True)
    assert other.extents == [(0, 41, 33)]
    assert volume.create("\\c", 1).extents == [(0, 41 + 48, 1)]


def test_space_behind_the_mft_is_kept_free():
    volume = Ntfs(Disk(800, [File("\\$MFT", [(0, 100, 10)], "system file")]))
    # An eighth of the volume behind the MFT is only used once the rest is full.
    assert volume.create("\\a", 100).extents == [(0, 0, 100)]
    assert volume.create("\\b", 590).extents == [(0, 210, 590)]
    assert volume.create("\\c", 10).extents == [(0, 160, 10)]
    assert volume.create("\\d", 90).extents == [(0, 170, 40), (40, 110, 50)]
    assert volume.disk.free == 0


# Algorithms

@pytest.mark.parametrize("name", simulate.algorithm_names())
def test_algorithms_make_no_mistakes(name):
    algorithm = simulate.load_algorithm(name)
    # In the last two, NTFS takes a cluster where the rest of a file should have gone.
    for number in [*range(400), 713, 912]:
        _, trial = check_puzzle(algorithm, number, HDD)
        assert trial.problem is None, number


@pytest.mark.parametrize(("name", "before", "after"), [
    # A goes to the smallest gap that is large enough and B to where A was.
    ("defragment", "A.A...B..B", "BB.....AA."),
    ("defragment", "ABAB", "ABAB"),
    ("fill_gaps", "A..B.CC", "ACCB..."),
    ("compact", "A..BB.#C.D", "ABBCD.#..."),
    ("compact", "AAA.BBBB.C", "AAABBBBC.."),
    ("compact", "ABABABABA.", "AAAAABBBB."),
    ("compact", ".A#BB", "A.#BB"),
    ("by_folder", "CC.AB.B", "ABBCC.."),
    ("by_folder", "BBBBBAAAA.", "AAAABBBBB."),  # with one free cluster
    ("by_folder", "BB#A", "BB#A"),  # already full
    # B does not use what A has freed.
    ("ud_defrag", "A.A...B..B", "...AA..BB."),
    ("ud_defrag", "ABA.B..", "..BB.AA"),  # except in the next pass
    ("ud_defrag", "BABACAC.....", "CC.....AAABB"),  # A first, as it is in 3 pieces
    ("ud_optimize", "B..A.C...", "ABC......"),
    ("ud_optimize", "BA#.C.A", "AA#BC.."),
])
def test_what_algorithms_do(name, before, after):
    disk = parse_drawing(before)
    simulate.load_algorithm(name).run(disk)
    assert draw(disk) == after


@pytest.mark.parametrize(("name", "before", "after"), [
    # A does not fit anywhere as a whole, so its small piece is joined with a part of the other,
    ("ud_defrag", "AABAAAAAAC......", "..B..AAAACAAAA.."),
    # or with all of it if the rest would be small,
    ("ud_defrag", "AAABAAAACAAAA.......", "...B....CAAAAAAAAAAA"),
    # and also if the large one comes first.
    ("ud_defrag", "AAAAAABAAC......", "AAAA..B..CAAAA.."),
    ("ud_defrag", "AAAABAAAAC......", "AAAABAAAAC......"),  # no small pieces
    ("ud_optimize", "C.AAAAB..", "BCAAAA..."),  # A is too large to be sorted
])
def test_ultradefrag_with_large_files(name, before, after):
    disk = parse_drawing(before)
    disk.cluster_size = 5 * 2 ** 20  # so files and pieces of 4 clusters are large
    simulate.load_algorithm(name).run(disk)
    assert draw(disk) == after


@pytest.mark.parametrize("name", simulate.algorithm_names())
def test_algorithms_on_a_nearly_full_disk(name):
    algorithm = simulate.load_algorithm(name)
    disk = make_disk(PROFILES["busy"], 2 ** 28)
    before = measure(disk, HDD)
    disk.reserved = disk.free
    trial = run_trial(algorithm, disk, before, HDD)
    assert (trial.problem, trial.moves) == (None, 0)
    disk.reserved = disk.free - 50  # less than 1 MiB
    trial = run_trial(algorithm, disk, before, HDD)
    assert trial.problem is None
    assert trial.moves > 0


@pytest.mark.parametrize("name", simulate.algorithm_names())
@pytest.mark.parametrize("record_size", [1, 300])
def test_algorithms_with_a_full_mft(name, record_size):
    algorithm = simulate.load_algorithm(name)
    original = make_disk(PROFILES["full"], 2 ** 27)
    original = Disk(original.clusters, original.files, reserved=original.free - 200,
                    record_size=record_size, free_records=0)
    trial = run_trial(algorithm, original, measure(original, HDD), HDD)
    assert trial.problem is None
    if name in ("compact", "by_folder"):
        assert trial.disk.file(MFT).clusters > original.file(MFT).clusters
        assert trial.layout and trial.layout.fragmented == 0
        if record_size == 1:
            assert any(file.path.endswith(records.LIST) for file in trial.disk.files)


@pytest.mark.parametrize("name", ["compact", "by_folder"])
def test_arranging_again_changes_nothing(name):
    algorithm = simulate.load_algorithm(name)
    disk = make_disk(PROFILES["busy"], 2 ** 30)
    algorithm.run(disk)
    assert len(disk.gaps()) == 1
    assert run_trial(algorithm, disk, measure(disk, HDD), HDD).moves == 0


def test_mistakes_are_found():
    def endless(disk):
        while True:
            disk.move(disk.file("\\A"), 1)
            disk.move(disk.file("\\A"), 0)

    def cut_off(disk):
        disk.file("\\B").extents[:] = [(0, 3, 1)]

    def replace(disk):
        disk.delete(disk.file("\\B"))

    def add(disk):
        disk.append(disk.create("\\C"), 1, 1)

    def move_fixed(disk):
        disk.file("\\#").fixed = None
        disk.move(disk.file("\\#"), 1)

    drawing = "A..BB.#"
    for run, message in [
        (lambda disk: disk.move(disk.file("\\A"), 3), r"not all free \(test_simulator.py line \d+\)"),
        (lambda disk: disk.move(disk.file("\\B"), 1, 1, 1), "in 1 more pieces than before"),
        (lambda disk: {}["oops"], "KeyError: 'oops'"),
        (endless, "still went on"),
        (cut_off, "no longer complete"),
        (replace, "not the same files"),
        (add, "not the same files"),
        (move_fixed, "is no longer where it was"),
    ]:
        problem = try_out(run, drawing).problem
        assert problem
        assert pytest.raises(AssertionError, match=message).matches(AssertionError(problem)), problem


def test_algorithms_may_fragment_files_if_they_say_so():
    def split(disk):
        disk.move(disk.file("\\B"), 1, 1, 1)

    def split_and_fail(disk):
        split(disk)
        raise KeyError("oops")

    def problem(run, **settings):
        disk = parse_drawing("A..BB.#")
        algorithm = SimpleNamespace(run=run, **settings)
        trial = run_trial(algorithm, disk, measure(disk, HDD), HDD)
        assert trial.layout and trial.layout.extra_pieces == 1
        return trial.problem

    assert problem(split, MAY_FRAGMENT=True) is None
    assert problem(split, MAY_FRAGMENT=False) == "the files are in 1 more pieces than before"
    # Other mistakes are still found.
    assert "KeyError: 'oops'" in (problem(split_and_fail, MAY_FRAGMENT=True) or "")


def test_replay_refuses_moves_onto_other_files():
    disk = parse_drawing("AAB.")
    with pytest.raises(DiskError, match="Windows would refuse"):
        replay(disk, [("\\A", 0, [(0, 2)], 2)])
    with pytest.raises(DiskError, match="Windows would refuse"):
        replay(disk, [("\\A", 0, [(1, 1)], 3)])


def test_measure():
    layout = measure(parse_drawing("ABAB..C.#.#"), HDD)
    assert (layout.files, layout.fragmented, layout.extra_pieces) == (3, 2, 2)
    assert (layout.gaps, layout.largest_gap) == (3, 2)


# Drives

def test_clock():
    # 1 cluster per second, seeks from 10 to 110 seconds
    drive = Drive(4096, 4096, 10, 110, 1000, buffer=2 * 4096)
    clock = Clock(drive, parse_drawing("." * 100))
    clock.access(0, 5)
    assert clock.seconds == 5
    clock.access(5, 5)  # goes on without a delay
    assert clock.seconds == 10
    clock.access(12, 1)  # faster to wait for it than to seek
    assert clock.seconds == 13
    clock.access(9, 1)  # back by 4% of the disk
    assert clock.seconds == pytest.approx(13 + 10 + 100 * 0.2 + 1)

    clock = Clock(drive, parse_drawing("." * 100))
    clock.move(None, 0, [(0, 3)], 66)
    # Reads 2, goes 64 further on, writes 2, comes back by 66 and does the same again.
    forward, back = min(10 + 100 * 0.8, 64), 10 + 100 * 0.66 ** 0.5
    assert clock.seconds == pytest.approx(6 + 2 * forward + back + 1000)


def test_reading_time():
    together = parse_drawing("AABBCC" + "." * 500)
    apart = parse_drawing("AA" + "." * 250 + "BB" + "." * 250 + "CC")
    fragmented = parse_drawing("ABCABC" + "." * 500)
    for drive in DRIVES.values():
        assert reading_time(drive, together) < reading_time(drive, fragmented)
        assert reading_time(drive, together) < reading_time(drive, apart)


# Drawings and made-up disks

def test_drawings():
    drawing = "AB..#aA0##."
    disk = parse_drawing(drawing)
    assert draw(disk) == drawing
    assert disk.file("\\A").extents == [(0, 0, 1), (1, 6, 1)]
    assert not disk.file("\\#").movable
    for bad in ("", "A B", "A-"):
        with pytest.raises(ValueError, match="not a drawing"):
            parse_drawing(bad)


def test_overview():
    assert overview(parse_drawing("AABCB.##"), width=4) == ["==%=", "%.##"]
    assert overview(parse_drawing("AAAB....###."), width=3, height=1) == ["=.#"]
    disk = make_disk(PROFILES["system"], 2 ** 28)
    lines = overview(disk, 50, 7)
    assert [len(line) for line in lines] == [50] * 7


@pytest.mark.parametrize("profile", PROFILES.values(), ids=PROFILES)
def test_made_up_disks(profile):
    disk = make_disk(profile, 2 ** 31, seed=1)
    assert disk.copy().gaps() == disk.gaps()
    assert 1 - disk.free / disk.clusters == pytest.approx(profile.full, abs=0.02)
    assert any(file.fragments > 1 for file in disk.files)
    assert any(not file.movable for file in disk.files)

    def extents(disk):
        return {file.path: file.extents for file in disk.files}

    assert extents(make_disk(profile, 2 ** 31, seed=1)) == extents(disk)
    assert extents(make_disk(profile, 2 ** 31, seed=2)) != extents(disk)


@pytest.mark.parametrize("size", [2 ** 19, 2 ** 30, 6 * 2 ** 30 + 4096, 2 ** 37, 2 ** 44])
def test_system_files_fit_on_disks_of_any_size(size):
    clusters = size // 4096
    for profile in PROFILES.values():
        disk = Disk(clusters, system_files(clusters, profile))
        _, start, count = disk.file("\\$MFT").extents[0]
        if size > 2 ** 20:  # there is no space for that on tiny ones
            assert disk.is_free(start + count, 1)


def test_made_up_disk_without_space():
    disk = make_disk(PROFILES["full"], 2 ** 26, full=1)
    assert (disk.free, disk.available) == (1024, 0)


def test_puzzles_are_varied():
    drawings = [draw(make_puzzle(number)) for number in range(300)]
    assert any("." not in drawing for drawing in drawings)
    assert any("#" in drawing for drawing in drawings)
    assert any(0 < make_puzzle(number).available < make_puzzle(number).free
               for number in range(300))
    assert sum(make_puzzle(number).record_size == 1 for number in range(300)) > 30
    assert max(map(len, drawings)) > 100
    assert draw(make_puzzle(50)) == drawings[50]


# Maps

def test_map_round_trip(tmp_path):
    path = tmp_path / "disk.map.gz"
    files = [
        File("\\\u0416 \ud800.txt", [(0, 5, 2), (2, 1, 1)], modified=1_700_000_000, accessed=5),
        File("\\sparse", [(0, 10, 1), (16, 11, 2)], "compressed or sparse"),
        File("", [(0, 0, 1)]),
    ]
    write_map(path, Disk(20, files, 8192, reserved=3))
    disk = read_map(path)
    assert (disk.record_size, disk.free_records) == (1024, None)
    assert (disk.clusters, disk.cluster_size, disk.reserved) == (20, 8192, 3)
    assert [
        (file.path, file.extents, file.fixed, file.modified, file.accessed) for file in disk.files
    ] == [(file.path, file.extents, file.fixed, file.modified, file.accessed) for file in files]
    with pytest.raises(FileExistsError):
        write_map(path, disk)


def test_records_in_a_map(tmp_path):
    path = tmp_path / "disk.map.gz"
    files = [File(MFT, [(0, 0, 64)], "system file"), File("\\a", [(0, 64, 9)], others=(344, 96))]
    write_map(path, Disk(100, files, record_size=4096, free_records=7).copy())
    disk = read_map(path)
    assert (disk.record_size, disk.free_records) == (4096, 7)
    assert [file.others for file in disk.files] == [None, (344, 96)]


HEADER = '{"format": "defrag map", "version": 1, "cluster_size": 4096, "clusters": 9}\n'


def test_map_without_a_reserve(tmp_path):
    path = tmp_path / "old.map.gz"
    path.write_bytes(gzip.compress(HEADER.replace(": 9}", ": 9000}").encode()))
    assert read_map(path).reserved == 1024


@pytest.mark.parametrize(("content", "message"), [
    (b"", "not a disk map"),
    (b"hello", "not a disk map"),
    (gzip.compress(b""), "not a disk map"),
    (gzip.compress(b"hello"), "not a disk map"),
    (gzip.compress(b"[]"), "not a disk map"),
    (gzip.compress(HEADER.replace("1,", "2,").encode()), "version 2"),
    (gzip.compress(f"{HEADER}{{}}".encode()), "damaged"),
    (gzip.compress(HEADER.encode() * 50)[:-12], "damaged"),
    (gzip.compress(f'{HEADER}{{"path": "a", "extents": [[8, 2]]}}'.encode()), "contradicts itself"),
])
def test_damaged_maps(tmp_path, content, message):
    path = tmp_path / "bad.map.gz"
    path.write_bytes(content)
    with pytest.raises(MapError, match=message):
        read_map(path)


# simulate.py

@pytest.fixture
def run(capsys):
    """Return a function that runs simulate.py and returns its code, output and errors."""

    def run_simulate(*args):
        code = simulate.main([str(arg) for arg in args])
        return code, *capsys.readouterr()

    return run_simulate


def test_list(run):
    code, output, _ = run("list")
    assert code == 0
    assert "  compact       Move all files together" in output
    assert "_layout" not in output
    assert "  busy          logs" in output


def test_watch(run):
    code, output, _ = run("watch", "fill_gaps", "A..B.CC")
    assert code == 0
    assert output == "A..B.CC\nACCB...  C: 2 from 5 to 1\n1 moves of 2 clusters in total\n"
    assert run("watch", "compact", "60")[0] == 0
    code, _, errors = run("watch", "compact", "A B")
    assert code == 1
    assert "not a drawing" in errors


def test_own_algorithm(run, tmp_path):
    path = tmp_path / "mine.py"
    path.write_text('"""Break things.\n\nMore."""\n\ndef run(disk):\n'
                    "    for file in disk.files:\n        disk.move(file, 0)\n")
    code, output, _ = run("check", path)
    assert code == 1
    assert "mine FAILED on disk 1: MoveError: cannot move" in output
    assert "(mine.py line 7)" in output
    assert "    before: " in output
    code, output, _ = run("bench", path, "--disk", "full")
    assert code == 1
    assert "    FAILED: MoveError" in output

    path.write_text("")
    code, _, errors = run("check", path)
    assert code == 1
    assert "has no run(disk) function" in errors
    assert "no file" in run("check", tmp_path / "missing.py")[2]
    assert "no algorithm called nothing; there are by_folder, compact" in run("check", "nothing")[2]


def test_check(run):
    assert run("check", "defragment", "compact", "-n", 20)[:2] == (
        0, "defragment: no mistakes on 20 disks\ncompact: no mistakes on 20 disks\n")


def test_new_show_and_bench(run, tmp_path):
    path = tmp_path / "small.map.gz"
    code, output, _ = run("new", "busy", path, "--size", "1G", "--full", "60%", "--seed", 3)
    assert code == 0
    assert "1.00 GiB, 60% full" in output
    assert run("new", "busy", path)[0] == 1  # exists already

    before = run("show", path)[1]
    after = run("show", path, "--after", "compact")[1]
    assert "\n0 files are fragmented, into 0 extra pieces\n1 gaps" in after
    assert "\n0 files are fragmented" not in before

    code, output, _ = run("bench", "--disk", path, "--drive", "ssd")
    assert code == 0
    lines = output.splitlines()
    assert lines[0].startswith(f"{path}: 1.00 GiB, 60% full")
    assert [line.split()[0] for line in lines[1:]] == [
        "algorithm", "(before)", *simulate.algorithm_names()]

    code, output, _ = run("bench", "compact", "--disk", path, "--csv")
    before, after = csv.DictReader(io.StringIO(output))
    assert (before["algorithm"], after["algorithm"]) == ("", "compact")
    assert int(before["extra_pieces"]) > int(after["extra_pieces"]) == 0
    assert float(before["reading_seconds"]) > float(after["reading_seconds"])
    assert int(after["moved_bytes"]) % 4096 == 0
    assert "no disk map missing" in run("bench", "--disk", "missing")[2]


# Sizes and other arguments

@pytest.mark.parametrize(("size", "expected"), [
    (0, "0 B"),
    (1023, "1023 B"),
    (1024, "1.00 KiB"),
    (1536, "1.50 KiB"),
    (1024**2, "1.00 MiB"),
    (1024**5, "1.00 PiB"),
    (1024**6, "1024.00 PiB"),  # there is no larger unit
])
def test_format_size(size, expected):
    assert sizes.format_size(size) == expected


@pytest.mark.parametrize(("text", "expected"), [
    ("0", 0),
    ("512", 512),
    ("512B", 512),
    ("64K", 64 * 1024),
    ("64kb", 64 * 1024),
    ("1.5 MiB", 3 * 512 * 1024),
    ("1G", 1024**3),
    ("2T", 2 * 1024**4),
])
def test_parse_size(text, expected):
    assert sizes.parse_size(text) == expected


@pytest.mark.parametrize("text", ["", "K", "-1", "1X", "1KK", "1.", "\u0661"])
def test_invalid_size(text):
    with pytest.raises(argparse.ArgumentTypeError, match="not a size"):
        sizes.parse_size(text)


def test_parse_count():
    assert simulate.parse_count("10") == 10
    for text in ("", "0", "-1", "1.5", "\u0661"):
        with pytest.raises(argparse.ArgumentTypeError, match="not a positive whole number"):
            simulate.parse_count(text)


# diskmap.py

@pytest.mark.parametrize("text", ["C", "c", "C:", "c:\\", "C:/"])
def test_parse_drive(text):
    assert diskmap.parse_drive(text) == "C:"


@pytest.mark.parametrize("text", ["", "CC", "1:", "C:\\dir", "\\\\server\\share"])
def test_invalid_drive(text):
    with pytest.raises(argparse.ArgumentTypeError, match="not a drive letter"):
        diskmap.parse_drive(text)


def u16(text):
    return text.encode("utf-16-le", "surrogatepass")


def chain(items):
    """Join structures whose second or, for names, first field says where the next one is."""
    data = b""
    for i, (step_at, item) in enumerate(items):
        item += bytes(-len(item) % 8)
        step = 0 if i == len(items) - 1 else len(item)
        data += item[:step_at] + struct.pack("<I", step) + item[step_at + 4:]
    return data


def layout_name(parent, name, flags):
    text = u16(name)
    return 0, struct.pack("<IIQII", 0, flags, parent, len(text), 0) + text


def layout_stream(identifier, kind, pointers, flags=0, attribute_flags=0, size=0):
    """pointers is [(next vcn, lcn), ...]"""
    text = u16(identifier)
    text += bytes(-(48 + len(text)) % 8)
    extents = struct.pack("<I4xI4xq", 3, len(pointers), 0)
    extents += b"".join(struct.pack("<qq", *pointer) for pointer in pointers)
    return 4, struct.pack(
        "<IIIIqqIIII", 1, 0, flags, 48 + len(text) if pointers else 0, 0, size, 0, kind,
        attribute_flags, len(u16(identifier)),
    ) + text + extents


def layout_file(record, names, streams, modified=0, accessed=0):
    parts = [
        chain(names),
        chain(streams),
        struct.pack("<qqqqIIIQI", 0, accessed, modified, 0, 0, 0, 0, 0, 0),
    ]
    offsets = [48 + sum(map(len, parts[:i])) if part else 0 for i, part in enumerate(parts)]
    sequence = 7 << 48  # says how often the record was reused
    return 4, struct.pack("<IIIIQIIII8x", 1, 0, 0, 0, sequence | record, *offsets, 60) + b"".join(parts)


def parse(*files):
    data = chain(files)
    return list(diskmap.parse_layout(struct.pack("<IIII", len(files), 16, 1, 0) + data))


SEQUENCE = 3 << 48
FILES = [
    layout_file(0, [layout_name(SEQUENCE | 5, "$MFT", 3)], [layout_stream("", 0x80, [(8, 100)])]),
    layout_file(5, [layout_name(SEQUENCE | 5, ".", 3)],
                [layout_stream("", 0xA0, [(1, 90)])]),
    layout_file(11, [layout_name(SEQUENCE | 5, "$Extend", 3)], []),
    layout_file(30, [layout_name(SEQUENCE | 11, "$UsnJrnl", 3)],
                [layout_stream(":$J:$DATA", 0x80, [(16, -1), (18, 80)], 0, 0x200)]),
    layout_file(40, [layout_name(SEQUENCE | 5, "b dir", 3)],
                [layout_stream("", 0xA0, [(1, 91)])]),
    # With a short name first, then a hard link in another folder
    layout_file(41, [layout_name(SEQUENCE | 40, "SECRET~1.TXT", 2),
                     layout_name(SEQUENCE | 40, "Secret plan \u0416.txt", 1),
                     layout_name(SEQUENCE | 5, "link.txt", 0)],
                [layout_stream("", 0x80, [(2, 10), (5, 20)]),
                 layout_stream(":private:$DATA", 0x80, [(1, 30)])],
                modified=133_444_800_000_000_000, accessed=133_444_800_010_000_000),
    layout_file(42, [layout_name(SEQUENCE | 40, "A.txt", 3)],
                [layout_stream("", 0x80, [(3, 40)], attribute_flags=0x800)]),
    layout_file(43, [layout_name(SEQUENCE | 5, "pagefile.sys", 3)],
                [layout_stream("", 0x80, [(4, 50)])]),
    layout_file(44, [layout_name(SEQUENCE | 5, "a.bin", 3)],
                [layout_stream("", 0x80, [(4, 60)], flags=1)]),
    layout_file(45, [layout_name(SEQUENCE | 5, "small.txt", 3)], []),
]


def test_parse_layout():
    entry = parse(*FILES)[5]
    assert entry.record == 41
    assert entry.names == [(40, "SECRET~1.TXT", False), (40, "Secret plan \u0416.txt", True),
                           (5, "link.txt", False)]
    assert [(stream.identifier, stream.extents) for stream in entry.streams] == [
        ("", [(0, 10, 2), (2, 20, 3)]), (":private:$DATA", [(0, 30, 1)])]
    assert (entry.modified, entry.accessed) == (1_700_006_400, 1_700_006_401)
    assert parse(*FILES)[9].streams == []
    assert list(diskmap.parse_layout(struct.pack("<IIII", 0, 0, 1, 0))) == []


def test_list_files():
    files = diskmap.list_files(parse(*FILES), keep_names=True)
    assert {file.path: file.fixed for file in files} == {
        "\\$MFT": "system file",
        "\\": "system file",
        "\\$Extend\\$UsnJrnl:$J": "system file",
        "\\b dir\\": None,
        "\\b dir\\Secret plan \u0416.txt": None,
        "\\b dir\\Secret plan \u0416.txt:private": None,
        "\\b dir\\A.txt": "compressed or sparse",
        "\\pagefile.sys": "kept open by Windows",
        "\\a.bin": "marked as immovable by Windows",
    }


def test_hidden_names(monkeypatch):
    monkeypatch.setattr(diskmap, "COMMON_EXTENSION", 3)
    files = diskmap.list_files(parse(*FILES), keep_names=False)
    assert [file.path for file in files] == [
        "\\$MFT", "\\", "\\$Extend\\$UsnJrnl:$J",
        "\\2\\", "\\2\\2.txt", "\\2\\2.txt:2", "\\2\\1.txt",
        "\\pagefile.sys", "\\1",  # .bin is rare here, so it is hidden too
    ]


def test_what_else_is_in_the_first_record():
    # From C: of Windows Server 2025, where the whole records have 608 and 472 bytes
    for names, size in (["N" * 8, "N" * 16], 608), (["N" * 5], 472):
        entry, = parse(layout_file(50, [layout_name(5, name, 0) for name in names], [
            layout_stream("::$STANDARD_INFORMATION", 0x10, [], size=72),
            layout_stream("::$FILE_NAME", 0x30, [], size=82),
            layout_stream(":$I30:$INDEX_ROOT", 0x90, [], size=56),
            layout_stream("", 0xA0, [(1, 500)], size=4096),
            layout_stream(":$I30:$BITMAP", 0xB0, [], size=8),
        ]))
        others = diskmap.what_else(entry)
        index = records.extents_attribute_size(6, len("$I30"))
        assert others == (size - index - (1024 - records.capacity(1024)), 32 * (1 + len(names)) + 80)
    # The contents of a file that Windows has compressed on its own are nothing but a hole.
    entry, = parse(layout_file(51, [layout_name(5, "N", 0)], [
        layout_stream("", 0x80, [(912, -1)], 0, 0x200),
        layout_stream(":WofCompressedData:$DATA", 0x80, [(87, 2320)]),
    ]))
    assert diskmap.what_else(entry) == (records.name_size(1) + 80, 64)


def test_hidden_names_do_not_change_the_records():
    entries = parse(layout_file(50, [layout_name(5, "N" * 200, 3)], [
        layout_stream("::$STANDARD_INFORMATION", 0x10, [], size=72),
        layout_stream("", 0x80, [(17, 500)]),
    ]), layout_file(51, [layout_name(5, "small", 3)], [layout_stream("", 0x80, [(16, 600)])]))
    for keep_names in True, False:
        files = diskmap.list_files(entries, keep_names)
        assert [file.others for file in files] == [records.usual_others(200), None]


def test_folders_in_a_circle():
    entries = parse(layout_file(50, [layout_name(51, "a", 3)], []),
                    layout_file(51, [layout_name(50, "b", 3)], []))
    paths = diskmap.Paths(entries, keep_names=True)
    assert not paths.is_system_file(50)
    assert paths.path(50).endswith("\\b\\a")


def test_make_consistent():
    files = [
        File("\\a", [(0, 0, 4)]),
        File("\\b", [(0, 10, 2), (2, 3, 2)]),  # claims a cluster of a
        File("\\c", [(0, 6, 2)]),  # free by the time the bitmap was read
        File("\\c", [(0, 14, 1)]),  # has the same name
        File("\\d", [(0, 19, 5)]),  # past the end
    ]
    disk, unknown = diskmap.make_consistent(files, [(5, 4), (13, 1), (17, 3)], 20, 4096)
    assert {file.path: file.extents for file in disk.files} == {
        "\\a": [(0, 0, 4)],
        "\\c": [(0, 6, 2)],
        "(unknown)": [(0, 4, 1), (1, 9, 4), (5, 14, 3)],
    }
    assert not disk.file("(unknown)").movable
    assert unknown == 8
    assert disk.gaps() == [(5, 1), (8, 1), (13, 1), (17, 3)]

    disk, unknown = diskmap.make_consistent(files[:1], [(4, 16)], 20, 4096)
    assert unknown == 0
    assert [file.path for file in disk.files] == ["\\a"]


def test_count_free_records():
    # The first 24 are for system files, and the last ones are not records yet.
    bitmap = bytes([0xFF, 0xFF, 0, 0b00000101, 0, 0xFF])
    assert diskmap.count_free_records(bitmap, 40) == 6 + 8
    assert diskmap.count_free_records(bitmap, 44) == 6 + 8
    assert diskmap.count_free_records(bitmap, 20) == 0


def test_diskmap_only_works_on_windows(capsys):
    assert diskmap.main(["C:", "c.map.gz"]) == 1
    assert "only works on Windows" in capsys.readouterr().err
