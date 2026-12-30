# Simulator

Tries out defragmentation algorithms on simulated NTFS volumes. It only knows which
clusters belong to which file, so it is fast, needs no Windows and cannot damage anything.

```
uv run simulate.py list
uv run simulate.py watch compact "AB.A.#B..C"
uv run simulate.py check
uv run simulate.py bench
```

- `watch` shows the disk after each move. In the drawing, each character is a cluster:
  letters and digits are files, `.` is free and `#` cannot be moved.
- `check` runs algorithms on 1000 tiny disks with files in random pieces, some of them
  completely full or without space that can be used, and reports the first one where
  something goes wrong. On some, NTFS takes a cluster (`+`) for each file in more than about
  three pieces, so that this happens at all. Pass its number to `watch` to see what happened.
- `bench` compares algorithms on larger disks. Without `--disk` it uses four made-up ones
  (see [how real they are](#how-real-the-made-up-disks-are)).
- `show` prints what a disk looks like, with `--after ALGORITHM` how that leaves it.
- `new` makes up a disk of another size or fill level and saves it as a map.

## Writing an algorithm

Create a file in `algorithms/`, or anywhere if you name its path instead. It needs a
description and a function `run(disk)`:

```python
"""Move each file to the first gap before it that is large enough."""


def run(disk):
    for file in list(disk.files):
        gap = disk.first_gap(file.clusters)
        if file.movable and gap and gap[0] < file.start and file.clusters <= disk.available:
            disk.move(file, gap[0])
```

```
uv run simulate.py check my_algorithm.py
uv run simulate.py bench my_algorithm.py compact --disk busy
```

Clusters are numbered from 0. An algorithm can use:

| | |
|---|---|
| `disk.clusters`, `disk.free`, `disk.cluster_size` | clusters in total and free, bytes per cluster |
| `disk.available` | free clusters without those that Windows keeps; do not move more at once |
| `disk.files` | all files, in no particular order; NTFS can add some during a move (see below) |
| `disk.gaps()` | `[(first cluster, count), ...]` in disk order |
| `disk.first_gap(count, start)` | first free stretch of at least `count` clusters from `start` on |
| `disk.best_gap(count)` | smallest gap of at least `count` clusters |
| `disk.largest_gap()` | largest gap |
| `disk.is_free(lcn, count)` | whether all these clusters are free |
| `disk.next_extent(lcn)` | `(file, vcn, lcn, count)` for what is at or after a cluster |
| `disk.move(file, lcn)` | move a whole file to `lcn` |
| `disk.move(file, lcn, vcn, count)` | move `count` clusters of it, from number `vcn` of the file on |
| `file.path`, `file.folder` | a path ending with `\` is the index of that folder |
| `file.extents` | `[(vcn, lcn, count), ...]` in file order |
| `file.clusters`, `file.start`, `file.fragments` | size, first cluster, number of pieces |
| `file.movable`, `file.fixed` | whether it can be moved, and if not, why |
| `file.modified`, `file.accessed` | seconds since 1970 |

The searches return `None` if there is nothing. `disk.move` raises `MoveError`, from
`simulator.disk`, where Windows would refuse, and may have moved a part of the file by then
(see below). As a move can also use up clusters, look for a gap right before each one instead
of planning them all in advance. With a file in many pieces, these can even be clusters where
the rest of it should have gone, so be prepared for a `MoveError` there. `algorithms/_layout.py` puts files in any order you give it, which
is enough for algorithms that only differ in the order.

`check` and `bench` report an algorithm as failed if it

- raises an error, such as for a move onto clusters that are in use,
- changes files in any other way than with `disk.move`,
- leaves the files in more pieces than before, unless the MFT has grown or the algorithm
  allows it (see below), or
- has moved a hundred times as much as there is on the disk and still goes on.

Some algorithms split files on purpose, for example to get all the free space in one piece.
Put this next to `run` in such an algorithm, and more pieces are no longer a mistake:

```python
MAY_FRAGMENT = True
```

`bench` still shows how many extra pieces there are.

## What the table of `bench` means

| | |
|---|---|
| fragmented | files in more than one piece |
| extra pieces | pieces beyond the first one of each file |
| gaps, largest gap | how scattered the free space is |
| moves, moved | how much the algorithm did; on an SSD this is wear |
| takes | estimated time for these moves |
| reading | estimated time to read all files, one folder after the other |
| computing | time that the algorithm and the simulator took on this computer |

"Reading" is only one way to use a disk, and it is exactly what `by_folder` optimizes for.

The two estimates are for a typical 7200 rpm hard disk or, with `--drive ssd`, a SATA SSD,
with the volume filling the whole drive. They have not been compared with a real drive, so
use them to compare algorithms and not to predict how long something will take. The
numbers are in `drives.py`.

## Maps of real disks

On Windows, from an Administrator prompt:

```
uv run diskmap.py C: c.map.gz
```

This only reads the volume. Then, on any system:

```
uv run simulate.py show c.map.gz
uv run simulate.py bench --disk c.map.gz
```

With a million files, `bench` needs a few minutes.

The map contains where each file is, when it was last modified and accessed, and whether
it can be moved, but nothing of what is in it. File and folder names are replaced by
numbers in the same alphabetical order. Extensions that at least 20 files share are kept. For
files of more than 16 clusters, the map also has how much space the names and small streams take
in the MFT, which tells roughly how long the names are.
`--names` includes the real names; think twice before putting such a map in a public
repository. `maps.py` describes the format.

## What is simulated and what is not

A move is accepted or refused as by `FSCTL_MOVE_FILE`, and any part of a file can be moved.
The Windows tests carry out the moves of every algorithm on a real volume too and compare
the outcome. Three things are easy to miss:

- Windows moves at most 1 MiB at once, one piece after the other, and stops at the first one
  whose target is not free. The move has failed then, but the pieces before it are in their
  new place. As each piece also frees clusters for later ones, a file can be moved towards the
  start of the disk by less than its size, but not by less than 1 MiB or about a tenth of it.
- Windows keeps some of the free space for itself: 4 MiB on a new volume, and 17 MiB on a
  system drive in use. A map contains how much it was. If nothing else is free, Windows
  refuses all moves, and with less than 1 MiB more, a piece can only be as large as that.
- NTFS needs space to note where the pieces of a file are. From about 230 pieces on, or fewer
  if the file has a long name, several names or further streams, a file needs further records in
  the MFT, one for every 100 to 300 pieces, and with thousands of pieces a list of those
  records, which has clusters of its own. This is an additional file with the name
  `...::$ATTRIBUTE_LIST`, which can be moved. When the MFT is full it grows by 256 KiB, into
  free space that an algorithm may have had other plans for, and it cannot be moved. If there is
  no space for the MFT or the list, Windows refuses the move, but if only the list does not fit,
  the MFT has grown by then. None of this is given back when the file is in one piece again. Even
  moving a file to a single place can need more records, as its pieces are moved one after the
  other.

Where Windows allows more under special conditions, the simulator is stricter:

- Compressed and sparse files cannot be moved. Windows moves them in units of 16 clusters.
- System files such as `$MFT` cannot be moved. Windows can move some of them in part.
- Clusters past the end of a file cannot be moved. Windows leaves them out.

How many pieces fit in a record depends on how far apart they are. The simulator counts this
like NTFS does. In 14,000 recorded moves on Windows Server 2025, it divided the pieces among
records in the same way after each one. But it has to guess how the records are filled at the
start. It puts the clusters that NTFS takes where they would go if the volume had just been
mounted, which is also only a guess.

Not simulated: other programs that use the disk in the meantime, so a real tool also has
to expect that a gap is gone by the time it wants to use it. Files that are so small that
they are stored in the MFT have no clusters and do not appear.

## How real the made-up disks are

They come from writing, extending and deleting files at random. `ntfs.py` chooses the
clusters like Windows Server 2025 does:

- NTFS only knows some of the gaps, and puts a file into the smallest one of them that is
  large enough. When a volume is mounted these are the 64 longest gaps in each 128 MiB. Space
  that is freed later is mostly not used until the known gaps have run out. Then NTFS looks for
  the 64 longest ones again.
- A program that writes a file in small steps gets clusters for each step separately, so the
  file ends up in many pieces if there are small gaps.
- The space behind the `$MFT`, up to 200 MiB, is kept free until there is hardly any other.

These are the averages for 8 disks of 512 MiB each, and for the same operations on a real
volume. The largest gap does not include the space behind the `$MFT`.

| | | fragmented | extra pieces | gaps | largest gap (clusters) |
|---|---|---|---|---|---|
| `system` | simulator | 60 | 386 | 304 | 9202 |
| | Windows | 62 | 384 | 304 | 9537 |
| `busy` | simulator | 141 | 1554 | 436 | 1592 |
| | Windows | 144 | 1588 | 434 | 1379 |
| `media` | simulator | 10 | 185 | 48 | 596 |
| | Windows | 11 | 173 | 47 | 1887 |
| `full` | simulator | 84 | 899 | 67 | 13 |
| | Windows | 80 | 989 | 84 | 239 |

On a single disk, the number of gaps can be off by 40%. On a volume that is almost full,
Windows leaves larger gaps than the simulator. What programs do is still made up. In
particular, files that grow are written in steps of 4 KiB, and the volume is mounted again
each time that files have been deleted. A real volume that is in use for longer than that
has more unused gaps. To see how an algorithm does on a disk that was really used, make a
map of one.
