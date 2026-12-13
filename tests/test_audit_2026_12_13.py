"""Fixes from the 2026-12-13 Astra audit (reports/astra-audit-2026-12-13/VERIFIED.md)."""
import argparse
import importlib
import os
import time

import pytest

from clippa import cli, jsonstate, retake, review, youtube
from clippa.errors import ClipperError
from clippa.record.state import Part, State

finalize = importlib.import_module("clippa.record.finalize")  # the package exports the function


def test_upload_next_zero_never_uploads(monkeypatch):
    """`--next 0` used to read as no --next and fall through to a real upload run."""
    monkeypatch.setattr(youtube, "run", lambda *a, **k: pytest.fail("uploaded"))
    monkeypatch.setattr(youtube, "upload_due", lambda *a, **k: pytest.fail("uploaded"))
    with pytest.raises(ClipperError, match="--next"):
        cli.cmd_upload({}, argparse.Namespace(next=0, attach=None))


def test_withdrawn_reads_the_synced_decision(tmp_path):
    sdir = tmp_path / "s1"
    sdir.mkdir()
    jsonstate.write(sdir / "review.json", {
        "a": {"decision": "approved", "fields": {}},
        "b": {"decision": "rejected", "fields": {}},
        "c": {"decision": "approved", "fields": {"Hold": "yes"}},
    })
    cfg = {"paths": {"streams": tmp_path}}
    entry = lambda k: {"stream": "s1", "key": f"s1/{k}"}
    assert youtube.withdrawn(cfg, entry("a")) == ""
    assert youtube.withdrawn(cfg, entry("b")) == "rejected"
    assert youtube.withdrawn(cfg, entry("c")) == "held"
    assert youtube.withdrawn(cfg, entry("gone")) == ""   # unknown: the replan decides


def test_join_keeps_a_part_whose_count_was_not_saved(tmp_path, monkeypatch):
    """A recorder killed between saves leaves a part with data but segments=0."""
    monkeypatch.setattr(finalize.media, "try_duration", lambda p: 10.0)   # no ffprobe in CI
    (tmp_path / "live").mkdir()
    (tmp_path / "live/part001.ts").write_bytes(b"x" * 10)
    st = State(stream_id="kick-1", channel="c", channel_id=1, user_id=1, chatroom_id=1, sessions=[],
               title="t", stream_started_at="2026-12-13T00:00:00+00:00", max_height=1080)
    st.parts = [Part(file="live/part001.ts", wall_start=0.0)]
    st.save(tmp_path)
    parts = finalize.join(tmp_path, st, "ts")
    assert [p.file for p in parts] == ["live/part001.ts"]
    assert (tmp_path / "source.ts").exists()


def test_stale_lock_reclaimed_by_another_waiter_is_left(tmp_path, monkeypatch):
    """Two waiters judge a lock stale; the first reclaims it and makes its own. The second
    must not delete the new lock (it re-reads the token first)."""
    p = tmp_path / "s.json"
    lock = tmp_path / "s.json.lock"
    lock.write_text("dead host pid 1\n")
    old = time.time() - jsonstate.STALE_S - 60
    os.utime(lock, (old, old))
    real_read = type(lock).read_text
    reads = []

    def read(self, *a, **k):
        if self == lock:
            reads.append(1)
            if len(reads) == 2:  # between our two reads, another waiter swaps in its lock
                self.write_text("live host pid 2\n")
        return real_read(self, *a, **k)

    monkeypatch.setattr(type(lock), "read_text", read)
    with pytest.raises(TimeoutError), jsonstate.locked(p, wait_s=0.3):
        pass
    assert real_read(lock) == "live host pid 2\n"


def test_retake_retry_after_discord_leaves_kitsu_alone(tmp_path, monkeypatch):
    """Kitsu's half done, Discord failed: the retry must not put an approved item back to wfa."""
    from clippa import actions, notify

    jsonstate.write(tmp_path / "review_state.json", {"v06_w11": {"revision": 5}})
    jsonstate.write(tmp_path / "retakes.json",
                    {"v06_w11": [{"comment_id": "c1", "publish": "pending", "kitsu": "done"}]})
    monkeypatch.setattr(retake, "for_stream", lambda cfg, sdir: cfg)
    monkeypatch.setattr(review, "connect", lambda rc: pytest.fail("Kitsu publish again"))
    monkeypatch.setattr(review, "publish", lambda *a, **k: pytest.fail("Kitsu publish again"))
    monkeypatch.setattr(actions, "_comment", lambda *a: pytest.fail("status set again"))
    monkeypatch.setattr(review, "sync", lambda *a, **k: {})
    monkeypatch.setattr(notify, "post", lambda *a, **k: None)
    entry = {"comment_id": "c1", "comment": "start later", "applied": ["cut"], "kitsu": "done"}
    retake.publish_retake({"review": {}, "discord": {"enabled": True, "review_channel_id": "1"}},
                          tmp_path, "v06_w11", entry)
    h = jsonstate.read(tmp_path / "retakes.json", {})["v06_w11"][0]
    assert h["publish"] == "done" and h["revision"] == 5


def test_retake_first_publish_marks_kitsu_done_before_discord(tmp_path, monkeypatch):
    from clippa import actions, notify

    jsonstate.write(tmp_path / "review_state.json", {"v06_w11": {"revision": 4}})
    jsonstate.write(tmp_path / "retakes.json", {"v06_w11": [{"comment_id": "c1", "publish": "pending"}]})
    monkeypatch.setattr(retake, "for_stream", lambda cfg, sdir: cfg)
    monkeypatch.setattr(review, "connect", lambda rc: object())
    monkeypatch.setattr(review, "publish", lambda *a, **k: [])
    monkeypatch.setattr(review, "sync", lambda *a, **k: {})
    monkeypatch.setattr(actions, "_comment", lambda *a: None)

    def down(*a, **k):
        raise RuntimeError("discord down")

    monkeypatch.setattr(notify, "post", down)
    entry = {"comment_id": "c1", "comment": "x", "applied": ["cut"]}
    with pytest.raises(RuntimeError):
        retake.publish_retake({"review": {}, "discord": {"enabled": True, "review_channel_id": "1"}},
                              tmp_path, "v06_w11", entry)
    h = jsonstate.read(tmp_path / "retakes.json", {})["v06_w11"][0]
    assert h["kitsu"] == "done" and h["publish"] == "pending"


def test_worker_that_lost_its_lock_at_save_starts_nothing(tmp_path, defaults, monkeypatch):
    """The lock taken over between the loop's check and the stage's save: no subprocess."""
    from clippa import worker

    monkeypatch.setattr(worker.subprocess, "call", lambda *a, **k: pytest.fail("stage started"))
    monkeypatch.setattr(worker, "keep_awake", lambda on: None)
    real_save = worker.Run.save

    def save(self):
        if any(s.get("status") == "running" for s in self.data.get("stages", {}).values()):
            self.lost = True
            return False
        return real_save(self)

    monkeypatch.setattr(worker.Run, "save", save)
    with pytest.raises(worker.Busy):
        worker.run_stream(defaults, tmp_path, stages=["signals"], force=True)


def test_x_claim_that_reached_the_post_call_is_never_retried(defaults, tmp_path):
    """Review of the audit branch: a run that died in POST /tweets may have posted."""
    from datetime import UTC, datetime, timedelta

    from clippa import xpost

    old = (datetime.now(UTC) - timedelta(seconds=xpost.CLAIM_S + 60)).isoformat(timespec="seconds")
    tweet = {"status": "posting", "claimed_at": old, "step": "tweet"}
    upload = {"status": "posting", "claimed_at": old}
    now = datetime.now(UTC)
    assert xpost.lost(tweet, now) and not xpost.lost(upload, now)
    assert xpost.active(tweet, now) is not None   # keeps its place in the allowance
    assert xpost.active(upload, now) is None       # died uploading: free to try again
    defaults["paths"]["schedule"] = tmp_path / "schedule.json"
    jsonstate.write(defaults["paths"]["schedule"], {"entries": [
        {"key": "kick-1/v01", "platforms": {"x": tweet}},
        {"key": "kick-1/v02", "platforms": {"x": upload}}]})
    assert "check x.com" in xpost.claim(defaults, "kick-1/v01")
    assert xpost.claim(defaults, "kick-1/v02") == ""
    x = jsonstate.read(defaults["paths"]["schedule"])["entries"][1]["platforms"]["x"]
    assert x["status"] == "posting" and "step" not in x


def test_old_sound_compilation_waits_until_approved_again(tmp_path):
    """Review of the audit branch: a compilation a music change couldn't cut again is held,
    with its own reason, until a person approves it after that."""
    sdir = tmp_path / "s1"
    sdir.mkdir()
    jsonstate.write(sdir / "retakes.json", {"s03_t20": [
        {"comment_id": "x", "at": "2026-12-13T10:00:00+00:00", "plan": {"music": [{"a": 1}]},
         "items": ["s03_t20", "c01_t20"], "result": "applied", "publish": "done",
         "held": ["c01_t20"], "held_at": "2026-12-13T10:05:00+00:00"}]})
    jsonstate.write(sdir / "review.json", {"c01_t20": {"decision": "approved", "updated_at": "2026-12-13T09:00:00"}})
    assert retake.old_sound(sdir) == {"c01_t20"} and "c01_t20" in retake.music_held(sdir)
    jsonstate.write(sdir / "review.json", {"c01_t20": {"decision": "approved", "updated_at": "2026-12-13T11:00:00"}})
    assert retake.old_sound(sdir) == set() and retake.music_held(sdir) == set()


def test_a_card_being_posted_by_another_run_is_left_alone(tmp_path):
    """Review of the latent fixes: the upload happens outside discord.json's lock."""
    from clippa import notify

    dpath = tmp_path / "discord.json"
    assert notify.claim_card(dpath, "c01", 2, force=False) is None          # taken
    assert notify.claim_card(dpath, "c01", 2, force=False) == {}            # another run: left alone
    notify.unclaim_card(dpath, "c01")
    assert "posting" not in jsonstate.read(dpath)
    jsonstate.write(dpath, {"messages": {"c01": {"id": "m1", "revision": 2}}})
    assert notify.claim_card(dpath, "c01", 2, force=False) == {"id": "m1", "revision": 2}
    assert notify.claim_card(dpath, "c01", 3, force=False) is None          # a new revision goes


def test_no_score_is_never_the_text_none():
    assert review.proposals_to_keep({"Topic": "x", "Score": None}, {}, set()) == {"Topic": "x"}


def test_stems_no_span_names_are_pruned_once_old(tmp_path):
    from clippa import music

    for n in ("s1.0-1000", "s1.0-2000", "s2.0-500"):
        for k in ("voice", "music"):
            (tmp_path / f"{n}.{k}.flac").write_bytes(b"x")
    old = time.time() - 7200
    for f in tmp_path.glob("s1.0-1000.*"):
        os.utime(f, (old, old))
    music.prune_stems(tmp_path, [{"stems": {"voice": "s1.0-2000.voice.flac", "music": "s1.0-2000.music.flac"}}])
    left = sorted(f.name for f in tmp_path.iterdir())
    assert "s1.0-1000.voice.flac" not in left and "s1.0-2000.voice.flac" in left
    assert "s2.0-500.voice.flac" in left   # unnamed but fresh: another run's split


def test_a_tiktok_send_that_died_waits_for_a_hand_check(defaults, tmp_path):
    from datetime import UTC, datetime, timedelta

    from clippa import tiktok

    old = (datetime.now(UTC) - timedelta(seconds=tiktok.CLAIM_S + 60)).isoformat(timespec="seconds")
    defaults["paths"]["schedule"] = tmp_path / "schedule.json"
    jsonstate.write(defaults["paths"]["schedule"], {"entries": [
        {"key": "kick-1/v01", "platforms": {"tiktok": {"status": "sending", "claimed_at": old, "before": {}}}}]})
    why, _ = tiktok.claim(defaults, "kick-1/v01", resend=False)
    assert "TikTok inbox" in why
    assert tiktok.claim(defaults, "kick-1/v01", resend=True)[0] == ""
