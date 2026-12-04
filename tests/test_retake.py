"""A spending limit stops a retake run instead of firing the rest of the queue."""
import pytest

from clippa import jsonstate, retake, review
from clippa.errors import OpenRouterLimit


def test_an_openrouter_limit_stops_before_the_next_retake(defaults, tmp_path, monkeypatch):
    root = tmp_path / "streams"
    defaults["paths"]["streams"] = root
    for name in ("kick-a", "kick-b"):
        d = root / name
        d.mkdir(parents=True)
        jsonstate.write(d / "review_state.json", {"s01": {}})
        jsonstate.write(d / "review.json", {"s01": {
            "decision": "changes_requested", "comment": "trim the start", "comment_id": name}})
    seen = []

    def process(cfg, sdir, key, note, comment_id, dry_run=False):
        seen.append(sdir.name)
        raise OpenRouterLimit(
            "OpenRouter limit openrouter_key_limit (HTTP 402), not retried: spent",
            "openrouter_key_limit")

    monkeypatch.setattr(retake, "process", process)
    monkeypatch.setattr(review, "sync", lambda *a, **k: None)
    with pytest.raises(OpenRouterLimit):
        retake.run(defaults, sync=True)
    assert seen == ["kick-a"]


# ---------- #326: notes pinned to a moment ----------

def test_pins_are_lines_that_start_with_a_time():
    note = ("make it tighter\n0:12 — cut here\n1:02:03.5 - end on the laugh\n  0:45 start here\nat 0:30, not a pin\n2:10"
            "\n10:30 pm release is better\n9:15am too")
    assert retake.pins(note) == [(12.0, "cut here"), (3723.5, "end on the laugh"), (45.0, "start here"), (130.0, "")]
    assert retake.pins("") == [] and retake.pins("start 5 s earlier") == []


def side(sdir, st, data):
    p = sdir / st["file"]
    p.parent.mkdir(parents=True, exist_ok=True)
    jsonstate.write(p.with_suffix(".json"), data)


def test_stream_time_of_a_clip_and_a_segment(tmp_path):
    clip = {"kind": "pick", "file": "clips/03_t12_x.mp4"}
    side(tmp_path, clip, {"in_s": 100.0, "out_s": 160.0})
    assert retake.stream_time(tmp_path, clip, 12) == 112.0
    assert retake.stream_time(tmp_path, clip, 90) == retake.PAST_END
    seg = {"kind": "segment", "file": "segments/s01_x.mp4"}
    side(tmp_path, seg, {"start_s": 500.0, "cut_start_s": 497.5, "end_s": 900.0})
    assert retake.stream_time(tmp_path, seg, 10) == 507.5   # its file starts on the keyframe before


def test_stream_time_of_a_tightened_short(tmp_path):
    """A Short plays without its cut pauses: 0:12 into it is later in the stream after each one."""
    short = {"kind": "short", "file": "shorts/v01_t03.mp4"}
    side(tmp_path, short, {"in_s": 200.0, "out_s": 250.0,
                           "tightened": {"pauses": [{"from": 5.0, "to": 7.0}, {"from": 20.0, "to": 21.5}]}})
    assert retake.stream_time(tmp_path, short, 4) == 204.0
    assert retake.stream_time(tmp_path, short, 12) == 214.0   # after the first pause
    assert retake.stream_time(tmp_path, short, 20) == 223.5   # after both


def test_stream_time_of_a_compilation(tmp_path):
    comp = {"kind": "compilation", "file": "compilations/c1.mp4"}
    side(tmp_path, comp, {"parts": [[100.0, 160.0, 0.0], [400.0, 430.0, 60.0]]})
    assert retake.stream_time(tmp_path, comp, 30) == 130.0
    assert retake.stream_time(tmp_path, comp, 65) == 405.0
    assert retake.stream_time(tmp_path, comp, 95) == retake.PAST_END
    old = {"kind": "compilation", "file": "compilations/c0.mp4"}
    side(tmp_path, old, {"segments": ["s01"]})   # cut before parts were kept: unknown, not past the end
    assert retake.stream_time(tmp_path, old, 5) is None


def test_a_compilation_pin_follows_the_preview_the_reviewer_watched(tmp_path, monkeypatch):
    """The review preview joins the segments' whole files (each with its keyframe lead-in), so
    it runs longer than the cut's parts; the preview's length says which timeline it plays."""
    from clippa import media

    comp = {"kind": "compilation", "file": "compilations/c1.mp4"}
    side(tmp_path, comp, {"segments": ["s01", "s02"],
                          "parts": [[100.0, 160.0, 0.0], [400.0, 430.0, 60.0]]})
    side(tmp_path, {"file": "segments/s01_a.mp4"}, {"id": "s01", "cut_start_s": 97.0, "end_s": 160.0})
    side(tmp_path, {"file": "segments/s02_b.mp4"}, {"id": "s02", "cut_start_s": 396.0, "end_s": 430.0})
    preview = tmp_path / "review" / "comp-c1.mp4"
    preview.parent.mkdir()
    preview.write_bytes(b"x")
    monkeypatch.setattr(media, "duration", lambda p: 97.0)    # the joined segment previews
    assert retake.stream_time(tmp_path, comp, 30, preview) == 127.0
    assert retake.stream_time(tmp_path, comp, 65, preview) == 398.0
    monkeypatch.setattr(media, "duration", lambda p: 90.0)    # made again from the cut
    assert retake.stream_time(tmp_path, comp, 65, preview) == 405.0
    assert retake.stream_time(tmp_path, comp, 65) == 405.0     # no preview to go by: the cut's


def test_pinned_lines_go_to_the_planner_on_both_clocks(tmp_path):
    clip = {"kind": "pick", "file": "clips/03_t12_x.mp4"}
    side(tmp_path, clip, {"in_s": 100.0, "out_s": 160.0})
    lines = retake.pinned_lines(tmp_path, clip, "0:12 — cut here\n1:30 — and here\nalso the title")
    assert lines[-2:] == ["- 0:12 into the video = 112.0 s in the stream: cut here",
                          "- 1:30 into the video = past the end of the video: and here"]
    assert retake.pinned_lines(tmp_path, clip, "start 5 s earlier") == []
    assert retake.stream_time(tmp_path, {"kind": "pick", "file": "clips/none.mp4"}, 3) is None
    assert retake.pinned_lines(tmp_path, {"kind": "pick", "file": "clips/none.mp4"}, "0:03 — x")[-1] \
        == "- 0:03 into the video = its stream time is unknown: x"


def test_publish_retake_sends_only_its_own_videos(tmp_path, monkeypatch):
    """publish_retake publishes the retaken item and the videos it re-cut, not the stream."""
    from clippa import actions, notify

    jsonstate.write(tmp_path / "review_state.json", {"v06_w11": {"revision": 4}, "comp-x": {"revision": 2}})
    jsonstate.write(tmp_path / "retakes.json", {"v06_w11": [{"comment_id": "c1", "publish": "pending"}]})
    calls = []
    monkeypatch.setattr(retake, "for_stream", lambda cfg, sdir: cfg)
    monkeypatch.setattr(review, "connect", lambda rc: object())
    monkeypatch.setattr(review, "publish", lambda sdir, cfg, **kw: calls.append(kw) or [])
    monkeypatch.setattr(review, "sync", lambda *a, **k: {})
    monkeypatch.setattr(actions, "_comment", lambda *a: None)
    monkeypatch.setattr(notify, "post", lambda *a, **k: None)
    entry = {"comment_id": "c1", "comment": "start later", "applied": ["cut"], "videos": ["comp-x"]}
    retake.publish_retake({"review": {}, "discord": {"enabled": False, "review_channel_id": ""}},
                          tmp_path, "v06_w11", entry)
    assert calls == [{"keys": ["v06_w11", "comp-x"]}]
    assert jsonstate.read(tmp_path / "retakes.json", {})["v06_w11"][0]["publish"] == "done"
