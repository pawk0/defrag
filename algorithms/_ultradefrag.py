"""What the algorithms of UltraDefrag 7.1.4 have in common.

Written after its source code (src/dll/udefrag in ultradefrag-7.1.4.src.7z), with the
settings that it has by default. Differences are because of what can be simulated:

- UltraDefrag also joins the pieces of the MFT when it optimizes. The simulator cannot move it.
- It leaves some files alone by name that a computer needs to start, such as bootstat.dat.
"""

from simulator.disk import MoveError
from simulator.runs import Gaps

# Files smaller than this are sorted, and pieces smaller than this are joined, in bytes
SMALL = 20 * 2 ** 20


class Session:
    """What UltraDefrag knows about a disk while it works on it.

    It only looks up what is free at the start of each pass. Until the next one, it uses
    neither the clusters that its own moves have freed nor those of failed moves.
    """

    def __init__(self, disk):
        self.disk = disk
        self.small = max(SMALL // disk.cluster_size, 1)  # in clusters
        # Without the lists that NTFS makes for files from now on
        self.movable = {file for file in disk.files if file.movable}
        self.failed = set()  # files that are not tried again
        self.start_pass()

    def start_pass(self):
        self.gaps = Gaps(self.disk.gaps())
        self.has_moved = False  # whether anything was moved in this pass

    def can_move(self, file):
        return file in self.movable and file not in self.failed

    def first_gap(self, count, start=0):
        """Return the first gap that begins at or after a cluster and is large enough."""
        return self.gaps.first_from(start, count)

    def last_gap(self):
        return self.gaps.last_until(self.disk.clusters)

    def move(self, file, lcn, vcn=0, count=None):
        """Move clusters of a file into a gap. Return whether all of them were moved.

        Windows can refuse this because it keeps some clusters free, or because NTFS has
        taken some for itself since the start of the pass.
        """
        if count is None:
            count = file.clusters
        before = file.extents[:]
        try:
            self.disk.move(file, lcn, vcn, count)
        except MoveError:
            self.failed.add(file)
        self.has_moved = self.has_moved or file.extents != before
        self._use(lcn, count)
        return file not in self.failed

    def _use(self, lcn, count):
        gap = self.gaps.last_until(lcn)
        assert gap and lcn + count <= sum(gap)
        start, length = gap
        self.gaps.remove(start)
        if lcn > start:
            self.gaps.add(start, lcn - start)
        if start + length > lcn + count:
            self.gaps.add(lcn + count, start + length - lcn - count)
