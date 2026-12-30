"""Estimates how long a drive needs to read files and to carry out moves.

The numbers describe typical drives, not any particular one, so use the times to compare
algorithms and layouts with each other. A volume is taken to fill the whole drive.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Drive:
    first_rate: int  # bytes per second at the start of the volume
    last_rate: int  # and at its end; the inner tracks of a hard disk are slower
    shortest_seek: float  # seconds to go to somewhere else nearby
    longest_seek: float  # and from one end of the volume to the other
    move_overhead: float  # seconds for updating the metadata after each move
    buffer: int = 1024 * 1024  # bytes that are read before they are written, when moving


DRIVES = {
    # 7200 rpm; both seek times include 4.2 ms for half a revolution.
    "hdd": Drive(200_000_000, 100_000_000, 0.0052, 0.0202, 0.005),
    # SATA; a "seek" is the delay of a separate request.
    "ssd": Drive(500_000_000, 500_000_000, 0.0001, 0.0001, 0.0001),
}


class Clock:
    """Adds up the time that a drive needs for a volume."""

    def __init__(self, drive, disk):
        self.drive = drive
        self.clusters = disk.clusters
        self.cluster_size = disk.cluster_size
        self.position = 0  # the cluster that could be accessed without a delay
        self.seconds = 0.0

    def _transfer(self, lcn, count):
        """Seconds to read or write clusters at the speed in the middle of them."""
        drive = self.drive
        place = (lcn + count / 2) / self.clusters
        rate = drive.first_rate + (drive.last_rate - drive.first_rate) * place
        return count * self.cluster_size / rate

    def _seek(self, start, end):
        if start == end:
            return 0
        drive = self.drive
        distance = abs(end - start)
        # The time grows quickly at first, while the head is still accelerating.
        seek = drive.shortest_seek + (drive.longest_seek - drive.shortest_seek) * (
            distance / self.clusters) ** 0.5
        # A bit further on it is faster to let the clusters in between pass by.
        return min(seek, self._transfer(start, distance)) if end > start else seek

    def access(self, lcn, count):
        """Read or write consecutive clusters."""
        self.seconds += self._seek(self.position, lcn) + self._transfer(lcn, count)
        self.position = lcn + count

    def move(self, _file, _vcn, sources, target):
        """Carry out a move. Has the arguments of Disk.on_move."""
        buffer = max(self.drive.buffer // self.cluster_size, 1)
        for lcn, count in sources:
            # A buffer is read and written, then the head goes back for the next one.
            # The way there is the same each time, and so is the way back.
            rounds = -(-count // buffer)
            piece = min(count, buffer)
            there = self._seek(lcn + piece, target)
            back = self._seek(target + piece, lcn + piece)
            self.seconds += (self._seek(self.position, lcn) + rounds * there
                             + (rounds - 1) * back
                             + self._transfer(lcn, count) + self._transfer(target, count))
            target += count
            self.position = target
        self.seconds += self.drive.move_overhead


def reading_time(drive, disk):
    """Return the seconds for reading everything, one folder after the other.

    This suffers both from files in several pieces and from files that are used together
    but far apart. What cannot be moved is left out, as it is the same for each layout.
    """
    clock = Clock(drive, disk)
    for file in sorted(disk.files, key=lambda file: (file.folder, file.path)):
        if file.movable:
            for _, lcn, count in file.extents:
                clock.access(lcn, count)
    return clock.seconds
