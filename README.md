# defrag

Tries out defragmentation algorithms on simulated Windows volumes, without touching a real
disk and on any system. It shows each move on tiny disks, looks for mistakes, and compares
algorithms on larger disks.

Install [uv](https://docs.astral.sh/uv/), then run:

```
uv run simulate.py watch compact "AB.A.#B..C"
uv run simulate.py check
uv run simulate.py bench
```

To use the layout of a real volume, save a map of it from an Administrator prompt. This
only reads the volume, and replaces file names by numbers:

```
uv run diskmap.py C: c.map.gz
uv run simulate.py bench --disk c.map.gz
```

See [simulator/README.md](simulator/README.md) for how to write an algorithm.

## Development

Check changes with [ruff](https://docs.astral.sh/ruff/) and
[pyrefly](https://pyrefly.org/):

```
uv run --group lint ruff check
uv run --group lint pyrefly check
```

Run the tests with [pytest](https://docs.pytest.org/):

```
uv run --group test pytest
```

`tests/test_windows.py` moves real files, so it is skipped unless `DEFRAG_TEST_DRIVE` names a
throwaway NTFS volume labelled `DEFRAGTEST`, such as the virtual disk that the Windows workflow
creates. The other tests run on any system.
