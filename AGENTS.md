# Rules for agents

## Where to test

`diskmap.py` only works on Windows, but not all of its code needs Windows to be tested.
Decide by what the code touches:

**Test on Linux** if it only computes, parses or prints. These tests must pass on any
system, without `DEFRAG_TEST_DRIVE`:

- in `tests/test_volumes.py`: finding gaps in a volume bitmap that is already in memory
- in `tests/test_simulator.py`: the simulator, the algorithms, the commands of
  `simulate.py`, and the parts of `diskmap.py` that only work on data in memory

**Always test on Windows**, in `tests/test_windows.py`, if it touches a volume, a file or
a Windows API:

- anything that calls Windows, and the structures and constants passed to it
- reading where files are and which clusters are free
- saving the map of a volume, and whether the simulator moves files like Windows does

Do not mock Windows calls to test these on Linux. That would test the mock, not where
files end up on the disk. If such a function contains logic worth testing on its own,
move the logic to a function that needs no Windows and test that on Linux as well.

## Before calling a change done

Run on any system:

```
uv run --locked --group test pytest tests/test_volumes.py tests/test_simulator.py
uv run --locked --group lint ruff check
uv run --locked --group lint pyrefly check
```

Every change to `volumes.py`, `diskmap.py` or what `diskmap.py` imports from `simulator/` also
needs a passing run of the Windows workflow, even if only the Linux tests were changed with
it. The workflow starts when one of them is pushed. On Linux the Windows tests are skipped,
and skipped is not passed: if they have not run on Windows, say so.

The Windows tests fill and rearrange a whole volume. Only ever set `DEFRAG_TEST_DRIVE` to a
throwaway one, and do not weaken the check for the `DEFRAGTEST` label.
