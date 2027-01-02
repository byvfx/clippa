"""Kitsu previews that fit its upload limit, and a stage that goes on when one doesn't."""
from pathlib import Path
from types import SimpleNamespace

from clippa import review


def test_fit_settings_keeps_540p_for_an_hour_and_shrinks_a_five_hour_compilation():
    h, fps, v, a = review.fit_settings(480, 3600, 30)
    assert (h, fps, a) == (540, 30, 64) and 800 < v < 900
    # comp-gta-6 on kick-139915441: 18,804 s, which the old 150 kbps floor sent over 480 MB
    h, fps, v, a = review.fit_settings(480, 18804, 30)
    assert (h, fps, a) == (240, 15, 32)
    assert (v + a) * 18804 / 8e3 <= 480 * 0.9 + 1
    assert review.fit_settings(480, 7000, 30)[:2] == (360, 30)
    assert review.fit_settings(480, 10 ** 6, 30)[2] == 40   # never asks for nothing
    assert review.fit_settings(480, 0, 30)[0] == 540         # no duration: no crash


def _fake_ffmpeg(monkeypatch, sizes):
    """ffmpeg that writes its output file at the next of `sizes`; returns the calls."""
    calls = []

    def run(cmd, check):
        calls.append(cmd)
        with open(cmd[-1], "wb") as f:
            f.truncate(sizes[len(calls) - 1])

    monkeypatch.setattr(review.media.subprocess, "run", run)
    return calls


def test_render_to_size_tries_again_lower_when_the_encoder_overshoots(tmp_path, monkeypatch):
    rc = {"max_upload_mb": 1, "preview_fps": 30}
    big = tmp_path / "comp.mp4"
    big.write_bytes(b"x" * 2_000_000)
    calls = _fake_ffmpeg(monkeypatch, [1_500_000, 800_000])
    dst = review.render_to_size(big, big, 10, rc, "h264_qsv")
    assert dst.name == "comp.small.mp4" and dst.stat().st_size == 800_000
    first, second = (int(c[c.index("-b:v") + 1].rstrip("k")) for c in calls)
    audio = 64 * 1e3 / 8 * 10   # the fixed audio isn't part of what the video can give up
    assert second == int(first * (0.9e6 - audio) / (1.5e6 - audio))
    assert not (tmp_path / "comp.small.over").exists()
    # reused while it fits
    assert review.render_to_size(big, big, 10, rc, "h264_qsv") == dst and len(calls) == 2


def test_render_to_size_redoes_a_cached_copy_that_does_not_fit(tmp_path, monkeypatch):
    rc = {"max_upload_mb": 1, "preview_fps": 30}
    big = tmp_path / "comp.mp4"
    big.write_bytes(b"x" * 2_000_000)
    (tmp_path / "comp.small.mp4").write_bytes(b"x" * 1_200_000)   # what the old floor left
    calls = _fake_ffmpeg(monkeypatch, [900_000])
    assert review.render_to_size(big, big, 10, rc, "h264_qsv").stat().st_size == 900_000
    assert len(calls) == 1


def test_render_to_size_keeps_its_best_when_both_passes_miss(tmp_path, monkeypatch):
    """Not encoded again on every publish (hours for a 5 h compilation): marked .over."""
    rc = {"max_upload_mb": 1, "preview_fps": 30}
    big = tmp_path / "comp.mp4"
    big.write_bytes(b"x" * 2_000_000)
    calls = _fake_ffmpeg(monkeypatch, [1_500_000, 1_100_000])
    dst = review.render_to_size(big, big, 10, rc, "h264_qsv")
    assert dst.stat().st_size == 1_100_000 and (tmp_path / "comp.small.over").exists()
    assert review.render_to_size(big, big, 10, rc, "h264_qsv") == dst and len(calls) == 2


def test_push_previews_skips_one_too_big_and_publishes_the_rest(tmp_path, capsys,
                                                                 monkeypatch):
    published, lookups = [], []
    monkeypatch.setattr(review, "upload_preview",
                        lambda gazu, task, wfa, text, path, normalize:
                        published.append(path) or {"id": "p1", "revision": 1})
    gazu = SimpleNamespace(
        shot=SimpleNamespace(get_sequence_by_name=lambda proj, name, **k: lookups.append(name)
                             or {"id": "seq"}),
        task=SimpleNamespace(get_task=lambda *a: None))
    monkeypatch.setattr(review, "ensure_task", lambda gazu, entity, ttype: {"id": "t1"})
    items = []
    for key, size in (("comp-gta-6", 2_000_000), ("comp-h3", 500_000)):
        f = tmp_path / f"{key}.mp4"
        f.write_bytes(b"x" * size)
        items.append({"key": key, "kind": "compilation", "seq": key, "seq_title": key,
                      "preview": f, "file": f, "duration_s": 60, "text": "",
                      "type": "Compilation", "meta": {"id": key}})
    rc = {"max_upload_mb": 1, "preview_fps": 30, "normalize": False,
          "host": "http://kitsu.test/api"}
    _, keys, skipped = review.push_previews(gazu, tmp_path, rc, {"id": "pr"}, {"id": "ep"},
                                            {"Compilation": {"id": "tt"}}, {"id": "wfa"},
                                            items, force=False)
    assert keys == ["comp-h3"] and skipped == ["comp-gta-6"] and len(published) == 1
    assert lookups == ["comp-h3"]   # no empty sequence for the skipped one (Grok)
    assert "skipped comp-gta-6: preview is 2 MB" in capsys.readouterr().out


def test_a_skipped_recut_sends_its_old_revision_back_for_review_once(tmp_path, monkeypatch):
    """Grok on #436: Kitsu keeps the previous cut, so its approval mustn't cover the new one."""
    from clippa import jsonstate, review_auto

    comments, again, lookups = [], [], []
    gazu = SimpleNamespace(
        shot=SimpleNamespace(get_sequence_by_name=lambda proj, name, **k: lookups.append(name)
                             or {"id": "seq"}),
        task=SimpleNamespace(add_comment=lambda task, status, text: comments.append(
            (task["id"], status["id"], text))))
    monkeypatch.setattr(review_auto, "republished", lambda sdir, key: again.append(key))
    f = tmp_path / "comp-dsp.mp4"
    f.write_bytes(b"x" * 2_000_000)
    jsonstate.write(tmp_path / "review_state.json",
                    {"comp-dsp": {"task_id": "t9", "preview_mtime": 1.0, "fields": {"a": "b"}}})
    it = {"key": "comp-dsp", "kind": "compilation", "seq": "dsp", "seq_title": "DSP",
          "preview": f, "file": f, "duration_s": 60, "text": "", "type": "Compilation",
          "meta": {"id": "comp-dsp"}}
    rc = {"max_upload_mb": 1, "preview_fps": 30, "normalize": False,
          "host": "http://kitsu.test/api"}
    for _ in range(2):
        state, keys, skipped = review.push_previews(gazu, tmp_path, rc, {"id": "pr"},
                                                    {"id": "ep"}, {}, {"id": "wfa"}, [it],
                                                    force=False)
    assert keys == [] and skipped == ["comp-dsp"] and lookups == []
    assert len(comments) == 1 and comments[0][:2] == ("t9", "wfa")
    assert "previous cut" in comments[0][2] and again == ["comp-dsp"]
    saved = jsonstate.load(tmp_path / "review_state.json")["comp-dsp"]
    assert saved["fields"] == {"a": "b"} and saved["over_mtime"] == f.stat().st_mtime


class _FakeTask:
    """gazu.task's preview calls; `fails` are what each upload_preview_file call raises."""

    def __init__(self, fails=()):
        self.fails, self.calls, self.uploaded = list(fails), [], []

    def add_comment(self, task, status, text):
        self.calls.append("comment")
        return {"id": "c1"}

    def create_preview(self, task, comment):
        self.calls.append("preview")
        return {"id": "p1"}

    def upload_preview_file(self, preview, path, normalize_movie):
        self.calls.append("upload")
        if self.fails:
            raise self.fails.pop(0)
        self.uploaded.append(Path(path).read_bytes())
        return {"id": preview["id"], "revision": 2}

    def set_main_preview(self, preview):
        self.calls.append("main")

    def remove_comment(self, comment):
        self.calls.append("remove")


def test_upload_preview_retries_a_failed_read_from_a_local_copy(tmp_path, capsys):
    """Windows refused one big read of a preview on the NAS share (EINVAL), kick-139915441."""
    f = tmp_path / "comp-gta-6.small.mp4"
    f.write_bytes(b"video")
    task = _FakeTask([OSError(22, "Invalid argument")])
    preview = review.upload_preview(SimpleNamespace(task=task), {"id": "t1"}, {"id": "wfa"},
                                    "", f, False)
    assert preview == {"id": "p1", "revision": 2} and task.uploaded == [b"video"]
    assert task.calls == ["comment", "preview", "upload", "upload", "main"]
    assert "uploading a local copy" in capsys.readouterr().out


def test_a_failed_upload_leaves_no_empty_revision(tmp_path):
    import pytest
    import requests

    f = tmp_path / "s10.small.mp4"
    f.write_bytes(b"video")
    for fails, uploads in (([requests.ConnectionError("reset")], 1),   # not retried
                           ([OSError(22, "x"), OSError(22, "x")], 2)):
        task = _FakeTask(fails)
        with pytest.raises(OSError):
            review.upload_preview(SimpleNamespace(task=task), {"id": "t1"}, {"id": "wfa"},
                                  "", f, False)
        assert task.calls == ["comment", "preview"] + ["upload"] * uploads + ["remove"]


def _stub_publish(monkeypatch, keys_in_stream):
    """review.publish with every Kitsu and ffmpeg step stubbed; returns what reached each step."""
    seen = {}
    monkeypatch.setattr(review, "for_stream", lambda cfg, sdir: cfg)
    monkeypatch.setattr(review, "items", lambda sdir, kinds, cfg: [{"key": k} for k in keys_in_stream])
    monkeypatch.setattr(review, "render_previews", lambda sdir, cfg, todo: seen.update(rendered=[i["key"] for i in todo]))
    gazu = SimpleNamespace(task=SimpleNamespace(get_task_status_by_short_name=lambda s: {}),
                           shot=SimpleNamespace(get_episode_by_name=lambda p, n: {"id": "ep"}))
    monkeypatch.setattr(review, "connect", lambda rc: gazu)
    monkeypatch.setattr(review, "ensure_project", lambda g, name: ({}, {}))
    monkeypatch.setattr(review, "project_name", lambda cfg: "p")
    monkeypatch.setattr(review, "episode_name", lambda sdir, rc, tz: "e")

    def push(gazu, sdir, rc, proj, ep, types, wfa, todo, force):
        seen["pushed"] = [i["key"] for i in todo]
        return {i["key"]: {} for i in todo}, seen["pushed"], []

    monkeypatch.setattr(review, "push_previews", push)
    monkeypatch.setattr(review, "fill_columns", lambda g, p, shown, state, path: state)
    monkeypatch.setattr(review, "make_playlists", lambda *a: None)
    monkeypatch.setattr(review, "attach_thumbnails", lambda sdir, cfg, g, keys=None: seen.update(covers=keys))
    return seen


def test_publish_with_keys_touches_only_those_items(tmp_path, monkeypatch):
    """A retake of one Short on an old stream whose previews were pruned re-encoded every
    segment's preview and put each back in Kitsu as a new revision (hand test, 2026-12-03):
    publish(keys=...) checks, renders and sends only those items; covers are attached as
    before (only the changed ones go up), so a clip's re-picked cover reaches its Shorts too."""
    cfg = {"review": {"include": ["segments", "shorts"], "checks": False, "host": "h"},
           "schedule": {"timezone": "UTC", "stream_budget": {}}, "thumbnail": {"kitsu": True}}
    seen = _stub_publish(monkeypatch, ["s04_a", "s06_b", "v06_w11", "comp-x"])
    assert review.publish(tmp_path, cfg, keys=["v06_w11", "comp-x"]) == ["v06_w11", "comp-x"]
    assert seen == {"rendered": ["v06_w11", "comp-x"], "pushed": ["v06_w11", "comp-x"], "covers": None}
    seen = _stub_publish(monkeypatch, ["s04_a", "v06_w11"])
    review.publish(tmp_path, cfg)   # no keys: the whole stream, as the review stage does
    assert seen["rendered"] == ["s04_a", "v06_w11"] and seen["covers"] is None


def _published_item(sdir: Path, key: str, cfg_kind: str = "short") -> dict:
    f = sdir / "shorts" / f"{key}.mp4"
    f.parent.mkdir(exist_ok=True)
    f.write_bytes(b"cut")
    return {"key": key, "kind": cfg_kind, "file": f, "preview": sdir / "review" / f"{key}.mp4"}


def test_already_published_is_the_same_video_whether_or_not_its_preview_is_there(tmp_path):
    """#514: a pruned preview of an unchanged video isn't a new revision."""
    import os

    it = _published_item(tmp_path, "v06_w11")
    st = {"preview_id": "p1", "preview_mtime": 1.0, "video": review.video_id(it["file"])}
    assert review.already_published(tmp_path, it, st)
    assert not it["preview"].exists()
    assert review.already_published(tmp_path, it, {**st, "file": "shorts/v06_w11.mp4"})
    assert not review.already_published(tmp_path, it, {**st, "file": "shorts/v07_w12.mp4"})  # renumbered
    os.utime(it["file"], ns=(0, st["video"]["mtime_ns"] + 1_000_000_000))   # the share's rounding
    assert review.already_published(tmp_path, it, st)
    os.utime(it["file"], ns=(0, st["video"]["mtime_ns"] + 60 * 10**9))     # re-cut
    assert not review.already_published(tmp_path, it, st)
    os.utime(it["file"], ns=(0, st["video"]["mtime_ns"]))
    it["file"].write_bytes(b"a new cut")
    os.utime(it["file"], ns=(0, st["video"]["mtime_ns"]))
    assert not review.already_published(tmp_path, it, st)                             # another size
    assert not review.already_published(tmp_path, it, None)                           # never published
    assert not review.already_published(tmp_path, it, {"video": st["video"]})         # no revision yet
    it["file"].unlink()
    assert not review.already_published(tmp_path, it, st)                             # no video to compare


def test_already_published_reads_an_entry_from_before_the_video_was_recorded(tmp_path):
    it = _published_item(tmp_path, "s04_a")
    v = it["file"].stat().st_mtime
    assert review.already_published(tmp_path, it, {"preview_id": "p1", "preview_mtime": v + 30})
    assert not review.already_published(tmp_path, it, {"preview_id": "p1", "preview_mtime": v - 30})


def test_publish_after_a_prune_renders_and_sends_only_the_changed_videos(tmp_path, monkeypatch):
    """kick-131151926, 2026-12-03: a whole-stream publish of a 56-day-old stream re-encoded every
    pruned preview (~6 h of video) and would have sent ~15 approved, uploaded videos back to
    waiting for approval. Unchanged videos are left out of render and push; --force sends all."""
    import os

    from clippa import jsonstate

    cfg = {"review": {"include": ["shorts"], "checks": False, "host": "h"},
           "schedule": {"timezone": "UTC", "stream_budget": {}}, "thumbnail": {"kitsu": False}}
    its = [_published_item(tmp_path, k) for k in ("v01_a", "v02_b", "v03_c")]
    jsonstate.write(tmp_path / "review_state.json",
                    {it["key"]: {"preview_id": "p", "preview_mtime": 1.0,
                                 "video": review.video_id(it["file"])} for it in its[:2]})
    new = its[1]["file"].stat().st_mtime_ns + 600 * 10**9
    os.utime(its[1]["file"], ns=(new, new))   # v02 re-cut since; v03 never published
    seen = _stub_publish(monkeypatch, [])
    monkeypatch.setattr(review, "items", lambda sdir, kinds, cfg: [dict(it) for it in its])
    shown = {}
    monkeypatch.setattr(review, "fill_columns",
                        lambda g, p, todo, state, path: shown.update(keys=[i["key"] for i in todo]) or state)
    review.publish(tmp_path, cfg)
    assert seen["rendered"] == seen["pushed"] == ["v02_b", "v03_c"]
    assert shown["keys"] == ["v01_a", "v02_b", "v03_c"]   # its columns are still kept up to date
    review.publish(tmp_path, cfg, force=True)
    assert seen["rendered"] == seen["pushed"] == ["v01_a", "v02_b", "v03_c"]


def test_push_previews_records_the_video_it_published(tmp_path, monkeypatch):
    monkeypatch.setattr(review, "upload_preview", lambda *a: {"id": "p1", "revision": 1})
    monkeypatch.setattr(review, "ensure_task", lambda gazu, entity, ttype: {"id": "t1"})
    gazu = SimpleNamespace(shot=SimpleNamespace(get_sequence_by_name=lambda *a, **k: {"id": "seq"}))
    it = _published_item(tmp_path, "comp-x", "compilation")
    it["preview"].parent.mkdir()
    it["preview"].write_bytes(b"p")
    it.update(seq="x", seq_title="X", duration_s=60, text="", type="Compilation", meta={"id": "comp-x"})
    rc = {"max_upload_mb": 1, "preview_fps": 30, "normalize": False, "host": "http://kitsu.test/api"}
    it["video"] = review.video_id(it["file"])   # as render_previews took it, before the render
    it["file"].write_bytes(b"a retake's cut, written during the upload")
    state, keys, _ = review.push_previews(gazu, tmp_path, rc, {"id": "pr"}, {"id": "ep"},
                                          {"Compilation": {"id": "tt"}}, {"id": "wfa"}, [it], False)
    assert keys == ["comp-x"] and state["comp-x"]["video"] == it["video"]
    assert not review.already_published(tmp_path, it, state["comp-x"])   # the new cut still goes up


def test_a_recut_compilation_is_joined_again_though_its_segment_previews_are_older(tmp_path,
                                                                                   monkeypatch):
    import os

    calls = _fake_ffmpeg(monkeypatch, [10, 10])
    part, comp, dst = (tmp_path / n for n in ("s01.mp4", "comp.mp4", "comp-x.mp4"))
    for f, t in ((part, 100), (dst, 200), (comp, 150)):
        f.write_bytes(b"x")
        os.utime(f, (t, t))
    assert review.concat_previews([part], dst, comp) == dst and calls == []
    os.utime(comp, (300, 300))   # re-cut after its preview was joined
    review.concat_previews([part], dst, comp)
    assert len(calls) == 1


def _render_setup(tmp_path, monkeypatch, its, segs=()):
    """render_previews over `its` with ffmpeg faked (it writes a 10-byte file); returns its calls."""
    monkeypatch.setattr(review, "items", lambda sdir, kinds, cfg: list(segs))
    calls = []

    def run(cmd, check):
        calls.append(cmd)
        Path(cmd[-1]).write_bytes(b"x" * 10)

    monkeypatch.setattr(review.media.subprocess, "run", run)
    cfg = {"review": {"preview_codec": "libx264", "preview_height": 540, "preview_quality": 23,
                      "preview_fps": 30, "max_upload_mb": 100}, "cut": {"clip_codec": "libx264"}}
    return calls, lambda: review.render_previews(tmp_path, cfg, [dict(it) for it in its])


def test_a_cut_put_back_with_an_older_mtime_gets_a_new_preview(tmp_path, monkeypatch):
    """Copilot on #519: a video of another size whose mtime is older than its cached preview (a
    copy that kept the mtime) reused the preview of the cut that went up, so a --force publish
    sent the old cut under the new video's stamp and later publishes skipped the new one."""
    import os

    from clippa import jsonstate

    it = _published_item(tmp_path, "v06_w11")
    it.update(duration_s=40, meta={"id": "v06"})
    it["preview"].parent.mkdir()
    it["preview"].write_bytes(b"the old cut's preview")
    jsonstate.write(tmp_path / "review_state.json",
                    {"v06_w11": {"preview_id": "p", "preview_mtime": it["preview"].stat().st_mtime,
                                 "video": review.video_id(it["file"])}})
    calls, render = _render_setup(tmp_path, monkeypatch, [it])
    render()
    assert calls == []   # the same video: its preview stands
    old = it["file"].stat().st_mtime_ns - 3600 * 10**9
    it["file"].write_bytes(b"the kept cut, put back")
    os.utime(it["file"], ns=(old, old))
    render()
    assert len(calls) == 1 and it["preview"].read_bytes() == b"x" * 10


def test_a_compilation_isnt_joined_from_a_re_cut_segments_old_preview(tmp_path, monkeypatch):
    """Copilot on #519: `publish --only compilations` after a segment re-cut joined the segment's
    old preview and stamped the compilation's new video on it. Encoded from its own file instead."""
    import os

    seg = _published_item(tmp_path, "s01_a", "segment")
    seg["meta"] = {"id": "s01"}
    (tmp_path / "review").mkdir()
    sp = tmp_path / "review" / "s01_a.mp4"
    sp.write_bytes(b"old")
    comp = _published_item(tmp_path, "comp-x", "compilation")
    comp.update(segments=["s01"], duration_s=60, meta={"id": "comp-x"})
    calls, render = _render_setup(tmp_path, monkeypatch, [comp], [seg])
    render()
    assert len(calls) == 1 and "concat" in calls[0]   # a fresh segment preview is joined
    later = sp.stat().st_mtime_ns + 60 * 10**9
    os.utime(seg["file"], ns=(later, later))            # the segment re-cut since
    os.utime(comp["file"], ns=(later, later))
    render()
    assert len(calls) == 2 and "concat" not in calls[1] and str(comp["file"]) in calls[1]


def test_a_cached_preview_of_the_file_a_key_used_to_name_isnt_reused(tmp_path):
    it = _published_item(tmp_path, "s04_a", "segment")
    it["preview"].parent.mkdir()
    it["preview"].write_bytes(b"p")
    st = {"preview_id": "p", "preview_mtime": it["preview"].stat().st_mtime,
          "file": "shorts/s04_a.mp4"}
    assert review.current_preview(it["preview"], it, st, tmp_path)
    assert not review.current_preview(it["preview"], it, {**st, "file": "segments/s04_old.mp4"},
                                      tmp_path)
