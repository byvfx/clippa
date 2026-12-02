"""#327: a retake beside the cut before it. retake.keep_before (what a retake keeps of the item
as it was) and clippa/warroom/compare.py (GET /api/compare: both sides, what changed, the
Kitsu fallback for a revision made before keep_before)."""
import os

import pytest

from clippa import actions, jsonstate, retake
from clippa.errors import ClipperError
from clippa.warroom import compare


@pytest.fixture
def sdir(tmp_path):
    d = tmp_path / "streams" / "kick-1"
    (d / "segments").mkdir(parents=True)
    (d / "review").mkdir()
    (d / "segments" / "s01_x.mp4").write_bytes(b"file v1")
    (d / "segments" / "s01_x.jpg").write_bytes(b"cover v1")
    (d / "review" / "s01_x.mp4").write_bytes(b"preview v1")
    jsonstate.write(d / "segments.json", {"segments": [{"id": "s01", "start_s": 100.0, "end_s": 400.0, "cut": True}]})
    return d


ST = {"kind": "segment", "id": "s01", "file": "segments/s01_x.mp4", "revision": 1, "task_id": "t1"}
ROW = {"duration_s": 300.0, "title": "Old title", "thumb_text": "OLD WORDS", "revision": 1}


def test_keep_before_keeps_the_files_and_the_state(sdir):
    out = retake.keep_before(sdir, "s01_x", ST, ROW)
    assert out == {"revision": 1, "duration_s": 300.0, "title": "Old title", "thumb_text": "OLD WORDS", "description": "", "hashtags": "",
                   "window": [100.0, 400.0], "preview": "review/before/s01_x.r1.mp4",
                   "cover": "review/before/s01_x.r1.jpg"}
    # the retake replaces the files (tmp + replace, as render_preview does): the kept ones stay as they were
    for p, data in ((sdir / "review" / "s01_x.mp4", b"preview v2"), (sdir / "segments" / "s01_x.jpg", b"cover v2")):
        tmp = p.with_name("x.tmp")
        tmp.write_bytes(data)
        tmp.replace(p)
    assert (sdir / out["preview"]).read_bytes() == b"preview v1"
    assert (sdir / out["cover"]).read_bytes() == b"cover v1"


def test_keep_before_copies_where_it_cant_link(sdir, monkeypatch):
    def no_link(*a):
        raise OSError("no hard links on this share")
    monkeypatch.setattr(os, "link", no_link)
    out = retake.keep_before(sdir, "s01_x", ST, ROW)
    src, kept = sdir / "segments" / "s01_x.jpg", sdir / out["cover"]
    assert kept.read_bytes() == b"cover v1" and kept.stat().st_mtime == src.stat().st_mtime   # its times too


def test_keep_before_without_files_or_a_window(sdir):
    (sdir / "review" / "s01_x.mp4").unlink()
    jsonstate.write(sdir / "segments.json", {"segments": []})
    out = retake.keep_before(sdir, "s01_x", ST, ROW)
    assert out["window"] is None and "preview" not in out and out["cover"]


def test_changes_in_words():
    before = {"window": [100.0, 400.0], "duration_s": 300.0, "title": "A", "thumb_text": "X", "layout": None}
    after = {"window": [108.3, 398.0], "duration_s": 289.7, "title": "B", "thumb_text": "X", "layout": None,
             "cover_changed": True}
    assert compare.changes(before, after) == ["Starts 8.3 s later", "Ends 2.0 s earlier", "Length 5:00 → 4:50",
                                              "Title: “A” → “B”", "New cover"]
    assert compare.changes({"window": None}, {"window": [1, 2]}) == []


@pytest.fixture
def item(sdir, monkeypatch, defaults):
    cfg = {**defaults, "paths": {**defaults["paths"], "streams": sdir.parent}}
    st = {**ST, "revision": 2}
    monkeypatch.setattr(actions, "resolve", lambda cfg, ref: actions.Item(sdir, "s01_x", st))
    monkeypatch.setattr(actions, "describe", lambda cfg, d, **k: {"s01_x": {**ROW, "revision": 2, "title": "New title",
                                                                       "duration_s": 290.0}})
    return cfg, st


def test_compare_after_a_retake(sdir, item):
    cfg, st = item
    before = retake.keep_before(sdir, "s01_x", ST, ROW)
    jsonstate.write(sdir / "retakes.json", {"s01_x": [
        {"comment": "start later", "result": "applied", "summary": "Starts 10 s later", "applied": ["cut ..."],
         "at": "2026-12-01T10:00:00+00:00", "before": before}]})
    jsonstate.write(sdir / "segments.json", {"segments": [{"id": "s01", "start_s": 110.0, "end_s": 400.0, "cut": True}]})
    for p, data in ((sdir / "review" / "s01_x.mp4", b"preview v2"), (sdir / "segments" / "s01_x.jpg", b"cover v2")):
        p.unlink()
        p.write_bytes(data)
    r = compare.compare_get(cfg, "kick-1/s01_x")
    assert r["before"]["video_url"].startswith("/media/kick-1/review/before/s01_x.r1.mp4?v=")
    assert r["after"]["video_url"].startswith("/media/kick-1/review/s01_x.mp4?v=")
    assert r["changes"] == ["Starts 10.0 s later", "Length 5:00 → 4:50", "Title: “Old title” → “New title”", "New cover"]
    assert r["note"] == "start later" and r["before"]["revision"] == 1 and r["after"]["revision"] == 2


def test_an_unchanged_cover_is_not_new(sdir, item):
    cfg, _ = item
    before = retake.keep_before(sdir, "s01_x", ST, ROW)
    jsonstate.write(sdir / "retakes.json", {"s01_x": [{"result": "applied", "before": before}]})
    assert "New cover" not in compare.compare_get(cfg, "kick-1/s01_x")["changes"]


class FakeFiles:
    def __init__(self, files):
        self.files, self.got = files, []

    def get_all_preview_files_for_task(self, task_id):
        return self.files

    def download_preview_movie(self, f, path):
        self.got.append(f["id"])
        with open(path, "wb") as fh:
            fh.write(b"from kitsu")


def test_an_older_revision_comes_from_kitsu_once(sdir, item, monkeypatch):
    """A revision made before keep_before: its preview movie, fetched once into review/before."""
    cfg, _ = item
    files = FakeFiles([{"id": "p1", "revision": 1, "extension": "mp4"}, {"id": "p2", "revision": 2, "extension": "mp4"},
                       {"id": "j1", "revision": 1, "extension": "png"}])
    gazu = type("G", (), {"files": files})
    monkeypatch.setattr(compare.review, "connect", lambda rc: gazu)
    r = compare.compare_get(cfg, "kick-1/s01_x")
    assert r["before"]["revision"] == 1 and r["before"]["video_url"].startswith("/media/kick-1/review/before/s01_x.r1.mp4")
    assert (sdir / "review" / "before" / "s01_x.r1.mp4").read_bytes() == b"from kitsu"
    compare.compare_get(cfg, "kick-1/s01_x")
    assert files.got == ["p1"]   # kept: not fetched again


def test_nothing_to_compare(sdir, item, monkeypatch):
    cfg, _ = item
    gazu = type("G", (), {"files": FakeFiles([{"id": "p2", "revision": 2, "extension": "mp4"}])})
    monkeypatch.setattr(compare.review, "connect", lambda rc: gazu)
    with pytest.raises(ClipperError, match="no earlier revision"):
        compare.compare_get(cfg, "kick-1/s01_x")

    def down(rc):
        raise ConnectionError("Kitsu not reachable")
    monkeypatch.setattr(compare.review, "connect", down)
    with pytest.raises(ClipperError, match="Kitsu didn't give it"):
        compare.compare_get(cfg, "kick-1/s01_x")


def test_a_cover_written_in_place_keeps_the_old_one(sdir):
    """draw.save writes into the cover's file: the kept one is a copy, not a link."""
    out = retake.keep_before(sdir, "s01_x", ST, ROW)
    (sdir / "segments" / "s01_x.jpg").write_bytes(b"cover v2")
    assert (sdir / out["cover"]).read_bytes() == b"cover v1"


def test_only_the_newest_applied_before_is_kept(sdir):
    """A retake that fails or does nothing leaves the last applied one's files for Compare;
    the next applied one replaces them."""
    retake.keep_before(sdir, "s01_x", ST, ROW)                        # r1 -> r2, applied
    retake.keep_before(sdir, "s01_x", {**ST, "revision": 2}, ROW)     # r2: unsupported, nothing pruned
    names = lambda: sorted(p.name for p in (sdir / "review" / "before").iterdir())
    assert names() == ["s01_x.r1.jpg", "s01_x.r1.mp4", "s01_x.r2.jpg", "s01_x.r2.mp4"]
    retake.prune_before(sdir, "s01_x", {"preview": "review/before/s01_x.r2.mp4", "cover": "review/before/s01_x.r2.jpg"})
    assert names() == ["s01_x.r2.jpg", "s01_x.r2.mp4"]


def test_a_kitsu_error_stays_in_the_log(sdir, item, monkeypatch, caplog):
    cfg, _ = item

    def down(rc):
        raise ConnectionError("http://kitsu.lan/api secret path /data/x")
    monkeypatch.setattr(compare.review, "connect", down)
    with pytest.raises(ClipperError) as e:
        compare.compare_get(cfg, "kick-1/s01_x")
    assert "kitsu.lan" not in str(e.value) and "ConnectionError" in str(e.value)
    assert "kitsu.lan" in caplog.text


def test_a_later_recut_is_compared_with_the_revision_before_it(sdir, item, monkeypatch):
    """The newest retake made r2, but the item is at r3 now: r2 from Kitsu, no retake note."""
    cfg, st = item
    st["revision"] = 3
    monkeypatch.setattr(actions, "describe", lambda cfg, d, **k: {"s01_x": {**ROW, "revision": 3}})
    before = retake.keep_before(sdir, "s01_x", ST, ROW)
    jsonstate.write(sdir / "retakes.json", {"s01_x": [{"comment": "x", "result": "applied", "revision": 2, "before": before}]})
    files = FakeFiles([{"id": "p2", "revision": 2, "extension": "mp4"}])
    monkeypatch.setattr(compare.review, "connect", lambda rc: type("G", (), {"files": files}))
    r = compare.compare_get(cfg, "kick-1/s01_x")
    assert r["before"]["revision"] == 2 and r["note"] == "" and files.got == ["p2"]
