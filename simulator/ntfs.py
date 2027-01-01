"""Chooses clusters for new files like NTFS does.

This comes from recording where Windows Server 2025 put each of thousands of files on
volumes of 512 MiB and 32 GiB. NTFS does not look for free clusters in the whole volume
bitmap each time. It keeps a list of gaps that it knows, and what is freed only gets into
it later. That is why it can cut up a large gap although there are smaller ones that fit.
"""

from collections import Counter
from contextlib import suppress

from simulator.records import MFT
from simulator.runs import Gaps

# When a volume is mounted, NTFS gets to know the longest gaps of each page of the bitmap, and
# again when it has used all of those.
KNOWN_PER_PAGE = 64
PAGE = 4096 * 8  # clusters
# It keeps files out of the space behind the MFT, until there is hardly any other.
ZONE_SHARE = 8  # one eighth of the volume,
LARGEST_ZONE = 200 * 2 ** 20  # but not more bytes than this
# A file that is written in small steps gets more clusters than it asks for: it has 4, 8
# and 16 in total, then multiples of 16. What it did not need is freed when it is closed.
STEPS = (1, 4, 8, 16)


class Ntfs:
    """Writes files to a simulated volume. Not for algorithms, which can only move them."""

    def __init__(self, disk):
        self.disk = disk
        self._whole_zone = 0, 0
        with suppress(KeyError):  # tiny disks can be without an MFT
            start = sum(disk.file(MFT).extents[-1][1:])
            size = min(disk.clusters // ZONE_SHARE, LARGEST_ZONE // disk.cluster_size)
            self._whole_zone = start, min(start + size, disk.clusters)
        self.restart()
        disk.add_volume(self)

    def restart(self):
        """Mount the volume again, as when Windows starts."""
        self._zone = self._whole_zone
        start, end = self._zone
        self._get_to_know(self._gaps_between(0, start)
                          + self._gaps_between(end, self.disk.clusters))

    def _get_to_know(self, gaps):
        """Forget the known gaps, and remember the longest ones of these instead."""
        in_page = Counter()
        known = []
        for lcn, count in sorted(gaps, key=lambda gap: -gap[1]):
            in_page[lcn // PAGE] += 1
            if in_page[lcn // PAGE] <= KNOWN_PER_PAGE:
                known.append((lcn, count))
        self._known = Gaps(sorted(known))

    def create(self, path, count, bit_by_bit=False, modified=0, accessed=0):
        """Write a new file, all at once or in small steps, and close it."""
        file = self.disk.create(path, modified, accessed)
        self.extend(file, count, bit_by_bit)
        return file

    def extend(self, file, count, bit_by_bit=False):
        """Open a file, add clusters at its end and close it."""
        if not 0 < count <= self.disk.available:
            raise ValueError(f"cannot add {count} clusters with {self.disk.available} available")
        before = file.clusters
        if not bit_by_bit:
            self.place(file, count)
        while (size := file.clusters - before) < count:
            step = next((total for total in STEPS if total > size), size + STEPS[-1]) - size
            if size >= STEPS[-1]:
                # Take all steps that fit into the same gap at once.
                steps = min(self._space_behind(file) // step, -(-(count - size) // step))
                step *= max(steps, 1)
            self.place(file, min(step, self.disk.available))
        self.disk.truncate(file, before + count)

    def delete(self, file):
        self.disk.delete(file)

    def _gaps_between(self, start, end):
        """Return the gaps in a part of the volume, cut off at its edges."""
        parts = ((max(lcn, start), min(lcn + count, end)) for lcn, count in self.disk.gaps())
        return [(first, last - first) for first, last in parts if first < last]

    def place(self, file, count):
        """Add free clusters to a file, in as few places as the known gaps allow."""
        if file.path == MFT:  # this is what the zone is there for
            end = sum(file.extents[-1][1:])
            gap = self.disk.first_gap(1, end)
            if gap and gap[0] == end < self._zone[1]:
                piece = min(count, gap[1], self._zone[1] - end)
                self.disk.append(file, end, piece)
                count -= piece
        while count:
            lcn, space = self._find_gap(file, count)
            piece = min(count, space)
            self.disk.append(file, lcn, piece)
            count -= piece

    def forget(self, lcn, count):
        """Note that clusters are no longer free. They can be ones that were not known.

        The disk calls this whenever it gives clusters to a file, also during moves.
        """
        end = lcn + count
        while (gap := self._known.last_until(end - 1)) and sum(gap) > lcn:
            start, length = gap
            self._known.remove(start)
            if start + length > end:
                self._known.add(end, start + length - end)
            if lcn > start:
                self._known.add(start, lcn - start)

    def _find_gap(self, file, count):
        """Return (first cluster, cluster count) of where to continue a file."""
        if space := self._space_behind(file):
            return sum(file.extents[-1][1:]), space
        if not self._known:
            self._look_for_more()
        gap = self._known.best_fit(count) or self._known.longest()
        assert gap
        return gap

    def _space_behind(self, file):
        """Return how many clusters directly behind a file are known to be free."""
        if not file.extents:
            return 0
        end = sum(file.extents[-1][1:])
        gap = self._known.last_until(end)
        return max(sum(gap) - end, 0) if gap else 0

    def _look_for_more(self):
        """Give up half of the zone, or if that has happened, look at the whole volume."""
        start, end = self._zone
        middle = (start + end) // 2
        gaps = self._gaps_between(middle, end) if self._zone == self._whole_zone else []
        self._zone = start, middle
        self._get_to_know(gaps or self.disk.gaps())
