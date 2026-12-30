"""Makes up disks that are fragmented by use, as far as possible like real ones."""

import random
from dataclasses import dataclass
from itertools import pairwise

from simulator.disk import MFT, Disk, File
from simulator.drawing import FIXED, NAMES
from simulator.ntfs import Ntfs

KIB, MIB, GIB = 1024, 1024 ** 2, 1024 ** 3
CLUSTER_SIZE = 4096
SYSTEM_FILE = "system file"
MFT_START = 786432  # where Windows puts it when it formats a volume that is large enough
GROWING_AT_ONCE = 6
FILES_PER_INDEX_CLUSTER = 30
FIRST_DAY = 1_600_000_000


@dataclass(frozen=True)
class Profile:
    """How a volume has been used."""

    description: str
    size: int  # bytes
    full: float  # share of the volume that is in use in the end
    typical_file: int  # bytes; half of the files are larger
    spread: float  # sigma of the log-normal distribution of the file sizes
    growing: float  # share of files that are written bit by bit, alongside others
    turnover: float  # how often the whole contents have been deleted and replaced
    folder_files: int  # files per folder, on average
    page_file: float = 0  # share of the volume


PROFILES = {
    "system": Profile("programs and documents, many of them small", 16 * GIB, 0.7,
                      24 * KIB, 2.2, 0.1, 1.0, 20, page_file=0.05),
    "media": Profile("large files that are mostly kept", 256 * GIB, 0.9,
                     20 * MIB, 1.8, 0.3, 0.3, 15),
    "busy": Profile("logs, databases and downloads that grow at the same time", 16 * GIB, 0.8,
                    256 * KIB, 2.0, 0.6, 2.0, 40),
    "full": Profile("hardly any space left", 16 * GIB, 0.97,
                    128 * KIB, 2.2, 0.2, 1.5, 20, page_file=0.03),
}


class Usage:
    """Writes and deletes files the way programs do."""

    def __init__(self, volume, profile, rng):
        self.volume = volume
        self.disk = volume.disk
        self.profile = profile
        self.rng = rng
        self.folders = [("", None, [])]  # (path, index, files); the root has no index here
        self.growing = []  # [file, clusters still to come, step]
        self.files = 0
        self.written = 0  # clusters
        self.names = 0

    def new_file(self):
        rng, profile = self.rng, self.profile
        size = rng.lognormvariate(0, profile.spread) * profile.typical_file
        if rng.random() < 1 / profile.folder_files:
            parent = rng.choice(self.folders)[0]
            path = f"{parent}\\folder{self.next_name()}"
            self.folders.append((path, self.volume.create(f"{path}\\", 1), []))
            if not self.disk.available:
                return
        # A single file must not decide what the whole disk looks like.
        clusters = min(int(size / CLUSTER_SIZE), self.disk.clusters // 20, self.disk.available)
        clusters = max(clusters, 1)
        growing = rng.random() < profile.growing
        first = min(clusters, 16) if growing else clusters
        path, index, files = rng.choice(self.folders)
        # Accessed at some point between being written and today
        modified = FIRST_DAY + self.names * 60
        file = self.volume.create(f"{path}\\{self.next_name()}.bin", first, growing, modified,
                                  modified + int(rng.random() ** 3 * 10_000_000))
        self.written += first
        self.files += 1
        files.append(file)
        if index and len(files) % FILES_PER_INDEX_CLUSTER == 0 and self.disk.available:
            self.volume.extend(index, 1)
        if clusters > first:
            # Large files are written in larger pieces.
            self.growing.append([file, clusters - first, max(clusters // 50, 16)])

    def next_name(self):
        # In a random order, because folders are not filled alphabetically.
        self.names += 1
        return f"{self.rng.randrange(1000):03}-{self.names}"

    def grow_file(self):
        entry = self.rng.choice(self.growing)
        file, missing, step = entry
        piece = min(missing, step * self.rng.randint(1, 4), self.disk.available)
        if piece:
            self.volume.extend(file, piece, bit_by_bit=True)
            self.written += piece
            entry[1] -= piece
        if not piece or not entry[1]:
            self.growing.remove(entry)

    def fill(self, used):
        """Write files until this many clusters are in use."""
        while self.disk.clusters - self.disk.free < used:
            if self.growing and (len(self.growing) >= GROWING_AT_ONCE or self.rng.random() < 0.7):
                self.grow_file()
            else:
                self.new_file()

    def clean_up(self, used):
        """Delete files until at most this many clusters are in use."""
        while self.files and self.disk.clusters - self.disk.free > used:
            _, _, files = self.rng.choice(self.folders)
            if not files:
                continue
            if self.rng.random() < 0.1:
                doomed = files[:]
            else:
                doomed = [self.rng.choice(files)]
            for file in doomed:
                self.volume.delete(file)
                files.remove(file)
                self.files -= 1
                # This may have been one that was still being written.
                self.growing = [entry for entry in self.growing if entry[0] is not file]


def system_files(clusters, profile):
    """Return the files that a volume has from the start and that stay where they are."""
    mft_start = MFT_START if clusters > 2 * MFT_START else clusters // 3
    mean_file = 2.718 ** (profile.spread ** 2 / 2) * profile.typical_file
    mft_size = int(clusters * CLUSTER_SIZE / mean_file * KIB / CLUSTER_SIZE) + 64
    log_size = min(clusters // 100 + 1, 64 * MIB // CLUSTER_SIZE)
    bitmap_size = clusters // 8 // CLUSTER_SIZE + 1
    # Nothing is directly behind the $MFT, as NTFS keeps files out of there.
    places = [
        ("$Boot", 0, 2),
        ("$LogFile", mft_start - bitmap_size - log_size, log_size),
        ("$Bitmap", mft_start - bitmap_size, bitmap_size),
        ("$MFT", mft_start, mft_size),
        ("pagefile.sys", max(clusters * 2 // 3, mft_start + mft_size),
         int(clusters * profile.page_file)),
    ]
    return [File(f"\\{name}", [(0, lcn, count)], SYSTEM_FILE)
            for name, lcn, count in places if count]


def make_disk(profile, size=None, full=None, seed=0):
    """Return a disk that was used as a profile describes. The same seed gives the same disk."""
    clusters = (size or profile.size) // CLUSTER_SIZE
    used = int(clusters * (profile.full if full is None else full))
    disk = Disk(clusters, system_files(clusters, profile), CLUSTER_SIZE)
    use(Ntfs(disk), profile, used, seed)
    return disk


def use(volume, profile, used, seed=0):
    """Write and delete files as a profile describes, until used clusters are in use.

    The volume is mounted again each time that files have been deleted. A real one often is
    not, and then more of its gaps stay unused.
    """
    used = min(used, volume.disk.clusters - volume.disk.reserved)
    usage = Usage(volume, profile, random.Random(seed))
    usage.fill(used)
    # There are no files if the system files alone take more than that.
    while usage.files and usage.written < used * (1 + profile.turnover):
        usage.clean_up(int(used * 0.85))
        volume.restart()
        usage.fill(used)


def make_puzzle(number):
    """Return a tiny disk with files in random pieces, for finding mistakes in algorithms.

    The same number gives the same disk. Higher numbers give larger disks, up to 200
    clusters. Some are completely full or empty, or have pieces that cannot be moved or
    free clusters that Windows keeps. On some, NTFS needs another cluster for each file in
    more than about three pieces, which it would only do for thousands of them otherwise.
    """
    rng = random.Random(number)
    clusters = rng.randint(1, min(8 + number // 2, 200))
    free = rng.choice([0, 1, rng.randint(0, clusters), rng.randint(0, clusters // 4)])
    fixed = rng.choice([0, 0, rng.randint(0, clusters // 4)])
    names = list(NAMES)
    rng.shuffle(names)

    pieces = []  # (path or None, vcn, count)
    left = clusters
    largest = rng.choice([2, 5, 20, 60])
    while left > 0:
        if free > 0:
            path, size = None, rng.randint(1, free)
            free -= size
        elif fixed > 0:
            path, size, fixed = f"\\{FIXED}", fixed, 0
        elif names:
            path = f"\\{rng.randint(1, 3)}\\{names.pop()}"
            size = rng.randint(1, largest)
        else:
            path, size = None, left
        size = min(size, left)
        left -= size
        cuts = rng.sample(range(1, size), min(rng.choice([0, 0, 1, 2, 5]), size - 1))
        edges = [0, *sorted(cuts), size]
        pieces += [(path, vcn, end - vcn) for vcn, end in pairwise(edges)]
    rng.shuffle(pieces)

    extents = {}
    lcn = 0
    for path, vcn, count in pieces:
        if path:
            extents.setdefault(path, []).append((vcn, lcn, count))
        lcn += count
    files = [
        File(path, sorted(own), "marked # in the drawing" if path[-1] == FIXED else None,
             modified=rng.randrange(1000), accessed=rng.randrange(1000))
        for path, own in sorted(extents.items())
    ]
    free = sum(count for path, _, count in pieces if not path)
    reserved = rng.choice([0, 0, rng.randint(0, free)])
    # There has to be enough space for NTFS, or an algorithm could get stuck halfway without
    # having made a mistake: a list for each file, and one cluster for the MFT to grow by.
    if free - reserved <= len(files) + 1 or rng.random() < 0.25:
        return Disk(clusters, files, reserved=reserved)
    for file in files:
        if file.fixed:
            file.path = MFT
    return Disk(clusters, files, reserved=reserved, record_size=1,
                free_records=rng.randint(0, 5))
