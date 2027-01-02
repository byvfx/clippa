"""The one way to put a finished file in place: written beside it under a name of its own, then
moved over it in one step, so a reader sees the old file or the new one, never half of one, and a
run killed mid-write leaves nothing the next run takes as done.

    with atomic.replacing(dst, ".mp4") as tmp:
        media.run(["ffmpeg", ..., str(tmp)])

A helper file a tool reads for the length of one run (ffmpeg's list of parts, a filter graph) has a
name of its own too: beside(dst, ".txt"), and drop() in a `finally`.

Every temp name is made here (tests/test_atomic.py fails on one made by hand): a fixed
`<name>.tmp.mp4` is shared by two processes writing the same file, and one truncates or moves away
what the other is writing. That was found and fixed one place at a time ten times over (#117, #248,
#255, #466, #472, the 2026-12-13 audit). JSON goes through jsonstate.write, which uses this."""
from __future__ import annotations

import os
import re
import secrets
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

LEFT_S = 86400  # a temp nothing has written to for this long is a killed run's
# <name>.<made at, hex>-<random>.tmp<ext>, and jsonstate's <name>.<pid>.<thread>.tmp from before this
TMP_RX = re.compile(r"\.(?:([0-9a-f]+)-[0-9a-f]{8}|\d+\.\d+)\.tmp(?:\.\w+)?$")


def is_temp(name: str) -> bool:
    """Whether a file name is one of ours, still being written or left by a killed run."""
    return TMP_RX.search(name) is not None


def beside(dst: Path, ext: str = "") -> Path:
    """A name beside dst that no other writer has, on this machine or another. ext: an ending for
    a tool that goes by it (ffmpeg, np.save); without one no `*.json` or `*.mp4` glob sees it."""
    return dst.with_name(f"{dst.name}.{int(time.time()):x}-{secrets.token_hex(4)}.tmp{ext}")


def replace(tmp: Path, dst: Path) -> None:
    """tmp becomes dst, in one step. Waits up to ~9 s for a reader that has dst open (Windows and
    the NAS share refuse the move meanwhile), then raises PermissionError."""
    for attempt in range(10):
        try:
            os.replace(tmp, dst)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.2 * (attempt + 1))


def drop(tmp: Path) -> None:
    """Remove a temp, best effort: the error that led here is the one to report."""
    try:
        tmp.unlink(missing_ok=True)
    except OSError:
        pass


@contextmanager
def replacing(dst: Path, ext: str = "") -> Iterator[Path]:
    """Write the path this gives; it becomes dst when the block ends (by return or break too).
    Raise to leave dst as it was: the temp is removed. Also removes what a killed run left of dst
    (sweep)."""
    sweep(dst)
    tmp = beside(dst, ext)
    try:
        yield tmp
        replace(tmp, dst)
        drop(tmp)   # still there on Linux when it was a hard link to what dst already was
    except BaseException:
        drop(tmp)
        raise


def last_written(tmp: Path) -> float:
    """When a temp was made or last written to, whichever is later. An encode still running writes to
    its temp all the time, however long ago it began; a hard link made just now has the original's
    time, so the one in its name counts too. Raises OSError when it is gone."""
    m = TMP_RX.search(tmp.name)
    return max(int(m[1], 16) if m and m[1] else 0, tmp.stat().st_mtime)


def sweep(dst: Path) -> None:
    """Remove what a killed run left of dst (an encode's temp, gigabytes of it for a compilation):
    the temps nothing has written to for LEFT_S."""
    try:
        found = [p for p in dst.parent.iterdir() if p.name.startswith(f"{dst.name}.")]
    except OSError:
        return
    for p in found:
        try:
            left = is_temp(p.name) and time.time() - last_written(p) > LEFT_S
        except OSError:
            continue   # its run just put it in place
        if left:
            drop(p)
