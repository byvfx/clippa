"""Latent bugs from the 2026-12-13 audit, part 4: uploads, covers, the recorder, cookies."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from clippa import daemon, jsonstate, youtube, ytdl
from clippa.bleep import Bleeper
from clippa.errors import ClipperError
from clippa.record import hls
from clippa.record import watch as rec_watch
from clippa.thumbs import enquirer
from clippa.thumbs.stage import printable

NOW = datetime.now(UTC)
WORD = "zorkle"   # a made-up banned word: the tests never spell a real one


def entry(key: str, hours: float, status: str = "scheduled", **kw) -> dict:
    return {"key": key, "stream": "kick-1", "kind": "short", "id": key, "title": key, "file": f"{key}.mp4",
            "publish_at": (NOW + timedelta(hours=hours)).isoformat(timespec="seconds"), "status": status, **kw}


@pytest.fixture
def ycfg(defaults, tmp_path):
    cfg = {**defaults, "youtube": {**defaults["youtube"], "upload_ahead_hours": 6, "min_lead_minutes": 20,
                                   "max_per_run": 1, "max_per_24h": 10},
           "bleep": {**defaults["bleep"], "patterns": [WORD]}}
    cfg["paths"] = {**cfg["paths"], "streams": tmp_path / "streams", "schedule": tmp_path / "schedule.json",
                    "youtube_token": tmp_path / "youtube_token.json", "youtube_quota": tmp_path / "quota.json"}
    (tmp_path / "streams").mkdir()
    return cfg


def sched_with(cfg, entries: list[dict]) -> dict:
    sched = {"timezone": "America/Los_Angeles", "entries": entries}
    jsonstate.write(cfg["paths"]["schedule"], sched)
    return sched


def fake_uploads(monkeypatch) -> list[str]:
    done: list[str] = []
    monkeypatch.setattr(youtube, "upload_one", lambda cfg, yt, e, *a, **k: done.append(e["key"]))
    monkeypatch.setattr(youtube, "service", lambda paths, sign_in=False, creds=None: object())
    monkeypatch.setattr(youtube, "refresh_review", lambda cfg, entries: None)
    return done


# ---------- upload_due ----------

def test_a_shows_own_lead_decides_missed(ycfg, monkeypatch, capsys):
    """P4 #3: a show's min_lead_minutes, as upload_one uses it, not the base value."""
    (ycfg["paths"]["streams"] / "a.mp4").write_bytes(b"x")
    sched = sched_with(ycfg, [entry("a", 1)])
    show = {**ycfg, "youtube": {**ycfg["youtube"], "min_lead_minutes": 90}}
    monkeypatch.setattr(youtube, "for_stream", lambda cfg, sdir: show)
    done = fake_uploads(monkeypatch)
    youtube.upload_due(ycfg, sched, ycfg["paths"]["schedule"], dry_run=False, limit=None)
    assert done == [] and "missed slot" in capsys.readouterr().out


def test_a_missing_file_doesnt_take_a_ready_ones_place(ycfg, monkeypatch):
    """#36: with max_per_run 1, an entry with no file no longer blocks every later one."""
    (ycfg["paths"]["streams"] / "b.mp4").write_bytes(b"x")
    sched = sched_with(ycfg, [entry("a", 1), entry("b", 2)])
    done = fake_uploads(monkeypatch)
    youtube.upload_due(ycfg, sched, ycfg["paths"]["schedule"], dry_run=False, limit=None)
    assert done == ["b"]


def test_a_second_upload_run_is_refused(ycfg):
    """P4 #1: a hand run while serve's runs would upload the same videos twice."""
    sched_with(ycfg, [])
    held = daemon.single_instance(ycfg, "upload")
    try:
        with pytest.raises(ClipperError, match="already running"):
            youtube.run(ycfg)
        youtube.run(ycfg, dry_run=True)   # a dry run writes nothing: no lock needed
    finally:
        held.close()


# ---------- the rest of youtube.py ----------

def test_related_refuses_a_short_not_uploaded(ycfg):
    """#41"""
    sched_with(ycfg, [entry("s", 1, video_id="abcdefghijk")])
    with pytest.raises(ClipperError, match="no uploaded Short"):
        youtube.related(ycfg, ["s"])


def test_source_link_titles_are_masked(ycfg):
    """#16: a word banned after the parent went up."""
    e = entry("c", 1, kind="clip")
    p = entry("seg", -5, status="uploaded", video_id="PARENT00001", title=f"the {WORD} story")
    ycfg["youtube"] = {**ycfg["youtube"], "clip_source": "From: {title} {url}"}
    line = youtube.source_links(ycfg, e, [("clip_source", p, 0)], {"PARENT00001": {"privacyStatus": "public"}})
    assert WORD not in line and "z*****" in line and "PARENT00001" in line


class Req:
    def __init__(self, out=None, calls=None, name=""):
        self.out, self.calls, self.name = out, calls, name

    def execute(self):
        if self.calls is not None:
            self.calls.append(self.name)
        return self.out


def test_links_cut_by_the_description_limit_arent_recorded(ycfg, monkeypatch):
    """#37: the links didn't fit, so they aren't noted as set (nor tried every hour)."""
    e = entry("u", -2, status="uploaded", video_id="VIDEO000001", url="https://youtu.be/VIDEO000001")
    sched = sched_with(ycfg, [e])
    want = "Full segment: https://youtu.be/PARENT00001"
    monkeypatch.setattr(youtube, "source_parents", lambda cfg, e, entries, cache: [("clip_source", {}, 0)])
    monkeypatch.setattr(youtube, "source_links", lambda cfg, e, ps, status: want)
    monkeypatch.setattr(youtube, "privacy", lambda yt, ids: {})
    monkeypatch.setattr(youtube, "spare", lambda cfg: 10_000)
    calls: list[str] = []

    class Videos:
        def list(self, **kw):
            return Req({"items": [{"snippet": {"title": "t", "description": "x" * 4990}}]})

        def update(self, **kw):
            return Req(calls=calls, name="update")

    yt = type("YT", (), {"videos": lambda self: Videos()})()
    youtube.backfill_links(ycfg, sched, ycfg["paths"]["schedule"], dry_run=False, limit=None, yt=yt)
    saved = jsonstate.read(ycfg["paths"]["schedule"])["entries"][0]
    assert calls == [] and saved.get("links_unfit") == want and not saved.get("source_links")
    youtube.backfill_links(ycfg, {"entries": [saved]}, ycfg["paths"]["schedule"], dry_run=False, limit=None, yt=yt)
    assert calls == []   # unchanged links: not tried again


def test_playlist_backfill_finds_an_uncached_playlist_and_skips_a_show_without(ycfg, monkeypatch):
    """#38: a playlist made outside clippa is found by name, so a video in it isn't added
    twice; #39: a show with add_to_playlist off is left out."""
    a = entry("a", -2, status="uploaded", video_id="VIDEO00000A", url="u", stream="kick-a")
    b = entry("b", -2, status="uploaded", video_id="VIDEO00000B", url="u", stream="kick-b")
    sched = sched_with(ycfg, [a, b])
    off = {**ycfg, "youtube": {**ycfg["youtube"], "add_to_playlist": False}}
    monkeypatch.setattr(youtube, "for_stream", lambda cfg, sdir: off if sdir.name == "kick-b" else ycfg)
    monkeypatch.setattr(youtube, "metadata", lambda e, cfg: {"playlists": ["Show"]})
    calls: list[str] = []

    class Playlists:
        def list(self, **kw):
            return Req({"items": [{"snippet": {"title": "Show"}, "id": "PL1"}]})

        def insert(self, **kw):
            return Req({"id": "PL2"}, calls, "playlist insert")

    class Items:
        def list(self, **kw):
            return Req({"items": [{"contentDetails": {"videoId": "VIDEO00000A"}}]})

        def insert(self, **kw):
            return Req({}, calls, "item insert")

    yt = type("YT", (), {"playlists": lambda self: Playlists(), "playlistItems": lambda self: Items()})()
    monkeypatch.setattr(youtube, "service", lambda paths, sign_in=False, creds=None: yt)
    youtube.backfill_playlists(ycfg, sched, ycfg["paths"]["schedule"], dry_run=False, limit=None)
    saved = {e["key"]: e for e in jsonstate.read(ycfg["paths"]["schedule"])["entries"]}
    assert calls == [] and saved["a"]["playlists"] == ["Show"] and "playlists" not in saved["b"]


# ---------- covers ----------

def bleeper(defaults):
    return Bleeper({**defaults["bleep"], "patterns": [WORD], "mode": "bleep"})


def test_printable_masks_a_headline_banned_since(defaults):
    """#17: the fallback headline is checked too."""
    e = {"id": "c1", "style": "enquirer", "text": f"{WORD} again", "headline": [f"{WORD.upper()} SAGA", "GOES ON"]}
    out = printable(e, bleeper(defaults))
    assert WORD not in out["text"].lower() and out["headline"][0].startswith("Z*") and out["headline"][1] == "GOES ON"
    assert out["text"] == " ".join(out["headline"])
    fine = {**e, "headline": ["BIG", "NEWS"]}
    assert printable(fine, bleeper(defaults))["text"] == "BIG NEWS"


def cover(teaser: str, kind: str = "segment", **kw) -> dict:
    return {"style": "enquirer", "kind": kind, "teaser": teaser, "topic": teaser, "frame": 1, "face": [0, 0, 1, 1],
            "frames": [{"path": "f1.jpg", "t": 5}], "band_kicker": "K", "band_headline": f"band {teaser}", **kw}


def test_cover_context_masks_other_texts_and_skips_missing_frames(defaults, tmp_path):
    """#18: side teasers and the band are masked; #68: a teaser whose frame was deleted
    goes on without a photo instead of failing."""
    state = {"me": cover("mine"), "b": cover(f"{WORD} one", "compilation"), "c": cover("two"),
             "d": cover(f"three {WORD}")}
    (tmp_path / "thumbs" / "c").mkdir(parents=True)
    (tmp_path / "thumbs" / "c" / "f1.jpg").write_bytes(b"x")
    ctx = enquirer.cover_context("me", state, tmp_path, {"_photos": {}}, "", bleeper(defaults))
    texts = [s["text"] for s in ctx["side"]] + [ctx["band"]["band_headline"]]
    assert all(WORD not in t for t in texts)
    frames = {s["text"]: s["frame"] for s in ctx["side"]}
    assert frames["two"] == tmp_path / "thumbs" / "c" / "f1.jpg"
    assert all(f is None for t, f in frames.items() if t != "two")
    plain = enquirer.cover_context("me", state, tmp_path, {"_photos": {}})   # no bleeper: as before
    assert any(WORD in t for t in [s["text"] for s in plain["side"]] + [plain["band"]["band_headline"]])


# ---------- the recorder ----------

def test_discontinuity_sequence_isnt_a_discontinuity():
    """#80"""
    text = ("#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:10\n#EXT-X-DISCONTINUITY-SEQUENCE:3\n"
            "#EXT-X-PROGRAM-DATE-TIME:2026-12-13T00:00:00.000Z\n#EXTINF:2.0,\na.ts\n"
            "#EXT-X-DISCONTINUITY\n#EXTINF:2.0,\nb.ts\n")
    segs = hls.parse_media(text, "https://x/")[0]
    assert [s.disc for s in segs] == [False, True]


def test_a_channels_own_record_settings_reach_finalize(defaults, tmp_path, monkeypatch):
    """#20: finalize gets the channel's merged [record], not the section's."""
    seen = []
    monkeypatch.setattr(rec_watch, "finalize", lambda d, cfg, alerts: seen.append(cfg["record"]))
    w = object.__new__(rec_watch.Watcher)
    w.cfg, w.alert, w.finalizing = defaults, lambda *a, **k: None, []
    own = {**defaults["record"], "slug": "chan", "keep_parts": not defaults["record"]["keep_parts"]}
    w._finalize_async(tmp_path, own)
    w._finalize_async(tmp_path)
    for t in w.finalizing:
        t.join()
    assert seen == [own, defaults["record"]]


# ---------- cookies ----------

def test_cookie_export_uses_its_own_temp_name(tmp_path, monkeypatch):
    """#81: no fixed <name>.tmp a second export would share."""
    monkeypatch.setattr(ytdl, "_browser_cookies", lambda spec: ["c"])
    monkeypatch.setattr(ytdl, "live", lambda c: c)
    monkeypatch.setattr(ytdl, "session_names", lambda c: {"SID"})
    monkeypatch.setattr(ytdl, "netscape_text", lambda c: "# Netscape\n")
    out = tmp_path / "cookies.txt"
    (tmp_path / "cookies.txt.tmp").write_text("another export's", encoding="utf-8")
    assert ytdl.export_browser_cookies("chrome", out) == 1
    assert out.read_text(encoding="utf-8").startswith("# Netscape")
    assert (tmp_path / "cookies.txt.tmp").read_text(encoding="utf-8") == "another export's"
