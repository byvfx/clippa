"""One way to put a finished file in place (clippa/atomic.py), and the scan that keeps it the
only one."""
import ast
import os
import re
import time

import pytest
from conftest import ROOT

from clippa import atomic, media

# (module, function) that places a file by hand -> how many places. Each was there before the
# scan and has a name of its own or a lock. The counts only go down: a new one uses
# atomic.replacing, or atomic.replace for a file that is whole already.
BEFORE = {
    ("archive.py", "transcribe_item"): 1,
    ("archive.py", "put_in_place"): 1,
    ("backup.py", "_write"): 2,
    ("kick.py", "put_in_place"): 1,
    ("local.py", "_place"): 3,
    ("modal_music.py", "fetch_models"): 2,
    ("record/finalize.py", "join"): 3,
    ("record/finalize.py", "write_chat"): 3,
    ("timeline.py", "remux_verified"): 1,
    ("weekly/__init__.py", "run"): 1,
}
TEMP = re.compile(r"\.(tmp|part)(\.|$)")


def _text(node: ast.AST) -> str:
    """The literal text in an expression, an f-string's pieces included."""
    return " ".join(n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str))


def by_hand(source: str) -> list[tuple[str, int]]:
    """(function, line) of every file moved into place by hand, `os.replace(a, b)`, `os.rename`,
    `a.rename(b)` or `a.replace(b)` (str.replace takes two arguments, datetime's takes keywords),
    and every `.tmp` or `.part` name built for one (with_name, with_suffix, `folder / name`)."""
    found: list[tuple[str, int]] = []

    def visit(node: ast.AST, fn: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn = node.name
        if isinstance(node, ast.Attribute) and ast.unparse(node) in ("os.replace", "os.rename"):
            found.append((fn, node.lineno))   # called, or handed on to be called
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            f = node.func
            owner = f.value.id if isinstance(f.value, ast.Name) else ""
            if f.attr in ("replace", "rename") and len(node.args) == 1 and owner not in ("os", "atomic"):
                found.append((fn, node.lineno))
            elif f.attr in ("with_name", "with_suffix") and any(TEMP.search(_text(a)) for a in node.args):
                found.append((fn, node.lineno))
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and TEMP.search(_text(node.right)):
            found.append((fn, node.lineno))
        for child in ast.iter_child_nodes(node):
            visit(child, fn)

    visit(ast.parse(source), "<module>")
    return found


def package() -> dict[tuple[str, str], list[int]]:
    out: dict[tuple[str, str], list[int]] = {}
    for path in sorted((ROOT / "clippa").rglob("*.py")):
        rel = path.relative_to(ROOT / "clippa").as_posix()
        if rel != "atomic.py":
            for fn, line in by_hand(path.read_text(encoding="utf-8")):
                out.setdefault((rel, fn), []).append(line)
    return out


def test_files_are_put_in_place_through_atomic():
    found = package()
    more = [f"clippa/{m}:{n} ({fn})" for (m, fn), ns in found.items() if len(ns) > BEFORE.get((m, fn), 0) for n in ns]
    assert not more, ("write a file with `with atomic.replacing(dst, \".mp4\") as tmp:` (clippa/atomic.py), "
                      "or move one that is whole with atomic.replace(src, dst): " + ", ".join(more))
    fewer = {k: len(found.get(k, [])) for k, n in BEFORE.items() if len(found.get(k, [])) < n}
    assert not fewer, f"fewer by hand now: lower BEFORE in tests/test_atomic.py to {fewer}"


@pytest.mark.parametrize("code, flagged", [
    ('tmp = dst.with_name(dst.stem + ".tmp.mp4")', True),     # cut, review, shorts, notify, lowres until 2027-01
    ('part = dest.with_name(f"{dest.name}.part")', True),     # local.py in #466
    ('tmp = p.with_suffix(".tmp.npy")', True),                # songs.py in #472
    ('tmp = d / f"{name}.tmp"', True),                        # faces.py in #117
    ("tmp.replace(dst)", True),
    ("os.replace(tmp, dst)", True),
    ("(put or os.replace)(tmp, dst)", True),
    ("atomic.replace(tmp, dst)", False),
    ('text.replace("a", "b")', False),
    ("when.replace(tzinfo=UTC)", False),
    ('if p.suffix in (".part", ".tmp"): pass', False),
])
def test_the_scan_tells_a_hand_made_temp(code, flagged):
    assert bool(by_hand(f"def f():\n    {code}\n")) is flagged


# (module, function) whose ffmpeg writes a file that isn't a temp of atomic's -> how many, and why it may.
# The counts only go down, as BEFORE's.
DIRECT = {
    ("archive.py", "_encode_flac"): 1,          # sent to Modal and removed, a failed one too
    ("doc.py", "heard_words"): 1,               # the same, named for its process
    ("faces.py", "grab"): 1,                    # a frame, made again each time
    ("faces.py", "scan_frames"): 1,             # into a temp folder
    ("modal_app.py", "transcribe_url"): 1,      # Modal's own disk
    ("narrate.py", "voice"): 1,                 # into a temp folder
    ("perform.py", "lipsync"): 1,               # into a temp folder
    ("receipts.py", "clip"): 1,                 # both callers hand it a temp, as they do join's
    ("receipts.py", "join"): 1,
    ("record/finalize.py", "join"): 1,          # the recorder's own, one process a stream
    ("shorts.py", "sample_frames"): 1,          # into a temp folder
    ("thumbs/frames.py", "grab"): 1,            # a frame, made again each time
    ("timeline.py", "_remux"): 1,               # handed a temp
    ("transcribe.py", "extract_audio"): 1,      # decode_tmp is atomic.beside
}


def direct(source: str) -> list[tuple[str, int]]:
    """(function, line) of every ffmpeg whose output isn't a name from atomic.replacing or atomic.beside: a
    killed encode leaves half a file under that name, and the next run takes it as done."""
    found: list[tuple[str, int]] = []

    def visit(node: ast.AST, fn: str, temps: frozenset) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn = node.name
            temps = frozenset(ast.unparse(n.targets[0]) for n in ast.walk(node) if isinstance(n, ast.Assign)
                              and ast.unparse(n.value).startswith("atomic.beside("))
        elif isinstance(node, ast.With):
            temps |= {ast.unparse(i.optional_vars) for i in node.items if i.optional_vars
                      and ast.unparse(i.context_expr).startswith("atomic.replacing(")}
        args = []
        if isinstance(node, ast.List) and node.elts and getattr(node.elts[0], "value", None) == "ffmpeg":
            args = node.elts
        elif isinstance(node, ast.Call) and getattr(node.func, "id", "") == "ffmpeg":
            args = node.args
        out = args[-1] if args else None
        if (out is not None and getattr(out, "value", None) != "-"   # stdout
                and not {n.id for n in ast.walk(out) if isinstance(n, ast.Name)} & temps
                and "-i" in [getattr(a, "value", None) for a in args]):
            found.append((fn, node.lineno))
        for child in ast.iter_child_nodes(node):
            visit(child, fn, temps)

    visit(ast.parse(source), "<module>", frozenset())
    return found


def test_ffmpeg_writes_to_a_temp():
    found: dict[tuple[str, str], list[int]] = {}
    for path in sorted((ROOT / "clippa").rglob("*.py")):
        for fn, line in direct(path.read_text(encoding="utf-8")):
            found.setdefault((path.relative_to(ROOT / "clippa").as_posix(), fn), []).append(line)
    more = [f"clippa/{m}:{n} ({fn})" for (m, fn), ns in found.items() if len(ns) > DIRECT.get((m, fn), 0) for n in ns]
    assert not more, ('encode into `with atomic.replacing(dst, ".mp4") as tmp:` (clippa/atomic.py), so a failed or '
                      "killed one leaves nothing under the finished name: " + ", ".join(more))
    fewer = {k: len(found.get(k, [])) for k, n in DIRECT.items() if len(found.get(k, [])) < n}
    assert not fewer, f"fewer now: lower DIRECT in tests/test_atomic.py to {fewer}"


@pytest.mark.parametrize("body, flagged", [
    ('out = d / "x.mp4"\n    run(["ffmpeg", "-i", a, str(out)])', True),     # xpost, doc, perform until 2027-01
    ('with atomic.replacing(out, ".mp4") as tmp:\n        run(["ffmpeg", "-i", a, str(tmp)])', False),
    ('with atomic.replacing(out, ".mp4") as tmp:\n        run(["ffmpeg", "-i", a, str(out)])', True),
    ('t = atomic.beside(out)\n    run(["ffmpeg", "-i", a, str(t)])', False),
    ('run(["ffmpeg", "-i", a, "-f", "null", "-"])', False),
    ('run(["ffmpeg", "-i", a, "out.mp4"])', True),
    ('run(["ffmpeg", "-i", a, *rest])', True),                                # can't be told: write it out
])
def test_the_scan_tells_an_encode_to_the_finished_name(body, flagged):
    assert bool(direct(f"def f(a, d, out):\n    {body}\n")) is flagged


def helpers(source: str) -> list[tuple[str, int]]:
    """(function, line) of each file named after another (with_name, with_suffix) that the same function
    removes in a `finally`: what a tool reads for one run, which a second run at once would share."""
    found = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        gone = {ast.unparse(c.func.value) for t in ast.walk(fn) if isinstance(t, ast.Try) for s in t.finalbody
                for c in ast.walk(s) if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                and c.func.attr == "unlink"}
        gone |= {ast.unparse(c.args[0]) for t in ast.walk(fn) if isinstance(t, ast.Try) for s in t.finalbody
                 for c in ast.walk(s) if isinstance(c, ast.Call) and ast.unparse(c.func) == "atomic.drop"}
        found += [(fn.name, n.lineno) for n in ast.walk(fn) if isinstance(n, ast.Assign)
                  and ast.unparse(n.targets[0]) in gone and isinstance(n.value, ast.Call)
                  and isinstance(n.value.func, ast.Attribute) and n.value.func.attr in ("with_name", "with_suffix")
                  and any(isinstance(a, ast.Constant) for x in n.value.args for a in ast.walk(x))
                  and not any(isinstance(c, ast.Name) and c.id in ("tmp", "uuid") for c in ast.walk(n.value))]
    return found


def test_a_helper_file_has_a_name_of_its_own():
    found = [f"clippa/{p.relative_to(ROOT / 'clippa').as_posix()}:{line} ({fn})"
             for p in sorted((ROOT / "clippa").rglob("*.py")) for fn, line in helpers(p.read_text(encoding="utf-8"))]
    assert not found, ('name a file one run uses with atomic.beside(dst, ".txt") and remove it with atomic.drop: '
                       + ", ".join(found))


@pytest.mark.parametrize("name, flagged", [
    ('dst.with_name(dst.stem + ".audio.txt")', True),     # cut.py, shorts.py and review.py until 2027-01
    ('dst.with_suffix(".txt")', True),
    ('atomic.beside(dst, ".txt")', False),
])
def test_the_scan_tells_a_shared_helper_file(name, flagged):
    code = f"def f(dst):\n    s = {name}\n    try:\n        run(s)\n    finally:\n        s.unlink(missing_ok=True)\n"
    assert bool(helpers(code)) is flagged


# (module, function) with a glob that could pick up a temp and no is_temp beside it -> why it may.
GLOBS = {
    ("archive.py", "transcribe_item"): "audio.*: yt-dlp's download, one run an item",
    ("archive.py", "keep_video"): "download.*: the same",
    ("backup.py", "_write"): "a zip is written as .zip.part",
    ("backup.py", "newest"): "a zip is written as .zip.part",
    ("faces.py", "scan"): "its own sheets and crops, not written through atomic",
    ("local.py", "fetch"): "drops links only",
    ("local.py", "_new_folder"): "reads what a stopped import left: a temp is that too",
    ("shorts.py", "sample_frames"): "a temp folder's frames",
    ("songs.py", "remove"): "everything of that song",
    ("story.py", "status"): "folders",
    ("thumbs/frames.py", "frames"): "its own frames, not written through atomic",
    ("weekly/__init__.py", "issue_pages"): "a page's temp has no ending",
}


def globs(source: str) -> list[tuple[str, int]]:
    """(function, line) of every glob a temp's name would match (`x*.mp4`, `x.*`; not `*.json`, whose temps have
    no ending) in a function that never asks is_temp."""
    found: list[tuple[str, int]] = []

    def visit(node: ast.AST, fn: str, asks: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn, asks = node.name, asks or "is_temp(" in ast.unparse(node)
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("glob", "rglob") and node.args and not asks):
            last = _text(node.args[0]).split("/")[-1]
            if last != "*" and re.search(r"\*(\.(mp4|mov|mkv|wav|flac|m4a|mp3|npy|jpg|png|zip))?$", last):
                found.append((fn, node.lineno))
        for child in ast.iter_child_nodes(node):
            visit(child, fn, asks)

    visit(ast.parse(source), "<module>", False)
    return found


def test_a_glob_for_videos_skips_the_ones_being_written():
    found = {(path.relative_to(ROOT / "clippa").as_posix(), fn): line for path in sorted((ROOT / "clippa").rglob("*.py"))
             for fn, line in globs(path.read_text(encoding="utf-8"))}
    more = [f"clippa/{m}:{line} ({fn})" for (m, fn), line in found.items() if (m, fn) not in GLOBS]
    assert not more, ("leave out the files another run is writing (`if not atomic.is_temp(p.name)`), or this moves, "
                      "deletes or reads one: " + ", ".join(more))
    assert not (gone := set(GLOBS) - set(found)), f"no longer needed in GLOBS in tests/test_atomic.py: {gone}"


@pytest.mark.parametrize("body, flagged", [
    ('return sorted(out.glob("render*.mp4"))', True),      # perform.set_aside_renders until 2027-01
    ('return [p for p in out.glob(f"{key}.r*")]', True),   # retake.prune_before
    ('return [p for p in out.glob("render*.mp4") if not atomic.is_temp(p.name)]', False),
    ('return sorted(out.glob("v*.json"))', False),
    ('return sorted(out.glob("*.master.mp4"))', False),
])
def test_the_scan_tells_a_glob_that_sees_temps(body, flagged):
    assert bool(globs(f"def f(out, key):\n    {body}\n")) is flagged


def test_a_link_to_the_same_file_leaves_no_second_name(tmp_path, monkeypatch):
    """On Linux, replacing one link to a file with another does nothing, and keeps both names."""
    src, dst = tmp_path / "a.mp4", tmp_path / "kept.mp4"
    src.write_bytes(b"x")
    real = os.replace
    monkeypatch.setattr(atomic.os, "replace", lambda a, b: None if os.path.exists(b) and os.path.samefile(a, b) else real(a, b))
    for _ in range(2):
        with atomic.replacing(dst) as tmp:
            os.link(src, tmp)
    assert sorted(os.listdir(tmp_path)) == ["a.mp4", "kept.mp4"] and os.path.samefile(src, dst)


def test_a_block_that_ends_puts_the_file_in_place(tmp_path):
    dst = tmp_path / "s01.mp4"
    dst.write_text("old")
    with atomic.replacing(dst, ".mp4") as tmp:
        assert tmp.parent == tmp_path and tmp.suffix == ".mp4" and atomic.is_temp(tmp.name)
        tmp.write_text("new")
        assert dst.read_text() == "old"
    assert dst.read_text() == "new" and os.listdir(tmp_path) == ["s01.mp4"]


def test_a_block_that_raises_leaves_the_file_as_it_was(tmp_path):
    dst = tmp_path / "s01.mp4"
    dst.write_text("old")
    with pytest.raises(KeyboardInterrupt), atomic.replacing(dst, ".mp4") as tmp:
        tmp.write_text("half")
        raise KeyboardInterrupt
    assert dst.read_text() == "old" and os.listdir(tmp_path) == ["s01.mp4"]


def test_two_writers_of_one_file_never_share_a_temp(tmp_path):
    dst = tmp_path / "s01.mp4"
    with atomic.replacing(dst) as a, atomic.replacing(dst) as b:
        a.write_text("a")
        b.write_text("b")
        assert a != b and a.read_text() == "a"
    assert dst.read_text() in ("a", "b") and os.listdir(tmp_path) == ["s01.mp4"]


def test_a_killed_runs_temp_goes_at_the_next_write_and_a_live_ones_stays(tmp_path):
    dst = tmp_path / "s01.mp4"
    old = tmp_path / f"s01.mp4.{int(time.time() - 2 * atomic.LEFT_S):x}-00000000.tmp.mp4"
    live, other = atomic.beside(dst, ".mp4"), tmp_path / old.name.replace("s01", "s02", 1)
    for p in (old, live, other):
        p.write_text("x")
    for p in (old, other):
        os.utime(p, (time.time() - 2 * atomic.LEFT_S,) * 2)
    with atomic.replacing(dst, ".mp4") as tmp:
        tmp.write_text("new")
    assert not old.exists() and live.exists() and other.exists()


def test_an_encode_running_for_over_a_day_keeps_its_temp(tmp_path):
    """The name says when it began, the file when it was last written to. A link made now has the old
    file's time, so neither alone tells."""
    dst, day = tmp_path / "s01.mp4", 2 * atomic.LEFT_S
    running = tmp_path / f"s01.mp4.{int(time.time() - day):x}-00000000.tmp.mp4"
    running.write_text("still going")
    link = atomic.beside(dst, ".mp4")
    link.write_text("x")
    os.utime(link, (time.time() - day,) * 2)
    atomic.sweep(dst)
    assert running.exists() and link.exists()
    os.utime(running, (time.time() - day,) * 2)
    atomic.sweep(dst)
    assert not running.exists() and link.exists()


def test_a_reader_holding_the_file_is_waited_for(tmp_path, monkeypatch):
    real, tries = os.replace, []

    def busy(a, b):
        tries.append(a)
        if len(tries) < 3:
            raise PermissionError("in use")
        real(a, b)
    monkeypatch.setattr(atomic.os, "replace", busy)
    monkeypatch.setattr(atomic.time, "sleep", lambda s: None)
    with atomic.replacing(tmp_path / "x.json") as tmp:
        tmp.write_text("{}")
    assert len(tries) == 3 and (tmp_path / "x.json").read_text() == "{}"


def test_names_from_before_are_temps_too():
    assert atomic.is_temp("run.json.123.456.tmp")
    assert not atomic.is_temp("s01.tmp.mp4") and not atomic.is_temp("notes.tmp") and not atomic.is_temp("source.ts")


def test_a_temp_is_never_the_streams_source(tmp_path):
    atomic.beside(tmp_path / "source.ts", ".ts").write_bytes(b"half")
    (tmp_path / "source.ts").write_bytes(b"whole")
    assert media.source_file(tmp_path) == tmp_path / "source.ts"
