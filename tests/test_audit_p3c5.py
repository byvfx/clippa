"""The 2026-12-13 audit's fixes in receipts, story, swarm, songs, transcript, setup, usage, signals
and review (part 3, findings 92-124)."""
import os
import subprocess
import time

import pytest
import test_story
import test_story_edit
from test_story import FakeLLM

from clippa import (
    jsonstate,
    media,
    meta,
    receipts,
    review,
    setup,
    signals,
    songs,
    story,
    story_edit,
    swarm,
    usage,
)
from clippa.errors import ClipperError
from clippa.transcript import transcript_lines

cfg = test_story_edit.cfg          # the story-edit fixtures, by these names
planned = test_story_edit.planned
story_cfg = test_story.cfg


# ---------- receipts (#92, #121) ----------

def test_drawtext_draws_a_percent_sign_as_it_is(tmp_path):
    f = receipts.drawtext(tmp_path / "f.ttf", tmp_path / "t.txt", 40, "white", "0", "0", ":line_spacing=14")
    assert ":expansion=none" in f and f.endswith(":line_spacing=14")


def test_a_failed_ffmpeg_is_one_clipper_error_line(monkeypatch):
    def run(*a, **k):
        return subprocess.CompletedProcess(a, 1, "", "frame=1\nconfig blah\n[Parsed_drawtext_0] Stray % near 'x'\n")

    monkeypatch.setattr(receipts.subprocess, "run", run)
    with pytest.raises(ClipperError) as e:
        receipts.ffmpeg("-i", "x")
    assert str(e.value) == "ffmpeg: [Parsed_drawtext_0] Stray % near 'x'"
    monkeypatch.setattr(receipts.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 2**32 - 22, "", ""))
    with pytest.raises(ClipperError, match="ffmpeg: exit -22"):
        receipts.ffmpeg("-i", "x")


def test_a_bad_wav_and_another_episodes_playlist_are_clipper_errors(tmp_path):
    p = tmp_path / "a.wav"
    p.write_bytes(b"not a wav at all")
    with pytest.raises(ClipperError, match="is not a wav file"):
        signals.wav_int16(p)

    class Playlists:
        get_playlist_by_name = staticmethod(lambda proj, name: {"id": "pl", "episode_id": "other"})

    class Gazu:
        playlist = Playlists

    with pytest.raises(ClipperError, match="belongs to another episode"):
        review.ensure_playlist(Gazu, {}, {"id": "ep", "name": "E1"}, "Clips", "shot", [])


# ---------- story cut --force (#94) ----------

def test_story_cut_force_redoes_meta_and_thumbs(cfg, planned, monkeypatch):
    cfg["story"].update(show="kino", narrate=False)
    story_edit.plan(cfg, planned, claude=test_story_edit.EditLLM(["M01", "M03"]))

    def fake_clip(cfg, idir, r, src, fonts, bug, bleeper, dst, label="THEN: ", seek=False):
        dst.write_bytes(b"x")
        return 0

    monkeypatch.setattr(receipts, "clip", fake_clip)
    monkeypatch.setattr(receipts, "first_font", lambda paths: test_story_edit.ROOT)
    monkeypatch.setattr(receipts, "join", lambda parts, lst, dst: dst.write_bytes(b"v"))
    monkeypatch.setattr(story_edit, "fetch", lambda cfg, p, dst: dst.write_bytes(b"s") and "Phil Fan")
    monkeypatch.setattr(media, "duration", lambda p: 20.0)
    calls = []
    monkeypatch.setattr(meta, "run", lambda sdir, cfg, missing=False: calls.append(("meta", missing)))
    from clippa import thumbs
    monkeypatch.setattr(thumbs, "run", lambda sdir, cfg, force=False, missing=False:
                        calls.append(("thumbs", force, missing)))
    monkeypatch.setattr(review, "publish", lambda sdir, cfg, force=False, only=None: None)
    story_edit.cut(cfg, planned)
    calls.clear()
    story_edit.cut(cfg, planned)                # unchanged: only what's missing
    assert calls == [("meta", True), ("thumbs", False, True)]
    calls.clear()
    story_edit.cut(cfg, planned, force=True)    # --force: both again
    assert calls == [("meta", False), ("thumbs", True, False)]


# ---------- story run (#98, #99) ----------

def test_a_swarm_cut_short_by_a_limit_stops_the_story_and_isnt_done(story_cfg, monkeypatch):
    slug = story.new(story_cfg, "Jer banned from Kick", since="2026-10-28")
    d = story.story_dir(story_cfg, slug)

    def cut_short(cfg, b, d, claude):
        jsonstate.write(d / "swarm.json", {"runs": [{"usd": 0, "limit": "key limit reached"}], "findings": []})
        return {"findings": [], "limit": "key limit reached"}

    monkeypatch.setattr(story, "run_swarm", cut_short)
    with pytest.raises(ClipperError, match="OpenRouter limit cut the search short"):
        story.run(story_cfg, slug, claude=FakeLLM())
    assert not story.done(d, "swarm") and not (d / "triage.json").exists()
    jsonstate.write(d / "swarm.json", {"runs": [{"limit": "x"}, {"usd": 0}], "findings": []})
    assert story.done(d, "swarm")             # the next run finished it


def test_a_step_is_done_only_when_made_after_its_input(tmp_path):
    jsonstate.write(tmp_path / "moments.json", {"moments": []})
    jsonstate.write(tmp_path / "dossier.json", {})
    old = time.time() - 60
    os.utime(tmp_path / "dossier.json", (old, old))
    assert not story.done(tmp_path, "dossier")   # find ran again (--from find) and dossier failed
    os.utime(tmp_path / "moments.json", (old - 60, old - 60))
    assert story.done(tmp_path, "dossier")
    assert not story.done(tmp_path, "triage")
    jsonstate.write(tmp_path / "triage.json", {})  # no swarm.json: nothing to be older than
    assert story.done(tmp_path, "triage")


# ---------- swarm (#100, #101) ----------

def test_merge_fills_what_the_first_sighting_lacked():
    found = {}
    url = "https://kick.com/dsp/videos/0b7e4c2a-1111-2222-3333-444455556666"
    swarm.merge(found, "t1", {"url": url, "title": "a VOD", "source": "web"}, "maybe", "an article")
    swarm.merge(found, "t2", {"url": url, "title": "other", "id": "vid", "m3u8": "https://x/m.m3u8",
                              "source": "kick"}, "strong", "the VOD")
    f = next(iter(found.values()))
    assert (f["id"], f["m3u8"], f["title"], f["source"]) == ("vid", "https://x/m.m3u8", "a VOD", "web")
    assert f["found_by"] == ["t1", "t2"] and f["relevance"] == "strong"


def test_every_dated_source_is_held_to_the_window(defaults, monkeypatch):
    from clippa import investigate

    rows = [{"url": "a", "date": "2026-01-01"}, {"url": "b", "date": "2026-11-02"},
            {"url": "c", "date": ""}, {"url": "d", "date": "3 days ago"}]
    monkeypatch.setattr(investigate, "reddit_search", lambda cfg, q, n: rows)
    monkeypatch.setattr(investigate, "brave_search", lambda cfg, q, n, kind: rows)
    monkeypatch.setattr(investigate, "our_streams", lambda cfg, terms, n: rows)
    tools = swarm.default_tools(defaults, since="2026-10-28", before="2026-12-01")
    for kind in ("reddit_search", "web_search", "our_streams"):
        assert [r["url"] for r in tools[kind]("jer", 10)] == ["b", "c", "d"], kind


# ---------- songs (#107) ----------

def test_two_unnamed_songs_of_one_label_stay_two():
    a = {"id": "r0001", "label": "Some Publisher"}
    b = {"id": "r0002", "label": "Some Publisher"}
    assert songs.name(a) != songs.name(b)
    assert songs.name(a) == "an unnamed song (Some Publisher, r0001)"
    assert songs.name({"ref": "r0003"}) == "an unnamed song (r0003)"
    assert songs.name({"ref": "r0003", "label": "L", "id": "x"}) == "an unnamed song (L, r0003)"


# ---------- transcript (#112) ----------

def test_a_word_ending_at_the_boundary_is_in_one_block_only():
    words = [{"word": "one", "start": 9.0, "end": 10.0, "seg": 0}, {"word": "two", "start": 10.0, "end": 11.0, "seg": 1},
             {"word": "dot", "start": 10.0, "end": 10.0, "seg": 2}]
    assert transcript_lines(words, 0, 10) == ["[9.0] one"]
    assert transcript_lines(words, 10, 20) == ["[10.0] two", "[10.0] dot"]


# ---------- setup (#115) ----------

def test_setup_state_is_written_through_jsonstate(tmp_path, monkeypatch):
    p = tmp_path / "setup.json"
    monkeypatch.setattr(setup, "state_path", lambda cfg: p)
    wrote = []
    real = jsonstate.write
    monkeypatch.setattr(jsonstate, "write", lambda path, data, indent=2: (wrote.append(path), real(path, data, indent)))
    setup.save_state({}, {"done": {"roles": "x"}})
    assert wrote == [p] and setup.load_state({})["done"] == {"roles": "x"}


# ---------- usage (#124) ----------

def test_usage_cache_is_keyed_by_day(defaults, monkeypatch):
    keys = []
    monkeypatch.setattr(usage, "throttled", lambda key, build: keys.append(key) or {})
    monkeypatch.setattr(usage, "logged", lambda cfg, month: {})
    s = usage.status(defaults)
    day = s["at"][:10]
    assert keys == [f"claude:{day}", f"openrouter:{day}"] and s["month"] == day[:7]
