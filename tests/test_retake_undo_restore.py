"""#508: an Undo puts the kept video back instead of cutting it again, unless something the cut
is made from changed since the retake; then it cuts again, as before."""
import os

import pytest

from clippa import cut, jsonstate, retake, shorts

SHORT = {"kind": "short", "id": "t12", "file": "shorts/v01_t12_x.mp4", "revision": 4}
PICK = {"kind": "pick", "id": "t12", "file": "clips/03_t12_x.mp4", "revision": 4}
ENTRY = {"file": "shorts/v01_t12_x.mp4", "layout": "cams 0:00 > watch 0:30", "layout_by": "model",
         "scenes": [[0.0, 30.0, "cams"], [30.0, 43.123, "watch"]], "in_s": 100.0, "out_s": 143.123,
         "sig": "aaaa"}


@pytest.fixture
def sdir(defaults, tmp_path):
    d = tmp_path / "streams" / "kick-1"
    for sub in ("shorts", "clips", "review"):
        (d / sub).mkdir(parents=True)
    defaults["paths"]["streams"] = d.parent
    CFG["cfg"] = defaults
    jsonstate.write(d / "review_state.json", {"v01_t12": SHORT, "c03_t12": PICK})
    jsonstate.write(d / "shorts.json", {"v01_t12": dict(ENTRY)})
    jsonstate.write(d / "candidates.json", {"pass_a": [{"id": "t12", "in_s": 100.0123, "out_s": 160.0}]})
    for rel, body in (("shorts/v01_t12_x.mp4", b"short v1"), ("shorts/v01_t12_x.json", b'{"in_s": 100.0}'),
                      ("shorts/v01_t12_x.jpg", b"short cover v1"), ("review/v01_t12.mp4", b"short preview v1"),
                      ("clips/03_t12_x.mp4", b"clip v1"), ("clips/03_t12_x.json", b'{"in_s": 100.0123}'),
                      ("review/c03_t12.mp4", b"clip preview v1")):
        (d / rel).write_bytes(body)
    for rel in ("shorts/v01_t12_x.mp4", "clips/03_t12_x.mp4"):   # made before their previews and covers
        os.utime(d / rel, (1_700_000_000, 1_700_000_000))
    return defaults, d


def retaken(d, rel, body):
    """The retake's new cut: a new file in its place (a cut is replaced, never written into)."""
    tmp = d / (rel + ".tmp")
    tmp.write_bytes(body)
    tmp.replace(d / rel)


CFG = {}


def keep(d, key, st):
    return retake.keep_before(d, key, st, {"duration_s": 43.1, "title": "t"}, CFG["cfg"])


def test_a_shorts_cut_is_kept_with_what_its_stage_reads(sdir):
    cfg, d = sdir
    b = keep(d, "v01_t12", SHORT)
    cut_ = b["cut"]
    assert cut_["file"] == "shorts/v01_t12_x.mp4" and cut_["entry"] == ENTRY
    assert (d / cut_["video"]).read_bytes() == b"short v1" and (d / cut_["side"]).read_bytes() == b'{"in_s": 100.0}'
    assert cut_["preview"] == b["preview"] and cut_["cover"] == b["cover"]
    retaken(d, "shorts/v01_t12_x.mp4", b"short v2")
    assert (d / cut_["video"]).read_bytes() == b"short v1"   # a link keeps the old file, not the new one
    retake.prune_before(d, "v01_t12", b)
    assert (d / cut_["video"]).is_file() and (d / cut_["side"]).is_file()


def test_a_picks_cut_keeps_its_exact_points(sdir):
    cfg, d = sdir
    assert keep(d, "c03_t12", PICK)["cut"]["inout"] == [100.0123, 160.0]   # not the window's rounding


def test_a_segment_keeps_no_cut(sdir):
    cfg, d = sdir   # a segment is a stream copy: cutting it again is cheap
    jsonstate.write(d / "review_state.json", {"s01": {"kind": "segment", "id": "s01", "file": "segments/s01.mp4"}})
    assert "cut" not in retake.keep_before(d, "s01", {"kind": "segment", "id": "s01", "file": "segments/s01.mp4",
                                                       "revision": 2}, {})


def undo_of(d, key, st, b, plan):
    h = {"comment_id": "n1", "result": "applied", "summary": "Start later.", "plan": plan, "before": b}
    return retake.undo_plan(d, st, h)[0]


def short_retake(d):
    b = keep(d, "v01_t12", SHORT)
    retaken(d, "shorts/v01_t12_x.mp4", b"short v2")
    retaken(d, "review/v01_t12.mp4", b"short preview v2")
    with jsonstate.update(d / "shorts.json", {}) as data:
        data["v01_t12"].update(in_s=106.0, window_override=[106.0, 143.123], sig="bbbb", scenes=[[0.0, 37.1, "cams"]])
    return undo_of(d, "v01_t12", SHORT, b, {"trim": {"start_s": 106.0, "end_s": 143.1}})


def test_an_undo_with_nothing_changed_puts_the_kept_short_back(sdir, monkeypatch):
    cfg, d = sdir
    p = short_retake(d)
    assert p["cut_restore"]["video"].endswith("v01_t12.r4.cut.mp4")
    runs = []
    monkeypatch.setattr(shorts, "run", lambda sdir, cfg, ids, **k: runs.append(ids) or [])   # the signature matched
    monkeypatch.setattr(retake, "trim_short", lambda *a: pytest.fail("cut again"))
    done, videos = retake.apply(cfg, d, "v01_t12", SHORT, p, "Brandon")
    assert runs == [["v01"]] and videos == ["v01_t12"]
    assert "the kept video put back (no new encode)" in done
    assert done[0] == "cut 106.0-143.1 s -> 100.0-143.1 s (43 s)"
    assert (d / "shorts/v01_t12_x.mp4").read_bytes() == b"short v1"
    assert (d / "shorts/v01_t12_x.json").read_bytes() == b'{"in_s": 100.0}'
    assert (d / "shorts/v01_t12_x.jpg").read_bytes() == b"short cover v1"
    assert (d / "review/v01_t12.mp4").read_bytes() == b"short preview v1"
    # the entry as it was, its points pinned: the model's scenes (no frames labelled again)
    assert jsonstate.read(d / "shorts.json", {})["v01_t12"] == {**ENTRY, "window_override": [100.0, 143.123]}
    video, preview = (d / "shorts/v01_t12_x.mp4").stat(), (d / "review/v01_t12.mp4").stat()
    assert video.st_mtime > (d / p["cut_restore"]["side"]).stat().st_mtime - 1   # a new revision
    assert preview.st_mtime >= video.st_mtime   # the preview stands: not made again


def test_an_undo_after_the_settings_changed_cuts_again(sdir, monkeypatch, capsys):
    cfg, d = sdir
    p = short_retake(d)

    def run(sdir, cfg, ids, **k):   # the signature differs now: rendered from the entry's window
        retaken(d, "shorts/v01_t12_x.mp4", b"short v3")
        return [{"key": "v01_t12"}]
    monkeypatch.setattr(shorts, "run", run)
    done, _ = retake.apply(cfg, d, "v01_t12", SHORT, p, "Brandon")
    assert "cut again from the old points (its settings changed since the retake)" in done
    assert (d / "shorts/v01_t12_x.mp4").read_bytes() == b"short v3"
    assert "changed since the retake" in capsys.readouterr().out
    # the old preview and cover aren't put back over a new cut: the preview is made again from it
    assert (d / "review/v01_t12.mp4").read_bytes() == b"short preview v2"


def test_a_choice_made_since_the_retake_stands(sdir, monkeypatch):
    cfg, d = sdir
    p = short_retake(d)
    with jsonstate.update(d / "shorts.json", {}) as data:
        data["v01_t12"]["tighten"] = False   # clippa shorts --no-tighten, after the retake
    monkeypatch.setattr(shorts, "run", lambda sdir, cfg, ids, **k: [])
    retake.apply(cfg, d, "v01_t12", SHORT, p, "Brandon")
    assert jsonstate.read(d / "shorts.json", {})["v01_t12"] == {**ENTRY, "window_override": [100.0, 143.123],
                                                                "tighten": False}


def test_a_layout_only_undo_puts_the_kept_short_back(sdir, monkeypatch):
    cfg, d = sdir
    b = keep(d, "v01_t12", SHORT)
    retaken(d, "shorts/v01_t12_x.mp4", b"short v2 cams")
    with jsonstate.update(d / "shorts.json", {}) as data:
        data["v01_t12"].update(layout="cams", layout_by="retake", sig="cccc")
        data["v01_t12"].pop("scenes")
    p = undo_of(d, "v01_t12", SHORT, b, {"layout": "cams"})
    assert p["layout_restore"] and p["cut_restore"] and not p["trim"]
    runs = []
    monkeypatch.setattr(shorts, "run", lambda sdir, cfg, ids, **k: runs.append(ids) or [])
    done, videos = retake.apply(cfg, d, "v01_t12", SHORT, p, "Brandon")
    assert runs == [["v01"], ["v01"]] and videos == ["v01_t12"]   # both runs keep the video
    assert done == ["the kept video put back (no new encode)", "layout back to cams 0:00 > watch 0:30"]
    assert (d / "shorts/v01_t12_x.mp4").read_bytes() == b"short v1"
    assert jsonstate.read(d / "shorts.json", {})["v01_t12"] == {**ENTRY, "window_override": [100.0, 143.123]}


def test_a_share_that_cant_link_keeps_no_cut(sdir, monkeypatch):
    cfg, d = sdir

    def no_link(*a):
        raise OSError("not supported")
    monkeypatch.setattr(os, "link", no_link)
    b = keep(d, "v01_t12", SHORT)
    assert "cut" not in b and b.get("cover")   # no copy of the whole video; the rest is kept as before


def test_an_undo_whose_kept_cut_is_gone_cuts_again(sdir, monkeypatch):
    cfg, d = sdir
    p = short_retake(d)
    (d / p["cut_restore"]["video"]).unlink()
    trims = []
    monkeypatch.setattr(retake, "trim_short", lambda cfg, sdir, st, a, b: trims.append((a, b)))
    done, _ = retake.apply(cfg, d, "v01_t12", SHORT, p, "Brandon")
    assert trims == [(100.0, 143.123)] and not any("kept" in x for x in done)
    p2 = {**p, "cut_restore": {**p["cut_restore"], "file": "shorts/v01_t12_y.mp4"}}   # retitled since
    assert retake.restore_cut(cfg, d, "v01_t12", SHORT, p2["cut_restore"]) is None


def pick_retake(d):
    b = keep(d, "c03_t12", PICK)
    retaken(d, "clips/03_t12_x.mp4", b"clip v2")
    retaken(d, "clips/03_t12_x.json", b'{"in_s": 106.0}')
    with jsonstate.update(d / "candidates.json", {}) as data:
        data["pass_a"][0]["in_s"] = 106.0
    return undo_of(d, "c03_t12", PICK, b, {"trim": {"start_s": 106.0, "end_s": 160.0}})


@pytest.fixture
def no_covers(monkeypatch):
    from clippa import meta, thumbs
    monkeypatch.setattr(meta, "captions_only", lambda *a, **k: None)
    monkeypatch.setattr(thumbs, "run", lambda *a, **k: None)


def test_a_pick_put_back_keeps_its_exact_points_and_isnt_cut(sdir, monkeypatch, no_covers):
    cfg, d = sdir
    p = pick_retake(d)
    cuts = []
    monkeypatch.setattr(cut, "cut_picks", lambda sdir, cfg, ids: cuts.append(ids))   # unchanged_pick: kept
    monkeypatch.setattr(retake, "trim_pick", lambda *a: pytest.fail("cut again"))
    done, videos = retake.apply(cfg, d, "c03_t12", PICK, p, "Brandon")
    assert cuts == [["t12"]] and videos == ["c03_t12"] and "the kept video put back (no new encode)" in done
    rec = jsonstate.read(d / "candidates.json", {})["pass_a"][0]
    assert (rec["in_s"], rec["out_s"], rec["orig_in_s"]) == (100.0123, 160.0, 106.0)
    assert (d / "clips/03_t12_x.mp4").read_bytes() == b"clip v1"
    assert (d / "review/c03_t12.mp4").read_bytes() == b"clip preview v1"


def test_a_pick_its_stage_cuts_again_says_so(sdir, monkeypatch, no_covers):
    cfg, d = sdir
    p = pick_retake(d)
    monkeypatch.setattr(cut, "cut_picks", lambda sdir, cfg, ids: retaken(d, "clips/03_t12_x.mp4", b"clip v3"))
    done, _ = retake.apply(cfg, d, "c03_t12", PICK, p, "Brandon")
    assert "cut again from the old points (its settings changed since the retake)" in done


def test_a_copy_the_share_refuses_cuts_again(sdir, monkeypatch, no_covers):
    cfg, d = sdir
    p = pick_retake(d)
    real = retake.keep_file

    def refuse(src, dst, link):
        if dst.name == "03_t12_x.mp4":
            raise OSError("disk full")
        real(src, dst, link)
    monkeypatch.setattr(retake, "keep_file", refuse)
    trims = []
    monkeypatch.setattr(retake, "trim_pick", lambda cfg, sdir, st, a, b: trims.append((a, b)))
    retake.apply(cfg, d, "c03_t12", PICK, p, "Brandon")
    assert trims == [(100.012, 160.0)]
    assert (d / "clips/03_t12_x.json").read_bytes() == b'{"in_s": 106.0}'   # nothing put back part way
    assert jsonstate.read(d / "candidates.json", {})["pass_a"][0]["in_s"] == 106.0   # (trim_pick is stubbed)


def test_an_undo_kept_before_508_cuts_again(sdir):
    cfg, d = sdir
    b = keep(d, "v01_t12", SHORT)
    b.pop("cut")
    with jsonstate.update(d / "shorts.json", {}) as data:
        data["v01_t12"].update(in_s=106.0)
    assert "cut_restore" not in undo_of(d, "v01_t12", SHORT, b, {"trim": {"start_s": 106.0, "end_s": 143.1}})


def test_the_cut_is_kept_by_a_hard_link(sdir):
    cfg, d = sdir
    b = keep(d, "v01_t12", SHORT)
    assert os.path.samefile(d / b["cut"]["video"], d / "shorts/v01_t12_x.mp4")


def test_an_encode_setting_changed_since_the_retake_cuts_again(sdir, monkeypatch):
    cfg, d = sdir   # crf, fades, loudness: what the stage's own check leaves out (Copilot on #524)
    p = short_retake(d)
    cfg["shorts"]["crf"] = cfg["shorts"].get("crf", 20) + 3
    trims = []
    monkeypatch.setattr(retake, "trim_short", lambda cfg, sdir, st, a, b: trims.append((a, b)))
    done, _ = retake.apply(cfg, d, "v01_t12", SHORT, p, "Brandon")
    assert trims and not any("kept" in x for x in done)
    assert (d / "shorts/v01_t12_x.mp4").read_bytes() == b"short v2"


def test_a_layout_a_person_chose_since_stands(sdir, monkeypatch):
    cfg, d = sdir
    p = short_retake(d)
    with jsonstate.update(d / "shorts.json", {}) as data:   # clippa shorts --layout cams, after the retake
        data["v01_t12"].update(layout="cams", layout_by="cli")
        data["v01_t12"].pop("scenes")
    monkeypatch.setattr(shorts, "run", lambda sdir, cfg, ids, **k: [{"key": "v01_t12"}])   # its sig differs
    retake.apply(cfg, d, "v01_t12", SHORT, p, "Brandon")
    got = jsonstate.read(d / "shorts.json", {})["v01_t12"]
    assert (got["layout"], got["layout_by"], "scenes" in got) == ("cams", "cli", False)
    assert got["window_override"] == [100.0, 143.123]   # the old points, cut again in that layout


def test_a_preview_older_than_its_video_isnt_kept_with_the_cut(sdir):
    cfg, d = sdir   # clippa shorts --force replaced the video; the preview wasn't made again
    t = (d / "review/v01_t12.mp4").stat().st_mtime + 5   # newer for sure: "now" may share the preview's clock tick on Windows
    os.utime(d / "shorts/v01_t12_x.mp4", (t, t))
    b = keep(d, "v01_t12", SHORT)
    assert b.get("preview") and "preview" not in b["cut"]   # Compare still has it; Undo makes it again


def test_without_the_config_no_cut_is_kept(sdir):
    cfg, d = sdir
    assert "cut" not in retake.keep_before(d, "v01_t12", SHORT, {})
