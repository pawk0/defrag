"""The simulated volume: which clusters belong to which file, and moving them.

An LCN is the number of a cluster on the volume, a VCN
the number of a cluster within a file, an extent is (vcn, lcn, cluster count) and a gap
is (first cluster, cluster count).
"""

from bisect import bisect_left, bisect_right
from contextlib import suppress
from itertools import pairwise
from operator import itemgetter
from weakref import WeakSet

from simulator import records
from simulator.ntfs import Ntfs
from simulator.records import MFT
from simulator.runs import Gaps, Runs

# How Windows carries out a move, as measured on Windows Server 2025
PIECE_BYTES = 2 ** 20  # it moves at most this much at once
MOST_WAITS = 10  # how often it waits in one move for clusters that this move has freed
# It keeps this much free on a new volume, unless that is tiny: 10 MB had nothing
# reserved and 16 MB did. It was more on a system drive in use.
RESERVED_BYTES = 2 ** 22
SMALLEST_WITH_RESERVE = 15 * 2 ** 20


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

    __slots__ = ("accessed", "clusters", "extents", "fixed", "modified", "others", "path",
                 "records")

    def __init__(self, path, extents, fixed=None, modified=0, accessed=0, others=None):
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
        # (bytes, bytes in the list) of what else is in that first one, see records.Records.
        # The same for all streams of a file. None if it is just one name, the one in the path.
        self.others = others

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
        # Every Ntfs that writes to this, as each has its own list of gaps. They are not kept
        # alive, because _take_for_ntfs needs one just for a moment.
        self._volumes = WeakSet()
        self._taken = []  # arguments for on_take, until on_move has been called
        self._capacity = records.capacity(record_size)
        self._most_others = records.usual_others(255)[0]  # with the longest possible name
        self._files = {}
        self._named_streams = {}  # {path of a file: [its streams that have a name]}
        extents = []
        for file in files:
            if file.path in self._files:
                raise DiskError(f"there are two files called {file.path}")
            if not file.extents:
                raise DiskError(f"{file.path} has no clusters")
            self._files[file.path] = file
            self._remember_stream(file)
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
            files.append(File(file.path, file.extents, file.fixed, file.modified, file.accessed,
                              file.others))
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
            for file in self.files:
                if not self._is_small(file):
                    self._settle_records(file)
            used = len({records.owner_path(path) for path in self._files})
            used += sum(len(file.records or []) for file in self.files)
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

    def add_volume(self, volume):
        """Call volume.forget(lcn, count) from now on whenever clusters are taken."""
        self._volumes.add(volume)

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
        if not (small := self._is_small(file)):
            self._settle_records(file)
        problem = None
        if (self.is_free(lcn, count) and min(count, self._piece) <= self.available
                and (small or self._fits_in_records(file, vcn, vcn + count))):
            # The pieces do the same.
            sources = self._move_at_once(file, lcn, vcn, count)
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
            if missing := self._note_extents(file, (start, start + size), source):
                self._move_at_once(file, source[0], start, size)
                return sources, (f"{missing}, Windows keeps {self.reserved} clusters free and "
                                 f"there are only {self.free}")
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
        self._tell_volumes(lcn, count)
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

    def _tell_volumes(self, lcn, count):
        """Let NTFS know that a file got clusters. What is freed it only notices later.

        This is not in _take, which is also used to set clusters aside for a moment.
        """
        for volume in self._volumes:
            volume.forget(lcn, count)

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

    def _remember_stream(self, file):
        if ":" in file.path and not file.path.endswith(records.LIST):
            self._named_streams.setdefault(records.owner_path(file.path), []).append(file)

    def _streams(self, file):
        """Return everything with clusters that shares its first record with a file."""
        if file.path.endswith(records.LIST):
            return [file]  # Its own extents are not worth simulating.
        owner = records.owner_path(file.path)
        both = self._files.get(owner), self._files.get(f"{owner}\\")
        return [own for own in both if own] + self._named_streams.get(owner, [])

    def _is_small(self, file):
        """Will a move certainly leave all extents of a file in its first record?

        This is only here because it is quick, and true for almost all files.
        """
        if file.records:
            return False
        owner, colon, name = file.path.removesuffix("\\").partition(":")
        streams = self._named_streams.get(owner)
        if colon:
            if streams != [file] or owner in self._files or f"{owner}\\" in self._files:
                return False
        elif streams:
            return False
        others = self._most_others if file.others is None else file.others[0]
        # It could have a list from earlier on, and a move adds up to two extents.
        most = (len(file.extents) + 2) * records.LONGEST_RUN + 1
        return (others + records.extents_attribute_size(most, max(len(name), len(records.INDEX)))
                + records.extents_attribute_size(1) <= self._capacity)

    def _look_up_records(self, file):
        """Return the records.Records of a file, as if new extents were still in the first one."""
        owner = records.owner_path(file.path)
        others = file.others or records.usual_others(len(owner.rpartition("\\")[2]))
        streams = {own.path: (own.extents, (own.records or [])[:]) for own in self._streams(file)}
        return records.Records(self.record_size, others, streams,
                               f"{owner}{records.LIST}" in self._files)

    def _settle_records(self, file):
        """Guess where the further records of a file begin, unless that is known."""
        streams = self._streams(file)
        if any(own.records is None for own in streams):
            now = self._look_up_records(file)
            now.make_room(list_stays=True)
            for own in streams:
                own.records = now.starts[own.path]

    def _fits_in_records(self, file, start, end):
        """Is there space in the records for whatever a move between two VCNs leads to?"""
        # In between there can be two more extents, and the one after them can need more bytes.
        most = 3 * records.LONGEST_RUN
        if not file.records:
            now = self._look_up_records(file)
            return now.contents[file.path] + most <= now.room_in_first(file.path)
        room = records.room_for_extents(self.record_size, len(records.stream_name(file.path)))
        first = bisect_right(file.records, start) - 1
        last = bisect_right(file.records, end)
        return all(
            records.extents_size(records.extents_in_record(file.extents, file.records, i)) + most
            <= room for i in range(first, last)
        )

    @property
    def _mft_step(self):
        """By how many clusters the MFT grows."""
        return -(-records.RECORDS_AT_ONCE * self.record_size // self.cluster_size)

    def _note_extents(self, file, changed, source):
        """Add records for a file whose extents have changed around some VCNs.

        source is (first cluster, count) of what this has freed. Returns what there is no
        space for, or None. The records are as before then, but the MFT may have grown.
        """
        if self._is_small(file):
            return None
        now = self._look_up_records(file)
        before = now.further
        now.split_full(file.path, changed)
        now.make_room()
        added = now.further - before
        if file.records and not added:  # so the first record is the same as before
            file.records = now.starts[file.path]
            return None
        path = records.owner_path(file.path) + records.LIST
        for_mft = for_list = 0
        free_records = self.free_records
        if free_records is not None and added > free_records:
            for_mft = self._mft_step
        if now.list_has_clusters:
            for_list = -(-now.list_bytes // self.cluster_size)
            if path in self._files:
                for_list = max(for_list - self._files[path].clusters, 0)

        if for_mft > self.available:
            return "the MFT is full"
        fits = for_mft + for_list <= self.available
        # Windows only notices that there is no space for the list after the MFT has grown.
        if for_mft and (fits or for_mft <= self.free - source[1]):
            self._take_for_ntfs(MFT, for_mft, source)
            free_records = (free_records or 0) + for_mft * self.cluster_size // self.record_size
            self._free_records = free_records
        if not fits:
            return "the list of its records needs space"
        if for_list:
            self._take_for_ntfs(path, for_list, source, file.modified, file.accessed)
        if free_records is not None:
            self._free_records = free_records - added
        for own in self._streams(file):
            own.records = now.starts[own.path]
        return None

    def _take_for_ntfs(self, path, count, source, modified=0, accessed=0):
        """Make one of the files of NTFS larger, or create it."""
        file = self._files.get(path) or self.create(path, modified, accessed)
        old = file.clusters
        # NTFS knows the gaps since the volume was mounted. That was not simulated, so this
        # takes them as if it had been just now. What this move has freed cannot be used yet,
        # but a tiny disk might have nothing else.
        waiting = count <= self.free - source[1]
        if waiting:
            self._take(*source)
        Ntfs(self).place(file, count)
        if waiting:
            self._release(*source)
        for vcn, lcn, length in file.extents:
            skip = max(old - vcn, 0)
            if skip < length:
                self._taken.append((file, vcn + skip, lcn + skip, length - skip))

    # What other programs do to a volume. Not for algorithms, which could not do this to
    # someone's files either. Where Windows puts new files is in ntfs.py.

    def create(self, path, modified=0, accessed=0):
        """Add a file without clusters. It has to get some before anything else is done."""
        if path in self._files:
            raise DiskError(f"there is already a file called {path}")
        file = self._files[path] = File(path, [], None, modified, accessed)
        self._remember_stream(file)
        return file

    def append(self, file, lcn, count):
        """Make a file larger by free clusters that start at lcn."""
        if count < 1 or not self.is_free(lcn, count):
            raise DiskError(f"clusters {lcn}-{lcn + count - 1} are not all free")
        old = file.extents[-1:]
        end = old[0][0] + old[0][2] if old else 0
        new = merge_extents([*old, (end, lcn, count)])
        self._replace_extents(file, max(len(file.extents) - 1, 0), old, new)
        self._take(lcn, count)
        self._tell_volumes(lcn, count)
        file.clusters += count
        file.records = None

    def truncate(self, file, count):
        """Free the clusters of a file after the first ones."""
        while file.clusters > count:
            vcn, lcn, length = old = file.extents[-1]
            keep = max(length - (file.clusters - count), 0)
            self._replace_extents(file, len(file.extents) - 1, [old],
                                  [(vcn, lcn, keep)] if keep else [])
            self._release(lcn + keep, length - keep)
            file.clusters -= length - keep
        file.records = None

    def delete(self, file):
        del self._files[file.path]
        with suppress(KeyError, ValueError):
            self._named_streams[records.owner_path(file.path)].remove(file)
        for _, lcn, count in file.extents:
            self._used.remove(lcn)
            del self._owners[lcn]
            self._release(lcn, count)
