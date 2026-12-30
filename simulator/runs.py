"""Stretches of clusters that can be searched quickly, even with a million of them."""

from bisect import bisect_left, bisect_right, insort
from heapq import heappop, heappush


class Runs:
    """Separate stretches of clusters, as (first cluster, length), in disk order.

    The first clusters are kept in blocks, so that adding or removing one does not
    shift all the others, and a search can skip blocks where everything is too short.
    """

    BLOCK = 512

    def __init__(self, runs):
        self.lengths = dict(runs)  # {first cluster: length}
        starts = list(self.lengths)
        self._blocks = [starts[i:i + self.BLOCK] for i in range(0, len(starts), self.BLOCK)]
        self._firsts = [block[0] for block in self._blocks]
        self._longest = [None] * len(self._blocks)  # None if it has to be looked up again

    def __len__(self):
        return len(self.lengths)

    def __iter__(self):
        for block in self._blocks:
            for start in block:
                yield start, self.lengths[start]

    def _block_of(self, start):
        return max(bisect_right(self._firsts, start) - 1, 0)

    def add(self, start, length):
        self.lengths[start] = length
        if not self._blocks:
            self._blocks.append([])
            self._firsts.append(start)
            self._longest.append(None)
        i = self._block_of(start)
        block = self._blocks[i]
        insort(block, start)
        self._firsts[i] = block[0]
        longest = self._longest[i]
        if longest is not None and length > longest:
            self._longest[i] = length
        if len(block) > 2 * self.BLOCK:
            self._blocks.insert(i + 1, block[self.BLOCK:])
            del block[self.BLOCK:]
            self._firsts.insert(i + 1, self._blocks[i + 1][0])
            self._longest.insert(i + 1, None)
            self._longest[i] = None

    def remove(self, start):
        length = self.lengths.pop(start)
        i = self._block_of(start)
        block = self._blocks[i]
        del block[bisect_left(block, start)]
        if not block:
            del self._blocks[i], self._firsts[i], self._longest[i]
            return
        self._firsts[i] = block[0]
        if length == self._longest[i]:
            self._longest[i] = None

    def last_until(self, lcn):
        """Return the last run that starts at or before a cluster, or None."""
        if not self._blocks or lcn < self._firsts[0]:
            return None
        block = self._blocks[self._block_of(lcn)]
        start = block[bisect_right(block, lcn) - 1]
        return start, self.lengths[start]

    def first_from(self, lcn, length=0):
        """Return the first run that starts at or after a cluster and is long enough."""
        if not self._blocks:
            return None
        first = self._block_of(lcn)
        for i in range(first, len(self._blocks)):
            block = self._blocks[i]
            longest = self._longest[i]
            if longest is None:
                longest = self._longest[i] = max(self.lengths[start] for start in block)
            if longest >= length:
                for j in range(bisect_left(block, lcn) if i == first else 0, len(block)):
                    if self.lengths[block[j]] >= length:
                        return block[j], self.lengths[block[j]]
        return None


class Gaps(Runs):
    """Runs that can also be searched by length."""

    def __init__(self, runs):
        super().__init__(runs)
        self._known = []  # the lengths that there are, in ascending order
        self._counts = {}  # {length: how many runs have it}
        self._starts = {}  # {length: heap of first clusters}, some of them outdated
        for start, length in self:
            self._remember(start, length)

    def _remember(self, start, length):
        if length not in self._counts:
            self._counts[length] = 0
            self._starts[length] = []
            insort(self._known, length)
        self._counts[length] += 1
        heappush(self._starts[length], start)

    def add(self, start, length):
        super().add(start, length)
        self._remember(start, length)

    def remove(self, start):
        length = self.lengths[start]
        super().remove(start)
        self._counts[length] -= 1
        if not self._counts[length]:
            del self._counts[length], self._starts[length]
            del self._known[bisect_left(self._known, length)]

    def _first_of(self, length):
        """Return the first of the runs that have exactly this length."""
        starts = self._starts[length]
        while self.lengths.get(starts[0]) != length:
            heappop(starts)
        return starts[0], length

    def best_fit(self, length):
        """Return the shortest run that is long enough, or None."""
        i = bisect_left(self._known, length)
        return self._first_of(self._known[i]) if i < len(self._known) else None

    def longest(self):
        """Return the longest run, or None if there are none."""
        return self._first_of(self._known[-1]) if self._known else None
