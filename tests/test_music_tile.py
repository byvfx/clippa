"""#396 step 5b: the war room's Music tile (music_settings.json over clipper.toml, through
config.for_show), Cleared / This is a song (music_tile.mark), and the one-line music summary."""
import os

import pytest

from clippa import config, jsonstate, music, music_tile, songs
from clippa.errors import ClipperError

TOML = '''[music]
strip = "off"
[shows.kino]
channels = ["k"]
[shows.kino.music]
under_talk = "mute"
'''


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    for k in [k for k in os.environ if k.startswith("CLIPPER_MUSIC_")]:
        monkeypatch.delenv(k)
    (tmp_path / "clipper.toml").write_text(TOML, encoding="utf-8")
    c = config.load(tmp_path / "clipper.toml", use_local=False)
    c["paths"]["music_refs"] = tmp_path / "music_refs"
    return c


def settings(cfg, shows):
    p = cfg["paths"]["music_settings"]
    jsonstate.write(p, {"version": 1, "shows": shows})
    st = os.stat(p)   # a new mtime, however fast the test runs
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


def test_the_tile_layers_over_the_toml_and_a_show_table(cfg):
    assert config.for_show(cfg, "")["music"]["strip"] == "off"
    settings(cfg, {"": {"strip": "all", "under_talk": "keep", "detector": "tagger"},
                   "kino": {"claimed": "mute", "allow": ["r0001"], "music_only": "loud", "_who": "x"}})
    base = config.for_show(cfg, "")["music"]
    assert (base["strip"], base["under_talk"], base["detector"]) == ("all", "keep", "off")   # detector isn't the tile's
    kino = config.for_show(cfg, "kino")["music"]
    assert kino["strip"] == "all"            # every show's
    assert kino["under_talk"] == "mute"      # the show's own table wins over every show's
    assert kino["claimed"] == "mute" and kino["allow"] == ["r0001"]
    assert kino["music_only"] == "auto"      # a value the tile may not set is left out
    layers = [name for name, _ in config.explain(cfg, "music.claimed", None)["layers"]]
    assert layers == ["default"]             # the base config: kino's own layer isn't its
    e = config.explain(cfg, "music.strip", None)
    assert e["value"] == "all" and e["layers"][-1] == ("music_settings.json, every show (war room)", "all")
    settings(cfg, {"kino": {"claimed": "keep"}})   # read again when it changes
    assert config.for_show(cfg, "kino")["music"]["claimed"] == "keep"
    assert config.for_show(cfg, "")["music"]["strip"] == "off"


def test_this_machines_env_still_wins(cfg, monkeypatch, tmp_path):
    monkeypatch.setenv("CLIPPER_MUSIC_STRIP", "identified")
    c = config.load(tmp_path / "clipper.toml", use_local=False)
    settings(c, {"kino": {"strip": "all"}})
    assert config.for_show(c, "kino")["music"]["strip"] == "identified"


def test_save_allow_and_view(cfg):
    v = music_tile.save(cfg, "kino", {"strip": "identified", "mute_max_s": 6}, "war room")
    kino = next(s for s in v["shows"] if s["key"] == "kino")
    assert kino["values"]["strip"] == "identified" and kino["set"] == {"strip": "identified", "mute_max_s": 6}
    assert config.for_show(cfg, "kino")["music"]["mute_max_s"] == 6
    music_tile.save(cfg, "kino", {"strip": None}, "war room")   # back to clipper.toml's
    assert config.for_show(cfg, "kino")["music"]["strip"] == "off"
    for bad in ({"strip": "loud"}, {"allow": ["x"]}, {"detector": "tagger"}, {"mute_max_s": True}, {}):
        with pytest.raises(ClipperError):
            music_tile.save(cfg, "kino", bad, "x")
    with pytest.raises(ClipperError, match="no show"):
        music_tile.save(cfg, "nope", {"strip": "all"}, "x")
    assert music_tile.allow(cfg, "kino", add=["r0002", "r0003"]) == ["r0002", "r0003"]
    assert music_tile.allow(cfg, "kino", remove=["r0002"]) == ["r0003"]
    kino = next(s for s in music_tile.view(cfg)["shows"] if s["key"] == "kino")
    assert kino["allow"] == [{"name": "r0003", "song": "", "tile": True}]
    assert kino["library"] is False


def test_replace_follows_each_shows_own_library(cfg, tmp_path):
    (tmp_path / "clipper.toml").write_text(TOML + 'library = "cleared"\n', encoding="utf-8")
    c = config.load(tmp_path / "clipper.toml", use_local=False)
    shows = {s["key"]: s["library"] for s in music_tile.view(c)["shows"]}
    assert shows == {"": False, "kino": True}


def span(a, b, fix="erase", match=None, under=True, **kw):
    return {"id": f"m{int(a):06d}", "kind": "music", "lane": "audio", "start_s": a, "end_s": b,
            "label": "music under talk", "state": "auto", "who": "clippa",
            "music": {"under_talk": under, "talk_share": 0.6, "score": 0.8}, "match": match,
            "fix": fix, "why": "", "review": False, "stems": None, **kw}


@pytest.fixture
def stream(cfg, monkeypatch, tmp_path):
    d = cfg["paths"]["streams"] / "kick-1"
    d.mkdir(parents=True)
    jsonstate.write(d / "meta.json", {"channel": "k"})
    known = {"ref": "r0001", "title": "Free Bird", "artist": "Lynyrd Skynyrd", "claimed": True, "score": 40}
    jsonstate.write(music.music_json(d), {"version": 1, "spans": [
        span(100, 130, match=known), span(200, 230, "keep"), span(300, 330, "mute", state="hand")]})
    added = []

    def add(c, src, start, dur, **kw):
        added.append((start, dur, kw))
        return {"id": f"r00{len(added) + 10}", "label": kw.get("label", ""), "title": kw.get("title", "")}

    monkeypatch.setattr(songs, "add", add)
    import clippa.media as media

    monkeypatch.setattr(media, "source_file", lambda sdir: tmp_path / "source.mp4")
    return d, added


def test_cleared_keeps_it_and_clears_the_song_everywhere(cfg, stream):
    d, added = stream
    ch = music_tile.mark(cfg, d, {"m000100": {"as": "cleared"}}, "war room")
    assert added == []                           # the library knows it: no new reference
    assert config.for_stream(cfg, d)["music"]["allow"] == ["r0001"]
    assert ch == [{"id": "m000100", "start_s": 100, "end_s": 130, "label": "music under talk",
                   "was": "erase", "fix": "keep"}]
    s = jsonstate.read(music.music_json(d))["spans"][0]
    assert s["fix"] == "keep" and "cleared" in s["why"]


def test_this_is_a_song_teaches_the_library_and_decides_again(cfg, stream):
    d, added = stream
    music_tile.save(cfg, "kino", {"strip": "identified"}, "x")   # only known songs are stripped
    ch = music_tile.mark(cfg, d, {"m000200": {"as": "song", "title": "Axel F", "artist": "Crazy Frog"},
                                  "m000300": {"as": "song"}}, "war room")
    assert [(a, round(t, 1)) for a, t, _ in added] == [(200, 30.0), (300, 30.0)]
    assert added[0][2]["title"] == "Axel F" and added[1][2]["label"] == "kick-1 5:00"   # unnamed: by where it is
    spans = {s["id"]: s for s in jsonstate.read(music.music_json(d))["spans"]}
    assert spans["m000200"]["match"]["ref"] == "r0011" and spans["m000200"]["fix"] == "mute"   # kino: under talk = mute
    assert spans["m000300"]["fix"] == "mute" and spans["m000300"]["state"] == "hand"   # a hand span keeps its fix
    assert spans["m000200"]["state"] == "hand"       # a rerun keeps the taught match, matcher on or off
    kept = music.keep_hand([], list(spans.values()))
    assert next(s for s in kept if s["id"] == "m000200")["match"]["ref"] == "r0011"
    assert [c["id"] for c in ch] == ["m000200"]
    with pytest.raises(ClipperError, match="no music span"):
        music_tile.mark(cfg, d, {"m999999": {"as": "song"}}, "x")
    with pytest.raises(ClipperError, match="Cleared or This is a song"):
        music_tile.mark(cfg, d, {"m000200": {"as": "maybe"}}, "x")


def test_summary_is_one_line():
    r = lambda applied, song="", pending=False: {"applied": applied, "song": song, "pending": pending}
    assert music.summary([]) == ""
    assert music.summary([r("erase", '"Free Bird", Lynyrd Skynyrd'), r("erase")]) \
        == '2 music stretches erased; 1 song: "Free Bird", Lynyrd Skynyrd'
    assert music.summary([r("erase"), r("mute"), r("keep", "x", True)]) \
        == "3 music stretches (1 erased, 1 muted, 1 left in); 1 song: x; 1 change not cut yet"
    assert music.summary([r("cut")]) == "1 music stretch cut"



def test_config_diff_lists_the_tiles_values(cfg):
    settings(cfg, {"kino": {"strip": "all"}, "": {}})
    rows = config.diff(cfg, "kino")
    assert ("music_settings.json, kino (war room)", "music.strip", "off", "all") in rows


def test_a_failed_add_leaves_no_reference_behind(cfg, stream, monkeypatch):
    d, added = stream
    real = songs.add
    removed = []

    def add(c, src, start, dur, **kw):
        if start == 300:
            raise ClipperError("too little to fingerprint (silence?)")
        return real(c, src, start, dur, **kw)

    monkeypatch.setattr(songs, "add", add)
    monkeypatch.setattr(songs, "remove", lambda c, ref_id: removed.append(ref_id))
    with pytest.raises(ClipperError, match="too little"):
        music_tile.mark(cfg, d, {"m000200": {"as": "song"}, "m000300": {"as": "song"}}, "x")
    assert removed == ["r0011"]
    assert jsonstate.read(music.music_json(d))["spans"][1]["match"] is None


def test_the_settings_route_and_the_sample(cfg, stream, monkeypatch):
    from clippa import actions
    from clippa.warroom import music as wmusic

    v = wmusic.music_settings_save(cfg, {"show": "kino", "values": {"claimed": "keep"}})
    assert next(s for s in v["shows"] if s["key"] == "kino")["set"] == {"claimed": "keep"}
    music_tile.allow(cfg, "kino", add=["r0005"])
    v = wmusic.music_settings_save(cfg, {"show": "kino", "unallow": ["r0005"]})
    assert next(s for s in v["shows"] if s["key"] == "kino")["allow"] == []
    for bad in ({"show": 3, "values": {}}, {"show": "kino", "unallow": "r0005"}, {"show": "kino", "values": None}):
        with pytest.raises(ClipperError):
            wmusic.music_settings_save(cfg, bad)

    d, _ = stream
    clip = d / "clips" / "01_t20.mp4"
    clip.parent.mkdir()
    clip.write_bytes(b"x")
    rows = [{"id": "m1", "applied": "erase", "pending": True, "at": 2, "until": 20},
            {"id": "m2", "applied": "erase", "pending": False, "at": 2, "until": 4},
            {"id": "m3", "applied": "erase", "pending": False, "at": 30, "until": 50, "song": "x", "src_at": 130}]
    monkeypatch.setattr(actions, "review_dirs", lambda c: [d])
    monkeypatch.setattr(actions, "describe", lambda c, s, links=True: {"c01": {"file": clip, "short": "kick-1/c01", "music": rows}})
    s = wmusic.music_sample(cfg)
    assert (s["id"], s["length_s"], s["song"]) == ("m3", 10.0, "x")   # not pending, at least 3 s
    assert s["src_at"] == 129.0                      # Original starts where Erased does, in the stream
    assert s["fixed"].endswith("01_t20.mp4#t=29.0,39.0")
    monkeypatch.setattr(actions, "describe", lambda c, s, links=True: {"c01": {"file": clip, "music": rows[:2]}})
    assert wmusic.music_sample(cfg) == {}
