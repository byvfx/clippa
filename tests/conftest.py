"""Shared fixtures. Tests are offline: no network, ffmpeg, GPU or model calls."""
from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from urllib.request import url2pathname

import pytest

from clippa import config

ROOT = Path(__file__).resolve().parent.parent
# Importing modal (clippa/modal_music.py does, where the modal extra is installed) switches
# Windows to the selector event loop, which can't run subprocesses: serve's tests need this one.
_LOOP_POLICY = asyncio.get_event_loop_policy()

# A test that writes in the checkout passes here and leaves files there (an undo log, blinds.sqlite, a
# streams folder), or passes only because this machine has them. So it is stopped and failed.
CACHES = {".git", ".venv", ".pytest_cache", ".ruff_cache", "__pycache__"}
_WRITES: list[str] | None = None   # this test's writes in the checkout; None between tests
# which arguments of an event are paths it changes, each with the one that holds its folder's descriptor
CHANGES = {"os.mkdir": ((0, 2),), "os.remove": ((0, 1),), "os.rmdir": ((0, 1),), "os.rename": ((0, 2), (1, 3)),
           "shutil.rmtree": ((0, 1),),   # before it starts: what is in it goes before the folder does
           "os.link": ((1, 3),), "os.symlink": ((1, 2),), "_winapi.CreateJunction": ((1, None),)}
# those that change the file itself: a link at the path is followed
INSIDE = {"os.truncate": ((0, None),), "os.utime": ((0, 3),), "os.chmod": ((0, 2),), "os.chown": ((0, 3),)}
_ALLOWED = ""                      # pytest's own temp folder, wherever --basetemp puts it


def in_checkout(path, contents: bool = True) -> bool:
    """Whether a write to `path` would land in the checkout (its caches don't count), also through a
    link. contents: what is written is the file itself, so a link at `path` is followed; moving,
    removing or making one changes the name, so only its folder is."""
    try:
        full = os.path.abspath(os.fsdecode(path))
    except TypeError:   # an open file's number
        return False
    real = (os.path.realpath(full) if contents else
            os.path.join(os.path.realpath(os.path.dirname(full)), os.path.basename(full)))
    return _inside(full) or _inside(real)


def _inside(full: str) -> bool:
    root, low = os.path.normcase(str(ROOT)), os.path.normcase(full)
    if low == root:
        return True
    if not low.startswith(root + os.sep) or (_ALLOWED and low.startswith(_ALLOWED)):
        return False
    return not CACHES & set(Path(full[len(root) + 1:]).parts)


def _in_folder(path, fd):
    """path as the call means it: a name given with an open folder's descriptor (shutil.rmtree on Linux)
    is in that folder, not in the current one. A descriptor for a path is that open file's. None when
    it can't be told."""
    if isinstance(path, int):
        try:
            return os.readlink(f"/proc/self/fd/{path}")
        except OSError:
            return None
    if not isinstance(fd, int) or fd < 0 or os.path.isabs(os.fsdecode(path)):
        return path
    try:
        return os.path.join(os.readlink(f"/proc/self/fd/{fd}"), os.fsdecode(path))
    except OSError:
        return None


def _database(name) -> str | None:
    """The file a sqlite3.connect may write, or None: in memory, or a file: address that is read-only."""
    name = os.fsdecode(name)
    if not name.startswith("file:"):
        return None if name in ("", ":memory:") else name
    url = urlsplit(name)
    asked = parse_qs(url.query)
    if asked.get("mode", [""])[-1] in ("ro", "memory") or asked.get("immutable", ["0"])[-1] == "1":
        return None
    path = url2pathname(url.path)
    return None if path in ("", ":memory:") else path


def _watch(event: str, args: tuple) -> None:
    if _WRITES is None:
        return
    if event == "open":
        path, mode, flags = args
        writes = (set(mode) & set("wax+") if isinstance(mode, str)
                  else (flags or 0) & (os.O_WRONLY | os.O_RDWR | os.O_CREAT))
        paths = [path] if writes else []
    elif event == "sqlite3.connect":
        paths = [_database(args[0])]
    else:
        paths = [_in_folder(args[i], args[fd] if fd is not None and fd < len(args) else -1)
                 for i, fd in (CHANGES.get(event) or INSIDE.get(event, ()))]
    for path in paths:
        if path is not None and in_checkout(path, contents=event not in CHANGES):
            _WRITES.append(f"{event} {path}")
            raise PermissionError(f"a test may not write in the checkout: {path} (use tmp_path)")


sys.addaudithook(_watch)


@pytest.fixture(autouse=True)
def checkout_untouched(tmp_path_factory):
    """Fails a test that wrote (or tried to) in the checkout, also when the code under test caught it."""
    global _WRITES, _ALLOWED
    _ALLOWED = os.path.normcase(str(tmp_path_factory.getbasetemp())) + os.sep
    _WRITES = []
    yield
    wrote, _WRITES = _WRITES, None
    assert not wrote, f"this test writes in the checkout, not under tmp_path (the `defaults` fixture's paths are): {wrote}"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """No CLIPPER_* or CLIPPA_* setting from this machine leaks into a test, nor a stream's channel
    cached by an earlier one."""
    for name in list(os.environ):
        if name.startswith(("CLIPPER_", "CLIPPA_")):
            monkeypatch.delenv(name)
    asyncio.set_event_loop_policy(_LOOP_POLICY)
    config._CHANNELS.clear()
    monkeypatch.setattr(config, "_registry", lambda name: "")   # nor this user's saved Windows variables
    # OpenRouter's public model list stays unfetched: tests are offline.
    from clippa import llm

    monkeypatch.setattr(llm, "_OPENROUTER_PRICES", {})
    monkeypatch.setattr(llm, "_OPENROUTER_CONTEXT", {})
    monkeypatch.setattr(llm, "_OPENROUTER_MAX_OUT", {})
    monkeypatch.setattr(llm, "_OPENROUTER_FAILED_AT", 0.0)


@pytest.fixture
def defaults(tmp_path):
    """The built-in defaults, as `clippa` loads them with no clipper.toml, in an install of its own:
    every path (streams, secrets, logs, people.json, ...) is under tmp_path, never the checkout's."""
    with contextlib.chdir(tmp_path):   # with no clipper.toml, paths start from the current folder
        return config.load(tmp_path / "clipper.toml", use_local=False)


@pytest.fixture
def link_or_skip():
    """A symlink, or a skip only where the OS demands a privilege this machine hasn't (Windows
    without Developer Mode: EPERM/EACCES, or WinError 1314). Anything else is a broken fixture and
    fails the test, so a Linux runner, where links always work, can't skip it quietly."""
    def make(target, link, *, directory=False):
        try:
            os.symlink(target, link, target_is_directory=directory)
        except NotImplementedError:  # a platform without symlinks
            pytest.skip("this platform has no symlinks")
        except OSError as e:
            if e.errno not in (errno.EPERM, errno.EACCES) and getattr(e, "winerror", None) != 1314:
                raise
            pytest.skip("a symlink needs Developer Mode or a privilege this machine hasn't")
    return make


@pytest.fixture
def junction_or_skip():
    """A Windows directory junction named `link` for the folder `target`, or a skip where the
    platform has none (no `os.path.isjunction` before 3.12, not Windows) or the filesystem won't
    make one. A junction needs no privilege, so on Windows it should run: a skip here is noted.
    `directory` is link_or_skip's argument and is always true here; it lets a test name either
    maker and its own kind of link the same way."""
    def make(target, link, *, directory=False):
        if not hasattr(os.path, "isjunction"):
            pytest.skip("this Python or platform has no junctions")
        try:
            import _winapi
        except ImportError:
            pytest.skip("junctions are Windows-only")
        if not hasattr(_winapi, "CreateJunction"):
            pytest.skip("this Python has no junction maker")
        try:
            _winapi.CreateJunction(str(target), str(link))
        except OSError:
            pytest.skip("this filesystem won't make a junction")
        assert os.path.isjunction(link), "the fixture did not make a junction"
    return make
