"""#434 PR 3: `clippa fetch <file> --chat <log>`, a chat log you have as an import's chat.jsonl
(clippa/chatfile.py)."""
import argparse
import gzip
import json
from datetime import datetime

import numpy as np
import pytest

from clippa import chatfile, cli, jsonstate, media, signals
from clippa.errors import ClipperError

START = "2026-11-24T03:00:00+00:00"
T0 = datetime.fromisoformat(START).timestamp()


@pytest.fixture
def cfg(defaults, tmp_path, monkeypatch):
    """No ffprobe: every file is a 2 h video made at START."""
    defaults["paths"]["streams"] = tmp_path / "streams"
    defaults["paths"]["streams"].mkdir()
    monkeypatch.setattr(media, "size", lambda p: (1920, 1080))
    monkeypatch.setattr(media, "duration", lambda p: 7200.0)
    monkeypatch.setattr(media, "creation_time", lambda p: START.replace("+00:00", "Z"))
    return defaults


def video(tmp_path, name="Kino Night.mkv", data=b"x" * 5000):
    p = tmp_path / "vods" / name
    p.parent.mkdir(exist_ok=True)
    p.write_bytes(data)
    return p


def log(tmp_path, name, body):
    p = tmp_path / "logs" / name
    p.parent.mkdir(exist_ok=True)
    p.write_bytes(body if isinstance(body, bytes) else body.encode())
    return p


def fetch(cfg, arg, **kw):
    ns = dict(url=arg if isinstance(arg, list) else [str(arg)], no_video=False, no_chat=False, fixup=False,
              link=False, move=False, title=None, started=None, run=False, yes=False, chat=None, config=None)
    cli.cmd_fetch(cfg, argparse.Namespace(**{**ns, **kw}))


TWITCH_DL = {"video": {"id": "1"}, "comments": [
    {"_id": "b", "content_offset_seconds": 12.5, "commenter": {"name": "bob", "display_name": "Bob"},
     "message": {"body": "LUL that", "fragments": [{"text": "LUL that"}]}},
    {"_id": "a", "content_offset_seconds": 3, "commenter": {"display_name": "Ann"},
     "message": {"fragments": [{"text": "first "}, {"text": "one"}]}},  # an older export: fragments only
]}


def test_twitch_downloader_json_and_gz(tmp_path):
    for p in (log(tmp_path, "c.json", json.dumps(TWITCH_DL)),
              log(tmp_path, "c.json.gz", gzip.compress(json.dumps(TWITCH_DL).encode()))):
        msgs, fmt = chatfile.parse(p)
        assert fmt == "TwitchDownloader"
        assert [(m["id"], m["t"], m["user"], m["content"]) for m in msgs] == [
            ("b", 12.5, "bob", "LUL that"), ("a", 3.0, "Ann", "first one")]


def test_chat_downloader_json_and_lines(tmp_path):
    items = [{"message_id": "m1", "message": "hi", "time_in_seconds": 4.2, "timestamp": 1e15,
              "author": {"name": "zed"}, "message_type": "text_message"},
             {"message_id": "m2", "message": "welcome", "time_in_seconds": 5, "message_type": "membership_item"},
             {"message_id": "m3", "message": "live one", "timestamp": (T0 + 60) * 1e6}]  # a live capture: clock only
    for p in (log(tmp_path, "c.json", json.dumps(items)),
              log(tmp_path, "c.jsonl", "".join(json.dumps(x) + "\n" for x in items))):
        msgs, fmt = chatfile.parse(p)
        assert fmt == "chat-downloader"
        assert [(m["id"], m["t"], m["user"]) for m in msgs] == [("m1", 4.2, "zed"), ("m3", None, None)]
        assert msgs[1]["ts"] == T0 + 60


def test_yt_dlp_live_chat(tmp_path):
    line = {"replayChatItemAction": {"videoOffsetTimeMsec": "7000", "actions": [{"addChatItemAction": {"item": {
        "liveChatTextMessageRenderer": {"id": "y1", "message": {"runs": [{"text": "yo"}]},
                                        "authorName": {"simpleText": "@cy"}}}}}]}}
    msgs, fmt = chatfile.parse(log(tmp_path, "v.live_chat.json", json.dumps(line) + "\n[1]\n"))
    assert fmt == "yt-dlp live_chat"
    assert [(m["id"], m["t"], m["user"], m["content"]) for m in msgs] == [("y1", 7.0, "@cy", "yo")]


def test_clippa_rows_keep_t_or_ts(tmp_path):
    rows = [{"id": "k1", "ts": T0 + 90, "user": "u", "type": "message", "content": "kick row"},
            {"id": "t1", "ts": 1.0, "t": 30, "user": "v", "type": "message", "content": "twitch row"}]
    msgs, fmt = chatfile.parse(log(tmp_path, "chat.jsonl", "".join(json.dumps(r) + "\n" for r in rows)))
    assert fmt == "clippa chat.jsonl"
    out, by_clock = chatfile.rows_for(msgs, {"started_at": START, "duration_s": 7200})
    assert [(r["id"], r["t"]) for r in out] == [("t1", 30), ("k1", 90)] and by_clock


def test_a_trimmed_twitch_downloader_chat_comes_off_the_trim(tmp_path):
    # review of PR 3: a trimmed download keeps offsets into the whole VOD, and its start in video.start
    doc = {**TWITCH_DL, "video": {"id": "1", "start": 10, "end": 600}}
    msgs, fmt = chatfile.parse(log(tmp_path, "c.json", json.dumps(doc)))
    assert "trimmed: offsets from 10 s" in fmt
    assert [(m["id"], m["t"]) for m in msgs] == [("b", 2.5), ("a", -7.0)]


def test_odd_values_are_missing_ones_not_a_traceback(tmp_path):
    # review of PR 3: a value of the wrong type, or a broken .gz, is one line, not a traceback
    doc = {"video": "x", "comments": [{"_id": "a", "content_offset_seconds": 1, "commenter": "bob",
                                       "message": {"body": "ok"}},
                                      {"_id": "b", "content_offset_seconds": "NaN", "message": {"body": "no time"}},
                                      {"_id": "c", "content_offset_seconds": 2, "message": "flat"}]}
    msgs, _ = chatfile.parse(log(tmp_path, "c.json", json.dumps(doc)))
    assert [(m["id"], m["user"]) for m in msgs] == [("a", None)]
    items = [{"message": "hi", "time_in_seconds": 1, "author": "zed"}]
    assert chatfile.parse(log(tmp_path, "d.json", json.dumps(items)))[0][0]["user"] is None
    broken = gzip.compress(json.dumps(TWITCH_DL).encode())[:40]
    with pytest.raises(ClipperError, match="couldn't read that chat log"):
        chatfile.parse(log(tmp_path, "c.json.gz", broken))


@pytest.mark.parametrize("body, match", [
    ('{"some": "json"}', "not a chat log clippa reads"),
    ("just some text\n", "not a chat log clippa reads"),
    (b"\xff\xfe\x00bin", "not a text chat log"),
    (json.dumps({"comments": []}), "a TwitchDownloader file with no chat messages"),
])
def test_what_isnt_a_chat_log_is_refused(tmp_path, body, match):
    with pytest.raises(ClipperError, match=match):
        chatfile.parse(log(tmp_path, "c.json", body))


def test_fetch_with_chat_writes_chat_jsonl_that_signals_reads(cfg, tmp_path, capsys):
    fetch(cfg, video(tmp_path), chat=str(log(tmp_path, "c.json", json.dumps(TWITCH_DL))))
    (d,) = cfg["paths"]["streams"].iterdir()
    rows = [json.loads(x) for x in (d / "chat.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(r["id"], r["t"], r["ts"]) for r in rows] == [("a", 3.0, T0 + 3), ("b", 12.5, T0 + 12.5)]
    assert "2 chat messages from c.json" in capsys.readouterr().out
    msgs, covered = signals.load_chat(d, jsonstate.load(d / "meta.json"), 7200)
    assert [m["content"] for m in msgs] == ["first one", "LUL that"] and np.all(covered)


def test_a_bad_log_stops_before_the_import(cfg, tmp_path):
    with pytest.raises(ClipperError, match="not a chat log"):
        fetch(cfg, video(tmp_path), chat=str(log(tmp_path, "c.json", "{}")))
    assert not list(cfg["paths"]["streams"].iterdir())
    with pytest.raises(ClipperError, match="no such file"):
        fetch(cfg, video(tmp_path), chat=str(tmp_path / "missing.json"))


def test_chat_is_for_one_file_on_disk(cfg, tmp_path):
    c = str(log(tmp_path, "c.json", json.dumps(TWITCH_DL)))
    with pytest.raises(ClipperError, match="for one video file"):
        fetch(cfg, [str(video(tmp_path, "a.mkv", b"a" * 5000)), str(video(tmp_path, "b.mkv", b"b" * 5000))], chat=c)
    with pytest.raises(ClipperError, match="for one video file"):
        fetch(cfg, video(tmp_path).parent, chat=c)
    with pytest.raises(ClipperError, match="--chat, --run and --yes are for files on disk"):
        fetch(cfg, "https://kick.com/kino/videos/abc", chat=c)


def test_a_chat_for_an_imported_stream_same_again_or_another(cfg, tmp_path, capsys):
    f = video(tmp_path)
    fetch(cfg, f)  # imported without one: added later
    (d,) = cfg["paths"]["streams"].iterdir()
    (d / "windows.json").write_text("[]")  # signals ran already
    c = log(tmp_path, "c.json", json.dumps(TWITCH_DL))
    fetch(cfg, f, chat=str(c))
    out = capsys.readouterr().out
    assert "already imported" in out and f"`clippa run {d.name} --from signals` uses it" in out
    fetch(cfg, f, chat=str(c))
    assert "that chat is in already" in capsys.readouterr().out
    other = log(tmp_path, "o.json", json.dumps({"comments": [TWITCH_DL["comments"][0]]}))
    with pytest.raises(ClipperError, match="has a chat already; remove"):
        fetch(cfg, f, chat=str(other))


def test_a_chat_outside_the_video_is_refused_with_why(cfg, tmp_path, capsys):
    late = {"comments": [{"_id": "z", "content_offset_seconds": 9000, "message": {"body": "late"}}]}
    with pytest.raises(ClipperError, match="none of the 1 chat messages.*Is it this video's chat"):
        fetch(cfg, video(tmp_path), chat=str(log(tmp_path, "late.json", json.dumps(late))))
    (d,) = cfg["paths"]["streams"].iterdir()  # the video is in; only the chat wasn't
    assert not (d / "chat.jsonl").exists()
    clock = [{"id": "k", "ts": T0 - 86400, "content": "a day early"}]
    with pytest.raises(ClipperError, match="clock times, placed by meta.json's started_at"):
        fetch(cfg, video(tmp_path), chat=str(log(tmp_path, "k.jsonl", json.dumps(clock[0]) + "\n")))


def test_clock_times_say_they_lean_on_started_at(cfg, tmp_path, capsys):
    rows = [{"id": "k1", "ts": T0 + 90, "content": "in"}, {"id": "k2", "ts": T0 + 9000, "content": "after"}]
    fetch(cfg, video(tmp_path), chat=str(log(tmp_path, "k.jsonl", "".join(json.dumps(r) + "\n" for r in rows))))
    out = capsys.readouterr().out
    assert "1 outside the video, left out" in out and "its times are clock times" in out
    (d,) = cfg["paths"]["streams"].iterdir()
    assert [json.loads(x)["id"] for x in (d / "chat.jsonl").read_text(encoding="utf-8").splitlines()] == ["k1"]
    assert not list(d.glob("chat.*.tmp"))
    fetch(cfg, video(tmp_path, "b.mkv", b"b" * 5000), started=START,
          chat=str(log(tmp_path, "k2.jsonl", json.dumps(rows[0]) + "\n")))
    assert "clock times" not in capsys.readouterr().out  # --started given: nothing to doubt


def test_a_new_imports_chat_is_in_before_its_meta(cfg, tmp_path, monkeypatch):
    # Copilot on #479: with take_local, meta.json is what the worker looks for; the chat comes first
    seen = []
    write = jsonstate.write

    def spy(path, data, *a, **kw):
        if path.name == "meta.json":
            seen.append((path.parent / "chat.jsonl").exists())
        return write(path, data, *a, **kw)
    monkeypatch.setattr(jsonstate, "write", spy)
    fetch(cfg, video(tmp_path), chat=str(log(tmp_path, "c.json", json.dumps(TWITCH_DL))))
    assert seen == [True]


def test_no_chat_goes_in_while_a_run_holds_the_stream(cfg, tmp_path, capsys):
    # Copilot on #479: an existing stream's chat waits for the worker's run to end
    from clippa.timefmt import now_iso
    f = video(tmp_path)
    fetch(cfg, f)
    (d,) = cfg["paths"]["streams"].iterdir()
    (d / ".run.lock").write_text("box:1")
    jsonstate.write(d / "run.json", {"worker": "box:1", "heartbeat": now_iso()})
    c = str(log(tmp_path, "c.json", json.dumps(TWITCH_DL)))
    with pytest.raises(ClipperError, match="being run now \\(box:1\\)"):
        fetch(cfg, f, chat=c)
    assert not (d / "chat.jsonl").exists()
    jsonstate.write(d / "run.json", {"worker": "box:1", "heartbeat": "2026-01-01T00:00:00+00:00"})  # stale
    fetch(cfg, f, chat=c)
    assert (d / "chat.jsonl").exists()
