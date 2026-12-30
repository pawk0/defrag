"""The simulated volume: which clusters belong to which file, and moving them.

Uses the same terms as gaps.py. An LCN is the number of a cluster on the volume, a VCN
the number of a cluster within a file, an extent is (vcn, lcn, cluster count) and a gap
is (first cluster, cluster count).
"""

from bisect import bisect_left
from itertools import pairwise
from operator import itemgetter

from simulator.runs import Gaps, Runs

TINY_GAP = 16  # clusters; shorter ones are not used for new files at first


class MoveError(Exception):
    """A move that Windows would refuse."""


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

    __slots__ = ("accessed", "clusters", "extents", "fixed", "modified", "path")

    def __init__(self, path, extents, fixed=None, modified=0, accessed=0):
        self.path = path  # ends with a backslash if this is the index of a folder
        # In file order. Compressed and sparse files have holes, seen as skipped VCNs.
        self.extents = merge_extents(extents)
        self.clusters = sum(count for _, _, count in extents)
        self.fixed = fixed  # why it cannot be moved, or None if it can
        self.modified = modified  # in seconds since 1970, as is accessed
        self.accessed = accessed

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

    def __init__(self, clusters, files, cluster_size=4096):
        self.clusters = clusters
        self.cluster_size = cluster_size
        self.on_move = None  # called as on_move(file, vcn, sources, lcn), to watch or limit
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
        return Disk(self.clusters, [
            File(file.path, file.extents, file.fixed, file.modified, file.accessed)
            for file in self.files
        ], self.cluster_size)

    # Looking around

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

        Moves the whole file unless vcn and count name a part of it. This is what
        FSCTL_MOVE_FILE does, and it is refused in the same cases: all the target
        clusters have to be free beforehand, so a file cannot overlap itself.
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
        if not self.is_free(lcn, count):
            raise MoveError(f"cannot move {file.path} to clusters {lcn}-{lcn + count - 1}, "
                            "because they are not all free")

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
        if self.on_move:
            self.on_move(file, vcn, sources, lcn)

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

    def delete(self, file):
        del self._files[file.path]
        for _, lcn, count in file.extents:
            self._used.remove(lcn)
            del self._owners[lcn]
            self._release(lcn, count)
