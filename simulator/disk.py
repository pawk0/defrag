"""The simulated volume: which clusters belong to which file, and moving them.

An LCN is the number of a cluster on the volume, a VCN
the number of a cluster within a file, an extent is (vcn, lcn, cluster count) and a gap
is (first cluster, cluster count).
"""

from bisect import bisect_left, bisect_right
from itertools import pairwise
from operator import itemgetter

from simulator import records
from simulator.runs import Gaps, Runs

TINY_GAP = 16  # clusters; shorter ones are not used for new files at first

# How Windows carries out a move, as measured on Windows Server 2025
PIECE_BYTES = 2 ** 20  # it moves at most this much at once
MOST_WAITS = 10  # how often it waits in one move for clusters that this move has freed
# It keeps this much free on a new volume, unless that is tiny: 10 MB had nothing
# reserved and 16 MB did. It was more on a system drive in use.
RESERVED_BYTES = 2 ** 22
SMALLEST_WITH_RESERVE = 15 * 2 ** 20
MFT = "\\$MFT"
MOST_RECORDS = 10  # more than a single move can need; it adds up to two extents


class MoveError(Exception):
    """A move that Windows would refuse, perhaps only after moving a part."""


class DiskError(Exception):
    """A volume that cannot exist, such as one with two files in the same cluster."""


def merge_extents(extents):
    """Join extents that follow each other both in the file and on the disk."""
    merged = []
    for vcn, lcn, count in extents:
        if merged:
            last_vcn, last_lcn, last_count = merged[-1]
            if (last_vcn + last_count, last_lcn + last_count) == (vcn, lcn):
                merged[-1] = last_vcn, last_lcn, last_count + count
                continue
        merged.append((vcn, lcn, count))
    return merged


class File:
    """Something that occupies clusters: a file, a folder index or another NTFS stream.

    Algorithms can read all of this but must not change it; only Disk.move does.
    """

    __slots__ = ("accessed", "clusters", "extents", "fixed", "modified", "path", "records")

    def __init__(self, path, extents, fixed=None, modified=0, accessed=0):
        self.path = path  # ends with a backslash if this is the index of a folder
        # In file order. Compressed and sparse files have holes, seen as skipped VCNs.
        self.extents = merge_extents(extents)
        self.clusters = sum(count for _, _, count in extents)
        self.fixed = fixed  # why it cannot be moved, or None if it can
        self.modified = modified  # in seconds since 1970, as is accessed
        self.accessed = accessed
        # The VCNs from which on the extents are in another record of the MFT, see
        # records.py. Empty if they are all in the first one, None if Disk has to guess.
        self.records = None

    def __repr__(self):
        return f"<File {self.path} {self.extents}>"

    @property
    def movable(self):
        return self.fixed is None

    @property
    def start(self):
        """The cluster where the file begins."""
        return self.extents[0][1]

    @property
    def fragments(self):
        """How many separate places on the disk the file is in."""
        extents = self.extents
        return 1 + sum(
            lcn + count != next_lcn
            for (_, lcn, count), (_, next_lcn, _) in pairwise(extents)
        )

    @property
    def folder(self):
        """The path of the folder that this is in. The index of a folder is in itself."""
        return self.path.rpartition("\\")[0]


class Disk:
    """A volume whose files can only be moved in the way Windows allows."""

    def __init__(self, clusters, files, cluster_size=4096, reserved=None,
                 record_size=records.USUAL_SIZE, free_records=None):
        self.clusters = clusters
        self.cluster_size = cluster_size
        if reserved is None:
            large = clusters * cluster_size >= SMALLEST_WITH_RESERVE
            reserved = RESERVED_BYTES // cluster_size if large else 0
        self.reserved = reserved  # clusters that are free, but that Windows keeps
        # Called as on_move(file, vcn, sources, lcn), to watch or limit moves. The sources
        # are (first cluster, count) and were moved one after the other.
        self.on_move = None
        # Called as on_take(file, vcn, lcn, count) when NTFS takes free clusters for itself
        self.on_take = None
        self.record_size = record_size  # bytes, of the records in the MFT
        self._free_records = free_records  # how many can be used before the MFT has to grow
        self._taken = []  # arguments for on_take, until on_move has been called
        # No file with this many extents or fewer needs a further record.
        self._few = records.room_for_extents(record_size, 255) // records.LONGEST_RUN
        self._files = {}
        extents = []
        for file in files:
            if file.path in self._files:
                raise DiskError(f"there are two files called {file.path}")
            if not file.extents:
                raise DiskError(f"{file.path} has no clusters")
            self._files[file.path] = file
            extents += [(lcn, count, vcn, file) for vcn, lcn, count in file.extents]
        extents.sort(key=itemgetter(0))

        gaps = []
        end = 0
        previous = None
        for lcn, count, _, file in extents:
            if count < 1 or lcn < 0 or lcn + count > clusters:
                raise DiskError(f"{file.path} has clusters {lcn}-{lcn + count - 1}, which are "
                                f"not on a volume with {clusters} clusters")
            if lcn < end:
                raise DiskError(f"cluster {lcn} belongs to both {previous} and {file.path}")
            if lcn > end:
                gaps.append((end, lcn - end))
            end = lcn + count
            previous = file.path
        if clusters > end:
            gaps.append((end, clusters - end))
        self._gaps = Gaps(gaps)
        self._used = Runs((lcn, count) for lcn, count, _, _ in extents)
        self._owners = {lcn: (file, vcn) for lcn, _, vcn, file in extents}
        self.free = sum(count for _, count in gaps)  # clusters

    def copy(self):
        """Return an independent copy, without on_move."""
        files = []
        for file in self.files:
            files.append(File(file.path, file.extents, file.fixed, file.modified, file.accessed))
            files[-1].records = None if file.records is None else file.records[:]
        return Disk(self.clusters, files, self.cluster_size, self.reserved, self.record_size,
                    self._free_records)

    # Looking around

    @property
    def available(self):
        """How many clusters can be moved at once without running out of space."""
        return max(self.free - self.reserved, 0)

    @property
    def free_records(self):
        """How many files or further records fit in the MFT. None if there is no MFT."""
        if MFT not in self._files:
            return None
        if self._free_records is None:
            # Files that have no clusters are not known here, so this can be too many.
            used = len({records.owner_path(path) for path in self._files})
            used += sum(len(self._records(file)) for file in self.files)
            size = self._files[MFT].clusters * self.cluster_size // self.record_size
            self._free_records = max(size - records.RESERVED_RECORDS - used, 0)
        return self._free_records

    @property
    def files(self):
        return self._files.values()

    def file(self, path):
        return self._files[path]

    def gaps(self):
        """Return [(first cluster, cluster count), ...] in disk order."""
        return list(self._gaps)

    def first_gap(self, count=1, start=0):
        """Return the first free stretch of at least count clusters from start on.

        If start is inside a gap, the stretch is the rest of that gap. None if there is
        no such stretch.
        """
        around = self._gaps.last_until(start)
        if around and sum(around) - start >= max(count, 1):
            return start, sum(around) - start
        return self._gaps.first_from(start, count)

    def best_gap(self, count):
        """Return the smallest gap of at least count clusters, or None."""
        return self._gaps.best_fit(count)

    def largest_gap(self):
        """Return the largest gap, or None if the disk is full."""
        return self._gaps.longest()

    def is_free(self, lcn, count):
        gap = self._gaps.last_until(lcn)
        return gap is not None and lcn + count <= sum(gap)

    def next_extent(self, lcn):
        """Return (file, vcn, lcn, count) for the first extent at or after a cluster.

        This is the whole extent, so it begins before the cluster if that is in the
        middle of it. None if there is nothing but free space.
        """
        run = self._used.last_until(lcn)
        if run is None or sum(run) <= lcn:
            run = self._used.first_from(lcn)
        if run is None:
            return None
        start, count = run
        return *self._owners[start], start, count

    # Changing it

    def move(self, file, lcn, vcn=0, count=None):
        """Move clusters of a file to free clusters that start at lcn.

        Moves the whole file unless vcn and count name a part of it. Like
        FSCTL_MOVE_FILE, this moves one piece after the other, and stops with a MoveError
        at the first one that is refused. The pieces before it have been moved then.

        If the file is in many pieces after that, NTFS may need clusters to note where they
        are. It takes them from the free ones.
        """
        if count is None:
            count = file.clusters - vcn
        if self._files.get(file.path) is not file:
            raise MoveError(f"{file.path} is not a file on this disk")
        if file.fixed:
            raise MoveError(f"{file.path} cannot be moved: {file.fixed}")
        if vcn < 0 or count < 1 or vcn + count > file.clusters:
            raise MoveError(f"{file.path} has {file.clusters} clusters, so {count} from "
                            f"number {vcn} on cannot be moved")
        file.records = self._records(file)
        problem = None
        if (self.is_free(lcn, count) and min(count, self._piece) <= self.available
                and self._records_to_spare()):
            # The pieces do the same.
            sources = self._move_at_once(file, lcn, vcn, count)
            self._note_extents(file, vcn, vcn + count)
        else:
            sources, problem = self._move_in_pieces(file, lcn, vcn, count)
        if sources and self.on_move:
            self.on_move(file, vcn, sources, lcn)
        while self._taken:
            taken = self._taken.pop(0)
            if self.on_take:
                self.on_take(*taken)
        if problem:
            moved = sum(count for _, count in sources)
            raise MoveError(f"cannot move {file.path} to clusters {lcn}-{lcn + count - 1}, "
                            f"because {problem}"
                            + (f"; the first {moved} have been moved" if moved else ""))

    @property
    def _piece(self):
        return max(PIECE_BYTES // self.cluster_size, 1)

    def _move_in_pieces(self, file, lcn, vcn, count):
        """Move as much as Windows would. Return (sources, why it stopped or None).

        Each piece frees clusters, which can be the target of a later one. That is how a
        file can overlap itself. Windows then waits until all clusters that were freed so
        far can be used, but it does not do that any number of times.
        """
        sources = []
        freed = []  # since the last time it waited
        waits = moved = 0
        while moved < count:
            start = vcn + moved
            target = lcn + moved
            old_vcn, _, old_count = file.extents[bisect_left(file.extents, (start + 1,)) - 1]
            size = min(self._piece, count - moved, old_vcn + old_count - start)
            if size > self.available:
                return sources, (f"Windows keeps {self.reserved} clusters free and there are "
                                 f"only {self.free}")
            if not self.is_free(target, size):
                return sources, "they are not all free"
            if any(first < target + size and target < first + length for first, length in freed):
                waits += 1
                if waits > MOST_WAITS:
                    return sources, "they overlap those of the file by too much"
                freed.clear()
            source, = self._move_at_once(file, target, start, size)
            if not self._note_extents(file, start, start + size):
                self._move_at_once(file, source[0], start, size)
                return sources, (f"the MFT is full, Windows keeps {self.reserved} clusters free "
                                 f"and there are only {self.free}")
            sources.append(source)
            if freed and sum(freed[-1]) == source[0]:
                freed[-1] = freed[-1][0], freed[-1][1] + size
            else:
                freed.append(source)
            moved += size
        return sources, None

    def _move_at_once(self, file, lcn, vcn, count):
        """Move clusters to others that are free. Return [(first cluster, count), ...]."""
        extents = file.extents
        end = vcn + count
        first = bisect_left(extents, (vcn + 1,)) - 1
        last = bisect_left(extents, (end,))
        sources = []
        for old_vcn, old_lcn, old_count in extents[first:last]:
            skip = max(vcn - old_vcn, 0)
            keep = max(old_vcn + old_count - end, 0)
            sources.append((old_lcn + skip, old_count - skip - keep))
        new = [(vcn, lcn, count)]
        old_vcn, old_lcn, _ = extents[first]
        if old_vcn < vcn:
            new.insert(0, (old_vcn, old_lcn, vcn - old_vcn))
        old_vcn, old_lcn, old_count = extents[last - 1]
        if old_vcn + old_count > end:
            new.append((end, old_lcn + end - old_vcn, old_vcn + old_count - end))
        # The neighbours may continue seamlessly now.
        first = max(first - 1, 0)
        old = extents[first:last + 1]
        new = merge_extents(
            [extent for extent in old if extent[0] + extent[2] <= new[0][0]]
            + new + [extent for extent in old if extent[0] >= new[-1][0] + new[-1][2]]
        )

        self._replace_extents(file, first, old, new)
        self._take(lcn, count)
        for source in sources:
            self._release(*source)
        return sources

    def _replace_extents(self, file, position, old, new):
        for extent in old:
            if extent not in new:
                self._used.remove(extent[1])
                del self._owners[extent[1]]
        for extent in new:
            if extent not in old:
                self._used.add(extent[1], extent[2])
                self._owners[extent[1]] = file, extent[0]
        file.extents[position:position + len(old)] = new

    def _take(self, lcn, count):
        gap = self._gaps.last_until(lcn)
        assert gap
        start, length = gap
        self._gaps.remove(start)
        if lcn > start:
            self._gaps.add(start, lcn - start)
        if start + length > lcn + count:
            self._gaps.add(lcn + count, start + length - lcn - count)
        self.free -= count

    def _release(self, lcn, count):
        self.free += count
        before = self._gaps.last_until(lcn)
        if before and sum(before) == lcn:
            self._gaps.remove(before[0])
            lcn, count = before[0], before[1] + count
        after = self._gaps.lengths.get(lcn + count)
        if after:
            self._gaps.remove(lcn + count)
            count += after
        self._gaps.add(lcn, count)

    # What NTFS needs for itself, see records.py

    def _records(self, file):
        """Return where the further records of a file begin, if necessary as a guess."""
        if file.records is not None:
            return file.records
        if len(file.extents) <= self._few:
            return []
        name = len(records.owner_path(file.path).rpartition("\\")[2])
        return records.pack(file.extents, records.room_for_extents(self.record_size, name),
                            records.room_for_extents(self.record_size))

    @property
    def _mft_step(self):
        """By how many clusters the MFT grows."""
        return -(-records.RECORDS_AT_ONCE * self.record_size // self.cluster_size)

    def _records_to_spare(self):
        """Is there space for the records that any single move could need?"""
        return (self.available > self._piece + self._mft_step or self.free_records is None
                or self.free_records >= MOST_RECORDS)

    def _note_extents(self, file, start, end):
        """Add records for a file whose extents have changed between two VCNs.

        Returns False, without having done anything, if there is no space for that.
        """
        if len(file.extents) <= self._few:
            return True
        path = records.owner_path(file.path)
        name = len(path.rpartition("\\")[2])
        starts = file.records[:]
        if not starts:
            room = records.room_for_extents(self.record_size, name)
            if records.extents_size(file.extents) <= room:
                return True
            starts.append(0)
        room = records.room_for_extents(self.record_size)
        # In between there is only one extent now, so only these can have become too full.
        for vcn in start, end:
            i = bisect_right(starts, vcn) - 1
            while middle := records.split(self._extents_in_record(file, starts, i), room):
                i += 1
                starts.insert(i, middle)
        added = len(starts) - len(file.records)
        if not added:
            return True

        if self.free_records is not None:
            free = self.free_records - added
            if free < 0:
                if self._mft_step > self.available:
                    return False
                free += self._mft_step * self.cluster_size // self.record_size
                self._take_for_ntfs(MFT, self._mft_step)
            self._free_records = free
        file.records = starts
        path += records.LIST
        if path in self._files or not records.list_fits(self.record_size, name, len(starts)):
            count = -(-records.list_bytes(len(starts)) // self.cluster_size)
            if path in self._files:
                count -= self._files[path].clusters
            self._take_for_ntfs(path, count, file.modified, file.accessed)
        return True

    @staticmethod
    def _extents_in_record(file, starts, number):
        """Return the extents, or parts of them, that are in one of the further records."""
        extents = file.extents
        start, end = [*starts[number:number + 2], extents[-1][0] + extents[-1][2]][:2]
        first = bisect_left(extents, (start + 1,)) - 1
        last = bisect_left(extents, (end,))
        return [
            (max(vcn, start), lcn + max(start - vcn, 0),
             min(vcn + count, end) - max(vcn, start))
            for vcn, lcn, count in extents[max(first, 0):last]
        ]

    def _take_for_ntfs(self, path, count, modified=0, accessed=0):
        """Make one of the files of NTFS larger, or create it."""
        count = min(count, self.free)
        if count < 1:
            return
        old = 0
        if path in self._files:
            file = self._files[path]
            old = file.clusters
            self.extend(file, count)
        else:
            file = self.create(path, count, modified, accessed)
        for vcn, lcn, length in file.extents:
            skip = max(old - vcn, 0)
            if skip < length:
                self._taken.append((file, vcn + skip, lcn + skip, length - skip))

    # What other programs do to a volume. Not for algorithms, which could not do this to
    # someone's files either.

    def create(self, path, count, modified=0, accessed=0):
        """Add a file where Windows would roughly put it."""
        if path in self._files:
            raise DiskError(f"there is already a file called {path}")
        file = self._files[path] = File(path, [], None, modified, accessed)
        self.extend(file, count)
        return file

    def extend(self, file, count):
        """Make a file larger, directly behind its end if there is space.

        Otherwise the new part goes to the smallest gap that is large enough, or to the
        largest gaps if none is. NTFS does not keep track of tiny gaps, so they stay
        unused until there is nothing else.
        """
        if not 0 < count <= self.free:
            raise DiskError(f"cannot add {count} clusters with {self.free} free")
        while count:
            gap = None
            if file.extents:
                gap = self.first_gap(1, sum(file.extents[-1][1:]))
                if gap and gap[0] != sum(file.extents[-1][1:]):
                    gap = None
            gap = gap or self.best_gap(max(count, TINY_GAP)) or self.largest_gap()
            assert gap
            piece = min(count, gap[1])
            old = file.extents[-1:]
            new = merge_extents([*old, (file.clusters, gap[0], piece)])
            self._replace_extents(file, max(len(file.extents) - 1, 0), old, new)
            self._take(gap[0], piece)
            file.clusters += piece
            count -= piece
        file.records = None

    def delete(self, file):
        del self._files[file.path]
        for _, lcn, count in file.extents:
            self._used.remove(lcn)
            del self._owners[lcn]
            self._release(lcn, count)
