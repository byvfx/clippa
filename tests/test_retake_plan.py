"""#306: a retake note makes a plan that waits for a yes; Apply makes it, Change it plans again
in the same conversation, Cancel drops it, and a Kitsu reply does any of the three."""
import pytest

from clippa import actions, jsonstate, llm, retake
from clippa.errors import ClipperError

MISSED_NOTES = retake.missed_notes
KEEP_BEFORE = retake.keep_before

KEY = "c03_t12"
ST = {"kind": "pick", "id": "t12", "file": "clips/03_t12_x.mp4", "task_id": "task"}
ROW = {"short": "kick-1/c03", "title": "Old title", "uploaded": False}
PLAN = {"summary": "Start 6 s later.", "trim": {"start_s": 106.0, "end_s": 160.0}, "layout": None,
        "title": None, "description": None, "hashtags": None, "thumbnail": None, "unsupported": None,
        "question": None}


@pytest.fixture
def stream(defaults, tmp_path, monkeypatch):
    sdir = tmp_path / "streams" / "kick-1"
    sdir.mkdir(parents=True)
    defaults["paths"]["streams"] = sdir.parent
    jsonstate.write(sdir / "review_state.json", {KEY: ST})
    jsonstate.write(sdir / "candidates.json", {"pass_a": [{"id": "t12", "in_s": 100.0, "out_s": 160.0}]})
    monkeypatch.setattr(actions, "describe", lambda cfg, sdir, *a, **k: {KEY: dict(ROW)})
    monkeypatch.setattr(retake, "snap_trim", lambda cfg, sdir, st, trim: (trim["start_s"], trim["end_s"]))
    monkeypatch.setattr(retake, "keep_before", lambda *a: {})
    monkeypatch.setattr(retake, "missed_notes", lambda *a: [])
    seen = {"notes": [], "discord": [], "plans": [], "applied": [], "published": []}
    monkeypatch.setattr(retake, "_kitsu_note", lambda cfg, sdir, key, text: seen["notes"].append(text))
    monkeypatch.setattr(retake, "discord_message",
                        lambda cfg, sdir, text, components=None, files=None: seen["discord"].append((text, components)))

    def plan(cfg, sdir, key, st, row, note, talk=None):
        seen["plans"].append((note, talk))
        return dict(PLAN), 0.02
    monkeypatch.setattr(retake, "plan", plan)

    def apply(cfg, sdir, key, st, p, who, rename_live=False):
        seen["applied"].append((p.get("window"), who, rename_live))
        return ["cut 100.0-160.0 s -> 106.0-160.0 s (54 s)"], [key]
    monkeypatch.setattr(retake, "apply", apply)
    monkeypatch.setattr(retake, "publish_retake", lambda cfg, sdir, key, entry: seen["published"].append(key))
    return defaults, sdir, seen


def entries(sdir):
    return jsonstate.read(sdir / "retakes.json", {})[KEY]


def test_a_note_makes_a_plan_and_changes_nothing(stream):
    cfg, sdir, seen = stream
    h = retake.process(cfg, sdir, KEY, "start later", "n1")
    assert h["result"] == "proposed" and seen["applied"] == [] and seen["published"] == []
    assert h["plan"]["window"] == [106.0, 160.0]   # what apply will cut, snapped at plan time
    assert h["words"][0].startswith("Starts 6.0 s later")
    assert "waiting for a yes" in seen["notes"][0]
    _, components = seen["discord"][0]
    tag = retake.plan_tag(h)
    assert [c["custom_id"] for c in components[0]["components"]] == [
        f"clippa:rtapply:kick-1/c03~{tag}", f"clippa:rtchange:kick-1/c03~{tag}", f"clippa:rtcancel:kick-1/c03~{tag}"]
    assert retake.pending(cfg) == []   # the note is handled: not planned again


def test_apply_makes_the_stored_plan_without_a_second_model_call(stream):
    cfg, sdir, seen = stream
    retake.process(cfg, sdir, KEY, "start later", "n1")
    assert retake.answer(cfg, sdir, KEY, "apply", "Brandon")["result"] == "go"
    with pytest.raises(ClipperError, match="no retake plan is waiting"):
        retake.answer(cfg, sdir, KEY, "apply", "Brandon")   # once
    retake.run(cfg, sync=False)
    assert len(seen["plans"]) == 1
    assert seen["applied"] == [([106.0, 160.0], "Brandon", True)]   # a title would rename a live video
    assert entries(sdir)[0]["result"] == "applied" and seen["published"] == [KEY]


def test_change_it_plans_again_with_the_conversation(stream):
    cfg, sdir, seen = stream
    retake.process(cfg, sdir, KEY, "start later", "n1")
    with pytest.raises(ClipperError, match="say what"):
        retake.answer(cfg, sdir, KEY, "change", "Brandon", "  ")
    assert retake.answer(cfg, sdir, KEY, "change", "Brandon", "no, the cover")["result"] == "replan"
    retake.run(cfg, sync=False)
    note, talk = seen["plans"][-1]
    assert note == "start later" and talk[0]["text"] == "no, the cover" and talk[0]["summary"] == "Start 6 s later."
    h = entries(sdir)[0]
    assert h["result"] == "proposed" and h["cost_usd"] == 0.04 and seen["applied"] == []
    assert "round 2" in seen["notes"][-1]


def test_an_answer_on_an_older_round_is_refused(stream):
    """Copilot on #488: Apply on the first plan's message, after it was planned again."""
    cfg, sdir, seen = stream
    first = retake.plan_tag(retake.process(cfg, sdir, KEY, "start later", "n1"))
    retake.answer(cfg, sdir, KEY, "change", "Brandon", "no, the cover", tag=first)
    retake.run(cfg, sync=False)
    with pytest.raises(ClipperError, match="has changed since"):
        retake.answer(cfg, sdir, KEY, "apply", "Brandon", tag=first)
    assert retake.answer(cfg, sdir, KEY, "apply", "Brandon", tag=retake.plan_tag(entries(sdir)[0]))["result"] == "go"


def test_cancel_drops_the_plan(stream):
    cfg, sdir, seen = stream
    retake.process(cfg, sdir, KEY, "start later", "n1")
    assert retake.answer(cfg, sdir, KEY, "cancel", "Brandon")["result"] == "cancelled"
    assert "cancelled by Brandon" in seen["notes"][-1]
    assert retake.answered(cfg) == [] and retake.waiting(sdir, KEY) is None


def test_a_plan_that_only_asks_cannot_be_applied(stream, monkeypatch):
    cfg, sdir, seen = stream
    monkeypatch.setattr(retake, "plan", lambda *a, **k: (
        {**PLAN, "trim": None, "question": "The cover or the length?"}, 0.02))
    h = retake.process(cfg, sdir, KEY, "single issue", "n1")
    assert h["words"] == ["Question: The cover or the length?"]
    # #540: answered, not changed: an Answer button, and the question leads the note and the message
    assert [c["custom_id"].split(":")[1] for c in seen["discord"][0][1][0]["components"]] == ["rtanswer", "rtcancel"]
    assert [c["label"] for c in seen["discord"][0][1][0]["components"]] == ["Answer", "Cancel"]
    note = seen["notes"][0]
    assert "waiting for a yes: It asks: The cover or the length?" in note and "reply here with your answer" in note
    assert "Question:" not in note and "It asks: The cover or the length?" in seen["discord"][0][0]
    with pytest.raises(ClipperError, match="changes nothing"):
        retake.answer(cfg, sdir, KEY, "apply", "Brandon")


def test_a_kitsu_reply_applies_changes_or_cancels(stream):
    cfg, sdir, seen = stream
    retake.process(cfg, sdir, KEY, "start later", "n1")
    jsonstate.write(sdir / "review.json", {KEY: {"decision": "changes_requested", "comment": "Yes, do it!",
                                                 "comment_id": "n2"}})
    assert [k for _, k, _ in retake.pending(cfg)] == [KEY]
    retake.run(cfg, sync=False)
    assert seen["applied"] and entries(sdir)[0]["result"] == "applied"
    assert entries(sdir)[0]["reply_ids"] == ["n2"] and retake.pending(cfg) == []

    retake.process(cfg, sdir, KEY, "end earlier", "n3")
    retake.process(cfg, sdir, KEY, "and keep the laugh", "n4")   # a reply that changes it
    h = entries(sdir)[-1]
    assert h["result"] == "proposed" and h["talk"][0]["text"] == "and keep the laugh" and h["talk"][0]["who"] == "Kitsu"
    retake.process(cfg, sdir, KEY, "cancel", "n5")
    assert entries(sdir)[-1]["result"] == "cancelled"


def test_confirm_off_applies_straight_away(stream):
    cfg, sdir, seen = stream
    cfg["retake"]["confirm"] = False
    h = retake.process(cfg, sdir, KEY, "start later", "n1")
    assert h["result"] == "applied" and seen["applied"] == [([106.0, 160.0], "clippa retake", False)]
    assert seen["notes"] == []


def test_a_video_on_youtube_keeps_its_cut_in_the_plan(stream, monkeypatch):
    cfg, sdir, _ = stream
    p = {**PLAN, "title": "New title", "thumbnail": {"redo": True, "guidance": "Jer", "text": None}}
    words = retake.settle_plan(cfg, sdir, ST, {**ROW, "uploaded": True}, p)
    assert p["trim"] is None and p["thumbnail"] is None and p["title"] == "New title"
    assert words[0] == "Title: New title (renames the video on YouTube)"
    assert "the cut and the cover can't change there" in words[-1]


def test_the_plan_says_where_snapping_moved_the_cut(stream, monkeypatch):
    cfg, sdir, _ = stream
    monkeypatch.setattr(retake, "snap_trim", lambda *a: (108.3, 160.0))
    p = dict(PLAN, trim={"start_s": 110.0, "end_s": 160.0})
    assert retake.settle_plan(cfg, sdir, ST, ROW, p) == [
        "Starts 8.3 s later (at 1:48 in the stream)",
        "Runs 0:52 instead of 1:00; starts 1.7 s earlier than asked, at the nearest clean cut between words"]
    monkeypatch.setattr(retake, "snap_trim", lambda *a: (109.6, 160.0))   # under a second off: no number
    p = dict(PLAN, trim={"start_s": 110.0, "end_s": 160.0})
    assert retake.settle_plan(cfg, sdir, ST, ROW, p)[-1] == "Runs 0:50 instead of 1:00; moved to the nearest clean cut, between words"
    monkeypatch.setattr(retake, "snap_trim", lambda *a: None)   # what it already is
    p = dict(PLAN)
    assert retake.settle_plan(cfg, sdir, ST, ROW, p) == [] and p["trim"] is None


def test_a_segment_trim_names_the_compilations_that_keep_their_cut(tmp_path):
    jsonstate.write(tmp_path / "segments.json", {"segments": [], "compilations": [
        {"file": "c1.mp4", "segments": ["s01", "s02"]}, {"file": "c2.mp4", "segments": ["s03"]}]})
    assert retake.kept_by(tmp_path, {"kind": "segment", "id": "s01"}) == ["comp-c1"]
    assert retake.kept_by(tmp_path, {"kind": "pick", "id": "t1"}) == []


def test_the_planner_gets_the_conversation(defaults, tmp_path, monkeypatch):
    sent = {}

    class Fake:
        cost = 0.01

        def __init__(self, cfg):
            pass

        def json_call(self, model, system, user, schema, effort):
            sent["user"], sent["schema"] = user, schema
            return dict(PLAN), {}
    monkeypatch.setattr(llm, "Claude", Fake)
    monkeypatch.setattr(retake, "context", lambda *a: "CONTEXT")
    talk = [{"who": "Brandon", "text": "no, the cover", "summary": "Start 6 s later.", "words": ["Starts 6.0 s later"]}]
    retake.plan(defaults, tmp_path, KEY, ST, ROW, "start later", talk)
    assert sent["user"].index("start later") < sent["user"].index("Your plan:\n- Start 6 s later.\n- Starts 6.0 s later") \
        < sent["user"].index("Reviewer's reply:\nno, the cover") < sent["user"].index("Plan again")
    assert "count it from the current cut" in sent["user"]   # #507: a correction's seconds are exact
    assert "question" in sent["schema"]["required"]


def test_a_yes_to_a_question_answers_it(stream, monkeypatch):
    cfg, sdir, seen = stream
    monkeypatch.setattr(retake, "plan", lambda *a, **k: (
        {**PLAN, "trim": None, "question": "Start on the laugh?"}, 0.02))
    retake.process(cfg, sdir, KEY, "start later", "n1")
    h = retake.process(cfg, sdir, KEY, "yes", "n2")
    assert h["talk"][0]["text"] == "yes" and h["result"] == "proposed" and seen["applied"] == []


def test_a_plan_that_cannot_be_settled_is_handled_once(stream, monkeypatch):
    cfg, sdir, seen = stream
    monkeypatch.setattr(retake, "settle_plan", lambda *a: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        retake.process(cfg, sdir, KEY, "start later", "n1")
    assert entries(sdir)[0]["result"] == "error"
    jsonstate.write(sdir / "review.json", {KEY: {"decision": "changes_requested", "comment": "start later",
                                                 "comment_id": "n1"}})
    assert retake.pending(cfg) == []


def test_a_gone_pick_is_a_cant_do_not_a_crash(stream, monkeypatch):
    cfg, sdir, _ = stream
    monkeypatch.setattr(retake, "window", lambda *a: next(iter([])))
    p = dict(PLAN)
    words = retake.settle_plan(cfg, sdir, ST, ROW, p)
    assert p["trim"] is None and words[-1].startswith("Can't do: Not the trim")


def test_an_end_kept_as_it_was_is_not_called_snapped(stream, monkeypatch):
    cfg, sdir, _ = stream
    p = dict(PLAN, trim={"start_s": 106.0, "end_s": 159.6})
    monkeypatch.setattr(retake, "snap_trim", lambda *a: (106.0, 160.0))
    assert retake.settle_plan(cfg, sdir, ST, ROW, p)[-1] == "Runs 0:54 instead of 1:00"


def test_compilation_chapters_follow_its_own_parts(defaults, tmp_path, monkeypatch):
    """A part trimmed 10 s later: its segment's chapters move 10 s earlier, and one now before
    the part's start is gone."""
    jsonstate.write(tmp_path / "segments.json", {"segments": [
        {"id": "s1", "file": "s1_a.mp4", "start_s": 100.0}, {"id": "s2", "file": "s2_b.mp4", "start_s": 300.0}]})
    for d in ("segments", "metadata/segments", "compilations"):
        (tmp_path / d).mkdir(parents=True)
    jsonstate.write(tmp_path / "segments" / "s1_a.json", {"cut_start_s": 98.0})
    jsonstate.write(tmp_path / "segments" / "s2_b.json", {"cut_start_s": 299.0})
    jsonstate.write(tmp_path / "metadata" / "segments" / "s1_a.json", {"chapters": [
        {"t": 0, "title": "intro"}, {"t": 5, "title": "gone"}, {"t": 40, "title": "a1"}]})
    jsonstate.write(tmp_path / "metadata" / "segments" / "s2_b.json", {"chapters": [
        {"t": 0, "title": "intro"}, {"t": 31, "title": "b1"}]})
    jsonstate.write(tmp_path / "compilations" / "x.json", {
        "chapters": [{"start_s": 0.0, "id": "s1", "title": "A"}, {"start_s": 91.5, "id": "s2", "title": "B"}],
        "parts": [[108.5, 200.0, 0.0], [299.0, 380.0, 91.5]]})
    got = {}
    monkeypatch.setattr(retake, "rewrite_draft", lambda cfg, path, ch: got.update(path=path.name, ch=ch))
    retake.comp_chapters(defaults, tmp_path, {"file": "x.mp4"})
    assert got["ch"] == [{"t": 0.0, "title": "A"}, {"t": 29.5, "title": "a1"},
                         {"t": 91.5, "title": "B"}, {"t": 122.5, "title": "b1"}]


# ---------- #306: Undo puts back what the last retake changed ----------

APPLIED = {"comment_id": "n1", "comment": "start later, new title", "result": "applied", "summary": "Start later.",
           "plan": {**PLAN, "title": "New title", "thumbnail": {"redo": True, "guidance": "", "text": "BIG WORDS"}},
           "before": {"revision": 2, "window": [100.0, 160.0], "title": "Old title", "thumb_text": "OLD WORDS",
                      "description": "d", "hashtags": "#a", "cover": "review/before/c03_t12.r2.jpg",
                      "thumb": {"key": "clips/03_t12_x", "entry": {"text": "OLD WORDS", "t": 3.0}}}}


def test_undo_plans_back_what_the_retake_changed(stream):
    cfg, sdir, seen = stream
    with jsonstate.update(sdir / "candidates.json", {}) as d:
        d["pass_a"][0].update(in_s=106.0)   # as the retake left it
    p, words = retake.undo_plan(sdir, ST, APPLIED)
    assert p["window"] == [100.0, 160.0] and p["title"] == "Old title" and p["description"] is None
    assert p["cover_restore"]["file"] == "review/before/c03_t12.r2.jpg" and p["thumbnail"]["text"] == "OLD WORDS"
    assert words == ["The cut back to 100.0-160.0 s (60 s)", "Title back to Old title", "The cover as it was",
                     "Cover words back to OLD WORDS"]


def test_undo_makes_it_and_marks_the_retake_undone(stream):
    cfg, sdir, seen = stream
    jsonstate.write(sdir / "retakes.json", {KEY: [dict(APPLIED)]})
    with jsonstate.update(sdir / "candidates.json", {}) as d:
        d["pass_a"][0].update(in_s=106.0)
    assert retake.undoable(sdir, KEY)["comment_id"] == "n1"
    h = retake.undo(cfg, sdir, KEY, "Brandon")
    assert h["result"] == "go" and h["undo_of"] == "n1"
    assert retake.undoable(sdir, KEY) is None   # a plan is going: not twice
    retake.run(cfg, sync=False)
    assert seen["applied"][-1] == ([100.0, 160.0], "Brandon", True) and seen["plans"] == []   # no model call
    old, new = entries(sdir)
    assert old["undone_by"] == new["comment_id"] and new["result"] == "applied"
    with pytest.raises(ClipperError, match="no retake to undo"):
        retake.undo(cfg, sdir, KEY, "Brandon")   # the undo itself has no "before" here (keep_before stubbed)


def test_undo_is_refused_for_a_music_change_a_video_thats_up_or_nothing(stream, monkeypatch):
    cfg, sdir, seen = stream
    with pytest.raises(ClipperError, match="no retake to undo"):
        retake.undo(cfg, sdir, KEY, "Brandon")
    jsonstate.write(sdir / "retakes.json", {KEY: [{**APPLIED, "plan": {"music": [{"id": "m1"}]}}]})
    assert retake.undoable(sdir, KEY) is None
    jsonstate.write(sdir / "retakes.json", {KEY: [dict(APPLIED)]})
    monkeypatch.setattr(actions, "describe", lambda cfg, sdir, *a, **k: {KEY: {**ROW, "uploaded": True}})
    with pytest.raises(ClipperError, match="on YouTube already"):
        retake.undo(cfg, sdir, KEY, "Brandon")


def test_restore_cover_puts_the_entry_and_the_picture_back(tmp_path):
    kept = tmp_path / "review" / "before" / "c03_t12.r2.jpg"
    kept.parent.mkdir(parents=True)
    kept.write_bytes(b"old cover")
    (tmp_path / "clips").mkdir()
    (tmp_path / "clips" / "03_t12_x.jpg").write_bytes(b"new cover")
    jsonstate.write(tmp_path / "thumbnails.json", {"clips/03_t12_x": {"text": "BIG WORDS"}, "other": {"text": "x"}})
    retake.restore_cover(tmp_path, ST, {**APPLIED["before"]["thumb"], "file": "review/before/c03_t12.r2.jpg"})
    assert (tmp_path / "clips" / "03_t12_x.jpg").read_bytes() == b"old cover"
    assert jsonstate.read(tmp_path / "thumbnails.json", {}) == {"clips/03_t12_x": {"text": "OLD WORDS", "t": 3.0},
                                                                "other": {"text": "x"}}


# ---------- #306: a trim plan's before/after preview ----------

def test_preview_pieces_show_each_moved_end_before_and_after():
    assert retake.preview_pieces((100.0, 160.0), (106.0, 160.0), 6) == [
        (100.0, "BEFORE - how it starts now"), (106.0, "AFTER - how it would start")]
    assert [x for x, _ in retake.preview_pieces((100.0, 160.0), (100.0, 150.0), 6)] == [154.0, 144.0]
    assert retake.preview_pieces((100.0, 160.0), (100.1, 160.0), 6) == []


def test_trim_preview_renders_the_pieces_and_keeps_only_the_newest(defaults, tmp_path, monkeypatch):
    import subprocess

    from clippa import media, receipts
    monkeypatch.setattr(media, "source_file", lambda d: d / "source.ts")
    monkeypatch.setattr(receipts, "first_font", lambda paths: tmp_path / "font.ttf")
    runs = []

    def run(cmd, check, capture_output):
        runs.append(cmd)
        open(cmd[-1], "wb").close()
    monkeypatch.setattr(subprocess, "run", run)
    old = tmp_path / retake.PLAN_DIR / f"{KEY}.n0.0.mp4"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"x")
    rel = retake.trim_preview(defaults, tmp_path, KEY, "n1.0", (100.0, 160.0), (106.0, 150.0))
    assert rel == f"review/plans/{KEY}.n1-0.mp4" and (tmp_path / rel).exists() and not old.exists()
    cmd = runs[0]
    assert [cmd[i + 1] for i, x in enumerate(cmd) if x == "-ss"] == ["100.000", "106.000", "154.000", "144.000"]
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert "concat=n=4:v=1:a=1" in graph and "AFTER - how it would end" in graph
    assert retake.trim_preview({**defaults, "retake": {**defaults["retake"], "preview_s": 0}}, tmp_path, KEY, "n2",
                               (100.0, 160.0), (106.0, 150.0)) is None


def test_a_trim_plan_carries_its_preview(stream, monkeypatch):
    cfg, sdir, seen = stream
    asked = []
    monkeypatch.setattr(retake, "trim_preview", lambda cfg, sdir, key, cid, cur, win, src: asked.append((cid, cur, win))
                        or f"review/plans/{key}.x.mp4")
    h = retake.process(cfg, sdir, KEY, "start later", "n1")
    assert h["preview"] == f"review/plans/{KEY}.x.mp4" and asked == [("n1.0", (100.0, 160.0), (106.0, 160.0))]
    assert "preview of the trim" in seen["notes"][0]
    retake.answer(cfg, sdir, KEY, "change", "Brandon", "a bit more")
    retake.run(cfg, sync=False)
    assert asked[-1][0] == "n1.1"


# ---------- #306: a reject with a fixable reason is offered as a retake ----------

def test_a_reject_reason_that_reads_like_a_fix():
    assert retake.reads_like_a_fix("say PPP, not Andy")
    assert retake.reads_like_a_fix("Starts too late, the setup is missing")
    assert retake.reads_like_a_fix("wrong name in the title")
    assert not retake.reads_like_a_fix("not funny")
    assert not retake.reads_like_a_fix("we already posted this moment")
    assert not retake.reads_like_a_fix("")


# ---------- #306: a story's trim plans its story.json edit ----------

def test_a_story_trim_is_planned_as_its_edit_and_made_by_cutting_it_again(defaults, tmp_path, monkeypatch):
    from clippa import story_edit

    sdir = tmp_path / "story-x"
    sdir.mkdir()
    jsonstate.write(sdir / "meta.json", {"kind": "story"})
    st = {"kind": "segment", "id": "s00", "file": "segments/s00_x.mp4"}
    jsonstate.write(sdir / "segments.json", {"segments": [{"id": "s00", "file": "s00_x.mp4", "start_s": 0.0,
                                                           "end_s": 120.0}], "compilations": []})
    monkeypatch.setattr(retake, "snap_trim", lambda cfg, sdir, st, trim: (trim["start_s"], trim["end_s"]))
    jsonstate.write(sdir / "story.json", {"parts": [{"id": "P01", "start": 0.0, "end": 30.0, "use": True}]})
    def trim_plan(cfg, sdir, a, b, parts=None, info=None):
        info.update(window=(a, b), start=a, end=0.0, moves={})
        return {"parts": []}, ["P01 starts 10.0 s later in its video"], (120.0, 110.0)
    monkeypatch.setattr(story_edit, "trim_plan", trim_plan)
    monkeypatch.setattr(story_edit, "trim_edit", lambda cfg, sdir, a, b, parts=None: ({"parts": []}, []))
    p = {**PLAN, "trim": {"start_s": 25.0, "end_s": 120.0}}
    words = retake.settle_plan(defaults, sdir, st, {"uploaded": False}, p)
    assert p["window"] == [25.0, 120.0] and "P01 starts 10.0 s later in its video" in words
    assert "Runs 1:50 instead of 2:00" in words and words[-1].startswith("The story is cut again from its parts")
    cut = []
    monkeypatch.setattr(story_edit, "apply_trim", lambda cfg, sdir, data: cut.append(data))
    monkeypatch.setattr(retake, "rewrite_draft", lambda cfg, path, ch: None)
    retake.trim_story(defaults, sdir, st, 25.0, 120.0, p)
    assert cut == [{"parts": []}]
    (sdir / "review" / "before").mkdir(parents=True)
    jsonstate.write(sdir / "review" / "before" / "s00.r1.story.json", {"parts": ["old"]})
    retake.trim_story(defaults, sdir, st, 0.0, 120.0, {"story_restore": "review/before/s00.r1.story.json"})
    assert cut[-1] == {"parts": ["old"]}   # an Undo: the kept edit back


# ---------- #306: Shorts' covers, once they go up ----------

SHORT = {"kind": "short", "id": "t12", "file": "shorts/v01_t12.mp4"}


def test_a_short_cover_is_planned_on_its_clips_only_when_short_covers_are_on(stream):
    cfg, sdir, seen = stream
    jsonstate.write(sdir / "review_state.json", {KEY: ST, "v01_t12": SHORT})
    jsonstate.write(sdir / "shorts.json", {"v01_t12": {"clip": "03_t12_x.mp4"}})   # cut from c03_t12
    p = {**PLAN, "trim": None, "thumbnail": {"redo": True, "guidance": "Jer's face", "text": None}}
    words = retake.settle_plan(cfg, sdir, SHORT, ROW, json_copy(p))
    assert words == ["Can't do: Not the cover: Shorts' covers aren't on ([youtube] short_thumbnails)."]
    cfg["youtube"]["short_thumbnails"], cfg["thumbnail"]["style"] = True, "enquirer"
    q = json_copy(p)
    words = retake.settle_plan(cfg, sdir, SHORT, ROW, q)
    assert q["thumbnail"]["clip"] == KEY and words == [
        "The Short's cover is drawn from its clip's: kick-1/c03's cover changes too", "A new cover: Jer's face"]



def test_a_short_cover_is_not_planned_on_a_clip_thats_up(stream, monkeypatch):
    """Its clip's cover would change here and not on YouTube."""
    cfg, sdir, seen = stream
    cfg["youtube"]["short_thumbnails"], cfg["thumbnail"]["style"] = True, "enquirer"
    jsonstate.write(sdir / "review_state.json", {KEY: ST, "v01_t12": SHORT})
    jsonstate.write(sdir / "shorts.json", {"v01_t12": {"clip": "03_t12_x.mp4"}})   # cut from c03_t12
    monkeypatch.setattr(actions, "describe", lambda cfg, d, **k: {KEY: {"uploaded": True}})
    q = json_copy({**PLAN, "trim": None, "thumbnail": {"redo": True, "guidance": "", "text": "BIG"}})
    words = retake.settle_plan(cfg, sdir, SHORT, ROW, q)
    assert q["thumbnail"] == {} and words == [
        "Can't do: Not the cover: a Short's cover is its clip's, and that one is on YouTube already."]


def test_a_short_cover_is_made_on_its_clip(stream, monkeypatch):
    from clippa import thumbs
    cfg, sdir, seen = stream
    jsonstate.write(sdir / "review_state.json", {KEY: ST, "v01_t12": SHORT})
    jsonstate.write(sdir / "shorts.json", {"v01_t12": {"clip": "03_t12_x.mp4"}})   # cut from c03_t12
    runs, texts = [], []
    monkeypatch.setattr(thumbs, "run", lambda sdir, cfg, **k: runs.append(k))
    monkeypatch.setattr(actions, "thumbtext", lambda cfg, item, text, who: texts.append((item.key, text)))
    done = retake.short_cover(cfg, sdir, SHORT, {"redo": True, "guidance": "Jer", "text": "BIG", "clip": KEY}, "B")
    assert runs == [{"ids": ["t12"], "force": True, "kitsu": True, "feedback": {"t12": "Jer"}}]
    assert texts == [(KEY, "BIG")] and len(done) == 2


def json_copy(x):
    import json
    return json.loads(json.dumps(x))


# ---------- Copilot on #488: a trim's lengths as the cut makes them ----------

def test_a_segments_trim_counts_from_its_keyframe(tmp_path, monkeypatch):
    from clippa import cut, media
    st = {"kind": "segment", "id": "s01", "file": "segments/s01_x.mp4"}
    (tmp_path / "segments").mkdir()
    jsonstate.write(tmp_path / "segments" / "s01_x.json", {"cut_start_s": 98.0})
    monkeypatch.setattr(media, "source_file", lambda d: d / "source.ts")
    monkeypatch.setattr(cut, "keyframe_before", lambda d, src, t: t - 1.5)
    (now, after), k = retake.trim_lengths(tmp_path, st, (100.0, 200.0), (110.0, 200.0))
    assert (now, after, k) == (102.0, 91.5, 108.5)
    words = retake.trim_words((100.0, 200.0), (110.0, 200.0), {"start_s": 110.0, "end_s": 200.0}, (now, after), k)
    assert words[0].endswith("; the video starts 1.5 s before that, on the keyframe (its cut copies the stream)")
    assert words[-1] == "Runs 1:32 instead of 1:42"
    assert retake.trim_lengths(tmp_path, st, (100.0, 200.0), (100.0, 190.0)) == ((102.0, 92.0), None)


def test_a_compilations_trim_counts_its_parts_not_the_gaps(tmp_path, monkeypatch):
    from clippa import cut, media
    st = {"kind": "compilation", "id": "comp-x", "file": "compilations/x.mp4"}
    (tmp_path / "compilations").mkdir()
    jsonstate.write(tmp_path / "compilations" / "x.json", {"parts": [[98.5, 200.0, 0.0], [299.0, 400.0, 101.5]]})
    monkeypatch.setattr(media, "source_file", lambda d: d / "source.ts")
    monkeypatch.setattr(cut, "keyframe_before", lambda d, src, t: t - 1.0)
    (now, after), k = retake.trim_lengths(tmp_path, st, (100.0, 400.0), (110.0, 400.0))
    assert (now, after, k) == (202.5, 192.0, 109.0)   # not 300 and 290
    jsonstate.write(tmp_path / "compilations" / "x.json", {})   # cut before parts were kept: from segments.json
    jsonstate.write(tmp_path / "segments.json", {"segments": [{"id": "s1", "start_s": 100.0, "end_s": 200.0},
                                                               {"id": "s2", "start_s": 300.0, "end_s": 400.0}],
                                                  "compilations": [{"file": "x.mp4", "segments": ["s1", "s2"]}]})
    assert retake.trim_lengths(tmp_path, st, (100.0, 400.0), (100.0, 390.0))[0] == (200.0, 190.0)


def test_an_answer_given_while_a_run_goes_is_made_by_it(stream, monkeypatch):
    """Copilot on #488: the war room's start_retake found the lock taken, so this run makes it."""
    cfg, sdir, seen = stream
    retake.process(cfg, sdir, KEY, "start later", "n1")
    monkeypatch.setattr(retake, "unpublished", lambda cfg: [1])   # something to do: finishing a publish
    monkeypatch.setattr(retake, "finish_pending", lambda cfg, lock=None: retake.answer(cfg, sdir, KEY, "apply", "Brandon"))
    retake.run(cfg, sync=False)   # the answer came after the run read what waits
    assert entries(sdir)[0]["result"] == "applied" and seen["published"] == [KEY]


def test_a_run_makes_what_waits_when_it_takes_the_lock(stream, monkeypatch):
    """Copilot on #488: what was read before the lock may have been made by the run before."""
    cfg, sdir, seen = stream
    retake.process(cfg, sdir, KEY, "start later", "n1")
    retake.answer(cfg, sdir, KEY, "apply", "Brandon")
    real = retake.Lock.__enter__

    def other_run_first(self):
        retake._settle(sdir, KEY, entries(sdir)[0], result="applied")   # the run before made it
        return real(self)
    monkeypatch.setattr(retake.Lock, "__enter__", other_run_first)
    retake.run(cfg, sync=False)
    assert seen["applied"] == []


def test_a_plan_applied_after_its_item_went_up_is_asked_again(stream, monkeypatch):
    """Copilot on #488: Apply on a trim, but the video was uploaded while the plan waited."""
    cfg, sdir, seen = stream
    retake.process(cfg, sdir, KEY, "start later", "n1")
    retake.answer(cfg, sdir, KEY, "apply", "Brandon")
    monkeypatch.setattr(actions, "describe", lambda cfg, sdir, *a, **k: {KEY: {**ROW, "uploaded": True}})
    retake.run(cfg, sync=False)
    h = entries(sdir)[0]
    assert seen["applied"] == [] and h["result"] == "proposed" and h["plan"]["trim"] is None
    assert any("on YouTube already" in w for w in h["words"]) and len(seen["discord"]) == 2


def test_a_correction_the_sync_missed_is_planned_before_an_apply(stream, monkeypatch):
    """Copilot on #488: "end at the laugh", then "apply", both before the next sync."""
    cfg, sdir, seen = stream
    retake.process(cfg, sdir, KEY, "start later", "n1")
    monkeypatch.setattr(retake, "missed_notes", lambda *a: [("n2", "end at the laugh"), ("n3", "ok")])
    h = retake.process(cfg, sdir, KEY, "apply", "n4")
    assert seen["applied"] == [] and h["result"] == "proposed" and seen["plans"][-1][1][-1]["text"] == "end at the laugh"
    assert entries(sdir)[0]["reply_ids"] == ["n2", "n3", "n4"]   # the "ok" was for the plan before: taken too
    monkeypatch.setattr(retake, "missed_notes", lambda *a: [("n5", "ok")])   # no correction: taken as it is
    h = retake.process(cfg, sdir, KEY, "apply", "n6")
    assert entries(sdir)[0]["reply_ids"][-2:] == ["n5", "n6"]   # the "ok" too: it never comes up again


def test_the_newest_answer_stands_for_the_ones_before_it(stream, monkeypatch):
    """Grok on #537: "cancel" then a Reply "end at the laugh": the correction is planned, and the
    cancel is taken with it (not left to cancel the new plan later); "apply" then a Reply
    "cancel": cancelled, and the apply taken with it (not planned from later)."""
    cfg, sdir, seen = stream
    retake.process(cfg, sdir, KEY, "start later", "n1")
    monkeypatch.setattr(retake, "missed_notes", lambda *a: [("n2", "cancel")])
    h = retake.process(cfg, sdir, KEY, "end at the laugh", "n3")
    assert h["result"] == "proposed" and seen["plans"][-1][1][-1]["text"] == "end at the laugh"
    assert entries(sdir)[0]["reply_ids"] == ["n2", "n3"]
    monkeypatch.setattr(retake, "missed_notes", lambda *a: [("n4", "apply")])
    assert retake.process(cfg, sdir, KEY, "cancel", "n5")["result"] == "cancelled" and seen["applied"] == []
    assert entries(sdir)[0]["reply_ids"] == ["n2", "n3", "n4", "n5"]
    jsonstate.write(sdir / "review.json", {KEY: {"decision": "changes_requested", "comment": "apply", "comment_id": "n4"}})
    assert retake.pending(cfg) == []


def test_missed_notes_are_the_kitsu_comments_since_the_plan(stream, monkeypatch):
    from clippa import review
    cfg, sdir, seen = stream
    h = {"comment_id": "n1", "at": "2026-12-01T10:00:00+00:00", "reply_ids": ["n2"],
         "talk": [{"at": "2026-12-01T10:05:00+00:00"}]}
    comments = [{"id": "n1", "text": "start later", "created_at": "2026-12-01T09:59:00"},
                {"id": "old", "text": "before this round", "created_at": "2026-12-01T10:04:00"},
                {"id": "n2", "text": "taken", "created_at": "2026-12-01T10:06:00"},
                {"id": "c", "text": f"{review.NOTE_PREFIX} Retake plan", "created_at": "2026-12-01T10:06:30"},
                {"id": "n4", "text": "apply", "created_at": "2026-12-01T10:08:00"},
                {"id": "n3", "text": "end at the laugh", "created_at": "2026-12-01T10:07:00"}]
    task = type("T", (), {"get_task": staticmethod(lambda tid: {"id": tid}),
                          "all_comments_for_task": staticmethod(lambda t: comments)})
    monkeypatch.setattr(review, "connect", lambda rc: type("G", (), {"task": task}))
    assert MISSED_NOTES(cfg, sdir, KEY, h, "n4") == [("n3", "end at the laugh")]

    def down(rc):
        raise ConnectionError("no Kitsu")
    monkeypatch.setattr(review, "connect", down)
    assert MISSED_NOTES(cfg, sdir, KEY, h, "n4") == []


# ---------- Copilot on #489: what an Undo puts back ----------

def test_undo_clears_what_had_no_value_before(stream):
    cfg, sdir, seen = stream
    h = {**APPLIED, "plan": {**PLAN, "trim": None, "hashtags": "#new", "description": "new"},
         "before": {**APPLIED["before"], "hashtags": "", "description": ""}}
    p, words = retake.undo_plan(sdir, ST, h)
    assert p["clear"] == ["description", "hashtags"] and retake.has_edits(p)
    assert words == ["Description cleared, as before the retake", "Hashtags cleared, as before the retake"]
    old = {**h, "before": {k: v for k, v in h["before"].items() if k not in ("hashtags", "description")}}
    assert "clear" not in retake.undo_plan(sdir, ST, old)[0]   # kept before Undo was: nothing to go back to


def test_undo_clears_a_column_through_apply(stream, monkeypatch):
    cfg, sdir, seen = stream
    monkeypatch.undo()   # the real apply
    edits = []
    monkeypatch.setattr(actions, "edit_meta", lambda cfg, item, values, who, rename_live=False: edits.append(values))
    retake.apply(cfg, sdir, KEY, ST, {**PLAN, "trim": None, "clear": ["hashtags"]}, "Brandon")
    assert edits == [{"Hashtags": ""}]


SHORT_ST = {"kind": "short", "id": "t12", "file": "shorts/v01_t12.mp4"}


def test_a_shorts_layout_undo_puts_back_its_scenes(stream, monkeypatch):
    from clippa import shorts
    cfg, sdir, seen = stream
    scenes = [[0.0, 30.0, "cams"], [30.0, 50.0, "watch"]]
    state = {"layout": "cams 0:00 > watch 0:30", "scenes": scenes, "layout_by": "model"}
    h = {**APPLIED, "plan": {**PLAN, "trim": None, "layout": "cams"},
         "before": {"revision": 2, "window": None, "layout": state["layout"], "layout_state": state}}
    p, words = retake.undo_plan(sdir, SHORT_ST, h)
    assert p["layout_restore"] == state and words == ["Layout back to cams 0:00 > watch 0:30"]
    old = {**h, "before": {"revision": 2, "layout": state["layout"]}}   # kept before layout_state was: a label only
    assert retake.undo_plan(sdir, SHORT_ST, old)[0]["layout"] is None
    jsonstate.write(sdir / "shorts.json", {"v01_t12": {"layout": "cams", "layout_by": "cli", "in_s": 1}})
    runs = []
    monkeypatch.undo()
    monkeypatch.setattr(shorts, "run", lambda sdir, cfg, ids, **k: runs.append((ids, k)))
    done, videos = retake.apply(cfg, sdir, "v01_t12", SHORT_ST, p, "Brandon")
    assert runs == [(["v01"], {})] and videos == ["v01_t12"]   # no layout name: choose_layout reads the scenes
    assert jsonstate.read(sdir / "shorts.json", {})["v01_t12"] == {**state, "in_s": 1}


def short_stream(sdir):
    jsonstate.write(sdir / "review_state.json", {KEY: ST, "v01_t12": SHORT_ST})
    (sdir / "clips").mkdir()
    (sdir / "clips" / "03_t12_x.jpg").write_bytes(b"cover v1")
    jsonstate.write(sdir / "thumbnails.json", {"clips/03_t12_x": {"text": "OLD WORDS", "t": 3.0}})
    jsonstate.write(sdir / "shorts.json", {"v01_t12": {"layout": "cams", "layout_by": "model", "clip": "03_t12_x.mp4"}})


def test_a_shorts_cover_undo_puts_back_its_clips(stream, monkeypatch):
    from clippa import review
    from clippa.thumbs import stage
    cfg, sdir, seen = stream
    short_stream(sdir)
    before = KEEP_BEFORE(sdir, "v01_t12", SHORT_ST, {})
    ct = before["clip_thumb"]
    assert ct["clip"] == KEY and ct["entry"]["text"] == "OLD WORDS" and before["layout_state"]["layout"] == "cams"
    # the retake: a new pick and new words on the clip
    (sdir / "clips" / "03_t12_x.jpg").write_bytes(b"cover v2")
    jsonstate.write(sdir / "thumbnails.json", {"clips/03_t12_x": {"text": "NEW", "t": 9.0}})
    h = {**APPLIED, "plan": {**PLAN, "trim": None, "thumbnail": {"redo": True, "guidance": "", "text": "NEW", "clip": KEY}},
         "before": before}
    p, words = retake.undo_plan(sdir, SHORT_ST, h)
    assert p["cover_restore"]["clip"] == KEY and p["thumbnail"]["text"] == "OLD WORDS"
    assert words == ["The cover as it was (its clip c03's too)", "Cover words back to OLD WORDS"]
    drawn, texts, attached = [], [], []
    monkeypatch.setattr(stage, "shorts_only", lambda sdir, cfg, short_keys, kitsu: drawn.append(short_keys))
    monkeypatch.setattr(actions, "thumbtext", lambda cfg, item, text, who: texts.append((item.key, text)))
    monkeypatch.setattr(review, "attach_thumbnails", lambda sdir, cfg, keys: attached.append(keys))
    done = retake.restore_short_cover(cfg, sdir, SHORT_ST, p["cover_restore"], p["thumbnail"], "B")
    assert (sdir / "clips" / "03_t12_x.jpg").read_bytes() == b"cover v1"
    assert jsonstate.read(sdir / "thumbnails.json", {})["clips/03_t12_x"]["t"] == 3.0
    assert texts == [(KEY, "OLD WORDS")] and drawn == [{"v01_t12"}] and attached == [[KEY]] and len(done) == 2


def test_a_shorts_plan_is_asked_again_when_its_clip_went_up(stream, monkeypatch):
    """Copilot on #489: the Short isn't up, but the clip its cover is drawn from went up."""
    cfg, sdir, seen = stream
    cfg["youtube"]["short_thumbnails"], cfg["thumbnail"]["style"] = True, "enquirer"
    jsonstate.write(sdir / "review_state.json", {KEY: ST, "v01_t12": SHORT_ST})
    p = {**PLAN, "trim": None, "thumbnail": {"redo": True, "guidance": "", "text": None, "clip": KEY}}
    jsonstate.write(sdir / "retakes.json", {"v01_t12": [{"comment_id": "n1", "comment": "new cover", "result": "go",
                                                         "plan": p, "words": [], "answered_by": "B"}]})
    monkeypatch.setattr(actions, "describe", lambda cfg, sdir, *a, **k: {"v01_t12": dict(ROW), KEY: {"uploaded": True}})
    retake.run(cfg, sync=False)
    h = jsonstate.read(sdir / "retakes.json", {})["v01_t12"][0]
    assert seen["applied"] == [] and h["result"] == "proposed" and h["plan"]["thumbnail"] == {}


def test_a_summary_with_seconds_the_trim_does_not_make_is_not_shown(stream, monkeypatch):
    """#507: the replan said "End 1 s earlier, at 9205.8 s" over a trim that ended 2 s earlier."""
    cfg, sdir, _ = stream
    monkeypatch.setattr(retake, "window", lambda *a: (100.0, 160.0))
    monkeypatch.setattr(retake, "snap_trim", lambda *a: (100.0, 158.0))
    p = dict(PLAN, summary="End 1 s earlier, at 159.0 s (the nearest line).", trim={"start_s": 100.0, "end_s": 158.0})
    words = retake.settle_plan(cfg, sdir, ST, ROW, p)
    assert p["summary"] == "" and p["summary_dropped"].startswith("End 1 s") and words[0].startswith("Ends 2.0 s earlier")
    for ok in ("End 2 s earlier.", "End 2 seconds earlier, at 158.0 s; the start stays at 100 s.", "Trim the tail.",
               "End 2.6 s earlier on the laugh."):   # a rounded move isn't a contradiction
        p = dict(PLAN, summary=ok, trim={"start_s": 100.0, "end_s": 158.0})
        retake.settle_plan(cfg, sdir, ST, ROW, p)
        shown = "End 2 seconds earlier; the start stays." if "158.0" in ok else ok   # #521: no stream times
        assert p["summary"] == shown and "summary_dropped" not in p
        assert p.get("summary_model") == (ok if shown != ok else None)   # the model's words, when changed


def test_a_replan_that_cuts_where_the_last_plan_did_says_so(stream, monkeypatch):
    cfg, sdir, seen = stream
    retake.process(cfg, sdir, KEY, "end 2 seconds earlier", "n1")
    retake.answer(cfg, sdir, KEY, "change", "Brandon", "end 1 second earlier")
    retake.run(cfg, sync=False)
    h = entries(sdir)[0]
    assert h["words"] == ["Starts 6.0 s later (at 1:46 in the stream)", "Runs 0:54 instead of 1:00",
                          "The same cut as the last plan"]
    assert retake.same_cut(["Title: X"], {"window": None}, {"window": None}) == ["Title: X"]


def test_a_short_held_to_its_length_limit_says_so(stream, monkeypatch):
    """Copilot on #517: a 60 s ask clamped to a 59 s Short is a 1 s miss the length limit made."""
    cfg, sdir, _ = stream
    cfg["shorts"]["max_s"] = 59
    monkeypatch.setattr(retake, "window", lambda *a: (100.0, 159.0))
    monkeypatch.setattr(retake, "snap_trim", lambda *a: (99.0, 158.0))
    p = dict(PLAN, summary="", trim={"start_s": 99.0, "end_s": 159.0})
    words = retake.settle_plan(cfg, sdir, {**ST, "kind": "short"}, ROW, p)
    assert words[-1] == "Runs 0:59 instead of 0:59; ends 1.0 s earlier than asked, at a clean cut between words, " \
                        "within a Short's length limits"
    assert retake.summary_agrees("Runs 41 s", (0.0, 60.0), (0.0, 50.0), lengths=(52.0, 41.2))


def test_an_end_snapped_back_where_it_was_still_says_it_missed():
    """Copilot on #517: asked to start 1 s later, the start snapped back to where it was."""
    words = retake.trim_words((100.0, 160.0), (100.0, 158.0), {"start_s": 101.0, "end_s": 158.0})
    assert words == ["Ends 2.0 s earlier (at 2:38 in the stream)",
                     "Runs 0:58 instead of 1:00; starts 1.0 s earlier than asked, at the nearest clean cut between words"]


def test_a_time_inside_a_word_goes_to_the_nearer_gap():
    """Copilot on #517: snap_window keeps the word (101.85); the gap after it is nearer to 103."""
    ws = [{"start": 100.0, "end": 101.6}, {"start": 102.0, "end": 103.2}, {"start": 103.4, "end": 104.0}]
    assert retake.nearest_cut(ws, 103.0, 0.2, True, 101.85) == 103.3
    assert retake.nearest_cut(ws, 102.2, 0.2, True, 101.85) == 101.8   # nearer the gap before it
    assert retake.nearest_cut(ws, 102.2, 0.2, False, 103.3) == 101.8   # an end: stop after the word before
    assert retake.nearest_cut(ws, 103.0, 0.2, False, 103.3) == 103.3
    assert retake.nearest_cut(ws, 101.8, 0.2, True, 101.85) == 101.85   # in a gap: snap_window's


def test_a_summary_number_must_be_true_of_what_it_names():
    """Copilot on #517: the start moved 6 s later, the end stayed, and it runs 54 s."""
    cur, win = (100.0, 160.0), (106.0, 160.0)
    for bad in ("End 6 s earlier.", "Start 6 s earlier.", "Runs 60 s.", "Cut 6 s.", "Start 6 s later, at 100 s.",
                "6 s earlier off the start."):
        assert not retake.summary_agrees(bad, cur, win), bad
    for ok in ("Start 6 s later.", "Start 6 s later; the end stays at 160 s.", "Runs 54 s instead of 60 s.",
               "Start later, on his question.", "Start 6.5 s later at 106.0 s.", "Start on the running joke, 6 s later.",
               "6 s later off the start."):
        assert retake.summary_agrees(ok, cur, win), ok



def test_a_shown_summary_leaves_out_the_stream_times_it_quotes():
    """#521: the lines below give the stream time as h:mm:ss; the summary needn't."""
    cur, win = (9166.449, 9209.557), (9169.390, 9209.557)
    drop = retake.drop_stream_times
    assert drop("Start 3 s later (9169.4 s); the end stays where it is.", cur, win) == \
        "Start 3 s later; the end stays where it is."
    assert drop("Start 3 s later; the end stays at 9209.6 s.", cur, win) == "Start 3 s later; the end stays."
    assert drop("Start 3 s later, at 9166.0 s before.", cur, win) == "Start 3 s later before."   # the old time too
    assert drop("Start at 9169.4 s, 3 s later.", cur, win) == "Start 3 s later."
    assert drop("Start 3 s later, at 9169.4 s, on his line.", cur, win) == "Start 3 s later, on his line."
    assert drop("Start at 9169.4 s.", cur, win) == ""   # nothing left to say
    assert drop("Start later (9169.4 s).", cur, win) == "Start later."   # Copilot on #548
    assert drop("End stays at 9209.6 s.", cur, win) == "End stays."
    assert drop("Runs (40 s) instead of 43 s.", (0.0, 43.0), (0.0, 40.0)) == "Runs (40 s) instead of 43 s."   # a length
    for same in ("Start 3 s later.", "Runs 40 s instead of 43 s.", "Start 3 s later (3 s).", "", "Start at 50 s."):
        assert drop(same, cur, win) == same.strip(), same


# ---------- #530: Kitsu's Reply under the plan's note ----------

def plan_note(nid, status="S", replies=(), at="2026-12-06T07:12:35", round_=""):
    return {"id": nid, "task_status_id": status, "created_at": at, "replies": list(replies),
            "text": f"[clippa] Retake plan{round_}, waiting for a yes: Start 7 s later.\n- Starts 7.0 s later"}


def test_a_reply_under_a_plan_note_is_the_newest_decision_comment():
    from clippa import review
    task = {"task_status_id": "S"}
    comments = [
        {"id": "c1", "text": "start 7 seconds later", "task_status_id": "S", "created_at": "2026-12-06T07:10:00"},
        plan_note("pn", replies=[{"id": "r1", "text": "apply", "created_at": "2026-12-06T07:14:43"}]),
        {"id": "cn", "text": "[clippa] Hold set", "task_status_id": "S", "created_at": "2026-12-06T07:15:00",
         "replies": [{"id": "r2", "text": "why?", "created_at": "2026-12-06T07:16:00"}]},   # not a plan's note
    ]
    gazu = type("G", (), {"task": type("T", (), {"all_comments_for_task": staticmethod(lambda t: comments)})})
    assert review.decision_comment_entry(gazu, task) == ("reply:pn/r1", "apply")
    assert review.reply_parent("reply:pn/r1") == "pn" and review.reply_parent("c1") is None
    # Clippa's own reply, and one dated the Kitsu way ("date"), with no id of its own
    comments[1]["replies"] = [{"text": "[clippa] noted", "created_at": "2026-12-06T07:17:00"},
                              {"text": "cancel", "date": "2026-12-06T07:14:43.120000"}]
    cid, text = review.decision_comment_entry(gazu, task)
    assert cid.startswith("reply:pn/") and text == "cancel"
    comments[1]["task_status_id"] = "OLD"   # the note was left with another status: not this decision's
    assert review.decision_comment_entry(gazu, task) == ("c1", "start 7 seconds later")
    # Grok on #537: a new retake note after an old plan's note, then a reply under the old one: the
    # reply is newest, and once taken (refused) the sync passes over it, so the note comes up next
    comments[1]["task_status_id"] = "S"
    comments[1]["replies"] = [{"id": "r9", "text": "apply", "created_at": "2026-12-06T12:00:00"}]
    comments.append({"id": "new", "text": "cut the intro", "task_status_id": "S", "created_at": "2026-12-06T11:00:00"})
    assert review.decision_comment_entry(gazu, task) == ("reply:pn/r9", "apply")
    assert review.decision_comment_entry(gazu, task, {"reply:pn/r9"}) == ("new", "cut the intro")


def test_the_sync_passes_over_replies_retake_has_taken(tmp_path):
    from clippa import review
    jsonstate.write(tmp_path / "retakes.json", {"c03": [{"comment_id": "n1", "reply_ids": ["n2", "reply:pn/r1"]}],
                                                "s02": [{"comment_id": "n3", "reply_ids": ["reply:pn2/r2"]}]})
    assert review.handled_replies(tmp_path) == {"reply:pn/r1", "reply:pn2/r2"}
    assert review.handled_replies(tmp_path / "none") == set()


@pytest.fixture
def noted(stream, monkeypatch):
    """The stream fixture with Kitsu note ids: note1, note2, ... in the order they were made."""
    cfg, sdir, seen = stream

    def note(cfg, sdir, key, text):
        seen["notes"].append(text)
        return f"note{len(seen['notes'])}"
    monkeypatch.setattr(retake, "_kitsu_note", note)
    return stream


def test_a_kitsu_reply_apply_under_the_plans_note_applies_it_once(noted):
    cfg, sdir, seen = noted
    retake.process(cfg, sdir, KEY, "start 7 seconds later", "n1")
    assert entries(sdir)[0]["kitsu_note_id"] == "note1"
    h = retake.process(cfg, sdir, KEY, "apply", "reply:note1/r1")
    assert h["result"] == "applied" and entries(sdir)[0]["reply_ids"] == ["reply:note1/r1"]
    assert seen["applied"] == [([106.0, 160.0], "Kitsu", True)] and len(seen["plans"]) == 1
    jsonstate.write(sdir / "review.json", {KEY: {"decision": "changes_requested", "comment": "apply",
                                                 "comment_id": "reply:note1/r1"}})
    assert retake.pending(cfg) == []   # taken once


def test_a_kitsu_reply_no_cancels_and_other_words_change_the_plan(noted):
    cfg, sdir, seen = noted
    retake.process(cfg, sdir, KEY, "start later", "n1")
    assert retake.process(cfg, sdir, KEY, "no", "reply:note1/r1")["result"] == "cancelled"
    retake.process(cfg, sdir, KEY, "end at the laugh", "n2")   # a new note: a new plan, its note note3
    h = retake.process(cfg, sdir, KEY, "and the title too", "reply:note3/r2")
    assert h["result"] == "proposed" and seen["plans"][-1][1][-1]["text"] == "and the title too"
    assert entries(sdir)[1]["kitsu_note_id"] == "note4"   # round 2 has its own note


def test_a_yes_or_no_to_a_plans_question_answers_it(noted, monkeypatch):
    """Grok on #541: while a plan asks, "no" or "yes" in Kitsu is its answer, planned again with it;
    only "apply" and "cancel" still act as the buttons do."""
    cfg, sdir, seen = noted
    asking = {**PLAN, "question": "Keep the laugh at the end?"}   # edits and a question: Apply and Answer
    monkeypatch.setattr(retake, "plan", lambda *a, **k: (dict(asking), 0.02))
    retake.process(cfg, sdir, KEY, "start later", "n1")
    h = retake.process(cfg, sdir, KEY, "no", "reply:note1/r1")
    assert h["result"] == "proposed" and h["talk"][-1]["text"] == "no" and not seen["applied"]
    h = retake.process(cfg, sdir, KEY, "yes please", "reply:note2/r2")
    assert h["result"] == "proposed" and h["talk"][-1]["text"] == "yes please" and not seen["applied"]
    assert retake.process(cfg, sdir, KEY, "apply", "reply:note3/r3")["result"] == "applied"
    retake.process(cfg, sdir, KEY, "end earlier", "n4")
    assert retake.process(cfg, sdir, KEY, "cancel", "reply:note4/r4")["result"] == "cancelled"
    assert retake.reply_verb("no") == "cancel" and retake.reply_verb("no", asks=True) == "change"
    assert retake.reply_verb("never mind", asks=True) == "cancel"


def test_a_kitsu_reply_under_an_earlier_rounds_note_is_refused(noted):
    cfg, sdir, seen = noted
    retake.process(cfg, sdir, KEY, "start later", "n1")
    retake.answer(cfg, sdir, KEY, "change", "Brandon", "no, the cover")
    retake.run(cfg, sync=False)   # round 2: note2
    h = retake.process(cfg, sdir, KEY, "apply", "reply:note1/r1")
    assert h["result"] == "refused" and seen["applied"] == []
    assert retake.waiting(sdir, KEY)["kitsu_note_id"] == "note2"
    assert entries(sdir)[0]["reply_ids"] == ["reply:note1/r1"]   # taken once
    assert "earlier plan's note" in seen["notes"][-1] and '"apply"' in seen["notes"][-1]
    assert "reply under its newest note" in seen["notes"][-1]
    retake.process(cfg, sdir, KEY, "apply", "reply:note1/r1")   # again: taken once, not listed twice
    assert entries(sdir)[0]["reply_ids"] == ["reply:note1/r1"]
    assert retake.process(cfg, sdir, KEY, "apply", "reply:note2/r2")["result"] == "applied"


def test_a_kitsu_reply_after_the_plan_was_answered_changes_nothing(noted):
    cfg, sdir, seen = noted
    retake.process(cfg, sdir, KEY, "start later", "n1")
    retake.answer(cfg, sdir, KEY, "cancel", "Brandon")
    h = retake.process(cfg, sdir, KEY, "apply", "reply:note1/r1")
    assert h["result"] == "refused" and len(seen["plans"]) == 1   # never planned from "apply"
    assert entries(sdir)[0]["result"] == "cancelled" and entries(sdir)[0]["reply_ids"] == ["reply:note1/r1"]
    assert "changed nothing" in seen["notes"][-1]
    assert retake.process(cfg, sdir, KEY, "apply", "reply:note1/r1", dry_run=True)["result"] == "reply"


def test_a_plan_from_before_note_ids_takes_a_reply_under_any_plan_note(stream):
    cfg, sdir, seen = stream
    retake.process(cfg, sdir, KEY, "start later", "n1")
    with jsonstate.update(sdir / "retakes.json", {}) as data:
        del data[KEY][0]["kitsu_note_id"]   # proposed by the code before #530
    assert retake.process(cfg, sdir, KEY, "apply", "reply:old/r1")["result"] == "applied"


def test_missed_notes_take_replies_under_this_plans_note(stream, monkeypatch):
    from clippa import review
    cfg, sdir, seen = stream
    h = {"comment_id": "n1", "at": "2026-12-06T07:12:00+00:00", "kitsu_note_id": "pn2"}
    comments = [plan_note("pn1", replies=[{"id": "a", "text": "old round", "created_at": "2026-12-06T07:13:00"}]),
                plan_note("pn2", replies=[{"id": "b", "text": "end at the laugh", "created_at": "2026-12-06T07:14:00"},
                                          {"id": "c", "text": "apply", "created_at": "2026-12-06T07:15:00"}],
                          round_=" (round 2)")]
    task = type("T", (), {"get_task": staticmethod(lambda tid: {"id": tid}),
                          "all_comments_for_task": staticmethod(lambda t: comments)})
    monkeypatch.setattr(review, "connect", lambda rc: type("G", (), {"task": task}))
    assert MISSED_NOTES(cfg, sdir, KEY, h, "reply:pn2/c") == [("reply:pn2/b", "end at the laugh")]
    # a correction left while the plan was being made: after its note, before the plan's "at"
    comments[:0] = [{"id": "n1", "text": "start later", "created_at": "2026-12-06T07:10:00"},
                    {"id": "mid", "text": "and keep the laugh", "created_at": "2026-12-06T07:11:00"}]
    assert MISSED_NOTES(cfg, sdir, KEY, h, "reply:pn2/c") == [("mid", "and keep the laugh"),
                                                              ("reply:pn2/b", "end at the laugh")]
    # Grok on #537: answering with b, c (left after it) isn't taken with it: it comes up next
    assert MISSED_NOTES(cfg, sdir, KEY, h, "reply:pn2/b") == [("mid", "and keep the laugh")]


def test_a_plan_with_edits_and_a_question_offers_apply_and_answer(stream, monkeypatch):
    """#540: edits it can make and a question besides: Apply, Answer and Cancel."""
    cfg, sdir, seen = stream
    monkeypatch.setattr(retake, "plan", lambda *a, **k: ({**PLAN, "question": "Keep the laugh at the end?"}, 0.02))
    retake.process(cfg, sdir, KEY, "start later", "n1")
    assert [c["label"] for c in seen["discord"][0][1][0]["components"]] == ["Apply", "Answer", "Cancel"]
    assert '"apply", "cancel", or your answer.' in seen["notes"][0]
    monkeypatch.setattr(retake, "plan", lambda *a, **k: (dict(PLAN), 0.02))   # the answer settles it
    retake.answer(cfg, sdir, KEY, "change", "Brandon", "yes keep it")   # what Answer sends
    retake.run(cfg, sync=False)
    assert [c["label"] for c in seen["discord"][-1][1][0]["components"]] == ["Apply", "Change it", "Cancel"]
    assert "what it should do instead." in seen["notes"][-1]
