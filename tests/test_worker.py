import json

import pytest

from clippa import jsonstate, stages, worker

SLOW = ["signals", "transcribe", "score", "segments", "cut", "meta", "thumbs", "shorts", "review"]


def cfg(fast_lane=True, stages=SLOW):
    return {"worker": {"stages": list(stages), "fast_lane": fast_lane, "notify": True}}


def test_plan_fast_lane(tmp_path):
    c = cfg()
    assert worker.plan(c, tmp_path, lane="fast") == [
        "signals", "transcribe", "score", "segments",
        "clips", "clips_meta", "clips_thumbs", "shorts", "clips_review"]
    assert worker.plan(c, tmp_path, lane="slow") == ["cut", "meta", "thumbs", "review"]
    assert worker.plan(c, tmp_path, ["meta", "cut"]) == ["cut", "meta"]


def test_faces_runs_after_the_fast_lane_before_the_slow_cut(tmp_path):
    with_faces = [*SLOW[:4], "faces", *SLOW[4:]]
    assert worker.plan(cfg(stages=with_faces), tmp_path, lane="slow") == ["faces", "cut", "meta", "thumbs", "review"]
    assert "faces" not in worker.plan(cfg(stages=with_faces), tmp_path, lane="fast")
    off = worker.plan(cfg(fast_lane=False, stages=with_faces), tmp_path)
    assert off.index("segments") < off.index("faces") < off.index("cut") < off.index("thumbs")


def test_plan_without_fast_lane_has_no_clips_stages(tmp_path):
    assert not [s for s in worker.plan(cfg(fast_lane=False), tmp_path) if s.startswith("clips")]


def test_plan_without_score_has_no_clips_stages(tmp_path):
    stages = [s for s in SLOW if s != "score"]
    assert "clips" not in worker.plan(cfg(stages=stages), tmp_path)


def test_preshow_uses_its_own_stages(tmp_path, defaults):
    (tmp_path / "meta.json").write_text(json.dumps({"kind": "preshow"}), encoding="utf-8")
    assert worker.plan(defaults, tmp_path) == defaults["preshow"]["stages"]


def test_stage_args():
    on, off = cfg()["worker"], cfg(fast_lane=False)["worker"]
    assert worker.stage_args("clips", "s", on) == ["cut", "s", "picks"]
    assert worker.stage_args("cut", "s", on) == ["cut", "s", "segments", "compilations"]
    assert worker.stage_args("cut", "s", off) == ["cut", "s"]
    assert worker.stage_args("clips_meta", "s", on) == ["meta", "s", "--missing"]
    assert worker.stage_args("meta", "s", off) == ["meta", "s"]
    assert worker.stage_args("transcribe", "s", on) == ["transcribe", "s", "--force"]
    assert worker.stage_args("clips_review", "s", on) == ["review", "publish", "s"]
    assert worker.stage_args("review", "s", {**on, "notify": False}) == [
        "review", "publish", "s", "--no-notify"]


def test_cut_before():
    on, off = cfg()["worker"], cfg(fast_lane=False)["worker"]
    assert worker.cut_before("clips_meta", on) == ("clips", ("clips",))
    assert worker.cut_before("shorts", on) == ("clips", ("clips",))
    assert worker.cut_before("meta", on) == ("cut", ("segments", "compilations"))
    assert worker.cut_before("meta", off) == ("cut", ("segments", "compilations", "clips"))
    assert worker.cut_before("transcribe", on) is None


def test_without_fast_lane_shorts_follow_the_cut(tmp_path):
    """B17: Shorts are cut from clips/, which only the slow cut makes then; and after meta,
    which titles those clips (a Short's draft takes its clip's title)."""
    order = worker.plan(cfg(fast_lane=False), tmp_path)
    assert order.index("cut") < order.index("meta") < order.index("shorts")
    assert order.index("shorts") == order.index("meta") + 1
    assert order[-1] == "review"


def test_an_empty_cut_folder_is_not_done(tmp_path):
    """B14: cut makes segments/ before cutting anything; a crashed cut isn't done."""
    run = worker.Run(tmp_path, cfg()["worker"])
    (tmp_path / "segments").mkdir()
    (tmp_path / "clips").mkdir()
    assert not run.done("cut") and not run.done("clips")
    (tmp_path / "segments" / "s01_x.json").write_text("{}", encoding="utf-8")
    (tmp_path / "clips" / "01_x_y.json").write_text("{}", encoding="utf-8")
    assert run.done("cut") and run.done("clips")


def wcfg():
    return {**cfg()["worker"], "stale_minutes": 10}


def test_heartbeat_survives_any_error(tmp_path, monkeypatch):
    """#77 L11: a failed beat is logged and the next one retries; the thread never dies."""
    run = worker.Run(tmp_path, wcfg())
    run.acquire()
    run._stop.set()  # no background beats: drive them by hand
    monkeypatch.setattr(worker, "write_json", lambda p, d: (_ for _ in ()).throw(RuntimeError("x")))
    assert run.beat() is True
    monkeypatch.undo()
    assert run.beat() is True
    run.release()
    assert not (tmp_path / ".run.lock").exists()


def test_release_after_a_takeover_leaves_the_new_holder_alone(tmp_path):
    """#77 L11: the old holder neither deletes the new lock nor saves over run.json."""
    old = worker.Run(tmp_path, wcfg())
    old.acquire()
    old._stop.set()
    (tmp_path / ".run.lock").write_text("other:1", encoding="utf-8")
    worker.write_json(tmp_path / "run.json", {"worker": "other:1", "stages": {}})
    assert old.beat() is False and old.lost
    assert old.save() is False  # a stage finishing after the takeover writes nothing either
    old.release()
    assert (tmp_path / ".run.lock").read_text(encoding="utf-8") == "other:1"
    assert jsonstate.read_or(tmp_path / "run.json", {})["worker"] == "other:1"


def test_a_takeover_is_serialized(tmp_path, monkeypatch):
    """#77 L11 (Copilot on #106): the stale check, takeover and first heartbeat happen under
    the takeover lock, so a second taker finds a fresh heartbeat and gets Busy."""
    (tmp_path / ".run.lock").write_text("gone:1", encoding="utf-8")
    worker.write_json(tmp_path / "run.json", {"worker": "gone:1", "heartbeat": "2026-01-01T00:00:00+00:00"})
    seen = []
    real_read = jsonstate.read_or
    monkeypatch.setattr(jsonstate, "read_or",
                        lambda p, d: seen.append((tmp_path / ".run.lock.lock").exists()) or real_read(p, d))
    first = worker.Run(tmp_path, wcfg())
    seen.clear()
    first.acquire()
    first._stop.set()
    assert seen and all(seen)  # every read of the old heartbeat was under the takeover lock
    with pytest.raises(worker.Busy):
        worker.Run(tmp_path, wcfg()).acquire()
    assert first.holds() and not (tmp_path / ".run.lock.lock").exists()


def test_snapshot_retries_a_dict_changing_size(monkeypatch):
    calls = []
    real = worker.copy.deepcopy

    def flaky(d):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("dictionary changed size during iteration")
        return real(d)
    monkeypatch.setattr(worker.copy, "deepcopy", flaky)
    assert worker.snapshot({"a": 1}) == {"a": 1} and len(calls) == 2


def test_every_stage_has_a_cli_command():
    from clippa import stages
    for st in stages.STAGES:
        for wc in ({"fast_lane": True, "notify": True}, {"fast_lane": False, "notify": False}):
            args = stages.argv(st.name, "S", wc)
            assert "S" in args and args[0] in {"signals", "transcribe", "score", "segments", "cut",
                                               "meta", "thumbs", "shorts", "review", "faces", "cast", "music"}


def test_run_from_follows_the_planned_order():
    """`run --from cut` without the fast lane redoes Shorts (cut from cut's clips);
    `--from shorts` doesn't recut."""
    from clippa import stages
    off, on = cfg(fast_lane=False)["worker"], cfg()["worker"]
    assert stages.from_stage("cut", off)[:3] == ["cut", "meta", "shorts"]
    assert "cut" not in stages.from_stage("shorts", off)
    assert stages.from_stage("cut", on) == ["cut", "meta", "thumbs", "review"]
    assert stages.from_stage("shorts", on)[0] == "shorts" and "cut" in stages.from_stage("shorts", on)


def test_run_passes_a_show_pin_to_its_stages(tmp_path, defaults, monkeypatch):
    """`clippa --show c404 run <stream>`: each stage child gets --show c404 too."""
    from clippa import config
    cfg = {**defaults, "shows": {"c404": {"channels": ["don"], "overrides": {}}}}
    calls = []
    monkeypatch.setattr(worker.subprocess, "call", lambda cmd, **kw: calls.append(cmd) or 0)
    monkeypatch.setattr(worker, "keep_awake", lambda on: None)
    assert worker.run_stream(config.pin_show(cfg, "c404"), tmp_path, stages=["signals"], force=True)
    assert calls[0][3:7] == ["--show", "c404", "signals", str(tmp_path)]
    calls.clear()
    worker.run_stream(cfg, tmp_path, stages=["signals"], force=True)
    assert "--show" not in calls[0]


def test_without_kitsu_the_review_stages_are_skipped_and_the_run_is_done(tmp_path, defaults, monkeypatch):
    """#434: [review] host empty: no review publish, the run ends done with the videos in the
    folder, and once Kitsu is set up a run that reaches review sends them there."""
    calls = []
    monkeypatch.setattr(worker.subprocess, "call", lambda cmd, **kw: calls.append(cmd[3:5]) or 0)
    monkeypatch.setattr(worker, "keep_awake", lambda on: None)
    defaults["review"]["host"] = ""
    assert worker.run_stream(defaults, tmp_path, stages=["signals", "clips_review", "review"], force=True)
    run = jsonstate.read_or(tmp_path / "run.json", {})
    assert calls == [["signals", str(tmp_path)]]
    assert run["stages"]["review"] == {"status": "skipped", "note": worker.NO_KITSU}
    assert run["stages"]["clips_review"]["status"] == "skipped" and run["review_off"]
    assert "clips_ready" not in run  # nothing went to review
    calls.clear()
    assert worker.run_stream(defaults, tmp_path, stages=["clips_review", "review"])  # still no Kitsu
    assert calls == [] and jsonstate.read_or(tmp_path / "run.json", {})["review_off"]
    # review: once Kitsu is set up, a plain run sends what was skipped (no --force needed)
    defaults["review"]["host"] = "http://kitsu.test/api"
    assert worker.run_stream(defaults, tmp_path, stages=["clips_review", "review"])
    assert calls == [["review", "publish"], ["review", "publish"]]
    run = jsonstate.read_or(tmp_path / "run.json", {})
    assert "review_off" not in run and run["stages"]["review"]["status"] == "done"


def test_the_slow_review_ends_the_clips_no_kitsu_skip(tmp_path, defaults, monkeypatch):
    # #466 review: the slow lane has no clips_review, but its publish sends the clips too
    monkeypatch.setattr(worker.subprocess, "call", lambda cmd, **kw: 0)
    monkeypatch.setattr(worker, "keep_awake", lambda on: None)
    defaults["review"]["host"] = ""
    assert worker.run_stream(defaults, tmp_path, stages=["clips_review"])  # the fast lane, no Kitsu
    defaults["review"]["host"] = "http://kitsu.test/api"
    assert worker.run_stream(defaults, tmp_path, stages=["review"])  # the slow lane, Kitsu now
    run = jsonstate.read_or(tmp_path / "run.json", {})
    assert run["stages"]["clips_review"] == {"status": "done", "note": "sent with review"}
    assert "review_off" not in run


def test_a_pause_before_review_keeps_the_clips_out_of_review(tmp_path, defaults, monkeypatch):
    # Grok on #466: the slow lane stepping aside before publish sent nothing, so no clips_ready
    calls = []
    monkeypatch.setattr(worker.subprocess, "call", lambda cmd, **kw: calls.append(cmd[3:5]) or 0)
    monkeypatch.setattr(worker, "keep_awake", lambda on: None)
    defaults["review"]["host"] = ""
    assert worker.run_stream(defaults, tmp_path, stages=["clips_review", "review"])
    defaults["review"]["host"] = "http://kitsu.test/api"
    assert worker.run_stream(defaults, tmp_path, stages=["review"], step_aside=lambda: "clips first")
    run = jsonstate.read_or(tmp_path / "run.json", {})
    assert calls == [] and run["review_off"] and "clips_ready" not in run
    assert run["paused"].startswith("before review")
    assert worker.run_stream(defaults, tmp_path, stages=["review"])  # its turn: published now
    run = jsonstate.read_or(tmp_path / "run.json", {})
    assert calls == [["review", "publish"]] and "review_off" not in run


def test_nothing_cut_ends_the_no_kitsu_flag(tmp_path, defaults, monkeypatch):
    # Grok on #466: with Kitsu set up and the cuts gone, review is skipped for that, not for Kitsu
    monkeypatch.setattr(worker.subprocess, "call", lambda cmd, **kw: 0)
    monkeypatch.setattr(worker, "keep_awake", lambda on: None)
    defaults["review"]["host"] = ""
    assert worker.run_stream(defaults, tmp_path, stages=["review"])
    assert jsonstate.read_or(tmp_path / "run.json", {})["review_off"]
    defaults["review"]["host"] = "http://kitsu.test/api"
    monkeypatch.setattr(worker, "cut_before", lambda stage, wc: ("cut", ("segments",)))
    monkeypatch.setattr(worker, "cut_videos", lambda d, kinds=None: [])
    run = jsonstate.read_or(tmp_path / "run.json", {})
    run["stages"]["cut"] = {"status": "done"}
    jsonstate.write(tmp_path / "run.json", run)
    assert worker.run_stream(defaults, tmp_path, stages=["review"])
    run = jsonstate.read_or(tmp_path / "run.json", {})
    assert run["stages"]["review"]["note"] == "nothing was cut" and "review_off" not in run


def test_a_failed_publishs_previews_dont_count_once_kitsu_is_back(tmp_path, defaults, monkeypatch):
    # Copilot on #466: a no-Kitsu skip over a failed publish, then Kitsu: publish again, not "output found"
    calls = []
    monkeypatch.setattr(worker.subprocess, "call", lambda cmd, **kw: calls.append(cmd[3:5]) or 0)
    monkeypatch.setattr(worker, "keep_awake", lambda on: None)
    monkeypatch.setattr(worker, "output_found", lambda d, stage: stage == "review")  # its previews
    jsonstate.write(tmp_path / "run.json", {"stages": {"review": {"status": "failed"}}})
    defaults["review"]["host"] = ""
    assert worker.run_stream(defaults, tmp_path, stages=["review"])
    defaults["review"]["host"] = "http://kitsu.test/api"
    assert worker.run_stream(defaults, tmp_path, stages=["review"], step_aside=lambda: "clips first")
    assert calls == [] and jsonstate.read_or(tmp_path / "run.json", {})["stages"]["review"]["status"] == "todo"
    assert worker.run_stream(defaults, tmp_path, stages=["review"])  # after the pause too
    assert calls == [["review", "publish"]]


def test_nothing_cut_in_the_slow_lane_keeps_the_clips_no_kitsu_flag(tmp_path, defaults, monkeypatch):
    # Copilot on #466: the clips are still in the folder, so no clips_ready and no "in review"
    monkeypatch.setattr(worker.subprocess, "call", lambda cmd, **kw: 0)
    monkeypatch.setattr(worker, "keep_awake", lambda on: None)
    defaults["review"]["host"] = ""
    assert worker.run_stream(defaults, tmp_path, stages=["clips_review"])
    monkeypatch.setattr(worker, "cut_before", lambda stage, wc: ("cut", ("segments",)) if stage == "review" else None)
    monkeypatch.setattr(worker, "cut_videos", lambda d, kinds=None: [])
    run = jsonstate.read_or(tmp_path / "run.json", {})
    run["stages"]["cut"] = {"status": "done"}
    jsonstate.write(tmp_path / "run.json", run)
    assert worker.run_stream(defaults, tmp_path, stages=["review"])
    run = jsonstate.read_or(tmp_path / "run.json", {})
    assert run["stages"]["review"]["note"] == "nothing was cut"
    assert run["review_off"] and "clips_ready" not in run


def test_take_local_runs_imported_files(tmp_path, defaults):
    # #434: off by default (run by hand); on, an import of a show's (or of any, without shows)
    cfg = {**defaults, "shows": {}, "paths": {**defaults["paths"], "streams": tmp_path}}
    d = tmp_path / "local-night-abc123"
    d.mkdir()
    jsonstate.write(d / "meta.json", {"platform": "local", "channel": "local"})
    (tmp_path / "local-unfinished-abc123").mkdir()  # no meta.json: still importing
    assert worker.pending(cfg) == []
    cfg["worker"] = {**cfg["worker"], "take_local": True}
    assert worker.pending(cfg) == [d]
    cfg["shows"] = {"kino": {"channels": ["kino"], "overrides": {}}}
    assert worker.pending(cfg) == []  # a file of no show's, with shows set up
    jsonstate.write(d / "meta.json", {"platform": "local", "channel": "kino"})
    assert worker.pending(cfg) == [d]
    jsonstate.write(d / "meta.json", ["not", "an", "object"])  # PR 2 review: skipped, not a crash
    assert worker.pending(cfg) == []


def test_a_broken_stream_config_doesnt_stop_the_run_before_review(tmp_path, defaults, monkeypatch):
    # review: kitsu_on runs in the worker, not a stage child; the stage's own log says what's wrong
    from clippa import errors

    def broken(cfg, d):
        raise errors.ClipperError("config.toml: bad")
    monkeypatch.setattr(worker, "for_stream", broken)
    assert worker.kitsu_on(defaults, tmp_path)


def test_face_framed_shorts_render_again_after_the_face_scan(tmp_path, defaults, monkeypatch):
    """Copilot on #164: the fast lane's Shorts come before `faces`, so a focus = "face"
    panel kept its middle; the slow lane renders them again once faces.json is there."""
    cam = {"panels": [{"src": [0.7, 0.6, 0.3, 0.4], "focus": "face"}]}
    c = {**defaults, "worker": {**defaults["worker"], "fast_lane": True,
                                "stages": [*SLOW[:4], "faces", *SLOW[4:]]},
         "shorts": {**defaults["shorts"], "layouts": {"cam": cam}}}
    calls = []
    monkeypatch.setattr(worker.subprocess, "call", lambda cmd, **kw: calls.append(cmd[3]) or 0)
    monkeypatch.setattr(worker, "keep_awake", lambda on: None)
    (tmp_path / "shorts.json").write_text("{}")  # the fast lane rendered them
    assert worker.run_stream(c, tmp_path, lane="slow")
    assert calls[:2] == ["faces", "shorts"]
    calls.clear()
    assert worker.run_stream(c, tmp_path, lane="slow")  # faces done before: no second pass
    assert "shorts" not in calls
    plain = {**c, "shorts": {**c["shorts"], "layouts": {"cam": {"panels": [{"src": [0, 0, 1, 1]}]}}}}
    assert not worker.shorts_after_faces(plain, tmp_path, worker.default_stages(plain, tmp_path),
                                         worker.plan(plain, tmp_path, lane="slow"))


def test_a_forced_run_passes_force_to_the_stages_that_refuse_reruns(defaults):
    wc = defaults["worker"]
    assert stages.argv("score", "kick-1", wc) == ["score", "kick-1"]
    assert stages.argv("score", "kick-1", wc, force=True) == ["score", "kick-1", "--force"]
    assert "--force" in stages.argv("cut", "kick-1", wc, force=True)
    assert "--force" not in stages.argv("meta", "kick-1", wc, force=True)


def test_a_pre_show_is_known_by_its_meta_kind(tmp_path):
    """states.is_preshow: the worker and segments ask it, preshow.py no longer owns it."""
    from clippa.states import PRESHOW_PREFIX, is_preshow

    d = tmp_path / f"{PRESHOW_PREFIX}abc123"
    d.mkdir()
    assert not is_preshow(d)                       # no meta.json yet
    jsonstate.write(d / "meta.json", {"kind": "preshow", "stream_id": d.name})
    assert is_preshow(d)
    jsonstate.write(d / "meta.json", {"stream_id": "kick-1"})
    assert not is_preshow(d)


def test_a_failed_stage_is_recorded_with_the_logs_last_lines(tmp_path, defaults, monkeypatch):
    """A stage child that exits non-zero: run.json names the stage, its exit code and the log's
    tail, and run_stream returns False so the worker moves on (wiki: How the processes talk)."""
    def fake_call(cmd, stdout=None, **kw):
        stdout.write(f"reading windows.json\n{tmp_path / 'source.ts'}: Invalid data\nTraceback: boom\n")
        return 3
    monkeypatch.setattr(worker.subprocess, "call", fake_call)
    monkeypatch.setattr(worker, "keep_awake", lambda on: None)
    assert worker.run_stream(defaults, tmp_path, stages=["signals"], force=True) is False
    run = jsonstate.read_or(tmp_path / "run.json", {})
    assert run["status"] == "failed" and run["stages"]["signals"]["status"] == "failed"
    assert run["stages"]["signals"]["exit"] == 3 and run["error"].startswith("signals exited 3: ") and "boom" in run["error"]
    assert str(tmp_path) not in run["error"] and "source.ts: Invalid data" in run["error"]   # ffmpeg's own line
    assert (tmp_path / "run_signals.log").read_text(encoding="utf-8").rstrip().endswith("boom")
    assert not (tmp_path / ".run.lock").exists()   # released, so the next worker pass can retry


def test_a_rejected_key_holds_the_stream_until_a_key_changes(tmp_path, defaults, monkeypatch):
    """A stage that exits KEY_REJECTED (a provider's 401): the attempt is given back, and
    pending() leaves the stream alone until the keys' fingerprint changes, then takes it at
    once instead of waiting out retry_minutes."""
    from clippa.errors import KEY_REJECTED

    for env in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY", "LOCAL_LLM_API_KEY"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "old")
    cfg = {**defaults, "shows": {}, "paths": {**defaults["paths"], "streams": tmp_path}}
    d = tmp_path / "kick-1"
    (d / "live").mkdir(parents=True)
    jsonstate.write(d / "live" / "state.json", {"status": "done", "channel": "x"})

    def refused(cmd, stdout=None, **kw):
        stdout.write("Claude API rejected ANTHROPIC_API_KEY (401): invalid x-api-key\n")
        return KEY_REJECTED
    monkeypatch.setattr(worker.subprocess, "call", refused)
    monkeypatch.setattr(worker, "keep_awake", lambda on: None)
    assert worker.run_stream(cfg, d, stages=["score"], force=True) is False
    run = jsonstate.read_or(d / "run.json", {})
    assert run["status"] == "failed" and run["attempts"] == 0 and run["key_rejected"]
    assert worker.pending(cfg) == []            # same key: held, not retried
    monkeypatch.setenv("ANTHROPIC_API_KEY", "new")
    assert worker.pending(cfg) == [d]           # a key changed: now, not in retry_minutes

    monkeypatch.setattr(worker.subprocess, "call", lambda cmd, **kw: 0)
    assert worker.run_stream(cfg, d, stages=["score"], force=True)
    assert "key_rejected" not in jsonstate.read_or(d / "run.json", {})


def test_the_held_fingerprint_is_the_one_the_stage_started_with(tmp_path, defaults, monkeypatch):
    """Copilot on #281: a key replaced while the stage ran is a change, so the stream is taken
    again at once instead of held on the new key's fingerprint."""
    from clippa.errors import KEY_REJECTED

    for env in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY", "LOCAL_LLM_API_KEY"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "old")
    cfg = {**defaults, "shows": {}, "paths": {**defaults["paths"], "streams": tmp_path}}
    d = tmp_path / "kick-2"
    (d / "live").mkdir(parents=True)
    jsonstate.write(d / "live" / "state.json", {"status": "done", "channel": "x"})

    def rotated_meanwhile(cmd, stdout=None, **kw):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "new")   # fixed while the old one was refused
        return KEY_REJECTED
    monkeypatch.setattr(worker.subprocess, "call", rotated_meanwhile)
    monkeypatch.setattr(worker, "keep_awake", lambda on: None)
    worker.run_stream(cfg, d, stages=["score"], force=True)
    assert worker.pending(cfg) == [d]


def test_a_rejected_key_passes_through_the_handlers_that_swallow_errors():
    from clippa.errors import KeyRejected, key_rejected

    auth = type("AuthenticationError", (Exception,), {"__module__": "anthropic._exceptions"})
    assert key_rejected(KeyRejected("x")) and key_rejected(auth("y"))
    assert not key_rejected(RuntimeError("z")) and not key_rejected(type("AuthenticationError", (Exception,), {})("w"))


def test_the_ready_dm_after_the_fast_lane_does_not_say_finished(tmp_path, defaults):
    d = tmp_path / "kick-1"
    d.mkdir()
    jsonstate.write(d / "meta.json", {"channel": "kick-1"})
    jsonstate.write(d / "review_state.json", {"a": {}, "b": {}})
    defaults["meta"]["show_name"] = "Stream A"
    early, show = worker.ready_text(defaults, d, "clips and Shorts, segments next")
    assert early == "Stream A: clips and Shorts are in review. 2 cuts in review. Segments next."
    assert show == "Stream A"
    done, _ = worker.ready_text(defaults, d, "everything")
    assert done == "Stream A finished processing. 2 cuts in review."


def test_a_stage_killed_by_a_signal_says_which(tmp_path, defaults, monkeypatch):
    """#422: earlyoom on the NAS stopped transcribe with SIGTERM, and run.json said only
    "exited -15". A negative exit code is named as the signal; the exit field stays the number."""
    assert worker.exit_text(3) == "exited 3"
    assert worker.exit_text(-15) == "killed by SIGTERM (-15)"
    assert worker.exit_text(-250) == "killed by signal 250 (-250)"
    monkeypatch.setattr(worker.subprocess, "call", lambda cmd, stdout=None, **kw: -15)
    monkeypatch.setattr(worker, "keep_awake", lambda on: None)
    assert worker.run_stream(defaults, tmp_path, stages=["signals"], force=True) is False
    run = jsonstate.read_or(tmp_path / "run.json", {})
    assert run["stages"]["signals"]["exit"] == -15
    assert run["error"].startswith("signals killed by SIGTERM (-15): ")
