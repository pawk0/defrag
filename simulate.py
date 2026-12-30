#!/usr/bin/env python3
"""Try out defragmentation algorithms on simulated Windows volumes.

    simulate.py list                          list the algorithms and made-up disks
    simulate.py watch compact "AB.A.#B..C"    show each move on a tiny disk
    simulate.py check my_algorithm.py         look for mistakes on many tiny disks
    simulate.py bench                         compare all algorithms on made-up disks
    simulate.py bench compact --disk c.map.gz the same for one, on the map of a real disk
    simulate.py show c.map.gz                 show what a disk looks like
    simulate.py new busy big.map.gz --size 1T make up a disk

Nothing here touches a real disk, and it runs on any system. Maps of real volumes come
from diskmap.py. simulator/README.md explains how to write an algorithm.
"""

import argparse
import csv
import importlib
import importlib.util
import re
import sys
from pathlib import Path

from simulator.drawing import draw, overview, parse_drawing, symbol
from simulator.drives import DRIVES
from simulator.generate import PROFILES, make_disk, make_puzzle
from simulator.maps import MapError, read_map, write_map
from simulator.sizes import format_size, parse_size
from simulator.trial import check_puzzle, measure, run_trial

ALGORITHMS = Path(__file__).resolve().parent / "algorithms"
LARGEST_DRAWING = 1000  # clusters
SMALLEST_VOLUME = 1024 * 1024  # bytes; the system files need some space


class Failure(Exception):
    """An error to report to the user without a traceback."""


def algorithm_names():
    return sorted(path.stem for path in ALGORITHMS.glob("*.py") if path.name[0] != "_")


def load_algorithm(text):
    """Return the module of an algorithm, given its name or the path of a .py file."""
    if not text.endswith(".py"):
        if text not in algorithm_names():
            raise Failure(f"there is no algorithm called {text}; there are "
                          f"{', '.join(algorithm_names())}, or name a .py file")
        return importlib.import_module(f"algorithms.{text}")
    path = Path(text)
    if not path.is_file():
        raise Failure(f"there is no file {path}")
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not callable(getattr(module, "run", None)):
        raise Failure(f"{path} has no run(disk) function")
    return module


def load_algorithms(texts):
    texts = texts or algorithm_names()
    return [(Path(text).stem, load_algorithm(text)) for text in texts]


def load_disk(text):
    """Return a disk, given the name of a profile or the path of a map."""
    if text in PROFILES:
        return make_disk(PROFILES[text])
    if not Path(text).is_file():
        raise Failure(f"there is no disk map {text}, and no made-up disk of that name; "
                      f"those are {', '.join(PROFILES)}")
    return read_map(text)


def first_line(module):
    return (module.__doc__ or "(no description)").strip().splitlines()[0]


def format_time(seconds):
    if seconds < 10:
        return f"{seconds:.1f} s"
    minutes, seconds = divmod(round(seconds), 60)
    return f"{minutes // 60}:{minutes % 60:02}:{seconds:02}"


def describe_disk(disk, layout):
    size = disk.clusters * disk.cluster_size
    return (f"{format_size(size)}, {(1 - disk.free / disk.clusters) * 100:.0f}% full, "
            f"{layout.files} files")


def run_list(args):
    print("Algorithms:")
    for name, algorithm in load_algorithms(None):
        print(f"  {name:<12}  {first_line(algorithm)}")
    print("\nMade-up disks:")
    for name, profile in PROFILES.items():
        print(f"  {name:<12}  {profile.description} ({format_size(profile.size)}, "
              f"{profile.full * 100:.0f}% full)")


def run_new(args):
    if args.size is not None and args.size < SMALLEST_VOLUME:
        raise Failure(f"a volume has at least {format_size(SMALLEST_VOLUME)}")
    disk = make_disk(PROFILES[args.profile], args.size, args.full, args.seed)
    write_map(args.file, disk)
    print(f"{args.file}: {describe_disk(disk, measure(disk, DRIVES['hdd']))}")


def run_show(args):
    disk = load_disk(args.disk)
    drive = DRIVES[args.drive]
    layout = measure(disk, drive)
    if args.after:
        (name, algorithm), = load_algorithms([args.after])
        trial = run_trial(algorithm, disk, layout, drive)
        if trial.problem or not trial.layout:
            raise Failure(f"{name} failed: {trial.problem}")
        disk, layout = trial.disk, trial.layout
    fixed = [file for file in disk.files if not file.movable]
    print(describe_disk(disk, layout))
    print(f"{layout.fragmented} files are fragmented, into {layout.extra_pieces} extra pieces")
    print(f"{layout.gaps} gaps, the largest {format_size(layout.largest_gap * disk.cluster_size)}")
    print(f"{len(fixed)} files cannot be moved "
          f"({format_size(sum(file.clusters for file in fixed) * disk.cluster_size)})")
    print(f"reading all others folder by folder takes about {format_time(layout.reading)} "
          f"({args.drive})\n")
    print("\n".join(overview(disk)))
    print("\n= files in one piece   % fragmented files   # cannot be moved   . free")


def run_watch(args):
    (name, algorithm), = load_algorithms([args.algorithm])
    if args.disk.isdecimal():
        disk = make_puzzle(int(args.disk))
    elif Path(args.disk).is_file():
        disk = read_map(args.disk)
    else:
        try:
            disk = parse_drawing(args.disk)
        except ValueError as exc:
            raise Failure(exc) from exc
    if disk.clusters > LARGEST_DRAWING or any(
        file.movable and len(file.path.rpartition("\\")[2]) != 1 for file in disk.files
    ):
        raise Failure("only disks that can be drawn can be watched, but see show --after")
    print(draw(disk))

    def show_move(disk, file, _vcn, sources, lcn):
        source = ", ".join(str(start) for start, _ in sources)
        print(f"{draw(disk)}  {symbol(file)}: {sum(count for _, count in sources)} "
              f"from {source} to {lcn}")

    def show_taken(disk, _file, _vcn, lcn, count):
        print(f"{draw(disk)}  NTFS takes {count} at {lcn}")

    drive = DRIVES["hdd"]
    trial = run_trial(algorithm, disk, measure(disk, drive), drive, show_move,
                      show_taken)
    if trial.problem:
        raise Failure(f"{name} failed: {trial.problem}")
    print(f"{trial.moves} moves of {trial.moved} clusters in total")


def run_check(args):
    failed = False
    for name, algorithm in load_algorithms(args.algorithms):
        for number in range(1, args.disks + 1):
            disk, trial = check_puzzle(algorithm, number, DRIVES["hdd"])
            if trial.problem:
                failed = True
                print(f"{name} FAILED on disk {number}: {trial.problem}\n"
                      f"    before: {draw(disk)}")
                if trial.layout:
                    print(f"    after:  {draw(trial.disk)}")
                print(f"    To see each move: simulate.py watch {name} {number}", flush=True)
                break
        else:
            print(f"{name}: no mistakes on {args.disks} disks", flush=True)
    return 1 if failed else 0


TABLE = {  # {column: width}
    "algorithm": -14, "fragmented": 10, "extra pieces": 12, "gaps": 8, "largest gap": 11,
    "moves": 9, "moved": 11, "takes": 9, "reading": 9, "computing": 9,
}
CSV_COLUMNS = [
    "disk", "drive", "algorithm", "fragmented", "extra_pieces", "gaps", "largest_gap_bytes",
    "moves", "moved_bytes", "takes_seconds", "reading_seconds", "computing_seconds", "problem",
]


def print_row(cells):
    print("  ".join(f"{cell:<{-width}}" if width < 0 else f"{cell:>{width}}"
                    for cell, width in zip(cells, TABLE.values())).rstrip(), flush=True)


def table_cells(layout, trial, cluster_size):
    quality = [""] * 4
    effort = [""] * 3
    reading = computing = ""
    if layout:
        quality = [layout.fragmented, layout.extra_pieces, layout.gaps,
                   format_size(layout.largest_gap * cluster_size)]
        reading = format_time(layout.reading)
    if trial:
        effort = [trial.moves, format_size(trial.moved * cluster_size),
                  format_time(trial.seconds)]
        computing = format_time(trial.computing)
    return [*quality, *effort, reading, computing]


def csv_cells(layout, trial, cluster_size):
    quality = [""] * 4
    effort = [""] * 3
    reading = computing = problem = ""
    if layout:
        quality = [layout.fragmented, layout.extra_pieces, layout.gaps,
                   layout.largest_gap * cluster_size]
        reading = f"{layout.reading:.3f}"
    if trial:
        effort = [trial.moves, trial.moved * cluster_size, f"{trial.seconds:.3f}"]
        computing = f"{trial.computing:.3f}"
        problem = trial.problem or ""
    return [*quality, *effort, reading, computing, problem]


def run_bench(args):
    algorithms = load_algorithms(args.algorithms)
    drive = DRIVES[args.drive]
    failed = False
    writer = csv.writer(sys.stdout, lineterminator="\n")
    if args.csv:
        writer.writerow(CSV_COLUMNS)
    for i, text in enumerate(args.disk or PROFILES):
        disk = load_disk(text)
        size = disk.cluster_size
        before = measure(disk, drive)
        if args.csv:
            writer.writerow([text, args.drive, "", *csv_cells(before, None, size)])
        else:
            if i:
                print()
            print(f"{text}: {describe_disk(disk, before)}, {args.drive}")
            print_row(TABLE)
            print_row(["(before)", *table_cells(before, None, size)])
        for name, algorithm in algorithms:
            trial = run_trial(algorithm, disk, before, drive)
            failed = failed or trial.problem is not None
            if args.csv:
                writer.writerow([text, args.drive, name, *csv_cells(trial.layout, trial, size)])
                sys.stdout.flush()
                continue
            print_row([name, *table_cells(trial.layout, trial, size)])
            if trial.problem:
                print(f"    FAILED: {trial.problem}", flush=True)
    return 1 if failed else 0


def parse_count(text):
    if not re.fullmatch(r"\d+", text, re.ASCII) or int(text) < 1:
        raise argparse.ArgumentTypeError(f"not a positive whole number: {text!r}")
    return int(text)


def parse_share(text):
    try:
        share = float(text.rstrip("%")) / 100
    except ValueError:
        share = 0
    if not 0 < share <= 1:
        raise argparse.ArgumentTypeError(f"not a percentage: {text!r}")
    return share


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Try out defragmentation algorithms on simulated Windows volumes. "
                    "Nothing here touches a real disk.",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    def add(name, run, description):
        command = commands.add_parser(name, help=description, description=description)
        command.set_defaults(run=run)
        return command

    algorithm_help = "name from the list, or the path of a .py file"
    disk_help = "path of a map, or name of a made-up disk from the list"
    add("list", run_list, "List the algorithms and the made-up disks.")

    command = add("watch", run_watch, "Show each move of an algorithm on a tiny disk.")
    command.add_argument("algorithm", help=algorithm_help)
    command.add_argument(
        "disk", help='a drawing such as "AB.A.#B..C", with one character per cluster: '
                     "letters are files, . is free and # cannot be moved; or the number of "
                     "a disk that check complained about",
    )

    command = add("check", run_check,
                  "Look for mistakes in algorithms by running them on many tiny disks.")
    command.add_argument("algorithms", nargs="*", metavar="algorithm",
                         help=f"{algorithm_help} (default: all)")
    command.add_argument("-n", "--disks", type=parse_count, default=1000, metavar="N",
                         help="how many disks to try (default: %(default)s)")

    command = add("bench", run_bench, "Compare algorithms on larger disks.")
    command.add_argument("algorithms", nargs="*", metavar="algorithm",
                         help=f"{algorithm_help} (default: all)")
    command.add_argument("-d", "--disk", action="append",
                         help=f"{disk_help}; can be repeated (default: all made-up disks)")
    command.add_argument("--csv", action="store_true",
                         help="write CSV with sizes in bytes and times in seconds")
    add_drive(command)

    command = add("show", run_show, "Show what a disk looks like.")
    command.add_argument("disk", help=disk_help)
    command.add_argument("--after", metavar="ALGORITHM",
                         help="show it as this algorithm leaves it")
    add_drive(command)

    command = add("new", run_new, "Make up a disk and save it as a map.")
    command.add_argument("profile", choices=PROFILES, help="what the disk was used for")
    command.add_argument("file", type=Path, help="map to create, e.g. test.map.gz")
    command.add_argument("--size", type=parse_size, help="e.g. 500G")
    command.add_argument("--full", type=parse_share, metavar="PERCENT", help="e.g. 95")
    command.add_argument("--seed", type=int, default=0,
                         help="another number gives another disk of the same kind")
    return parser.parse_args(argv)


def add_drive(command):
    command.add_argument("--drive", choices=DRIVES, default="hdd",
                         help="kind of drive to estimate times for (default: %(default)s)")


def main(argv=None):
    args = parse_args(argv)
    try:
        return args.run(args) or 0
    except (Failure, MapError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
