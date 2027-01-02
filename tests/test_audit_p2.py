"""The Astra audit's part 2 fixes (2026-12-13): one test a fix where the logic is cheap to reach."""
import sqlite3
import time

import numpy as np
import pytest

from clippa import (
    atomic,
    doc,
    gold,
    investigate,
    jsonstate,
    kick,
    meta,
    models,
    notify,
    openrouter_budget,
    people,
    perform,
)
from clippa.errors import ClipperError, KeyRejected

# ---------- doc ----------


def test_leaks_finds_a_name_split_into_three_or_more_words():
    hits = doc.leaks([("A-B-C", 1.0)], ["ABC"], set(), 0.85)
    assert hits and hits[0]["exact"] and hits[0]["heard"] == "A B C"
    hits = doc.leaks([(w, float(i)) for i, w in enumerate("he said d o n e then".split())], ["done"], set(), 0.85)
    assert [h["heard"] for h in hits] == ["d o n e"]
    assert doc.leaks([("a", 0.0), ("bc", 1.0), ("d", 2.0)], ["abc"], set(), 0.85)[0]["heard"] == "a bc"


def test_kit_isnt_written_or_printed_when_it_has_a_banned_term(tmp_path, monkeypatch, capsys):
    (tmp_path / "work").mkdir()
    jsonstate.write(tmp_path / "work" / "build.json", {"bought": False})
    monkeypatch.setattr(doc, "load_plan", lambda cfg, slug: (tmp_path, {"disclosures": None}))
    monkeypatch.setattr(doc, "kit_text", lambda plan, b, lines: "a story about Secretname here")
    monkeypatch.setattr(doc, "read_banned", lambda p: (["Secretname"], set()))
    with pytest.raises(ClipperError, match="not written"):
        doc.kit({"doc": {"disclosures": [], "own_voice_disclosures": [], "leak_fuzzy": 0.85}}, "x")
    assert not (tmp_path / "kit.md").exists() and "Secretname" not in capsys.readouterr().out


def test_new_writes_a_title_with_a_backslash_as_valid_toml(defaults, tmp_path):
    defaults["paths"]["documentaries"] = tmp_path
    d = doc.new(defaults, "piece", 'Back\\slash "quoted"')
    import tomllib

    assert tomllib.loads((d / doc.PLAN).read_text(encoding="utf-8"))["title"] == 'Back\\slash "quoted"'


def test_a_bad_plan_value_is_one_clipper_error_naming_its_line():
    with pytest.raises(ClipperError, match=r"line 2: a bad value"):
        doc.parse_plan('title = "x"\n[[seq]]\ncard = "c"\nseconds = "lots"\n')
    with pytest.raises(ClipperError, match="a bad value"):
        doc.parse_plan('[[seq]]\ncard = "c"\nseconds = 2\n[room_tone]\ncredit = "no file"\n')


def test_music_skips_back_to_back_silent_cards():
    b = {"fps": 10, "total": 600, "sections": [], "quiet": [[150, 300], [0, 150]], "audio": []}
    plan = {"music": [{"file": "m", "at": None, "at_s": 0, "tail": False, "credit": ""}], "room_tone": None}
    doc.add_score(b, plan, {"m": 100.0}, {"crossfade_s": 2.0})
    assert [r["record"] for r in b["audio"] if r.get("music")] == [300]


def test_a_long_shot_gets_a_new_label_every_label_max_s(defaults):
    plan = doc.parse_plan('fps = 10\n[[seq]]\nclip = "c"\nreel = "reel"\nfrom = 0\nto = 50\n')
    plan["fps"] = 10
    dc = {**defaults["doc"], "label_max_s": 20.0}
    b = doc.layout(plan, {}, {"reel": 100.0}, dc, {"reel": "lab"})
    assert [(r["record"], r["end"]) for r in b["v2"]] == [(0, 200), (200, 200), (400, 100)]


# ---------- meta ----------


def test_wrap_keeps_both_lines_within_the_width():
    text = " ".join(["abcdef"] * 12)
    lines = meta.wrap(text, 42).split("\n")
    assert len(lines) == 2 and all(len(x) <= 42 for x in lines)
    assert meta.wrap("short", 42) == "short" and meta.wrap("x" * 50, 42) == "x" * 50


def test_srt_minimum_time_stops_at_the_next_cue_and_the_part_end():
    words = [{"start": 1.0, "end": 1.1, "word": "Yes."}, {"start": 1.15, "end": 1.2, "word": "No."}]
    srt = meta.make_srt(words, [(0.0, 1.25, 0.0)], {"srt_line_chars": 42, "srt_max_s": 6})
    assert "00:00:01,000 --> 00:00:01,150" in srt and "00:00:01,150 --> 00:00:01,250" in srt


def test_chapters_are_capped_at_max_chapters():
    class Fake:
        def json_call(self, *a, **k):
            return {"chapters": [{"start_s": 60 * i, "title": f"c{i}"} for i in range(12)]}, {}

    class P:
        def get(self, name):
            return ""

    words = [{"start": 60.0 * i, "end": 60.0 * i + 1, "word": "w", "seg": i} for i in range(12)]
    asset = {"parts": [(0.0, 800.0, 0.0)], "title": "t", "body": ""}
    mc = {"model": "m", "effort": "low", "chapter_min_gap_s": 10, "max_chapters": 8}
    assert len(meta.segment_chapters(asset, words, mc, Fake(), P())) == 8


def test_a_draft_with_the_word_hosts_has_a_problem(tmp_path):
    x = {"kind": "short", "id": "c01", "video": tmp_path / "c01.mp4", "title": "t", "body": "b",
         "parts": [(0.0, 10.0, 0.0)]}
    g = {"hashtags": [], "lead": "The hosts react", "body": "", "title": "Fine title", "tags": [], "playlist": ""}
    out = meta.draft(x, g, [], "", "", {"model": "m", "prompt_version": "v1"})
    assert any("hosts" in p and "lead" in p for p in out["problems"])
    g["lead"] = "Andy reacts"
    assert meta.draft(x, g, [], "", "", {"model": "m", "prompt_version": "v1"})["problems"] == []


# ---------- investigate ----------


def words_of(text: str) -> list[dict]:
    return [{"start": float(i), "word": w} for i, w in enumerate(text.split())]


def test_locate_refuses_swapped_amounts():
    ws = investigate.Words(words_of("I paid ten dollars and he paid twenty dollars"))
    assert investigate.locate(ws, "I paid ten dollars and he paid twenty dollars") == 0
    assert investigate.locate(ws, "I paid twenty dollars and he paid ten dollars") is None


def test_a_refused_chunk_leaves_the_item_unread(defaults, tmp_path, monkeypatch):
    monkeypatch.setattr(investigate, "subject_dir", lambda cfg, s: tmp_path)
    (tmp_path / "v1").mkdir()
    jsonstate.write(tmp_path / "v1" / "transcript.json", {"segments": [{"start": 0, "end": 5, "text": "hi there"}]})

    class Fake:
        def json_call(self, *a, **k):
            return None, {}

    class B:
        def reserve(self, x):
            pass

        def release(self, x):
            pass

    it = {"id": "v1", "title": "t", "channel": "c", "date": "2026-01-01", "duration_s": 5, "url": "u", "source": "s"}
    rec = investigate.item_facts(defaults, "jer", it, Fake(), "", B())
    assert rec["refused"] == 1 and rec["key"] is None


def test_a_stopped_facts_run_keeps_the_floor_for_the_next_new_run(defaults, tmp_path, monkeypatch):
    monkeypatch.setattr(investigate, "inv_dir", lambda cfg, s: tmp_path)
    (tmp_path / "facts").mkdir()
    jsonstate.write(tmp_path / "facts" / "new.json", {})
    every = [{"id": "new", "date": "2026-11-01"}, {"id": "old", "date": "2026-01-01"}]
    defaults["investigate"]["since_days"] = 0
    assert investigate.facts_floor(defaults, "s", None, True, every) == "2026-11-01"
    investigate.log_run(tmp_path, {"step": "facts", "floor": None, "stopped": "over budget"})
    assert investigate.facts_floor(defaults, "s", None, True, every) is None    # resume where it started
    investigate.log_run(tmp_path, {"step": "facts", "floor": None, "stopped": ""})
    assert investigate.facts_floor(defaults, "s", None, True, every) == "2026-11-01"


def test_a_failed_index_search_claims_nothing(defaults, monkeypatch):
    from clippa import archive_index

    class Db:
        def close(self):
            pass

    def broken(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(archive_index, "open_index", lambda cfg, s: Db())
    monkeypatch.setattr(archive_index, "hits", broken)
    c = {"kind": "dropped", "key": "e:someone", "why": "gone quiet", "facts": [{"date": "2026-01-01"}]}
    out = investigate.still_silent(defaults, "jer", [c])
    assert out == [c] and "not in any later transcript" not in c["why"]


def test_a_rejected_key_stops_facts_and_is_raised(defaults, tmp_path, monkeypatch):
    monkeypatch.setattr(investigate, "inv_dir", lambda cfg, s: tmp_path)
    todo = [{"id": f"v{i}", "date": "2026-01-01", "duration_s": 60, "channel": "c"} for i in range(3)]
    monkeypatch.setattr(investigate, "facts_todo", lambda *a, **k: (todo, 0))
    monkeypatch.setattr(investigate, "facts_estimate", lambda *a: (0, 0, 0.0))

    class C:
        cost = 0.0

    class P:
        vars: dict = {}

        def get(self, name):
            return ""

    monkeypatch.setattr(investigate, "llm_setup", lambda cfg, m: (C(), P()))

    def refuse(*a):
        raise KeyRejected("key refused")

    monkeypatch.setattr(investigate, "item_facts", refuse)
    with pytest.raises(KeyRejected):
        investigate.run_facts(defaults, "jer")
    assert jsonstate.read(tmp_path / "runs.json")[-1]["stopped"] == "key refused"


# ---------- gold, models ----------


def test_gold_keep_right_doesnt_credit_a_failed_call():
    g = [{"stream": "s", "id": "a", "label": "no_clip"}, {"stream": "s", "id": "b", "label": "no_clip"}]
    assert gold.score(g, {("s", "a"): "no_clip"})["keep_right"] == 1


def test_the_cover_check_model_needs_vision():
    assert "vision" in models.NEEDS["review.check_model"]


# ---------- perform ----------


def test_the_last_piece_is_never_under_min_piece_s():
    pc = {"max_piece_s": 15, "min_piece_s": 3}
    assert perform.cut_points([], 16.0, pc) == [0.0, 13.0, 16.0]


def test_take_detection_finds_the_read_and_not_unrelated_sound():
    rng = np.random.default_rng(1)
    read = rng.normal(size=perform.SR).astype(np.float32)
    rec = rng.normal(size=perform.SR * 4).astype(np.float32) * 0.3
    rec[perform.SR:2 * perform.SR] += read
    takes = perform.find_takes(rec, read)
    assert len(takes) == 1 and abs(takes[0][0] - 1.0) < 0.01 and takes[0][1] > 0.5
    other = rng.normal(size=perform.SR * 4).astype(np.float32)
    assert perform.find_takes(other, read) == []


def test_a_new_prepare_moves_the_old_renders_aside(tmp_path):
    (tmp_path / "render1.mp4").write_bytes(b"x")
    (live := atomic.beside(tmp_path / "render2.mp4", ".mp4")).write_bytes(b"a lip-sync still writing")
    old = {"recording": "r", "read": "a", "take_start": 1.0, "pieces": [{"start": 0, "end": 5}]}
    perform.set_aside_renders(tmp_path, old, old)
    assert (tmp_path / "render1.mp4").exists()
    perform.set_aside_renders(tmp_path, old, {**old, "take_start": 9.0})
    assert not (tmp_path / "render1.mp4").exists()
    assert list((tmp_path / "old-renders").glob("*/render1.mp4")) and live.exists()


# ---------- people ----------


@pytest.fixture
def pcfg(defaults, tmp_path):
    p = tmp_path / "streamers.json"
    p.write_text('{"streamers": [{"name": "Phil (Collins)", "slug": "pc", "channels": {"youtube": "@philc"}}]}',
                 encoding="utf-8")
    defaults["paths"].update(streamers=p, archive=tmp_path / "archive")
    defaults["thumbnail"]["photos"] = str(tmp_path / "photos")
    return defaults


def test_an_older_list_folds_into_the_whole_name_not_the_first_phil(pcfg):
    jsonstate.write(people.path(pcfg), {"people": {"phil-burnell": {"name": "Phil (Burnell)"},
                                                  "phil-collins": {"name": "Phil (Collins)"}}})
    got = people.load(pcfg)
    assert got["phil-collins"]["channels"].get("youtube") == ["@philc"]
    assert not got["phil-burnell"]["channels"].get("youtube")


def test_an_unchannelled_list_channel_stays_off(pcfg):
    pid = people.set_person(pcfg, "Phil (Collins)", unchannels=["youtube=@philc"])
    assert not people.load(pcfg)[pid]["channels"].get("youtube")
    people.set_person(pcfg, pid, channels=["youtube=@philc"])    # added again by hand: back on
    assert people.load(pcfg)[pid]["channels"]["youtube"] == ["@philc"]


# ---------- notify, kick, openrouter_budget ----------


def test_a_passing_discord_error_keeps_the_thread(defaults, tmp_path):
    jsonstate.write(tmp_path / "meta.json", {})
    defaults["discord"]["review_channel_id"] = "1"
    dstate = {"thread_id": "9", "channel_id": "1", "messages": {"c01": {"id": "m"}}}

    def api(method, path, *a, **k):
        raise ClipperError("Discord GET: 503")

    with pytest.raises(ClipperError, match="503"):
        notify.stream_thread(api, defaults, tmp_path, dstate, [])
    assert dstate["messages"] == {"c01": {"id": "m"}}


def test_a_429_pauses_a_request_that_already_had_its_slot(monkeypatch):
    lim = kick.RateLimiter(100.0)
    real = time.sleep
    calls = []

    def sleep(s):
        if not calls:
            lim.throttled(0.15)     # another thread's 429 while this one waits its turn
        calls.append(s)
        real(s)

    monkeypatch.setattr(kick.time, "sleep", sleep)
    t0 = time.monotonic()
    lim.wait()
    assert time.monotonic() - t0 >= 0.14


def test_a_fractional_warning_percent_is_refused():
    assert openrouter_budget.parse_warn(75) == 75 and openrouter_budget.parse_warn("80") == 80
    with pytest.raises(ClipperError):
        openrouter_budget.parse_warn(75.9)
    assert openrouter_budget.parse_warn(75.0) == 75


def test_publish_with_nothing_new_still_posts_an_owed_resplit_notice(defaults, tmp_path, monkeypatch):
    from clippa import review

    defaults["discord"]["enabled"] = True
    monkeypatch.setattr(notify, "for_stream", lambda cfg, d: cfg)
    monkeypatch.setattr(review, "publish", lambda *a, **k: [])
    posted = []
    monkeypatch.setattr(notify, "post", lambda d, cfg, **k: posted.append(k))
    notify.publish_and_post(tmp_path, defaults)
    assert posted == []
    jsonstate.write(tmp_path / "segments.json", {"segments": [{"id": "s01", "resplit": True}]})
    notify.publish_and_post(tmp_path, defaults)
    assert posted == [{"cards": False}]


def test_doctor_takes_schedule_beside_the_streams_folder(defaults, tmp_path):
    from clippa import doctor

    cfg = {**defaults, "serve": {"url": "http://nas:8765/"},
           "paths": {**defaults["paths"], "streams": tmp_path / "streams", "schedule": tmp_path / "schedule.json",
                     "news": tmp_path / "news"}}
    assert [r[0] for r in doctor.collect(doctor.check_shared_with_serve, cfg)] == ["OK", "OK"]
