"""Audit 2026-12-13, part 1: the latent findings (wrong code that needs an unused setting, an
unusual hand action, or two hand runs at once). Offline; everything under tmp_path."""
import argparse
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from clippa import (
    actions,
    alerts,
    analytics,
    archive,
    archive_index,
    audit,
    backup,
    blinds,
    broll,
    catalog,
    claims,
    cli,
    codereview,
    config,
    cut,
    daemon,
    jsonstate,
)
from clippa.bleep import Bleeper
from clippa.errors import ClipperError


@pytest.fixture
def defaults(tmp_path):
    """The built-in defaults with a clipper.toml in tmp_path, so every path (streams included)
    resolves under it, never this checkout."""
    (tmp_path / "clipper.toml").write_text('[paths]\nstreams = "streams"\n', encoding="utf-8")
    return config.load(tmp_path / "clipper.toml", use_local=False)


# ---------- backup (#2, #3, #4) ----------

def test_backup_refuses_a_to_that_holds_the_config_folder(defaults, tmp_path):
    with pytest.raises(ClipperError, match="holds the config folder"):
        backup.run(defaults, to=tmp_path, dry_run=True)
    with pytest.raises(ClipperError, match="holds the config folder"):
        backup.run(defaults, to=tmp_path.parent, dry_run=True)


def test_backup_names_carry_seconds(defaults, tmp_path):
    (tmp_path / "schedule.json").write_text("{}", encoding="utf-8")
    lines = backup.run(defaults, to=tmp_path.parent / f"{tmp_path.name}-out", dry_run=True)
    assert re.search(r"taste-\d{4}-\d\d-\d\d-\d{6}\.zip", lines[0])


def test_backup_says_when_a_folder_could_not_be_listed(tmp_path):
    notes: list[str] = []
    assert list(backup._walk(tmp_path / "gone", notes)) == []   # os.walk calls onerror for its top
    assert notes and notes[0].startswith(backup.UNREAD)


# ---------- catalog / actions (#8, #9, #12, #78, #92, #93) ----------

def test_blank_items_name_nothing(defaults):
    plan = catalog._bulk_prepare(defaults, {"verb": "approve", "items": [""]})
    assert plan.kind == "answer" and "which ones" in plan.text


def test_a_new_revision_makes_a_card_stale():
    assert "revision" in catalog.SNAPSHOT


def test_a_column_note_posts_the_status_kitsu_has_last(tmp_path):
    calls = []
    task = {"id": "t", "task_status_id": "now"}

    class Task:
        def get_task(self, tid):
            calls.append("get_task")
            return task

        def get_task_status(self, sid):
            raise AssertionError("an extra read widens the window")

        def add_comment(self, t, status, text):
            calls.append(("add", status["id"]))
            return {}

    item = actions.Item(tmp_path, "c01_x", {"task_id": "t"})
    actions._comment(SimpleNamespace(task=Task()), item, None, "note")
    assert calls == ["get_task", ("add", "now")]


def test_background_runs_keep_the_show_pin(defaults):
    pinned = {**defaults, "_pinned": True, "show": {"key": "kino", "channel": ""}}
    assert actions.clipper_cmd(pinned)[-2:] == ["--show", "kino"]
    assert "--show" not in actions.clipper_cmd(defaults)


def test_a_resplit_ask_is_stored_to_the_microsecond(tmp_path):
    actions._asked_resplit(tmp_path, "s01", "me")
    at = jsonstate.load(tmp_path / "resplit_asks.json")["s01"]["at"]
    assert "." in at


# ---------- archive (#13, #14, #18, #39, #43, #100) ----------

def test_one_lstat_answers_both(tmp_path):
    f = tmp_path / "source.ts"
    assert archive._probe(f) == (False, False)
    f.write_bytes(b"")
    assert archive._probe(f) == (False, False)
    f.write_bytes(b"x")
    assert archive._probe(f) == (True, False)


def test_limit_zero_is_refused_and_none_is_every_item(defaults, tmp_path, monkeypatch, capsys):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["archive", "transcribe", "s", "--limit", "0"])
    capsys.readouterr()
    defaults["paths"]["archive"] = tmp_path
    archive.save_catalog(tmp_path / "s", {i: {"id": i, "source": "odysee", "title": i, "duration_s": 60.0}
                                          for i in ("a", "b")})
    seen = []
    monkeypatch.setattr(archive, "transcribe_estimate", lambda cfg, s, todo, *a: seen.append(len(todo)) or "")
    archive.run_transcribe(defaults, "s", None, False, "L4", 1, dry_run=True)
    archive.run_transcribe(defaults, "s", 1, False, "L4", 1, dry_run=True)
    assert seen == [2, 1]


def test_a_second_transcribe_of_one_subject_is_refused(defaults, tmp_path, monkeypatch):
    defaults["paths"]["archive"] = tmp_path
    archive.save_catalog(tmp_path / "s", {"a": {"id": "a", "source": "odysee", "title": "a", "duration_s": 60.0}})
    monkeypatch.setattr(archive, "transcribe_estimate", lambda *a: "")
    held = daemon.single_instance(defaults, "x", tmp_path / "s" / ".transcribe.lock")
    try:
        with pytest.raises(ClipperError, match="already running"):
            archive.run_transcribe(defaults, "s", None, False, "L4", 1, False)
    finally:
        held.close()


def test_link_checks_merge_into_the_file_as_it_is_now(defaults, tmp_path, monkeypatch):
    defaults["paths"]["archive"] = tmp_path
    d = tmp_path / "s"
    archive.save_catalog(d, {"a": {"id": "a", "source": "odysee", "url": "lbry://a", "title": "a"}})

    def check(urls):   # another `archive check` writes its own item meanwhile
        archive.save_json(d, "links.json", {"other": {"status": "dead", "reason": "gone", "checked_at": "x",
                                                      "since": "x"}})
        return {u: ("alive", "") for u in urls}
    monkeypatch.setattr(archive, "check_odysee", check)
    archive.check_links(defaults, "s", None, False, None)
    links = jsonstate.load(d / "links.json")
    assert set(links) == {"a", "other"}


def test_an_odysee_outage_does_not_stop_the_youtube_checks(defaults, tmp_path, monkeypatch):
    defaults["paths"]["archive"] = tmp_path
    defaults["archive"]["stop_after_failures"] = 2
    cat = {f"o{i}": {"id": f"o{i}", "source": "odysee", "url": f"lbry://o{i}", "title": "o"} for i in range(3)}
    cat["y"] = {"id": "y", "source": "youtube", "url": "https://youtu.be/y", "title": "y"}
    archive.save_catalog(tmp_path / "s", cat)
    monkeypatch.setattr(archive, "check_odysee", lambda urls: {u: ("unknown", "down") for u in urls})
    monkeypatch.setattr(archive, "check_youtube", lambda url, session: ("alive", ""))
    archive.check_links(defaults, "s", None, False, None)
    assert jsonstate.load(tmp_path / "s" / "links.json")["y"]["status"] == "alive"


# ---------- archive_index (#44, #45) ----------

def test_the_index_drops_items_whose_transcript_is_gone(defaults, tmp_path):
    defaults["paths"]["archive"] = tmp_path
    d = tmp_path / "s"
    archive.save_catalog(d, {i: {"id": i, "source": "odysee", "title": i} for i in ("a", "b")})
    for i in ("a", "b"):
        (d / i).mkdir()
        jsonstate.write(d / i / "transcript.json", {"segments": [{"start": 0, "end": 5, "text": f"word {i}"}]})
    archive_index.build(defaults, "s", False)
    (d / "b" / "transcript.json").unlink()
    archive_index.build(defaults, "s", False)
    db = archive_index.connect(d)
    try:
        assert [r[0] for r in db.execute("SELECT id FROM items")] == ["a"]
        assert db.execute("SELECT count(*) FROM windows WHERE item = 'b'").fetchone()[0] == 0
    finally:
        db.close()


# ---------- cut (#16, #17, #46, #47) ----------

def test_a_bleep_policy_change_recuts_a_pick(tmp_path):
    dst = tmp_path / "01_c1_x.mp4"
    dst.write_bytes(b"x")
    p, c = {"id": "c1"}, {"in_s": 1.0, "out_s": 9.0}
    on = Bleeper({"mode": "bleep", "pad_s": 0.08, "tone_hz": 1000, "tone_level": 0.25, "patterns": ["x+"]}).policy
    cut.write_sidecar(dst, {"id": "c1", "in_s": 1.0, "out_s": 9.0, "bleep_policy": None})
    assert cut.unchanged_pick(dst, p, c, [], None)
    assert not cut.unchanged_pick(dst, p, c, [], on)
    cut.write_sidecar(dst, {"id": "c1", "in_s": 1.0, "out_s": 9.0})   # from before the field: kept
    assert cut.unchanged_pick(dst, p, c, [], on)


def test_bleep_policy_is_none_when_off():
    assert Bleeper({"mode": "off", "pad_s": 0.08, "tone_hz": 1000, "tone_level": 0.25, "patterns": ["x"]}).policy is None


# ---------- alerts (#19, #21, #63) ----------

def test_quiet_hours_without_an_end_is_a_clipper_error(defaults):
    defaults["notify"]["quiet_hours"] = "23:00"
    with pytest.raises(ClipperError, match="HH:MM-HH:MM"):
        alerts.quiet(defaults, datetime.now(UTC))


def test_an_unread_alert_is_kept_for_the_next_pass(defaults, tmp_path, monkeypatch):
    good, bad = tmp_path / "a.json", tmp_path / "b.json"
    for f in (good, bad):
        jsonstate.write(f, {"kind": "test", "key": f.stem, "text": "hi", "at": datetime.now(UTC).isoformat()})
    real = jsonstate.load
    monkeypatch.setattr(jsonstate, "load", lambda p: (_ for _ in ()).throw(PermissionError(13, "busy"))
                        if Path(p) == bad else real(p))
    st = {"sent": {}}
    now = datetime.now(UTC)
    _, _, handled = alerts._payloads([good, bad], defaults["notify"], st, now, UTC)
    assert handled == [good]


def test_a_state_file_the_share_will_not_read_skips_the_pass(defaults, monkeypatch):
    monkeypatch.setattr(jsonstate, "load", lambda p: (_ for _ in ()).throw(PermissionError(13, "busy")))
    with pytest.raises(OSError):
        alerts.load_state(defaults)
    monkeypatch.setattr(jsonstate, "load", lambda p: (_ for _ in ()).throw(FileNotFoundError(2, "no")))
    assert alerts.load_state(defaults)["sent"] == {}


# ---------- bot (#22) ----------

def test_dms_go_to_the_first_allowed_id():
    bot = pytest.importorskip("clippa.bot")
    assert bot.first_allowed({"allowed_user_ids": ["9", "1"]}) == 9
    assert bot.first_allowed({"allowed_user_ids": "9,1"}) == 9
    assert bot.first_allowed({"allowed_user_ids": []}) == 0


# ---------- blinds (#26, #28, #29) ----------

@pytest.fixture
def bcfg(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "clipper.toml").write_text('[paths]\nnews = "news"\nstreams = "streams"\n', encoding="utf-8")
    (tmp_path / "streams").mkdir()
    return config.load(tmp_path / "clipper.toml", use_local=False)


SRC = {"name": "bg", "kind": "wordpress", "blind": re.compile("^Blind"), "reveal": re.compile("Revealed")}


def entry(title: str, text: str = "<p>a singer</p>") -> dict:
    return {"title": title, "published": "2026-12-01T10:00:00+00:00", "uid": "post-1",
            "url": "https://bg.example/1", "html": text}


def test_a_post_retitled_into_a_reveal_becomes_one(bcfg):
    db = blinds.connect(bcfg)
    try:
        assert blinds.store(db, SRC, [entry("Blind: the singer")]) == (1, 0)
        assert blinds.store(db, SRC, [entry("Revealed: the singer")]) == (0, 1)
        row = db.execute("SELECT kind, title, status FROM blinds").fetchone()
        assert tuple(row) == ("reveal", "Revealed: the singer", "reveal")
    finally:
        db.close()


def test_a_digest_whose_first_message_failed_is_given_back(bcfg):
    db = blinds.connect(bcfg)
    db.execute("INSERT INTO digests (day, posted_at) VALUES ('2026-12-13', 'x')")
    db.commit()
    db.close()
    blinds.undo_digest(bcfg, "2026-12-13")
    assert blinds.digest_due(bcfg, datetime(2026, 12, 13, 23, 59, tzinfo=UTC)) in ("", "2026-12-13")
    db = blinds.connect(bcfg)
    try:
        assert db.execute("SELECT count(*) FROM digests").fetchone()[0] == 0
    finally:
        db.close()


def test_a_reveal_corrected_while_posting_is_not_marked_told(bcfg):
    db = blinds.connect(bcfg)
    blinds.store(db, SRC, [entry("Blind: the singer")])
    db.execute("UPDATE blinds SET revealed = 'B', reveal_id = 'r2'")
    db.commit()
    db.close()
    bid = "bg-" + __import__("hashlib").sha1(b"post-1").hexdigest()[:10]
    blinds.mark_told(bcfg, bid, {"reveal_id": "r1", "revealed": "A"})   # what was posted
    db = blinds.connect(bcfg)
    try:
        assert db.execute("SELECT reveal_told FROM blinds").fetchone()[0] is None
    finally:
        db.close()
    blinds.mark_told(bcfg, bid, {"reveal_id": "r2", "revealed": "B"})
    db = blinds.connect(bcfg)
    try:
        assert db.execute("SELECT reveal_told FROM blinds").fetchone()[0]
    finally:
        db.close()


# ---------- claims (#30, #99) ----------

def test_a_short_csv_row_is_refused(tmp_path):
    f = tmp_path / "claims.csv"
    f.write_text(",".join(claims.CSV_FIELDS) + "\nabc\n", encoding="utf-8")
    with pytest.raises(ClipperError, match="fields"):
        claims._read_csv(f)


def test_a_nan_time_is_not_a_time():
    for bad in ("nan", "inf", "1:nan"):
        with pytest.raises(ClipperError, match="not a time"):
            claims._secs(bad, "x")


# ---------- config (#32, #33, #97, #98) ----------

def test_empty_broll_and_clipart_stay_unset(tmp_path):
    (tmp_path / "clipper.toml").write_text('[paths]\nbroll = ""\nclipart = ""\n', encoding="utf-8")
    cfg = config.load(tmp_path / "clipper.toml", use_local=False)
    assert cfg["paths"]["broll"] is None and cfg["paths"]["clipart"] is None
    with pytest.raises(ClipperError, match="unset"):
        broll.root(cfg)


def test_a_tilde_in_thumbnail_photos_is_expanded(tmp_path):
    (tmp_path / "clipper.toml").write_text('[thumbnail]\nphotos = "~/faces"\n', encoding="utf-8")
    cfg = config.load(tmp_path / "clipper.toml", use_local=False)
    assert not cfg["thumbnail"]["photos"].startswith("~")


def test_env_follows_the_default_type(tmp_path, monkeypatch):
    float_key = next((s, k) for s, v in config.DEFAULTS.items() if isinstance(v, dict)
                     for k, x in v.items() if isinstance(x, float) and not isinstance(x, bool))
    s, k = float_key
    (tmp_path / "clipper.toml").write_text(f"[{s}]\n{k} = 8\n", encoding="utf-8")
    monkeypatch.setenv(f"CLIPPER_{s}_{k}".upper(), "8.5")
    cfg = config.load(tmp_path / "clipper.toml", use_local=False)
    assert cfg[s][k] == 8.5


def test_a_stream_config_paths_override_is_a_path(tmp_path):
    (tmp_path / "clipper.toml").write_text('[paths]\nstreams = "streams"\n', encoding="utf-8")
    sdir = tmp_path / "streams" / "kick-1"
    sdir.mkdir(parents=True)
    (sdir / "meta.json").write_text("{}", encoding="utf-8")
    (sdir / "config.toml").write_text('[paths]\nfaces = "myfaces"\n', encoding="utf-8")
    cfg = config.load(tmp_path / "clipper.toml", use_local=False)
    got = config.for_stream(cfg, sdir)["paths"]["faces"]
    assert isinstance(got, Path) and got == tmp_path / "myfaces"


# ---------- cli (#34, #35, #36, #38) ----------

def test_items_that_name_nothing_are_an_error(capsys):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["retake", "s", "--items", ","])
    assert "names no items" in capsys.readouterr().err


def test_retake_comment_needs_an_item(defaults):
    args = argparse.Namespace(items=None, comment="tighter", stream="s", dry_run=True, no_sync=True)
    with pytest.raises(ClipperError, match="exactly one item"):
        cli.cmd_retake(defaults, args)


def test_x_mark_has_no_dry_run(defaults):
    args = argparse.Namespace(sign_in=False, items=None, mark=["a", "b"], dry_run=True, issue=None, auto=False,
                              stream=None)
    with pytest.raises(ClipperError, match="no --dry-run"):
        cli.cmd_x(defaults, args)


# ---------- analytics (#52, #55) ----------

def test_no_examples_means_no_block(defaults, tmp_path, monkeypatch):
    defaults["analytics"]["examples"] = 0
    defaults["analytics"]["min_videos"] = 1
    monkeypatch.setattr(analytics, "load", lambda cfg: {
        "v": {"d7": {"views": 5}, "show": "", "kind": "clip", "title": "t"}})
    assert analytics.feedback_block(defaults, "") == ""


def test_a_gone_stream_keeps_what_the_record_had(defaults):
    old = {"show": "kino", "show_name": "Kino", "category": "rant", "score": "9", "topic": "x"}
    got = analytics.entry_details(defaults, {"stream": "kick-gone", "key": "c01_x"}, old)
    assert got == old


# ---------- broll (#65, #67) ----------

def test_clip_ids_tell_close_late_times_apart_and_keep_old_ones():
    assert broll.clip_id("s", "k", 12345.6, 12350.0) != broll.clip_id("s", "k", 12345.9, 12350.0)
    import hashlib
    assert broll.clip_id("s", "k", 12.5, 20) == f"s-{hashlib.sha1(b'k|12.5-20').hexdigest()[:8]}"


def test_to_zero_alone_is_refused():
    with pytest.raises(ClipperError, match="--to"):
        broll._inside(None, 0, 100.0, "x")


# ---------- audit (#83, #84) ----------

def test_the_github_lists_follow_every_page(defaults, monkeypatch):
    pages = {"pulls": ([], ""), "branches": ([{"name": "a"}] * 100, "next-branches"),
             "next-branches": ([{"name": "main"}, {"name": "b"}], "")}

    def get(url, headers=None, params=None, timeout=None):
        body, nxt = pages[url.rsplit("/", 1)[-1]]
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: body,
                               links={"next": {"url": f"https://x/{nxt}"}} if nxt else {})
    monkeypatch.setattr(audit.requests, "get", get)
    assert audit.check_repo(defaults, datetime.now(UTC), 7)["branches"] == 101


# ---------- codereview (#89) ----------

def test_a_line_moved_to_another_function_is_reviewed_again():
    a = "@@ -10,0 +11 @@ def one():\n+    x = 1\n"
    b = "@@ -40,0 +41 @@ def two():\n+    x = 1\n"
    moved = "@@ -12,0 +13 @@ def one():\n+    x = 1\n"
    assert codereview.digest(a) != codereview.digest(b)
    assert codereview.digest(a) == codereview.digest(moved)   # a catch-up merge moves positions only


# ---------- daemon (#91) ----------

def test_a_naive_heartbeat_time_is_unknown_not_a_crash(defaults):
    p = daemon.heartbeat_path(defaults, "bot")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"at": "2026-12-13T10:00:00"}), encoding="utf-8")
    hb = daemon.heartbeat(defaults, "bot")
    assert hb["age_s"] is None and not hb["up"]
