"""#434: `clippa fetch <path>`, a video already on disk as a stream (clippa/local.py)."""
import argparse
import os
from pathlib import Path

import pytest

from clippa import cli, config, jsonstate, local, media
from clippa.errors import ClipperError


@pytest.fixture
def cfg(defaults, tmp_path, monkeypatch):
    """No ffprobe: every file is a 2 h video with a creation date."""
    defaults["paths"]["streams"] = tmp_path / "streams"
    defaults["paths"]["streams"].mkdir()
    monkeypatch.setattr(media, "size", lambda p: (1920, 1080))
    monkeypatch.setattr(media, "duration", lambda p: 7200.0)
    monkeypatch.setattr(media, "creation_time", lambda p: "2026-11-24T03:00:00.000000Z")
    return defaults


def video(tmp_path, name="Kino Night #12.mkv", data=b"x" * 5000):
    p = tmp_path / "vods" / name
    p.parent.mkdir(exist_ok=True)
    p.write_bytes(data)
    return p


def fetch(cfg, arg, **kw):
    ns = dict(url=arg if isinstance(arg, list) else [str(arg)], no_video=False, no_chat=False, fixup=False,
              link=False, move=False, title=None, started=None, run=False, yes=False, config=None)
    cli.cmd_fetch(cfg, argparse.Namespace(**{**ns, **kw}))


def test_a_path_is_told_from_a_url(tmp_path):
    f = video(tmp_path)
    assert local.is_path(str(f)) and local.is_path(str(f.parent))
    assert not local.is_path("https://kick.com/kino/videos/abc")
    assert not local.is_path("kick.com/kino/videos/abc")  # no such file here: a url
    assert not local.is_path(f"file://{f}") and not local.is_path(f"file:{f}")


def test_a_file_becomes_a_stream_with_meta(cfg, tmp_path, capsys):
    f = video(tmp_path)
    fetch(cfg, f)
    (d,) = (cfg["paths"]["streams"]).iterdir()
    assert d.name.startswith("local-kino-night-12-") and len(d.name) == len("local-kino-night-12-") + 6
    assert (d / "source.mkv").read_bytes() == f.read_bytes() and f.exists()  # copied, original kept
    assert not list(d.glob("*.part"))
    meta = jsonstate.read(d / "meta.json")
    assert meta["platform"] == "local" and meta["channel"] == "local"
    assert meta["title"] == "Kino Night #12" and meta["duration_s"] == 7200.0
    assert meta["started_at"] == "2026-11-24T03:00:00+00:00"
    assert meta["source"] == f.name  # the name, never the path
    assert media.source_file(d) == d / "source.mkv"
    assert f"clippa run {d.name}" in capsys.readouterr().out


def test_the_same_file_again_under_any_name_is_a_no_op(cfg, tmp_path, capsys):
    f = video(tmp_path)
    fetch(cfg, f)
    (d,) = cfg["paths"]["streams"].iterdir()
    capsys.readouterr()
    fetch(cfg, f.rename(f.with_name("renamed.mkv")))
    assert list(cfg["paths"]["streams"].iterdir()) == [d]
    assert "already imported" in capsys.readouterr().out
    fetch(cfg, video(tmp_path, "other.mkv", b"y" * 5000))  # other bytes: a stream of its own
    assert len(list(cfg["paths"]["streams"].iterdir())) == 2


def test_the_fingerprint_reads_both_ends_of_a_big_file(tmp_path):
    big = bytearray(3 * local._EDGE)
    a, b = tmp_path / "a.mp4", tmp_path / "b.mp4"
    a.write_bytes(bytes(big))
    big[-1] = 1  # only the last byte differs
    b.write_bytes(bytes(big))
    assert local.fingerprint(a) != local.fingerprint(b)


def test_a_small_file_is_hashed_whole(tmp_path):
    # review: 1-2 MiB files differing only after the first MiB had one fingerprint
    size = local._EDGE + local._EDGE // 2
    a, b = tmp_path / "a.mp4", tmp_path / "b.mp4"
    a.write_bytes(b"\0" * size)
    b.write_bytes(b"\0" * (size - 1) + b"\1")
    assert local.fingerprint(a) != local.fingerprint(b)


def test_started_is_in_the_shows_timezone(cfg, tmp_path):
    # review: a NAS container runs in UTC; "20:00" means the show's evening
    cfg["schedule"]["timezone"] = "America/Los_Angeles"
    fetch(cfg, video(tmp_path), started="2026-11-24T20:00")
    (d,) = cfg["paths"]["streams"].iterdir()
    assert jsonstate.read(d / "meta.json")["started_at"] == "2026-11-24T20:00:00-08:00"


def test_another_files_stream_with_the_same_short_id_is_left_alone(cfg, tmp_path):
    f = video(tmp_path)
    d = cfg["paths"]["streams"] / f"local-{local.slug(f.stem)}-{local.fingerprint(f)[:6]}"
    d.mkdir()
    jsonstate.write(d / "meta.json", {"fingerprint": "someone else's"})
    with pytest.raises(ClipperError, match="another file's"):
        fetch(cfg, f)
    assert jsonstate.read(d / "meta.json") == {"fingerprint": "someone else's"}


def test_a_show_without_channels_is_refused(cfg, tmp_path):
    # review: for_show would hand back the base [kick] channel, which may be another show's
    pinned = config.pin_show({**cfg, "shows": {"pod": {"channels": [], "overrides": {}}}, "_resolved": {}}, "pod")
    with pytest.raises(ClipperError, match=r"\[shows.pod\] has no channels"):
        fetch(pinned, video(tmp_path))
    assert not list(cfg["paths"]["streams"].iterdir())


@pytest.mark.parametrize("maker", ["link_or_skip", "junction_or_skip"])
def test_youtube_fetch_refuses_a_linked_stream_folder(cfg, tmp_path, monkeypatch, request, maker):
    link_or_skip = request.getfixturevalue(maker)
    from clippa import ytvod

    monkeypatch.setattr(ytvod, "resolve", lambda url, c: {"stream_id": "youtube-abc", "title": "t",
                                                          "duration_s": 1.0})
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    link_or_skip(elsewhere, cfg["paths"]["streams"] / "youtube-abc", directory=True)
    with pytest.raises(ClipperError, match="is a link or outside"):
        ytvod.fetch(cfg, "https://www.youtube.com/watch?v=abcdefghijk", no_video=True, no_chat=True)
    assert not list(elsewhere.iterdir())


def test_title_started_and_show_flags(cfg, tmp_path):
    shows = {"kino": {"channels": ["kinocasino", "kino2"], "overrides": {}}}
    pinned = config.pin_show({**cfg, "shows": shows, "_resolved": {}}, "kino")
    f = video(tmp_path)
    fetch(pinned, f, title="Night 12", started="2026-11-24T20:00")
    (d,) = cfg["paths"]["streams"].iterdir()
    meta = jsonstate.read(d / "meta.json")
    assert meta["channel"] == "kinocasino" and meta["title"] == "Night 12"
    assert meta["started_at"].startswith("2026-11-24T20:00") and meta["started_at"][16:] != ""  # tz-aware
    with pytest.raises(ClipperError, match="--started"):
        fetch(cfg, video(tmp_path, "x.mp4", b"z" * 10), started="last tuesday")


def test_move_and_link(cfg, tmp_path):
    f = video(tmp_path)
    fetch(cfg, f, move=True)
    (d,) = cfg["paths"]["streams"].iterdir()
    assert not f.exists() and (d / "source.mkv").exists()
    g = video(tmp_path, "two.mp4", b"q" * 100)
    fetch(cfg, g, link=True)
    linked = next(p for p in cfg["paths"]["streams"].iterdir() if p != d) / "source.mp4"
    assert g.exists() and os.path.samefile(g, linked)


def test_move_refuses_a_link(cfg, tmp_path, link_or_skip):
    # #466 review: a rename moves the link itself, and its relative target breaks in the stream folder
    real = video(tmp_path, "real.mkv")
    link_or_skip(real, tmp_path / "vods" / "show.mkv")
    with pytest.raises(ClipperError, match="--move would move the link"):
        fetch(cfg, tmp_path / "vods" / "show.mkv", move=True)
    assert real.exists() and not list(cfg["paths"]["streams"].iterdir())


def test_move_goes_straight_onto_the_source(cfg, tmp_path, monkeypatch):
    # #466 review: no .part to strand; a move is one rename on one drive
    moved = []
    real = local.os.replace
    monkeypatch.setattr(local.os, "replace", lambda s, d: moved.append(Path(d).name) or real(s, d))
    fetch(cfg, video(tmp_path), move=True)
    assert [m for m in moved if m.startswith("source")] == ["source.mkv"]


def across_drives(monkeypatch, copy=None):
    """os.replace refuses src -> stream folder as another drive's (EXDEV); copy fails if given."""
    import errno
    real = local.os.replace

    def replace(s, d):
        if Path(d).name.startswith("source") and not str(s).endswith(".part"):  # not jsonstate's
            raise OSError(errno.EXDEV, "not the same device")
        return real(s, d)
    monkeypatch.setattr(local.os, "replace", replace)
    if copy:
        monkeypatch.setattr(local.shutil, "copyfile", copy)


def test_a_move_across_drives_copies_through_part_then_removes_the_original(cfg, tmp_path, monkeypatch):
    across_drives(monkeypatch)
    f = video(tmp_path)
    fetch(cfg, f, move=True)
    (d,) = cfg["paths"]["streams"].iterdir()
    assert not f.exists() and (d / "source.mkv").exists() and not list(d.glob("*.part"))


def test_a_stopped_move_across_drives_leaves_no_short_source(cfg, tmp_path, monkeypatch):
    # Grok on #466: a short source.* would be taken as whole by the resume (fetching it)
    def stop(s, d):
        Path(d).write_bytes(b"half")
        raise OSError(28, "No space left on device")
    across_drives(monkeypatch, stop)
    f = video(tmp_path)
    with pytest.raises(ClipperError, match="couldn't move"):
        fetch(cfg, f, move=True)
    (d,) = cfg["paths"]["streams"].iterdir()
    assert f.exists() and not list(d.glob("source.*"))


def test_each_fetch_copies_through_a_part_of_its_own(cfg, tmp_path, monkeypatch):
    # Copilot on #466: another fetch's copy in progress is left alone; a stopped one's is removed
    import os
    import time
    f = video(tmp_path)
    d = cfg["paths"]["streams"] / f"local-kino-night-12-{local.fingerprint(f)[:6]}"
    d.mkdir(parents=True)
    busy, stale = d / "source.mkv.1-aaaaaa.part", d / "source.mkv.part"
    busy.write_bytes(b"copying"), stale.write_bytes(b"stopped")
    old = time.time() - local.STALE_PART_S - 60
    os.utime(stale, (old, old))
    seen = []
    real = local.shutil.copyfile
    monkeypatch.setattr(local.shutil, "copyfile", lambda s, p: seen.append(Path(p).name) or real(s, p))
    fetch(cfg, f)
    assert seen and seen[0] not in (busy.name, stale.name) and seen[0].endswith(".part")
    assert busy.read_bytes() == b"copying" and not stale.exists()
    assert (d / "source.mkv").read_bytes() == f.read_bytes()


def test_an_imported_stream_whose_folder_is_now_a_link_is_refused(cfg, tmp_path, monkeypatch):
    # Copilot on #466: "already imported" checks the folder too, not only its source
    f = video(tmp_path)
    fetch(cfg, f)

    def refuse(cfg, d):
        raise ClipperError(f"{d.name}: that stream folder is a link")
    monkeypatch.setattr(local.media, "refuse_link_stream", refuse)
    with pytest.raises(ClipperError, match="is a link"):
        fetch(cfg, f)


def test_a_finished_copy_without_meta_is_kept(cfg, tmp_path, monkeypatch):
    f = video(tmp_path)
    fetch(cfg, f)
    (d,) = cfg["paths"]["streams"].iterdir()
    (d / "meta.json").unlink()  # the import stopped after the copy
    monkeypatch.setattr(local, "_place", lambda *a: pytest.fail("copied again"))
    fetch(cfg, f, move=True)
    assert (d / "meta.json").exists() and (d / "source.mkv").exists() and not f.exists()


def test_a_file_in_the_streams_folder_is_refused(cfg, tmp_path):
    f = video(tmp_path)
    fetch(cfg, f)
    (d,) = cfg["paths"]["streams"].iterdir()
    with pytest.raises(ClipperError, match="already in the streams folder"):
        fetch(cfg, d / "source.mkv", move=True)  # its own source, given back: never moved out
    assert (d / "source.mkv").exists() and list(cfg["paths"]["streams"].iterdir()) == [d]


def test_a_move_stopped_before_meta_is_finished_from_the_folders_source(cfg, tmp_path):
    # #466 review: the original is gone after the rename, so the folder's own source is the way back
    f = video(tmp_path)
    fetch(cfg, f, move=True)
    (d,) = cfg["paths"]["streams"].iterdir()
    (d / "meta.json").unlink()  # killed between the rename and meta.json
    fetch(cfg, d / "source.mkv")
    meta = jsonstate.read(d / "meta.json")
    assert meta["stream_id"] == d.name and meta["fingerprint"] == local.fingerprint(d / "source.mkv")
    assert (d / "source.mkv").exists() and list(cfg["paths"]["streams"].iterdir()) == [d]


def test_the_folders_source_in_another_case_still_finishes_it(cfg, tmp_path):
    # Grok on #466: Windows and most shares ignore case, so Source.MKV is the source.mkv it wrote
    f = video(tmp_path)
    fetch(cfg, f, move=True)
    (d,) = cfg["paths"]["streams"].iterdir()
    typed = d.parent / d.name.upper() / "SOURCE.MKV"
    if not typed.exists():
        pytest.skip("a case-sensitive file system")
    (d / "meta.json").unlink()
    fetch(cfg, typed)
    assert jsonstate.read(d / "meta.json")["stream_id"] == d.name


def test_a_name_typed_in_another_case_reads_as_the_folder_spells_it(tmp_path):
    # macOS ignores case but its resolve() keeps the typed one, so LOCAL-x/SOURCE.MKV wasn't the import's own
    d = tmp_path / "local-x-abc123"
    d.mkdir()
    (d / "source.mkv").write_bytes(b"")
    assert local._real_case(tmp_path / "LOCAL-X-ABC123" / "SOURCE.MKV") == d / "source.mkv"
    assert local._real_case(tmp_path / "other" / "x") == tmp_path / "other" / "x"


def test_a_mac_finishes_the_import_typed_in_another_case(cfg, tmp_path):
    # a Mac's resolve() keeps the typed case, as Linux's does for a name that isn't there
    f = video(tmp_path)
    fetch(cfg, f, move=True)
    (d,) = cfg["paths"]["streams"].iterdir()
    (d / "meta.json").unlink()
    streams = cfg["paths"]["streams"]
    assert local._unfinished(streams, d.parent / d.name.upper() / "SOURCE.MKV") == d
    typed_root = streams.parent / streams.name.upper()  # the streams folder typed in another case too
    # Copilot on #518: the folder comes back under the streams path as configured, which
    # refuse_link_stream compares case and all
    assert local._unfinished(typed_root, d / "source.mkv") == typed_root / d.name
    with pytest.raises(ClipperError, match="already in the streams folder"):
        local._unfinished(streams, typed_root / d.name / "notes.mkv")


def test_a_kept_copy_it_cant_stat_is_one_line(cfg, tmp_path, monkeypatch):
    # Grok on #466: is_link re-raises a refused stat (Python 3.12); link_or_raise names it instead
    f = video(tmp_path)
    fetch(cfg, f)
    (d,) = cfg["paths"]["streams"].iterdir()
    (d / "meta.json").unlink()

    def refused(p):
        if p.name == "source.mkv":
            raise PermissionError(13, "Permission denied")
        return False
    monkeypatch.setattr(media, "is_link", refused)
    with pytest.raises(ClipperError, match="couldn't tell whether source.mkv is a link"):
        fetch(cfg, f)


def test_fetching_again_puts_back_a_streams_missing_video(cfg, tmp_path, capsys):
    # #466 review: "already imported" for a stream whose video was deleted or pruned left it unrunnable
    f = video(tmp_path)
    fetch(cfg, f)
    (d,) = cfg["paths"]["streams"].iterdir()
    jsonstate.write(d / "meta.json", {**jsonstate.read(d / "meta.json"), "title": "kept"})
    (d / "source.mkv").unlink()
    capsys.readouterr()
    fetch(cfg, f)
    assert (d / "source.mkv").read_bytes() == f.read_bytes() and "video restored" in capsys.readouterr().out
    assert jsonstate.read(d / "meta.json")["title"] == "kept"  # its meta.json is left as it was


def test_a_linked_source_is_no_source_and_fetching_again_replaces_it(cfg, tmp_path, link_or_skip):
    # #466 review: "already imported" kept a link where the video was, which ffmpeg -y writes through
    f = video(tmp_path)
    fetch(cfg, f)
    (d,) = cfg["paths"]["streams"].iterdir()
    other = video(tmp_path, "other.bin", b"o" * 10)
    (d / "source.mkv").unlink()
    link_or_skip(other, d / "source.mkv")
    fetch(cfg, f)
    assert not media.is_link(d / "source.mkv") and (d / "source.mkv").read_bytes() == f.read_bytes()
    assert other.read_bytes() == b"o" * 10  # what the link named is untouched


def test_another_files_unfinished_import_at_the_same_short_id_is_left_alone(cfg, tmp_path):
    # #466 review: same size was taken for same file, and --move then deleted the new one. Grok on
    # #466: a source.* with no meta.json is whole (copies go through .part), so other bytes there are
    # another file's stopped --move, its only copy: refused, neither replaced nor kept as this one's
    f = video(tmp_path, data=b"x" * 5000)
    fetch(cfg, f)
    (d,) = cfg["paths"]["streams"].iterdir()
    (d / "meta.json").unlink()
    (d / "source.mkv").write_bytes(b"y" * 5000)  # an earlier, different file's bytes at the same size
    with pytest.raises(ClipperError, match="another file's"):
        fetch(cfg, f, move=True)
    assert (d / "source.mkv").read_bytes() == b"y" * 5000 and f.exists()
    assert not (d / "meta.json").exists()


def test_a_meta_json_that_isnt_an_object_hides_nothing(cfg, tmp_path):
    # Grok on #466: `null` or `[]` in one local-*/meta.json crashed every import with AttributeError
    junk = cfg["paths"]["streams"] / "local-junk-abcdef"
    junk.mkdir()
    (junk / "meta.json").write_text("null")
    f = video(tmp_path)
    fetch(cfg, f)
    d = local.find(cfg["paths"]["streams"], local.fingerprint(f))
    assert d and d != junk and (d / "source.mkv").exists()


def test_a_folder_whose_meta_json_has_no_fingerprint_is_not_taken_over(cfg, tmp_path):
    f = video(tmp_path)
    d = cfg["paths"]["streams"] / f"local-{local.slug(f.stem)}-{local.fingerprint(f)[:6]}"
    d.mkdir()
    jsonstate.write(d / "meta.json", {"title": "made by hand"})
    with pytest.raises(ClipperError, match="another file's"):
        fetch(cfg, f)
    assert jsonstate.read(d / "meta.json") == {"title": "made by hand"}


def test_an_unfinished_source_it_cant_read_is_one_line(cfg, tmp_path, monkeypatch):
    f = video(tmp_path)
    fetch(cfg, f)
    (d,) = cfg["paths"]["streams"].iterdir()
    (d / "meta.json").unlink()
    real = local.fingerprint

    def refused(p):
        if p.parent == d:
            raise PermissionError(13, "Permission denied")
        return real(p)
    monkeypatch.setattr(local, "fingerprint", refused)
    with pytest.raises(ClipperError, match="couldn't read the source.mkv an earlier import left"):
        fetch(cfg, f)


def test_a_move_whose_original_cant_be_removed_is_one_line(cfg, tmp_path, monkeypatch):
    # Grok on #466: a kept copy + --move unlinked the original outside _place, so a file open in a
    # player was a traceback; meta.json waits, so the next fetch finishes it
    f = video(tmp_path)
    fetch(cfg, f)
    (d,) = cfg["paths"]["streams"].iterdir()
    (d / "meta.json").unlink()
    real = Path.unlink

    def locked(self, *a, **kw):
        if self == f:
            raise PermissionError(13, "Permission denied")
        return real(self, *a, **kw)
    monkeypatch.setattr(Path, "unlink", locked)
    with pytest.raises(ClipperError, match="couldn't remove the original"):
        fetch(cfg, f, move=True)
    assert f.exists() and not (d / "meta.json").exists()
    monkeypatch.setattr(Path, "unlink", real)
    fetch(cfg, f, move=True)
    assert (d / "meta.json").exists() and not f.exists()


def test_what_a_file_refuses(cfg, tmp_path):
    with pytest.raises(ClipperError, match="not a video file"):
        fetch(cfg, video(tmp_path, "notes.txt"))
    with pytest.raises(ClipperError, match="no video files in that folder"):
        fetch(cfg, tmp_path / "vods")  # only notes.txt in it
    with pytest.raises(ClipperError, match="are for urls"):
        fetch(cfg, video(tmp_path), fixup=True)
    with pytest.raises(ClipperError, match="are for files on disk"):
        fetch(cfg, "https://www.youtube.com/watch?v=abcdefghijk", title="x")
    with pytest.raises(ClipperError, match="one url at a time"):
        fetch(cfg, ["https://kick.com/a/videos/1", "https://kick.com/a/videos/2"])
    with pytest.raises(ClipperError, match="no such file"):
        fetch(cfg, [str(video(tmp_path)), "https://kick.com/a/videos/1"])
    assert not list(cfg["paths"]["streams"].iterdir())


def test_a_folder_imports_each_video_in_it(cfg, tmp_path):
    a = video(tmp_path, "a.mkv", b"a" * 5000)
    video(tmp_path, "b.mp4", b"b" * 5000)
    video(tmp_path, "notes.txt", b"n")
    video(tmp_path, ".hidden.mp4", b"h" * 5000)
    (tmp_path / "vods" / "sub").mkdir()
    (tmp_path / "vods" / "sub" / "c.mkv").write_bytes(b"c" * 5000)  # subfolders aren't read
    fetch(cfg, [str(tmp_path / "vods"), str(a)])  # a.mkv named twice: once
    names = sorted(d.name.rsplit("-", 1)[0] for d in cfg["paths"]["streams"].iterdir())
    assert names == ["local-a", "local-b"]
    with pytest.raises(ClipperError, match="for one file"):
        fetch(cfg, tmp_path / "vods", title="x")


def test_one_bad_file_doesnt_stop_the_others(cfg, tmp_path, monkeypatch, capsys):
    good, bad = video(tmp_path, "good.mkv", b"g" * 5000), video(tmp_path, "bad.mkv", b"b" * 5000)

    def size(p):
        if p.name == "bad.mkv":
            raise ClipperError("bad.mkv: no video stream")
        return 1920, 1080
    monkeypatch.setattr(media, "size", size)
    with pytest.raises(ClipperError, match=r"1 not imported \(bad.mkv\); the rest are in"):
        fetch(cfg, [str(bad), str(good)])
    assert "bad.mkv: not imported" in capsys.readouterr().out
    (d,) = cfg["paths"]["streams"].iterdir()
    assert d.name.startswith("local-good-")


def test_an_unreadable_file_doesnt_stop_the_others(cfg, tmp_path, monkeypatch, capsys):
    # PR 2 review: a locked file is an OSError, not a ClipperError
    good, bad = video(tmp_path, "good.mkv", b"g" * 5000), video(tmp_path, "bad.mkv", b"b" * 5000)
    real = local.fingerprint

    def fingerprint(p):
        if p.name == "bad.mkv":
            raise PermissionError(13, "Permission denied")
        return real(p)
    monkeypatch.setattr(local, "fingerprint", fingerprint)
    with pytest.raises(ClipperError, match=r"1 not imported \(bad.mkv\)"):
        fetch(cfg, [str(bad), str(good)])
    assert "bad.mkv: not imported: Permission denied" in capsys.readouterr().out
    (d,) = cfg["paths"]["streams"].iterdir()
    assert d.name.startswith("local-good-")
    with pytest.raises(ClipperError, match="bad.mkv: couldn't read it"):  # on its own: one line too
        fetch(cfg, bad)


def test_the_import_says_where_its_date_came_from(cfg, tmp_path, monkeypatch, capsys):
    fetch(cfg, video(tmp_path))
    (d,) = cfg["paths"]["streams"].iterdir()
    out = capsys.readouterr().out
    assert jsonstate.read(d / "meta.json")["started_from"] == "creation_time"
    assert "streamed 2026-11-24? That's the video's creation date" in out and "--started" in out
    monkeypatch.setattr(media, "creation_time", lambda p: "")
    fetch(cfg, video(tmp_path, "b.mkv", b"b" * 5000), started="2026-11-20")
    assert "streamed 2026" not in capsys.readouterr().out  # given: nothing to doubt
    fetch(cfg, video(tmp_path, "c.mkv", b"c" * 5000))
    assert "the file's modified date" in capsys.readouterr().out


@pytest.fixture
def runs(cfg, monkeypatch):
    """--run without the stages: the streams worker.run_stream was given."""
    from clippa import costs, worker
    ran = []
    monkeypatch.setattr(worker, "run_stream", lambda c, d, *a, **kw: ran.append(d.name) or True)
    monkeypatch.setattr(worker, "setup_logging", lambda: None)
    monkeypatch.setattr(costs, "usd_per_hour", lambda c: (0.5, 15))
    monkeypatch.setattr(cli, "config_path", lambda a: "clipper.toml")
    return ran


def test_run_shows_the_cost_then_runs_each_import(cfg, tmp_path, runs, capsys):
    fetch(cfg, [str(video(tmp_path, "a.mkv", b"a" * 5000)), str(video(tmp_path, "b.mkv", b"b" * 5000))],
          run=True, yes=True)
    assert len(runs) == 2 and all(r.startswith("local-") for r in runs)
    assert "run 2 streams, 4.0 h of video: about $2.00 ($0.50 an hour" in capsys.readouterr().out


def test_run_asks_first(cfg, tmp_path, runs, monkeypatch):
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False, raising=False)
    with pytest.raises(ClipperError, match="add --yes"):
        fetch(cfg, video(tmp_path), run=True)
    assert runs == [] and len(list(cfg["paths"]["streams"].iterdir())) == 1  # imported, not run
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    fetch(cfg, video(tmp_path), run=True)
    assert runs == []
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    fetch(cfg, video(tmp_path), run=True)  # already imported: still run, since stages are left
    assert len(runs) == 1
    with pytest.raises(ClipperError, match="are for files on disk"):
        fetch(cfg, "https://kick.com/a/videos/1", run=True)


def test_one_streams_error_doesnt_stop_the_other_runs(cfg, tmp_path, runs, monkeypatch):
    # PR 2 review: a ClipperError from one run (a broken stream config) ends only that one
    from clippa import worker

    def run_stream(c, d, *a, **kw):
        if not runs:
            runs.append(d.name)
            raise ClipperError("config.toml: broken")
        return runs.append(d.name) or True
    monkeypatch.setattr(worker, "run_stream", run_stream)
    with pytest.raises(ClipperError, match="stopped"):
        fetch(cfg, [str(video(tmp_path, "a.mkv", b"a" * 5000)), str(video(tmp_path, "b.mkv", b"b" * 5000))],
              run=True, yes=True)
    assert len(runs) == 2


def test_an_empty_folder_doesnt_stop_the_files_beside_it(cfg, tmp_path, capsys):
    # Copilot on #476: a folder with no videos is one failure, not the whole fetch
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ClipperError, match=r"1 not imported \(empty\); the rest are in"):
        fetch(cfg, [str(video(tmp_path)), str(empty)])
    assert "empty: not imported: empty: no video files" in capsys.readouterr().out
    assert len(list(cfg["paths"]["streams"].iterdir())) == 1
    with pytest.raises(ClipperError, match="no video files in that folder"):  # on its own: as before
        fetch(cfg, empty)


@pytest.mark.parametrize("error", [ClipperError("broken"), ValueError("bad toml"), OSError(5, "I/O error")])
def test_any_streams_run_error_leaves_the_others(cfg, tmp_path, runs, monkeypatch, error):
    # Copilot on #476: a broken stream config.toml is a ValueError (TOMLDecodeError)
    from clippa import worker

    def run_stream(c, d, *a, **kw):
        runs.append(d.name)
        if len(runs) == 1:
            raise error
        return True
    monkeypatch.setattr(worker, "run_stream", run_stream)
    with pytest.raises(ClipperError, match="stopped"):
        fetch(cfg, [str(video(tmp_path, "a.mkv", b"a" * 5000)), str(video(tmp_path, "b.mkv", b"b" * 5000))],
              run=True, yes=True)
    assert len(runs) == 2


def test_run_sends_a_no_kitsu_stream_to_review_once_kitsu_is_set_up(cfg, tmp_path, runs, monkeypatch, capsys):
    # Copilot on #476: waiting() reads the no-Kitsu skip as done; `clippa run` would still send it
    from clippa import worker
    fetch(cfg, video(tmp_path))
    (d,) = cfg["paths"]["streams"].iterdir()
    jsonstate.write(d / "run.json", {"status": "done", "stages": {"review": {"status": "skipped",
                                                                             "note": worker.NO_KITSU}}})
    monkeypatch.setattr(worker, "waiting", lambda c, d, lane=None: False)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False, raising=False)
    monkeypatch.setattr(worker, "kitsu_on", lambda c, d: False)
    fetch(cfg, video(tmp_path), run=True)
    assert runs == [] and "nothing left to run" in capsys.readouterr().out
    monkeypatch.setattr(worker, "kitsu_on", lambda c, d: True)  # [review] host set now
    fetch(cfg, video(tmp_path), run=True)  # nothing to spend: no question, no --yes needed
    assert runs == [d.name] and "to send to review" in capsys.readouterr().out


def test_yes_goes_with_run(cfg, tmp_path, runs):
    with pytest.raises(ClipperError, match="--yes goes with --run"):
        fetch(cfg, video(tmp_path), yes=True)
    assert not list(cfg["paths"]["streams"].iterdir())


@pytest.mark.parametrize("maker", ["link_or_skip", "junction_or_skip"])
def test_a_link_at_the_stream_folder_is_refused(cfg, tmp_path, request, maker):
    link_or_skip = request.getfixturevalue(maker)
    f = video(tmp_path)
    sid = f"local-{local.slug(f.stem)}-{local.fingerprint(f)[:6]}"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    link_or_skip(elsewhere, cfg["paths"]["streams"] / sid, directory=True)
    with pytest.raises(ClipperError, match="is a link or outside"):
        fetch(cfg, f)
    assert not list(elsewhere.iterdir())
