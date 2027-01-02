"""media: the probe facts it gives, its source lookup, and what counts as a link (#444)."""
import os
import subprocess
from pathlib import Path

import pytest

from clippa import media
from clippa.errors import ClipperError
from clippa.media import source_file


def test_a_symlink_is_a_link(tmp_path, link_or_skip):
    target = tmp_path / "a.ts"
    target.write_bytes(b"x")
    link = tmp_path / "link.ts"
    link_or_skip(target, link)
    assert media.is_link(link)


def test_an_ordinary_file_is_no_link(tmp_path):
    plain = tmp_path / "source.ts"
    plain.write_bytes(b"x")
    assert not media.is_link(plain)


def test_a_junction_is_a_link_even_though_is_symlink_misses_it(tmp_path, junction_or_skip):
    """#444: on Windows a junction needs no privilege and Path.is_symlink() is false for it, so a
    guard built on is_symlink alone would let one through. This is why the guards ask is_link."""
    folder = tmp_path / "elsewhere"
    folder.mkdir()
    junction = tmp_path / "source.ts"
    junction_or_skip(folder, junction)
    assert not junction.is_symlink() and os.path.isjunction(junction)
    assert media.is_link(junction)


def test_source_file_skips_downloads_in_progress(tmp_path):
    with pytest.raises(ClipperError):
        source_file(tmp_path)
    for name in ("source.mp4.part", "source.f137.mp4.ytdl", "source.mp4-Frag12"):
        (tmp_path / name).touch()
    with pytest.raises(ClipperError):
        source_file(tmp_path)
    (tmp_path / "source.mkv").touch()
    assert source_file(tmp_path).name == "source.mkv"


def test_ffprobe_is_kept_to_local_files(tmp_path, monkeypatch):
    """#440: transcribe's wav check takes its length from try_duration, so an `audio.wav` that is
    really an HLS playlist must not send ffprobe to a url: -protocol_whitelist file before the
    input, on both the format and the stream probe."""
    seen = []

    def run(cmd, **kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "3600.0\n", "")

    monkeypatch.setattr(media.subprocess, "run", run)
    assert media.try_duration(tmp_path / "audio.wav") == 3600.0
    assert media.try_duration(tmp_path / "source.ts", video=True) == 3600.0
    assert seen == [
        ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-show_entries",
         "format=duration", "-of", "csv=p=0", str(tmp_path / "audio.wav")],
        ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-select_streams", "v:0",
         "-show_entries", "stream=duration", "-of", "csv=p=0", str(tmp_path / "source.ts")],
    ]


def test_a_duration_with_a_field_after_it_is_still_a_duration(tmp_path, monkeypatch):
    """#440: only the first CSV field is the value. ffprobe can append a side-data field to a
    line (`3600.0,`), and reading the whole line would turn every length into no length."""
    monkeypatch.setattr(media.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "3600.0,\n", ""))
    assert media.try_duration(tmp_path / "audio.wav") == 3600.0
    assert media.try_duration(tmp_path / "source.ts", video=True) == 3600.0


def refuse_stat(monkeypatch, name):
    """Path.is_symlink as a share that won't stat `name` answers on 3.12: EACCES re-raised."""
    real = Path.is_symlink

    def is_symlink(self):
        if self.name == name:
            raise PermissionError(13, "Access is denied")
        return real(self)

    monkeypatch.setattr(Path, "is_symlink", is_symlink)


def test_a_link_test_the_share_refuses_is_one_line(tmp_path, monkeypatch):
    """#449: a guard must have an answer, and a refused stat is not "no link": one line naming the
    label (the stream) and the reason, never a path."""
    refuse_stat(monkeypatch, "source.ts")
    with pytest.raises(ClipperError) as err:
        media.link_or_raise(tmp_path / "source.ts", "kick-1")
    assert str(err.value) == "kick-1: couldn't tell whether source.ts is a link (Access is denied)"
    assert str(tmp_path) not in str(err.value)


def test_link_or_raise_answers_like_is_link(tmp_path, link_or_skip):
    plain = tmp_path / "source.ts"
    plain.write_bytes(b"x")
    assert media.link_or_raise(plain, "kick-1") is False
    link_or_skip(plain, tmp_path / "link.ts")
    assert media.link_or_raise(tmp_path / "link.ts", "kick-1") is True


def test_drop_output_link_takes_the_link_alone_and_leaves_a_file(tmp_path, junction_or_skip):
    """#447: where ffmpeg will write with -y, a link goes first (its target keeps its contents);
    an ordinary file is ffmpeg's to overwrite and stays."""
    folder = tmp_path / "elsewhere"
    folder.mkdir()
    (folder / "keep.txt").write_bytes(b"someone else's")
    junction_or_skip(folder, tmp_path / "x.tmp.mp4", directory=True)
    media.drop_output_link(tmp_path / "x.tmp.mp4", "kick-1")
    assert not os.path.lexists(tmp_path / "x.tmp.mp4")
    assert (folder / "keep.txt").read_bytes() == b"someone else's"
    plain = tmp_path / "y.tmp.mp4"
    plain.write_bytes(b"old encode")
    media.drop_output_link(plain, "kick-1")
    assert plain.read_bytes() == b"old encode"


def test_drop_output_link_that_cannot_go_is_one_line(tmp_path, junction_or_skip, monkeypatch):
    folder = tmp_path / "elsewhere"
    folder.mkdir()
    junction_or_skip(folder, tmp_path / "x.tmp.mp4", directory=True)

    def denied(p):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(media, "remove_link", denied)
    with pytest.raises(ClipperError) as err:
        media.drop_output_link(tmp_path / "x.tmp.mp4", "kick-1")
    assert str(err.value) == "kick-1: couldn't drop the linked x.tmp.mp4 (Access is denied)"


def test_a_failed_tool_is_one_line_without_its_command(monkeypatch, capsys):
    def fail(cmd, **kw):
        raise subprocess.CalledProcessError(3199971767, cmd, stderr=b"moov atom not found\n" if kw else None)
    monkeypatch.setattr(media.subprocess, "run", fail)
    cmd = ["ffmpeg", "-i", "//nas/share/streams/kick-1/source.ts", "out.mp4"]
    with pytest.raises(ClipperError) as e:
        media.run(cmd, "cut s01.mp4", capture_output=True)
    assert str(e.value) == "ffmpeg couldn't cut s01.mp4 (exit -1094995529)"
    assert capsys.readouterr().err == "moov atom not found\n"   # captured, so it is said here


def test_a_missing_tool_says_where_to_get_it(monkeypatch):
    def gone(cmd, **kw):
        raise FileNotFoundError(2, "No such file", "ffprobe")
    monkeypatch.setattr(media.subprocess, "run", gone)
    with pytest.raises(ClipperError, match="ffprobe not found: put it on PATH"):
        media.run(["ffprobe", "x.ts"], "read x.ts")
