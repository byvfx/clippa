"""#325: a Short's card shows a still of the Short (clippa/warroom/lowres.py makes it from the
low-res copy; data.row_json gives it to the card as poster_url)."""
import shutil
import subprocess

import pytest

from clippa.review import Listing
from clippa.warroom import data, lowres


def row(sdir, kind: str, key: str = "v01_t03") -> dict:
    folder = sdir / ("shorts" if kind == "short" else "segments")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{key}.mp4").write_bytes(b"x")
    return {"kind": kind, "file": folder / f"{key}.mp4", "preview": sdir / "review" / f"{key}.mp4"}


def test_a_short_gets_its_poster_once_there_is_one(tmp_path):
    sdir = tmp_path / "kick-1"
    r = row(sdir, "short")
    assert data.row_json(sdir, r)["poster_url"] == ""
    p = lowres.poster_path(r["file"])
    p.parent.mkdir()
    p.write_bytes(b"jpg")
    out = data.row_json(sdir, r, Listing())
    assert out["poster_url"].startswith("/media/kick-1/shorts/lowres/v01_t03.jpg?v=")
    assert out["video_url"] == "/media/kick-1/shorts/v01_t03.mp4"   # no preview yet: the file


def test_only_shorts_get_a_poster(tmp_path):
    sdir = tmp_path / "kick-1"
    r = row(sdir, "segment", "s01")
    p = lowres.poster_path(r["file"])
    p.parent.mkdir()
    p.write_bytes(b"jpg")
    assert data.row_json(sdir, r)["poster_url"] == ""


def test_the_poster_follows_the_preview(tmp_path):
    """The card plays the preview when there is one, so the still comes from it too."""
    sdir = tmp_path / "kick-1"
    r = row(sdir, "short")
    r["preview"].parent.mkdir()
    r["preview"].write_bytes(b"x")
    p = lowres.poster_path(r["preview"])
    p.parent.mkdir()
    p.write_bytes(b"jpg")
    assert data.row_json(sdir, r)["poster_url"].startswith("/media/kick-1/review/lowres/v01_t03.jpg")


def test_a_poster_is_stale_once_the_video_changes(tmp_path):
    src = tmp_path / "v.mp4"
    src.write_bytes(b"x")
    assert not lowres.poster_ready(src)
    p = lowres.poster_path(src)
    p.parent.mkdir()
    p.write_bytes(b"jpg")
    assert lowres.poster_ready(src)
    import os
    os.utime(src, (p.stat().st_mtime + 10,) * 2)   # re-cut after the poster
    assert not lowres.poster_ready(src)


def test_wanting_a_poster_queues_it(tmp_path, monkeypatch):
    monkeypatch.setitem(lowres.LOWRES, "queue", [])
    monkeypatch.setattr(lowres, "POSTERS", set())
    src = tmp_path / "v.mp4"
    lowres.lowres_want(src, poster=True)
    lowres.lowres_want(tmp_path / "s.mp4")
    assert lowres.LOWRES["queue"] == [str(src), str(tmp_path / "s.mp4")]
    assert lowres.POSTERS == {str(src)}


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
@pytest.mark.parametrize("seconds", [4, 1])   # shorter than POSTER_AT_S: its first frame
def test_render_poster(tmp_path, seconds):
    src = tmp_path / "v.mp4"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                    f"testsrc=s=180x320:d={seconds}:r=10", "-pix_fmt", "yuv420p", str(src)], check=True)
    lowres.render_lowres(src, 90)
    out = lowres.render_poster(src)
    assert out == lowres.poster_path(src) and out.stat().st_size > 0
    assert lowres.poster_ready(src)
    assert not list(out.parent.glob("*.tmp.*"))


def test_a_poster_from_before_a_recut_is_not_shown(tmp_path):
    import os
    sdir = tmp_path / "kick-1"
    r = row(sdir, "short")
    p = lowres.poster_path(r["file"])
    p.parent.mkdir()
    p.write_bytes(b"jpg")
    os.utime(r["file"], (p.stat().st_mtime + 10,) * 2)
    assert data.row_json(sdir, r)["poster_url"] == ""


def test_a_new_poster_drops_its_streams_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(data, "CACHE", {("kick-1", "rows"): 1, ("kick-1", "info"): 2, ("kick-2", "rows"): 3})
    monkeypatch.setattr(lowres, "CACHE", data.CACHE)
    cfg = {"paths": {"streams": tmp_path}}
    lowres.forget_rows(cfg, tmp_path / "kick-1" / "shorts" / "v01.mp4")
    lowres.forget_rows(cfg, tmp_path.parent / "elsewhere.mp4")   # not under streams: nothing
    assert set(data.CACHE) == {("kick-1", "info"), ("kick-2", "rows")}
