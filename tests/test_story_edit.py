import json
import pathlib
import subprocess

import pytest
from conftest import ROOT
from test_story import transcribed

from clippa import (
    config,
    jsonstate,
    kick,
    media,
    meta,
    receipts,
    retake,
    review,
    story,
    story_edit,
)
from clippa.archive import save_catalog
from clippa.errors import ClipperError

TOML = """
[shows.kino]
channels = ["kinocasinogaming"]
[shows.kino.meta]
show_name = "Kino Casino"

[shows.c404]
channels = ["donflurgundy"]
[shows.c404.meta]
show_name = "Channel 404"
"""
QUOTE = "so last night I pulled my own credit report to confirm that it was fine"


@pytest.fixture
def cfg(tmp_path):
    (tmp_path / "clipper.toml").write_text(TOML, encoding="utf-8")
    cfg = config.load(tmp_path / "clipper.toml", use_local=False)
    cfg["paths"].update(prompts=ROOT / "prompts", archive=tmp_path / "archive", streams=tmp_path / "streams",
                        streamers=tmp_path / "streamers.json")
    (tmp_path / "streamers.json").write_text(json.dumps({"streamers": [
        {"name": "DSP (DarkSydePhil)", "slug": "dsp", "channels": {"youtube": "@DSPGaming"}}]}), encoding="utf-8")
    return cfg


def moment(mid, item, t, quote, ours=False, channel="DSP Meltdown", role="event"):
    return {"id": mid, "subject": "", "item": item, "source": "kick" if ours else "youtube", "channel": channel,
            "date": "2026-10-30", "title": f"{item} title", "url": f"https://www.youtube.com/watch?v={item[3:]}",
            "page": "", "ours": ours, "t": t, "link": "", "quote": quote, "role": role, "fit": "strong", "why": "x"}


class EditLLM:
    """The edit model: narration (v2) when the schema asks for it; a lead_in for the moments in leads."""
    def __init__(self, parts, leads=()):
        self.cost, self.parts, self.leads, self.user, self.schema = 0.0, parts, leads, "", None

    def json_call(self, model, system, user, schema, effort):
        assert schema in (story_edit.PLAN_SCHEMA, story_edit.NARRATED_SCHEMA)
        self.user, self.schema = user, schema
        narrated = schema is story_edit.NARRATED_SCHEMA
        out = {"title": "DSP's credit score", "topic": "DSP credit score", "summary": "s", "description": "d",
               "figures": ["DSP"], "parts": [{"moment": m, "chapter": f"Part {m}", "why": "w",
                                              **({"lead_in": f"October 30: {m}." if m in self.leads else ""}
                                                 if narrated else {})} for m in self.parts]}
        if narrated:
            out.update(tldr="DSP says his score is 590. Nobody buys it.", close="He hasn't shown the report.")
        return out, {}


@pytest.fixture
def planned(cfg, tmp_path):
    """A story with three moments: his video, our stream playing it, a reaction."""
    slug = story.new(cfg, "DSP says his credit score is 590", since="2026-10-28")
    d = story.story_dir(cfg, slug)
    transcribed(d / "yt-aaaaaaaaaaa", QUOTE + " and it was 590", start=100)
    transcribed(d / "yt-bbbbbbbbbbb", "Phil is lying about the credit score again and everyone knows it now", start=50)
    ours = tmp_path / "streams" / "kick-9"
    transcribed(ours, QUOTE + " chat look at him", start=5000, channel="donflurgundy")
    (ours / "source.mkv").write_bytes(b"")
    save_catalog(d, {
        "yt-aaaaaaaaaaa": {"id": "yt-aaaaaaaaaaa", "source": "youtube", "url": "https://www.youtube.com/watch?v=aaaaaaaaaaa"},
        "yt-bbbbbbbbbbb": {"id": "yt-bbbbbbbbbbb", "source": "youtube", "url": "https://www.youtube.com/watch?v=bbbbbbbbbbb"},
        "kick-9": {"id": "kick-9", "source": "kick", "url": "https://kick.com/donflurgundy", "dir": str(ours), "ours": True}})
    ms = [moment("M01", "yt-aaaaaaaaaaa", 100.0, QUOTE),
          moment("M02", "kick-9", 5000.0, QUOTE, ours=True, channel="donflurgundy"),
          moment("M03", "yt-bbbbbbbbbbb", 50.0, "Phil is lying about the credit score again", role="reaction",
                 channel="YouTube")]
    for m in ms:
        m["subject"] = d.name
    jsonstate.write(d / "moments.json", {"moments": ms})
    jsonstate.write(d / "dossier.json", {"dossier": {
        "summary": "He said 590.", "angles": [],
        "timeline": [{"date": "2026-10-30", "what": "DSP says 590 on stream.", "status": "shown", "cites": ["M01"]}],
        "conflicts": [{"what": "He says 590; chat says lower.", "cites": ["M01", "M03"]}]}})
    return slug


def test_plan_bounds_parts_and_drops_a_repeat(cfg, planned):
    with pytest.raises(ClipperError, match="which show"):
        story_edit.plan(cfg, planned, claude=EditLLM(["M01"]))
    cfg["story"]["show"] = "kino"
    llm = EditLLM(["M01", "M02", "M03", "M99"])
    data = story_edit.plan(cfg, planned, claude=llm)
    assert "M02 | event, strong | 2026-10-30 | donflurgundy (our show, Kino Casino)" in llm.user
    p1, p2, p3 = data["parts"]
    assert (p1["use"], p2["use"], p3["use"]) == (True, False, True)
    assert p2["note"] == "repeats P01 (DSP Meltdown)" and p2["channel"] == "Channel 404"
    assert p1["start"] < 100 and p1["end"] > 112 and p1["found"]   # the quote, 100-112 s, and room
    d = story.story_dir(cfg, planned)
    assert (p1["dir"], p2["dir"]) == (f"{d.name}/yt-aaaaaaaaaaa", "kick-9")   # #544: relative to its root
    sdir = story_edit.stream_dir(cfg, planned)
    m = jsonstate.load(sdir / "meta.json")
    assert (m["kind"], m["channel"], m["show"]) == ("story", "kinocasinogaming", "kino")
    assert config.show_of_channel(cfg, config.stream_channel(sdir)) == "kino"
    # planned: printed again, not re-planned, until --force
    assert story_edit.plan(cfg, planned, claude=EditLLM(["M03"]))["parts"][0]["moments"] == ["M01"]
    story_edit.plan(cfg, planned, force=True, claude=EditLLM(["M03"]))
    assert len(list(sdir.glob("story.*.json"))) == 1



def test_a_part_dir_from_another_machine_is_found_under_this_ones_root(cfg, tmp_path):
    """#544: a story made on the Windows laptop keeps C:\\clipper\\archive\\...; on the NAS it is
    under [paths] archive (or streams, for one of our own streams)."""
    item = tmp_path / "archive" / "story-x" / "yt-aaaaaaaaaaa"
    stream = tmp_path / "streams" / "kick-9"
    item.mkdir(parents=True)
    stream.mkdir(parents=True)
    pd = story_edit.part_dir
    assert pd(cfg, {"dir": "C:\\clipper\\archive\\story-x\\yt-aaaaaaaaaaa"}) == item
    assert pd(cfg, {"dir": "/mnt/old/archive/story-x/yt-aaaaaaaaaaa"}) == item
    assert pd(cfg, {"dir": "D:\\elsewhere\\story-x\\yt-aaaaaaaaaaa"}) == item   # by its last two parts
    assert pd(cfg, {"dir": "C:\\clipper\\streams\\kick-9", "ours": True}) == stream
    assert pd(cfg, {"dir": "\\data\\streams\\kick-9", "ours": True}) == stream   # Copilot on #548: a NAS path on Windows
    assert pd(cfg, {"dir": "story-x/yt-aaaaaaaaaaa"}) == item   # the form new stories keep
    assert pd(cfg, {"dir": "kick-9", "ours": True}) == stream
    assert pd(cfg, {"dir": str(item)}) == item
    with pytest.raises(ClipperError, match=r"P03: its folder .*yt-zzz.* isn't here, nor under .*\(\[paths\] archive\)"):
        pd(cfg, {"id": "P03", "dir": "C:\\clipper\\archive\\story-x\\yt-zzz"})
    with pytest.raises(ClipperError, match="P04: its folder 'story-x/yt-gone'"):
        pd(cfg, {"id": "P04", "dir": "story-x/yt-gone"})   # a relative one is checked too
    assert story_edit.stored_dir(cfg, item, False) == "story-x/yt-aaaaaaaaaaa"
    assert story_edit.stored_dir(cfg, stream, True) == "kick-9"
    assert story_edit.stored_dir(cfg, tmp_path / "other", True) == str(tmp_path / "other")


def test_plan_finds_our_stream_when_the_catalog_kept_another_machines_path(cfg, planned):
    """#544: the catalog's dir for one of our streams was written on the laptop."""
    d = story.story_dir(cfg, planned)
    cat = jsonstate.load(d / "catalog.json")
    cat["kick-9"]["dir"] = "C:\\clipper\\streams\\kick-9"
    save_catalog(d, cat)
    cfg["story"]["show"] = "kino"
    data = story_edit.plan(cfg, planned, claude=EditLLM(["M02"]))
    assert data["parts"][0]["dir"] == "kick-9" and data["parts"][0]["found"]


def test_shape_merges_overlaps_and_stops_at_the_length():
    def part(n, item, a, b, quote):
        return {"id": f"P0{n}", "subject": "s", "item": item, "start": a, "end": b, "quote": quote,
                "moments": [f"M0{n}"], "channel": "c", "use": True, "note": ""}

    parts = [part(1, "a", 0, 30, "one two three four five six"), part(2, "a", 25, 50, "seven eight"),
             part(3, "b", 0, 40, "nine ten"), part(4, "c", 0, 40, "eleven")]
    story_edit.shape(parts, 100)
    assert [p["use"] for p in parts] == [True, False, True, False]
    assert (parts[0]["start"], parts[0]["end"], parts[0]["moments"]) == (0, 50, ["M01", "M02"])
    assert parts[1]["note"] == "merged into P01" and parts[3]["note"] == "past [story] max_minutes"
    # a merge that would pass the length leaves the part out instead
    parts = [part(1, "a", 0, 30, "one two three four five six"), part(2, "a", 25, 50, "seven eight")]
    story_edit.shape(parts, 40)
    assert (parts[0]["end"], parts[1]["use"], parts[1]["note"]) == (30, False, "past [story] max_minutes")


def test_chapters_are_a_part_each_at_least_ten_seconds_apart():
    parts = [{"chapter": c} for c in "ABCD"]
    assert story_edit.chapters_of(parts, [0, 5, 40, 80], 120) == \
        [{"t": 0, "title": "A"}, {"t": 40, "title": "C"}, {"t": 80, "title": "D"}]
    assert story_edit.chapters_of(parts[:2], [0, 40], 80) == []
    assert story_edit.chapters_of(parts, [0, 20, 40, 60], 65) == \
        [{"t": 0, "title": "A"}, {"t": 20, "title": "B"}, {"t": 40, "title": "C"}]  # a 5 s last part folds in


def test_cut_writes_one_segment_with_its_words_chapters_and_sources(cfg, planned, monkeypatch):
    cfg["story"].update(show="kino", narrate=False)   # the clips alone (the narration: below)
    story_edit.plan(cfg, planned, claude=EditLLM(["M01", "M03", "M02"]))
    sdir = story_edit.stream_dir(cfg, planned)
    data = jsonstate.load(sdir / "story.json")
    data["parts"][2].update(use=True, note="")  # by hand: our stream too
    assert data["parts"][1]["channel"] == "?"    # the search said "YouTube"
    jsonstate.write(sdir / "story.json", data)
    made = []

    def fake_clip(cfg, idir, r, src, fonts, bug, bleeper, dst, label="THEN: ", seek=False):
        made.append((r["id"], src.name, seek))
        dst.write_bytes(b"x")
        return 1

    monkeypatch.setattr(receipts, "clip", fake_clip)
    monkeypatch.setattr(receipts, "first_font", lambda paths: ROOT)
    monkeypatch.setattr(receipts, "join", lambda parts, dst: dst.write_bytes(b"v"))
    monkeypatch.setattr(story_edit, "fetch", lambda cfg, p, dst: dst.write_bytes(b"s") and "Phil Fan")
    monkeypatch.setattr(media, "duration", lambda p: 20.0)
    final = story_edit.cut(cfg, planned, review=False)
    assert [(i, seek) for i, _, seek in made] == [("P01", False), ("P02", False), ("P03", True)]
    assert made[2][1] == "source.mkv"   # our own stream: its source, read from the part's start
    assert [p["channel"] for p in jsonstate.load(sdir / "story.json")["parts"]] ==         ["DSP Meltdown", "Phil Fan", "Channel 404"]   # yt-dlp's uploader for the site's name
    seg = jsonstate.load(final.with_suffix(".json"))
    assert (seg["start_s"], seg["end_s"], seg["bleeps"]) == (0.0, 60.0, 3)
    assert seg["signature"][1][3] == "Phil Fan"   # saved after yt-dlp named the channel: the next cut matches
    assert [c["t"] for c in seg["chapters"]] == [0, 20, 40]
    words = [json.loads(x) for x in (sdir / "words.jsonl").read_text(encoding="utf-8").splitlines()]
    first = next(w for w in words if w["word"] == "Phil")    # P02 starts 20 s into the video
    assert 20 <= first["start"] < 30 and len({w["seg"] for w in words}) == 3
    m = jsonstate.load(sdir / "meta.json")
    assert [s["t"] for s in m["sources"]] == [0, 20, 40] and m["duration_s"] == 60
    assert jsonstate.load(sdir / "segments.json")["segments"][0]["file"] == final.name
    made.clear()
    story_edit.cut(cfg, planned, review=False)      # nothing changed: nothing rendered
    assert made == []
    calls = []
    monkeypatch.setattr(meta, "run", lambda sdir, cfg, missing=False: calls.append(("meta", missing)))
    from clippa import thumbs
    monkeypatch.setattr(thumbs, "run", lambda sdir, cfg, force=False, missing=False:
                        calls.append(("thumbs", force, missing)))
    monkeypatch.setattr(review, "publish", lambda sdir, cfg, force=False, only=None: calls.append(("review",)))
    story_edit.cut(cfg, planned)      # after --no-review: meta and thumbs still to do
    assert calls == [("meta", False), ("thumbs", True, False), ("review",)]
    calls.clear()
    story_edit.cut(cfg, planned)
    assert calls == [("meta", True), ("thumbs", False, True), ("review",)]
    # reordered by hand: the same length, a new video: rendered parts kept, meta and the cover redone
    data = jsonstate.load(sdir / "story.json")
    data["parts"][0], data["parts"][1] = data["parts"][1], data["parts"][0]
    data["parts"][2]["channel"] = "Channel 404 News"   # a new lower third renders that part again
    jsonstate.write(sdir / "story.json", data)
    made.clear()
    calls.clear()
    story_edit.cut(cfg, planned)
    assert [i for i, _, _ in made] == ["P03"]
    assert jsonstate.load(final.with_suffix(".json"))["bleeps"] == 3   # the kept parts' bleeps still count
    assert calls == [("meta", False), ("thumbs", True, False), ("review",)]
    # planned again under another topic: still one s00, the old one's files gone
    (sdir / "segments" / "s00_old-topic.json").write_text("{}", encoding="utf-8")
    story_edit.cut(cfg, planned, review=False)
    assert sorted(f.name for f in (sdir / "segments").iterdir()) == [final.with_suffix(".json").name, final.name]


def test_a_struck_sources_moments_are_left_out(cfg, planned):
    cfg["story"]["show"] = "kino"
    d = story.story_dir(cfg, planned)
    cat = jsonstate.load(d / "catalog.json")
    cat["yt-bbbbbbbbbbb"]["key"] = "yt:bbbbbbbbbbb"
    save_catalog(d, cat)
    dj = jsonstate.load(d / "dossier.json")
    dj["sources"] = [{"id": "S01", "key": "yt:bbbbbbbbbbb", "struck": True}]
    dj["dossier"]["timeline"].append({"date": "2026-10-31", "what": "Chat calls it a lie.", "status": "reported",
                                      "cites": ["M03", "S01"]})   # backed only by what was struck
    jsonstate.write(d / "dossier.json", dj)
    llm = EditLLM(["M01", "M03"])
    data = story_edit.plan(cfg, planned, claude=llm)
    assert "M03" not in llm.user and [p["moments"] for p in data["parts"]] == [["M01"]]
    assert "Chat calls it a lie" not in llm.user
    assert "DSP says 590 on stream." in llm.user and "He says 590; chat says lower." in llm.user   # M01 still backs them


def test_check_parts():
    assert story_edit.check_parts({"parts": [{"id": "P01", "use": True, "start": 5, "end": 2},
                                             {"id": "P01", "use": False, "start": 0, "end": 1}]}) == \
        ["P01: start 5 / end 2", "part id 'P01' (P01, P02 ..., each once)"]


def test_a_storys_credit_episode_and_retake(cfg, tmp_path):
    m = {"kind": "story", "started_at": "2026-11-03T20:00:00+00:00",
         "sources": [{"t": 0, "channel": "DSP Meltdown", "date": "2026-10-31", "link": "https://youtu.be/x&t=5s"},
                     {"t": 75.5, "channel": "Kino Casino", "date": "", "link": "https://kick.com/k at 1:00:00"}]}
    credit = meta.credit_line(m, cfg["meta"], cfg)
    assert credit.splitlines() == [cfg["story"]["credit"], "- DSP Meltdown, 2026-10-31: https://youtu.be/x&t=5s (at 0:00)",
                                   "- Kino Casino: https://kick.com/k at 1:00:00 (at 1:15)"]
    sdir = tmp_path / "streams" / "story-dsp"
    sdir.mkdir(parents=True)
    jsonstate.write(sdir / "meta.json", m)
    assert review.episode_name(sdir, cfg["review"]) == "2026-11-03 story-dsp"
    with pytest.raises(ClipperError, match="story cut dsp"):
        retake.trim_segment(cfg, sdir, {"id": "s00"}, 0, 10)


def test_a_storys_video_is_never_one_of_our_streams(cfg, tmp_path):
    from clippa import investigate

    for sid in ("kick-1", "story-dsp"):
        transcribed(tmp_path / "streams" / sid, "dsp credit score", channel="kinocasinogaming")
        jsonstate.write(tmp_path / "streams" / sid / "segments.json",
                        {"segments": [{"id": "s00", "title": "DSP credit score", "summary": ""}]})
    assert [f["channel"] for f in investigate.our_streams(cfg, ["credit"], 5)] == ["kick-1"]
    assert story.our_stream(cfg, "story-dsp") is None and story.our_stream(cfg, "kick-1")


def test_source_links():
    p = {"page": "", "url": "https://www.youtube.com/watch?v=HjJ", "ours": True, "source": "kick", "start": 581.0}
    assert story_edit.source_link(p) == "https://www.youtube.com/watch?v=HjJ&t=578s"   # our pre-show
    assert story_edit.source_link({**p, "url": "https://kick.com/donflurgundy"}) == "https://kick.com/donflurgundy"
    assert story_edit.source_link({**p, "ours": False, "source": "odysee", "url": "lbry://x",
                                   "page": "https://odysee.com/@a/x"}) == "https://odysee.com/@a/x at 0:09:38"


def test_plan_writes_the_narration_from_the_dossier(cfg, planned):
    cfg["story"]["show"] = "kino"
    llm = EditLLM(["M01", "M03"], leads=["M01"])
    data = story_edit.plan(cfg, planned, claude=llm)
    assert llm.schema is story_edit.NARRATED_SCHEMA and data["prompt_version"] == "v2"
    assert "Timeline:\n- 2026-10-30 [shown] DSP says 590 on stream." in llm.user
    assert "Conflicts:\n- He says 590; chat says lower." in llm.user
    assert data["tldr"].startswith("DSP says") and data["close"] == "He hasn't shown the report."
    assert [p["lead_in"] for p in data["parts"]] == ["October 30: M01.", ""]
    cfg["story"]["edit_prompt_version"] = "v1"     # the clips-only edit: the old schema, no timeline
    cfg["_resolved"].clear()                        # for_show caches each show's config
    data = story_edit.plan(cfg, planned, force=True, claude=llm)
    assert llm.schema is story_edit.PLAN_SCHEMA and "Timeline:" not in llm.user
    assert data["tldr"] == "" and story_edit.sequence(data, data["parts"], True) == \
        [{"part": p} for p in data["parts"]]


def test_cut_reads_the_narration_as_cards(cfg, planned, monkeypatch):
    from clippa import narrate

    cfg["story"].update(show="kino", voice_id="narrator1", tts_settings={"speed": 1.0})
    cfg["narrate"]["voice_id"] = "mother-moo"
    story_edit.plan(cfg, planned, claude=EditLLM(["M01", "M03"], leads=["M01"]))
    sdir = story_edit.stream_dir(cfg, planned)
    reads, stills = [], []

    def fake_read(nc, text, folder):
        reads.append((nc["voice_id"], nc["tts_settings"], text))
        return folder / "vo.wav"

    def fake_still(lines, rc, bug, dst, vo=None, min_s=0.0, extra=""):
        stills.append((dst.stem, lines[0][4], vo is not None, min_s))
        dst.write_bytes(b"c")

    def fake_clip(cfg, idir, r, src, fonts, bug, bleeper, dst, label="THEN: ", seek=False):
        dst.write_bytes(b"x")
        return 0

    monkeypatch.setattr(narrate, "read", fake_read)
    monkeypatch.setattr(receipts, "still", fake_still)
    monkeypatch.setattr(receipts, "clip", fake_clip)
    monkeypatch.setattr(receipts, "first_font", lambda paths: ROOT)
    monkeypatch.setattr(receipts, "join", lambda parts, dst: dst.write_bytes(b"v"))
    monkeypatch.setattr(story_edit, "fetch", lambda cfg, p, dst: dst.write_bytes(b"s") and "")
    monkeypatch.setattr(media, "duration", lambda p: 4.0 if p.stem == "vo" else    # a read: shorter than its card
                        10.0 if p.stem.endswith(("tldr", "_lead", "close")) else 20.0)
    final = story_edit.cut(cfg, planned, review=False)
    # the short version, P01's lead-in, P01, P02 (no lead-in: its chapter starts at the clip), the close
    assert [n for n, *_ in stills] == ["tldr", "P01_lead", "close"]
    assert stills[0][1] == "THE SHORT VERSION" and stills[1][1] == "PART M01" and stills[0][2]
    # read to render, then again (from the cache) to time the captions
    assert {v for v, _, _ in reads} == {"narrator1"} and reads[0][1] == {"speed": 1.0}   # not Mother Moo
    assert [x for _, _, x in reads[:3]] == [x for _, _, x in reads[3:]]
    seg = jsonstate.load(final.with_suffix(".json"))
    assert seg["duration_s"] == 10 + 10 + 20 + 20 + 10
    assert [(c["t"], c["title"]) for c in seg["chapters"]] == \
        [(0, "The short version"), (10, "Part M01"), (40, "Part M03"), (60, "Where it stands")]
    m = jsonstate.load(sdir / "meta.json")
    assert [s["t"] for s in m["sources"]] == [20, 40]
    words = [json.loads(x) for x in (sdir / "words.jsonl").read_text(encoding="utf-8").splitlines()]
    tldr = [w for w in words if w["start"] < 10]
    assert " ".join(w["word"] for w in tldr) == "DSP says his score is 590. Nobody buys it."
    assert tldr[-1]["end"] == 4.0 and len({w["seg"] for w in tldr}) == 2   # over the read, not the card
    stills.clear()
    story_edit.cut(cfg, planned, review=False)      # nothing changed
    assert stills == []
    data = jsonstate.load(sdir / "story.json")
    data["tldr"] = "DSP says 590."                  # a line edited by hand: the video again
    jsonstate.write(sdir / "story.json", data)
    story_edit.cut(cfg, planned, review=False)
    assert [n for n, *_ in stills] == ["tldr", "P01_lead", "close"] and reads[-3][2] == "DSP says 590."
    cfg["story"]["voice_id"] = ""                   # no narrator: silent cards, up long enough to read
    cfg["_resolved"].clear()
    stills.clear()
    story_edit.cut(cfg, planned, review=False)
    assert stills and all(not voiced and min_s > 2 for _, _, voiced, min_s in stills)
    cfg["story"]["read_wpm"] = 100                  # a slower pace: the cards again
    cfg["_resolved"].clear()
    stills.clear()
    story_edit.cut(cfg, planned, review=False)
    assert len(stills) == 3
    cfg["bleep"].update(mode="bleep", patterns=["part"], profanity=False)   # a listed word on a card: masked
    cfg["_resolved"].clear()
    stills.clear()
    story_edit.cut(cfg, planned, review=False)      # a new pattern alone re-cuts the cards
    assert stills[1][1] == "P*** M01"
    cfg["bleep"]["patterns"] = ["report"]           # ... in a read: refused, rewritten by hand
    cfg["_resolved"].clear()
    with pytest.raises(ClipperError, match="narration of close"):
        story_edit.cut(cfg, planned, review=False)
    assert not any(w["start"] < 10 for w in
                   map(json.loads, (sdir / "words.jsonl").read_text(encoding="utf-8").splitlines()))


def test_card_lines_and_reading_time():
    lines = story_edit.card_lines((ROOT, ROOT), {"header": "THE SHORT VERSION", "title": "A title",
                                                 "text": "word " * 40})
    assert [ln[1] for ln in lines] == [64, 80, 46] and [ln[3] for ln in lines] == sorted(ln[3] for ln in lines)
    assert all(len(row) <= 62 for row in lines[2][4].split("\n"))
    rows = lines[2][4].count("\n") + 1
    bottom = lines[2][3] + rows * (46 + 14) - 14
    assert abs(lines[0][3] - (receipts.H - bottom)) <= 2          # the block is centred
    assert story_edit.reading_s({"text": "one two three four"}, 120) == 3.0
    words, n = story_edit.read_words("One two. Three!", 5.0, 3.0, 7)
    assert [w["seg"] for w in words] == [7, 7, 8] and n == 9
    assert words[0]["start"] == 5.0 and words[-1]["end"] == 8.0


# ---------- #306: a retake's trim of a story is an edit of story.json ----------

def trimmed_story(tmp_path, defaults, monkeypatch):
    from clippa import jsonstate, media

    sdir = tmp_path / "story-x"
    (sdir / "work").mkdir(parents=True)
    jsonstate.write(sdir / "meta.json", {"kind": "story"})
    parts = [{"id": f"P0{i}", "item": f"i{i}", "start": 100.0 * i, "end": 100.0 * i + 30, "use": True,
              "chapter": f"Ch {i}", "channel": "c", "date": "", "title": "", "lead_in": f"lead {i}"} for i in (1, 2, 3)]
    data = {"title": "T", "tldr": "short", "close": "where", "parts": parts}
    jsonstate.write(sdir / "story.json", data)
    defaults["story"]["narrate"] = True
    lens = {"tldr": 10.0, "close": 8.0}
    seq = story_edit.sequence(data, parts, True)
    for x in seq:
        f = sdir / "work" / (f"{x['card']}.mp4" if "card" in x else
                             story_edit.part_file(sdir / "work", x["part"], story_edit.loud(defaults["story"]["lufs"])).name)
        f.write_bytes(b"x")
        lens.setdefault(f.name.removesuffix(".mp4"), 5.0 if "card" in x else 30.0)
    monkeypatch.setattr(media, "duration", lambda f: lens.get(f.stem, lens.get(f.stem.split("_")[0], 5.0)))
    return sdir


def test_a_story_trim_drops_what_falls_outside_and_moves_the_part_it_lands_in(defaults, tmp_path, monkeypatch):
    sdir = trimmed_story(tmp_path, defaults, monkeypatch)
    # tldr 0-10, P01 lead 10-15, P01 15-45, P02 lead 45-50, P02 50-80, P03 lead 80-85, P03 85-115, close 115-123
    pieces = story_edit.pieces(defaults, sdir, jsonstate.read(sdir / "story.json", {}))
    assert [(x.get("card") or x["part"]["id"], x["t0"]) for x in pieces][:4] == [("tldr", 0.0), ("P01_lead", 10.0),
                                                                                ("P01", 15.0), ("P02_lead", 45.0)]
    data, words = story_edit.trim_edit(defaults, sdir, 25.0, 100.0)
    p1, p2, p3 = data["parts"]
    assert data["tldr"] == "" and p1["lead_in"] == "" and (p1["start"], p1["end"]) == (110.0, 130.0)
    assert p2 == jsonstate.read(sdir / "story.json", {})["parts"][1]   # whole
    assert p3["use"] and (p3["start"], p3["end"]) == (300.0, 315.0) and data["close"] == ""
    assert words == ["The short version card left out", "P01's lead-in card left out",
                     "P01 starts 10.0 s later in its video", "P03 ends 15.0 s earlier in its video",
                     "The where-it-stands card left out"]
    assert jsonstate.read(sdir / "story.json", {})["tldr"] == "short"   # not written


def test_a_story_trim_keeps_a_card_whole_and_refuses_to_leave_nothing(defaults, tmp_path, monkeypatch):
    sdir = trimmed_story(tmp_path, defaults, monkeypatch)
    data, words = story_edit.trim_edit(defaults, sdir, 12.0, 123.0)
    assert data["tldr"] == "" and data["parts"][0]["lead_in"] == "lead 1"
    assert "The start lands in a card (P01_lead): it stays whole" in words
    with pytest.raises(ClipperError, match="no part"):
        story_edit.trim_edit(defaults, sdir, 116.0, 123.0)



def test_a_short_part_the_trim_doesnt_touch_stays_and_its_words_too(defaults, tmp_path, monkeypatch):
    sdir = trimmed_story(tmp_path, defaults, monkeypatch)
    data = jsonstate.read(sdir / "story.json", {})
    data["parts"][1]["end"] = data["parts"][1]["start"] + 2.0   # P02 is 2 s long already
    jsonstate.write(sdir / "story.json", data)
    lufs = story_edit.loud(defaults["story"]["lufs"])
    story_edit.part_file(sdir / "work", data["parts"][1], lufs).write_bytes(b"x")   # rendered: 5 s here
    out, words = story_edit.trim_edit(defaults, sdir, 25.0, 200.0)
    assert out["parts"][1]["use"] and words[-1] == "P01 starts 10.0 s later in its video"


# ---------- #545: a story's single parts, and a trim that changes nothing ----------

def test_a_part_is_shortened_or_left_out_alone(defaults, tmp_path, monkeypatch):
    sdir = trimmed_story(tmp_path, defaults, monkeypatch)
    # tldr 0-10, P01 lead 10-15, P01 15-45, P02 lead 45-50, P02 50-80, P03 lead 80-85, P03 85-115, close 115-123
    data, words, (now, after) = story_edit.trim_plan(defaults, sdir, 0.0, 123.0,
                                                     parts=[{"part": "P03", "start_s": None, "end_s": 112.0, "leave_out": False}])
    p1, p2, p3 = data["parts"]
    assert (p3["start"], p3["end"]) == (300.0, 327.0) and data["close"] == "where"   # the card after it stays
    assert words == ["P03 ends 3.0 s earlier in its video"] and (now, after) == (123.0, 120.0)
    data, words, (_, after) = story_edit.trim_plan(defaults, sdir, 0.0, 123.0,
                                                   parts=[{"part": "P02", "start_s": None, "end_s": None, "leave_out": True}])
    assert not data["parts"][1]["use"] and words == ["P02 (Ch 2) left out, with its lead-in card"] and after == 88.0
    data, words, _ = story_edit.trim_plan(defaults, sdir, 0.0, 123.0,
                                          parts=[{"part": "P02", "start_s": 20.0, "end_s": None, "leave_out": False}])
    assert data == jsonstate.read(sdir / "story.json", {}) and "is not inside it" in words[0]
    # one end moves, the other can't: both said (Grok on #546)
    _, words, _ = story_edit.trim_plan(defaults, sdir, 0.0, 123.0,
                                       parts=[{"part": "P03", "start_s": 100.0, "end_s": 125.0, "leave_out": False}])
    assert "P03 starts 15.0 s later in its video" in words
    assert "P03: the new end asked for, 125.0 s, is not inside it (85.0-115.0 s in the video), so its end stays" in words


def test_a_story_plan_that_changes_nothing_has_no_apply(defaults, tmp_path, monkeypatch):
    from clippa import retake
    sdir = trimmed_story(tmp_path, defaults, monkeypatch)
    st = {"kind": "segment", "id": "s00", "file": "segments/s00_x.mp4"}
    jsonstate.write(sdir / "segments.json", {"segments": [{"id": "s00", "file": "s00_x.mp4", "start_s": 0.0,
                                                           "end_s": 123.0}], "compilations": []})
    monkeypatch.setattr(retake, "snap_trim", lambda cfg, sdir, st, trim: (trim["start_s"], trim["end_s"]))
    base = {"summary": "", "trim": None, "layout": None, "title": None, "description": None, "hashtags": None,
            "thumbnail": None, "unsupported": None, "question": None}
    # the Kevin Langue plan: "end 3 s sooner" of a part, planned as the video's end, inside the closing card
    p = {**base, "trim": {"start_s": 0.0, "end_s": 120.0}}
    words = retake.settle_plan(defaults, sdir, st, {"uploaded": False}, p)
    assert p["trim"] is None and not retake.has_edits(p) and "window" not in p
    assert words == ["Can't do: Not the trim: it would change nothing in the story "
                     "(The end lands in a card (close): it stays whole)."]
    # the same note as a part edit: P03 ends 3 s earlier, the closing card stays
    p = {**base, "story_parts": [{"part": "P03", "start_s": None, "end_s": 112.0, "leave_out": False}]}
    words = retake.settle_plan(defaults, sdir, st, {"uploaded": False}, p)
    assert retake.has_edits(p) and p["window"] == [0.0, 123.0]
    assert words == ["P03 ends 3.0 s earlier in its video", "Runs 2:00 instead of 2:03",
                     "The story is cut again from its parts (one from another site is downloaded again)"]
    cut = []
    monkeypatch.setattr(story_edit, "apply_trim", lambda cfg, sdir, data: cut.append(data))
    monkeypatch.setattr(retake, "rewrite_draft", lambda cfg, path, ch: None)
    retake.trim_story(defaults, sdir, st, 0.0, 123.0, p)
    assert cut[0]["parts"][2]["end"] == 327.0
    # on YouTube already: a story's parts are its cut, and can't change there
    p = {**base, "story_parts": [{"part": "P03", "start_s": None, "end_s": 112.0, "leave_out": False}]}
    retake.settle_plan(defaults, sdir, st, {"uploaded": True}, p)
    assert p["story_parts"] is None and "the cut can't change there" in p["unsupported"]


def test_a_storys_planner_sees_its_pieces(defaults, tmp_path, monkeypatch):
    from clippa import retake
    sdir = trimmed_story(tmp_path, defaults, monkeypatch)
    lines = retake.story_lines(defaults, sdir)
    assert lines[1] == "  0.0-10.0 s card tldr (the short version)"
    assert "  85.0-115.0 s part P03: 'Ch 3', c" in lines and lines[-1] == "  115.0-123.0 s card close (where it stands)"
    assert retake.story_lines(defaults, tmp_path / "none") == []


def test_undo_of_a_part_edit_puts_the_storys_edit_back_when_its_length_barely_moved(defaults, tmp_path, monkeypatch):
    from clippa import retake
    sdir = trimmed_story(tmp_path, defaults, monkeypatch)
    st = {"kind": "segment", "id": "s00", "file": "segments/s00_x.mp4"}
    jsonstate.write(sdir / "segments.json", {"segments": [{"id": "s00", "file": "s00_x.mp4", "start_s": 0.0,
                                                           "end_s": 123.0}], "compilations": []})
    (sdir / "review" / "before").mkdir(parents=True)
    kept = jsonstate.read(sdir / "story.json", {})
    jsonstate.write(sdir / "review" / "before" / "s00.r1.story.json", kept)
    edited = {**kept, "parts": [{**kept["parts"][0], "start": 100.2}, *kept["parts"][1:]]}
    jsonstate.write(sdir / "story.json", edited)   # 0.2 s off P01: the window as it was
    h = {"comment_id": "n1", "summary": "P01 starts later", "plan": {"story_parts": [{"part": "P01"}]},
         "before": {"window": [0.0, 123.0], "story": "review/before/s00.r1.story.json",
                    "thumb": {"key": "segments/s00_x", "entry": {"text": "HAND PICKED"}}, "cover": "review/before/c.jpg"}}
    p, words = retake.undo_plan(sdir, st, h)
    assert p["story_restore"] == "review/before/s00.r1.story.json" and p["window"] == [0.0, 123.0]
    assert retake.has_edits(p) and "The story's edit back as it was" in words
    assert p["cover_restore"]["file"] == "review/before/c.jpg" and "The cover as it was" in words   # Grok on #546
    # a title's retake never touched the edit: a hand edit since stays (Grok on #546)
    p, words = retake.undo_plan(sdir, st, {**h, "plan": {"title": "New"}})
    assert "story_restore" not in p
    jsonstate.write(sdir / "story.json", kept)   # already as it was: nothing to put back
    p, words = retake.undo_plan(sdir, st, h)
    assert "story_restore" not in p


def test_a_part_edit_stands_beside_a_trim_that_is_the_cut_as_it_is(defaults, tmp_path, monkeypatch):
    """Grok on #546: the model keeps the ends it isn't asked about at the current cut."""
    from clippa import retake
    sdir = trimmed_story(tmp_path, defaults, monkeypatch)
    st = {"kind": "segment", "id": "s00", "file": "segments/s00_x.mp4"}
    jsonstate.write(sdir / "segments.json", {"segments": [{"id": "s00", "file": "s00_x.mp4", "start_s": 0.0,
                                                           "end_s": 123.0}], "compilations": []})
    monkeypatch.setattr(retake, "snap_trim", lambda cfg, sdir, st, trim: None)   # within 0.3 s of the cut
    edit = [{"part": "P03", "start_s": None, "end_s": 112.0, "leave_out": False}]
    p = {"summary": "", "trim": {"start_s": 0.0, "end_s": 123.0}, "layout": None, "title": None, "description": None,
         "hashtags": None, "thumbnail": None, "unsupported": None, "question": None, "story_parts": edit}
    words = retake.settle_plan(defaults, sdir, st, {"uploaded": False}, p)
    assert p["trim"] is None and p["story_parts"] == edit and retake.has_edits(p)
    assert words[0] == "P03 ends 3.0 s earlier in its video" and not p["unsupported"]

    def short(cfg, sdir, st, trim):
        raise ClipperError("under 3 s")
    monkeypatch.setattr(retake, "snap_trim", short)
    p = {**p, "trim": {"start_s": 0.0, "end_s": 2.0}, "story_parts": edit, "unsupported": None}
    retake.settle_plan(defaults, sdir, st, {"uploaded": False}, p)
    assert p["story_parts"] == edit and p["unsupported"] == "Not the trim: under 3 s."
    data, words, _ = story_edit.trim_plan(defaults, sdir, 0.0, 123.0,
                                          parts=[{"part": "P03", "start_s": None, "end_s": 114.8, "leave_out": False}])
    assert "within 0.3 s of where it ends now" in words[0]


def test_a_trim_and_a_part_edit_on_one_end_say_where_it_ends_up(defaults, tmp_path, monkeypatch):
    """Grok on #546: one line for the part, from its end as cut, whichever moved it further."""
    sdir = trimmed_story(tmp_path, defaults, monkeypatch)
    # P03 85-115 in the video, 300-330 in its own: a trim to 100 and a part edit to 90
    _, words, _ = story_edit.trim_plan(defaults, sdir, 0.0, 100.0,
                                       parts=[{"part": "P03", "start_s": None, "end_s": 90.0, "leave_out": False}])
    assert "P03 ends 25.0 s earlier in its video" in words and "P03 ends 15.0 s earlier in its video" not in words
    _, words, _ = story_edit.trim_plan(defaults, sdir, 0.0, 100.0,
                                       parts=[{"part": "P03", "start_s": None, "end_s": 112.0, "leave_out": False}])
    assert "P03 ends 15.0 s earlier in its video" in words and "P03 ends 3.0 s earlier in its video" not in words


def test_a_story_summary_whose_seconds_the_edit_doesnt_make_is_dropped(defaults, tmp_path, monkeypatch):
    from clippa import retake
    sdir = trimmed_story(tmp_path, defaults, monkeypatch)
    st = {"kind": "segment", "id": "s00", "file": "segments/s00_x.mp4"}
    jsonstate.write(sdir / "segments.json", {"segments": [{"id": "s00", "file": "s00_x.mp4", "start_s": 0.0,
                                                           "end_s": 123.0}], "compilations": []})
    monkeypatch.setattr(retake, "snap_trim", lambda cfg, sdir, st, trim: (trim["start_s"], trim["end_s"]))
    base = {"layout": None, "title": None, "description": None, "hashtags": None, "thumbnail": None,
            "unsupported": None, "question": None, "story_parts": None}
    # a trim to 110 drops the closing card and 5 s of P03: 13 s shorter, not 3
    p = {**base, "summary": "End 3 s earlier.", "trim": {"start_s": 0.0, "end_s": 110.0}}
    retake.settle_plan(defaults, sdir, st, {"uploaded": False}, p)
    assert p["summary"] == "" and p["summary_dropped"] == "End 3 s earlier."
    p = {**base, "summary": "Shorten P03 by 3 s.", "trim": None,
         "story_parts": [{"part": "P03", "start_s": None, "end_s": 112.0, "leave_out": False}]}
    retake.settle_plan(defaults, sdir, st, {"uploaded": False}, p)
    assert p["summary"] == "Shorten P03 by 3 s."


def test_a_story_plans_window_summary_and_part_times_are_the_cut_it_makes(defaults, tmp_path, monkeypatch):
    """Grok on #546, round 5: a card an end lands in is kept, so the window (the preview's) ends
    on it; a summary's number about an end is that end's; a part's new end is at a word gap."""
    from clippa import retake
    sdir = trimmed_story(tmp_path, defaults, monkeypatch)
    st = {"kind": "segment", "id": "s00", "file": "segments/s00_x.mp4"}
    jsonstate.write(sdir / "segments.json", {"segments": [{"id": "s00", "file": "s00_x.mp4", "start_s": 0.0,
                                                           "end_s": 123.0}], "compilations": []})
    monkeypatch.setattr(retake, "snap_trim", lambda cfg, sdir, st, trim: (trim["start_s"], trim["end_s"]))
    (sdir / "words.jsonl").write_text('{"start": 111.2, "end": 112.4, "word": "word"}\n', encoding="utf-8")
    base = {"layout": None, "title": None, "description": None, "hashtags": None, "thumbnail": None,
            "unsupported": None, "question": None, "summary": ""}
    # the trim's end in the closing card, and P02 left out: the cut still ends on the card
    p = {**base, "trim": {"start_s": 0.0, "end_s": 120.0},
         "story_parts": [{"part": "P02", "start_s": None, "end_s": None, "leave_out": True}]}
    retake.settle_plan(defaults, sdir, st, {"uploaded": False}, p)
    assert p["window"] == [0.0, 123.0]
    # a trim to 110: the card goes and 5 s of P03, so the video ends 13 s earlier and starts as it did
    for summary, kept in (("End 13 s earlier.", True), ("Start 13 s later.", False), ("End 5 s earlier.", False),
                          ("Runs 1:50 instead of 2:03; ends 13 seconds sooner.", True), ("End 13 s later.", False)):
        p = {**base, "summary": summary, "trim": {"start_s": 0.0, "end_s": 110.0}, "story_parts": None}
        retake.settle_plan(defaults, sdir, st, {"uploaded": False}, p)
        assert (p["summary"] == summary) is kept, summary
    # "3 s shorter" asks for 112.0, inside a word (111.2-112.4): it ends at the nearer gap, after it
    p = {**base, "trim": None, "story_parts": [{"part": "P03", "start_s": None, "end_s": 112.0, "leave_out": False}]}
    retake.settle_plan(defaults, sdir, st, {"uploaded": False}, p)
    assert p["story_parts"][0]["end_s"] >= 112.4


def test_a_part_edit_past_the_trim_moves_the_window_too(defaults, tmp_path, monkeypatch):
    """Grok on #546, round 6: a trim to 100 and P03 ending at 90 end the video at 90, not 100."""
    sdir = trimmed_story(tmp_path, defaults, monkeypatch)
    info = {}
    story_edit.trim_plan(defaults, sdir, 0.0, 100.0, info=info,
                         parts=[{"part": "P03", "start_s": None, "end_s": 90.0, "leave_out": False}])
    assert info["window"] == (0.0, 90.0) and info["end"] == 33.0
    info = {}   # the last part left out: the window ends on P02 (its lead-in, the card before P03, goes too)
    story_edit.trim_plan(defaults, sdir, 0.0, 115.0, info=info,
                         parts=[{"part": "P03", "start_s": None, "end_s": None, "leave_out": True}])
    assert info["window"] == (0.0, 80.0)


def test_an_end_in_a_lead_in_card_says_the_card_goes_with_its_part(defaults, tmp_path, monkeypatch):
    """Grok on #546, round 7: P03's lead-in (80-85) is shown only with P03, which starts after 82."""
    sdir = trimmed_story(tmp_path, defaults, monkeypatch)
    info = {}
    data, words, _ = story_edit.trim_plan(defaults, sdir, 0.0, 82.0, info=info)
    assert "The end lands in P03's lead-in card, which goes with P03" in words
    assert not data["parts"][2]["use"] and info["window"] == (0.0, 80.0)


def test_a_two_ended_story_summary_reads_each_numbers_own_way(defaults, tmp_path, monkeypatch):
    from clippa import retake
    info = {"start": 6.0, "end": 3.0, "moves": {}}
    assert retake.story_summary_agrees("Start 6 s later and end 3 s earlier.", info, 123.0, 114.0)
    assert not retake.story_summary_agrees("Start 6 s earlier and end 3 s earlier.", info, 123.0, 114.0)


def test_a_snapped_part_end_stays_inside_the_part(defaults, tmp_path, monkeypatch):
    """Grok on #546, round 8: P03 ends at 115; 114.5 is in a word (114.2-114.8) whose nearer gap,
    114.9, is too close to the part's end to cut: the gap before the word is used."""
    from clippa import retake
    sdir = trimmed_story(tmp_path, defaults, monkeypatch)
    (sdir / "words.jsonl").write_text("".join(
        f'{{"start": {a}, "end": {b}, "word": "w"}}\n' for a, b in ((113.5, 113.9), (114.2, 114.8), (115.0, 115.4))),
        encoding="utf-8")
    out = retake.snap_parts(defaults, sdir, [{"part": "P03", "start_s": None, "end_s": 114.5, "leave_out": False}])
    assert 113.9 <= out[0]["end_s"] <= 114.2
    _, words, _ = story_edit.trim_plan(defaults, sdir, 0.0, 123.0, parts=out)
    assert words[0].startswith("P03 ends ")


def test_a_part_left_out_names_its_lead_in_only_when_it_has_one(defaults, tmp_path, monkeypatch):
    """Grok on #546, round 9."""
    sdir = trimmed_story(tmp_path, defaults, monkeypatch)
    drop = [{"part": "P02", "start_s": None, "end_s": None, "leave_out": True}]
    _, words, _ = story_edit.trim_plan(defaults, sdir, 0.0, 123.0, parts=drop)
    assert words == ["P02 (Ch 2) left out, with its lead-in card"]
    data = jsonstate.read(sdir / "story.json", {})
    data["parts"][1]["lead_in"] = ""   # no card before P02
    jsonstate.write(sdir / "story.json", data)
    _, words, _ = story_edit.trim_plan(defaults, sdir, 0.0, 118.0, parts=drop)
    assert "P02 (Ch 2) left out" in words and not any("lead-in" in w for w in words if w.startswith("P02"))


def test_a_kick_vod_part_carries_what_its_address_is_asked_by(cfg, planned):
    """#559: Kick's list gives no address any more, so the catalog item has none stored. The part
    keeps the channel id and start time the cut asks Kick with; one of our own streams, read from
    disk, carries neither."""
    d = story.story_dir(cfg, planned)
    transcribed(d / "kick-7", "and that is when he said the score was 590 on his own stream", start=300)
    cat = jsonstate.read(d / "catalog.json", {})
    page = "https://kick.com/dsp/videos/01a29110-4f98-7d00-b09b-b9aaf3f9f5e7"
    cat["kick-7"] = {"id": "kick-7", "source": "kick", "url": page, "channel_id": 77,
                     "started_at": "2026-10-30T01:00:00+00:00"}
    save_catalog(d, cat)
    ms = jsonstate.read(d / "moments.json", {})["moments"]
    ms.append({**moment("M04", "kick-7", 300.0, "he said the score was 590", channel="dsp"),
               "source": "kick", "url": page, "subject": d.name})
    jsonstate.write(d / "moments.json", {"moments": ms})
    cfg["story"]["show"] = "kino"
    theirs, ours = story_edit.plan(cfg, planned, claude=EditLLM(["M04", "M02"]))["parts"]
    assert (theirs["channel_id"], theirs["started_at"]) == (77, "2026-10-30T01:00:00+00:00")
    assert "channel_id" not in ours and "started_at" not in ours


def kick_part(**more):
    return {"id": "P01", "source": "kick", "start": 10.0, "end": 40.0, "page": "",
            "url": "https://kick.com/dsp/videos/01a29110-4f98-7d00-b09b-b9aaf3f9f5e7", **more}


def fetched_from(monkeypatch, cfg, tmp_path, part):
    """`story_edit.fetch` with yt-dlp faked: the url it was handed."""
    seen = []

    def run_retrying(cfg, *args, retry_on):
        seen.append(args[-1])
        pathlib.Path(args[args.index("-o") + 1]).write_bytes(b"mp4")
        return subprocess.CompletedProcess(args, 0, "", ""), False

    monkeypatch.setattr(story_edit.ytdl, "run_retrying", run_retrying)
    story_edit.fetch(cfg, part, tmp_path / "P01.src.mp4")
    return seen


def test_two_downloads_of_a_section_share_no_file(cfg, tmp_path, monkeypatch):
    """Both wrote P01.src.dl.mp4. yt-dlp's own pieces go with the temp; the uploader is asked once a try."""
    outs = []

    def run_retrying(cfg, *args, retry_on):
        outs.append(out := pathlib.Path(args[args.index("-o") + 1]))
        out.with_name(out.stem + ".f137.mp4").write_bytes(b"video only")
        with open(args[args.index("--print-to-file") + 2], "a", encoding="utf-8") as f:
            f.write("Phil Fan\n")
        if len(outs) < 3:
            return subprocess.CompletedProcess(args, 1, "", "ERROR: no"), False
        out.write_bytes(b"mp4")
        return subprocess.CompletedProcess(args, 0, "", ""), False
    monkeypatch.setattr(story_edit.ytdl, "run_retrying", run_retrying)
    part = {"id": "P01", "source": "youtube", "url": "https://youtu.be/x", "start": 0, "end": 5}
    for _ in range(2):
        with pytest.raises(ClipperError):
            story_edit.fetch(cfg, part, tmp_path / "P01.src.mp4")
    assert story_edit.fetch(cfg, part, tmp_path / "P01.src.mp4") == "Phil Fan"
    assert len(set(outs)) == 3
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("P01")) == ["P01.channel.txt", "P01.src.mp4"]


def test_overlapping_cuts_read_their_own_labels_and_parts(cfg, tmp_path, monkeypatch):
    """work/concat.txt and the labels had one name: the second cut wrote over what the first's ffmpeg
    was about to read."""
    read, work = [], tmp_path / "work"
    work.mkdir()

    def run(cmd, **kw):
        if len(read) < 2:   # the other cut starts while this one's ffmpeg does
            read.append(None)
            receipts.join([work / f"{len(read)}.mp4"], work / "out.mp4")
        read.append(pathlib.Path(cmd[cmd.index("-i") + 1]).read_text(encoding="utf-8"))
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(receipts.subprocess, "run", run)
    receipts.join([work / "0.mp4"], work / "out.mp4")
    assert [x.split("/")[-1].strip("'\n") for x in read if x] == ["2.mp4", "1.mp4", "0.mp4"]
    assert not list(work.iterdir())


def test_a_kick_section_downloads_from_the_address_kick_gives_now(cfg, tmp_path, monkeypatch):
    """#559: yt-dlp can't read a Kick VOD page, so the cut asks Kick for the playlist."""
    asked = []
    monkeypatch.setattr(kick, "vod_address",
                        lambda name, cid, started, cfg: asked.append((name, cid, started)) or "https://stream/now.m3u8")
    part = kick_part(channel_id=77, started_at="2026-10-30T01:00:00+00:00")
    assert fetched_from(monkeypatch, cfg, tmp_path, part) == ["https://stream/now.m3u8"]
    assert asked == [("P01", 77, "2026-10-30T01:00:00+00:00")]


def test_a_kick_section_with_a_stored_address_downloads_from_it(cfg, tmp_path, monkeypatch):
    """A part planned before Kick's change has the playlist as its url, and asks for nothing."""
    monkeypatch.setattr(kick, "vod_address", lambda *a: pytest.fail("asked Kick"))
    assert fetched_from(monkeypatch, cfg, tmp_path, kick_part(url="https://stream/then.m3u8")) == ["https://stream/then.m3u8"]
