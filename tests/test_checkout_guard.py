"""conftest's guard: a test that writes in the checkout is stopped and failed. Ten fixes were for one
that did, or that passed only on the machine it was written on (75bd118, c0995d5, 5184502, ...)."""
import os
import sqlite3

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


def test_reading_it_and_writing_in_tmp_path_are_fine(tmp_path):
    assert (conftest.ROOT / "pyproject.toml").read_text(encoding="utf-8")
    sqlite3.connect(":memory:").close()
    sqlite3.connect(tmp_path / "a.sqlite").close()
    assert conftest._WRITES == []


def test_the_defaults_are_an_install_under_tmp_path(defaults, tmp_path):
    outside = {k: str(v) for k, v in defaults["paths"].items()
               if v and isinstance(v, os.PathLike) and not v.is_relative_to(tmp_path)}
    assert not outside
