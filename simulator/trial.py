"""Runs algorithms on simulated disks, measures the outcome and looks for mistakes."""

import time
import traceback
from dataclasses import dataclass
from pathlib import Path

from simulator.disk import MFT, Disk, DiskError, merge_extents
from simulator.drives import Clock, reading_time
from simulator.generate import make_puzzle
from simulator.records import LIST, owner_path

# An algorithm that moves everything this many times over is not going to finish.
MOST_MOVES_PER_CLUSTER = 100


class EndlessMoves(Exception):
    """An algorithm keeps moving the same clusters around."""


@dataclass(frozen=True)
class Layout:
    """How well a disk is laid out. Leaves out what cannot be moved."""

    files: int
    fragmented: int  # files in more than one piece
    extra_pieces: int  # beyond the first one of each file
    gaps: int
    largest_gap: int  # clusters
    reading: float  # estimated seconds to read all files


def measure(disk, drive):
    fragments = [file.fragments for file in disk.files if file.movable]
    return Layout(
        files=len(fragments),
        fragmented=sum(count > 1 for count in fragments),
        extra_pieces=sum(fragments) - len(fragments),
        gaps=len(disk.gaps()),
        largest_gap=(disk.largest_gap() or (0, 0))[1],
        reading=reading_time(drive, disk),
    )


@dataclass
class Trial:
    """What an algorithm did to a copy of a disk."""

    disk: Disk  # afterwards
    layout: Layout | None = None  # afterwards; None if the disk is no longer valid
    moves: int = 0
    moved: int = 0  # clusters
    seconds: float = 0  # that the drive would need, as an estimate
    computing: float = 0  # seconds that the algorithm and the simulator took here
    problem: str | None = None  # what the algorithm did wrong


def run_trial(algorithm, original, before, drive, on_move=None, on_take=None):
    """Run an algorithm on a copy of a disk.

    It can set MAY_FRAGMENT = True if leaving the files in more pieces is not a mistake.
    before is the Layout of the original. on_move is called after each move, with the disk
    followed by the arguments of Disk.on_move, and on_take likewise when NTFS took clusters.
    """
    disk = original.copy()
    trial = Trial(disk)
    clock = Clock(drive, disk)
    limit = MOST_MOVES_PER_CLUSTER * disk.clusters

    def count_move(file, vcn, sources, lcn):
        clock.move(file, vcn, sources, lcn)
        trial.moves += 1
        trial.moved += sum(count for _, count in sources)
        if on_move:
            on_move(disk, file, vcn, sources, lcn)
        if trial.moved > limit:
            raise EndlessMoves("it moved everything many times over and still went on")

    disk.on_move = count_move
    if on_take:
        disk.on_take = lambda *args: on_take(disk, *args)
    started = time.perf_counter()
    try:
        algorithm.run(disk)
    except Exception as exc:  # noqa: BLE001 (any error is a mistake in the algorithm)
        trial.problem = describe_error(exc)
    trial.computing = time.perf_counter() - started
    trial.seconds = clock.seconds

    damage = find_damage(original, disk)
    if damage:
        # Worse than an error, and the reason for it in case there was one as well
        trial.problem = damage
        return trial
    trial.layout = measure(disk, drive)
    # If the MFT has grown, it can be in the only place that was large enough for a file.
    if (not trial.problem and not getattr(algorithm, "MAY_FRAGMENT", False)
            and trial.layout.extra_pieces > before.extra_pieces
            and mft_size(disk) == mft_size(original)):
        trial.problem = (f"the files are in {trial.layout.extra_pieces - before.extra_pieces} "
                         "more pieces than before")
    return trial


def mft_size(disk):
    return sum(file.clusters for file in disk.files if file.path == MFT)


def describe_error(exc):
    """Return the message and the line of the algorithm that it comes from."""
    simulator = Path(__file__).parent
    frames = [frame for frame in traceback.extract_tb(exc.__traceback__)
              if Path(frame.filename).parent != simulator]
    where = f" ({Path(frames[-1].filename).name} line {frames[-1].lineno})" if frames else ""
    return f"{type(exc).__name__}: {exc}{where}"


def find_damage(original, disk):
    """Return what is wrong with a disk that can only differ in where files are, or None.

    NTFS may also have taken clusters for the MFT and for the lists of files.
    Disk.move does not let this happen, but an algorithm might have changed the disk in
    another way.
    """
    old = {file.path: file for file in original.files}
    new = {file.path: file for file in disk.files}
    if old.keys() - new.keys() or any(
        not path.endswith(LIST) or owner_path(path) not in map(owner_path, old)
        for path in new.keys() - old.keys()
    ):
        return "there are not the same files on the disk as before"
    for path, file in new.items():
        before = old.get(path, file)
        extents = file.extents
        if path == MFT:  # may have grown
            extents = merge_extents([
                (vcn, lcn, min(count, before.clusters - vcn))
                for vcn, lcn, count in extents if vcn < before.clusters
            ])
        if file.fixed != before.fixed or (file.fixed and extents != before.extents):
            return f"{path} is no longer where it was, but it cannot be moved"
        if file.movable:
            end = 0
            for vcn, _, count in file.extents:
                if vcn != end:
                    break
                end += count
            if end != file.clusters or end < before.clusters or (
                end > before.clusters and not path.endswith(LIST)
            ):
                return f"{path} is no longer complete"
    try:
        gaps = disk.copy().gaps()
    except DiskError as exc:
        return str(exc)
    if gaps != disk.gaps():
        return "clusters are marked as free that are in use, or the other way round"
    return None


def clusters_of(disk):
    """Return what is in each cluster: (path, number within the file) or None."""
    clusters = [None] * disk.clusters
    for file in disk.files:
        for vcn, lcn, count in file.extents:
            for i in range(count):
                clusters[lcn + i] = file.path, vcn + i
    return clusters


def replay(disk, moves):
    """Carry out [(path, vcn, sources, lcn), ...] one cluster at a time.

    The first cluster of a source is None if NTFS has taken the target for itself.
    Does the same as Disk.move in the simplest possible way, as a second opinion on it.
    """
    clusters = clusters_of(disk)
    for path, vcn, sources, target in moves:
        for start, count in sources:
            for i in range(count):
                if clusters[target + i] is not None or (
                    start is not None and clusters[start + i] != (path, vcn + i)
                ):
                    raise DiskError(f"{path} was moved in a way that Windows would refuse")
            for i in range(count):
                clusters[target + i] = path, vcn + i
                if start is not None:
                    clusters[start + i] = None
            vcn += count
            target += count
    return clusters


def check_puzzle(algorithm, number, drive):
    """Run an algorithm on one of the tiny disks. Return (disk, trial)."""
    disk = make_puzzle(number)
    moves = []
    trial = run_trial(algorithm, disk, measure(disk, drive), drive,
                      lambda _, file, *move: moves.append((file.path, *move)),
                      lambda _, file, vcn, lcn, count: moves.append(
                          (file.path, vcn, [(None, count)], lcn)))
    try:
        if not trial.problem and replay(disk, moves) != clusters_of(trial.disk):
            trial.problem = "the moves do not lead to what is on the disk now"
    except DiskError as exc:
        trial.problem = str(exc)
    return disk, trial
