"""conftest's guard: a test that writes in the checkout is stopped and failed. Ten fixes were for one
that did, or that passed only on the machine it was written on (75bd118, c0995d5, 5184502, ...)."""
import contextlib
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import conftest
import pytest


@pytest.fixture
def caught():
    """What the guard stopped; taken off its list, so this test doesn't fail for it."""
    yield conftest._WRITES
    conftest._WRITES.clear()


@pytest.mark.parametrize("write", [
    lambda p: p.write_text("x"),
    lambda p: p.mkdir(),
    lambda p: sqlite3.connect(p),
    lambda p: os.close(os.open(p, os.O_CREAT | os.O_WRONLY)),
], ids=["file", "folder", "sqlite", "os.open"])
def test_a_write_in_the_checkout_is_stopped(caught, write):
    target = conftest.ROOT / "left-by-a-test"
    with pytest.raises(PermissionError, match="use tmp_path"):
        write(target)
    assert len(caught) == 1 and not target.exists()


def test_a_file_moved_into_the_checkout_is_stopped(caught, tmp_path):
    (tmp_path / "a").write_text("x")
    with pytest.raises(PermissionError, match="use tmp_path"):
        os.replace(tmp_path / "a", conftest.ROOT / "left-by-a-test")
    assert (tmp_path / "a").exists() and len(caught) == 1


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="folder descriptors are looked up in /proc")
def test_a_name_inside_an_open_folder_is_that_folders(caught, tmp_path):
    """As shutil.rmtree, so TemporaryDirectory too, deletes on Linux: by name, with the folder's descriptor."""
    for folder, stopped in ((tmp_path, 0), (conftest.ROOT, 1)):
        fd = os.open(folder, os.O_RDONLY)
        try:
            with pytest.raises(PermissionError) if stopped else contextlib.nullcontext():
                sys.audit("os.remove", "no-such-file", fd)
        finally:
            os.close(fd)
        assert len(caught) == stopped


CHANGE_IN_PLACE = [lambda p: os.truncate(p, 0), lambda p: os.utime(p, (0, 0)), lambda p: os.chmod(p, 0o600)]


@pytest.mark.parametrize("change", CHANGE_IN_PLACE, ids=["truncate", "utime", "chmod"])
def test_a_file_of_the_checkout_changed_in_place_is_stopped(caught, tmp_path, change):
    (mine := tmp_path / "a").write_text("x")
    change(mine)
    assert not caught
    with pytest.raises(PermissionError, match="use tmp_path"):
        change(conftest.ROOT / "no-such-file")
    assert len(caught) == 1


@pytest.mark.parametrize("change", CHANGE_IN_PLACE, ids=["truncate", "utime", "chmod"])
def test_a_file_of_the_checkout_changed_through_a_link_is_stopped(caught, tmp_path, change, link_or_skip):
    link_or_skip(conftest.ROOT / "no-such-file", tmp_path / "link")
    with pytest.raises(PermissionError, match="use tmp_path"):
        change(tmp_path / "link")
    assert len(caught) == 1


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="descriptors are looked up in /proc")
def test_an_open_file_or_folders_descriptor_is_followed(caught):
    folder, file = os.open(conftest.ROOT, os.O_RDONLY), os.open(conftest.ROOT / "pyproject.toml", os.O_RDONLY)
    try:
        for event, args in (("os.utime", ("no-such-file", None, None, folder)), ("os.chmod", ("no-such-file", 0o600, folder)),
                            ("os.truncate", (file, 0)), ("os.chmod", (file, 0o600, -1))):
            with pytest.raises(PermissionError, match="use tmp_path"):
                sys.audit(event, *args)
    finally:
        os.close(folder)
        os.close(file)
    assert len(caught) == 4


def test_a_file_moved_out_of_the_checkout_is_stopped(caught, tmp_path):
    with pytest.raises(PermissionError, match="use tmp_path"):
        os.replace(conftest.ROOT / "no-such-file", tmp_path / "a")
    assert len(caught) == 1


def test_a_folder_of_the_checkout_is_not_emptied_first(caught):
    """rmtree deletes what is in a folder before the folder: stopped before it starts."""
    with pytest.raises(PermissionError, match="use tmp_path"):
        shutil.rmtree(conftest.ROOT / "no-such-folder")
    assert caught[0].startswith("shutil.rmtree")


def test_the_checkout_itself_is_in_it(caught, tmp_path):
    with pytest.raises(PermissionError, match="use tmp_path"):
        sys.audit("shutil.rmtree", str(conftest.ROOT), None)   # not rmtree: this is the real one
    with pytest.raises(PermissionError, match="use tmp_path"):
        sys.audit("os.rename", str(conftest.ROOT), str(tmp_path / "gone"), -1, -1)
    assert len(caught) == 2


@pytest.mark.parametrize("make", [os.link, os.symlink])
def test_a_link_made_in_the_checkout_is_stopped(caught, tmp_path, make):
    (tmp_path / "a").write_text("x")
    with pytest.raises(PermissionError, match="use tmp_path"):
        make(tmp_path / "a", conftest.ROOT / "left-by-a-test")
    assert len(caught) == 1


def test_a_write_through_a_link_into_the_checkout_is_stopped(caught, tmp_path, request):
    link = tmp_path / "repo"
    maker = "junction_or_skip" if os.name == "nt" else "link_or_skip"
    request.getfixturevalue(maker)(conftest.ROOT, link, directory=True)
    for change in (lambda: (link / "left-by-a-test").write_text("x"), lambda: (link / "no-such-file").unlink(),
                   lambda: os.replace(link / "no-such-file", tmp_path / "b")):
        with pytest.raises(PermissionError, match="use tmp_path"):
            change()
    assert len(caught) == 3
    link.rmdir() if os.name == "nt" else link.unlink()   # the link is the test's own
    assert len(caught) == 3 and (conftest.ROOT / "pyproject.toml").exists()


@pytest.mark.parametrize("query, stopped", [("", True), ("?mode=rwc", True), ("?mode=rw", True),
                                            ("?mode=ro", False), ("?mode=memory", False), ("?immutable=1", False)])
def test_a_sqlite_address_is_stopped_unless_it_only_reads(caught, query, stopped):
    with pytest.raises(PermissionError) if stopped else contextlib.nullcontext():
        sys.audit("sqlite3.connect", (conftest.ROOT / "left-by-a-test").as_uri() + query)
    assert len(caught) == stopped


def test_a_temporary_directory_cleans_up(tmp_path):
    with tempfile.TemporaryDirectory(dir=tmp_path) as d:
        (Path(d) / "sub").mkdir()
        (Path(d) / "sub" / "a.json").write_text("{}")
    assert not Path(d).exists() and conftest._WRITES == []


def test_reading_it_and_writing_in_tmp_path_are_fine(tmp_path):
    assert (conftest.ROOT / "pyproject.toml").read_text(encoding="utf-8")
    sqlite3.connect(":memory:").close()
    sqlite3.connect(tmp_path / "a.sqlite").close()
    assert conftest._WRITES == []


def test_the_defaults_are_an_install_under_tmp_path(defaults, tmp_path):
    outside = {k: str(v) for k, v in defaults["paths"].items()
               if v and isinstance(v, os.PathLike) and not v.is_relative_to(tmp_path)}
    assert not outside
