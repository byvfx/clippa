"""A JSON file read, changed and written back goes through jsonstate.update (or merge): between a
bare read and its write another process's change is lost. Review found this in PRs #105, #113,
#115, #117, #125, #141, #242, #277, #281, #469, #479 and #488, and the 2026-12-13 audit in 15
more places."""
import ast
import threading
from pathlib import Path

import pytest

from clippa import jsonstate, speakers

CLIPPA = Path(__file__).resolve().parents[1] / "clippa"
READS = {"jsonstate.load", "jsonstate.read", "jsonstate.read_or"}
# Written back without the lock when this check came in (2027-01-01): a stage's own cache or
# checkpoint mostly, which nothing else writes. {file: {function: how many}}. Only ever take away.
BEFORE = {
    "checkup.py": {"alert": 1},
    "cli.py": {"cmd_fetch": 1},
    "doc.py": {"voice": 1, "lengths": 1, "build": 1},
    "investigate.py": {"post_discord": 2},
    "meta.py": {"run": 2},
    "music.py": {"match_runs": 1, "run": 1},
    "preshow.py": {"write_segments": 1},
    "scoring.py": {"run": 2, "_finish": 2},
    "segments.py": {"run": 1},
    "story.py": {"dossier": 1},
    "story_edit.py": {"plan": 1, "write_meta": 1, "cut": 3},
}


def _own(fn: ast.AST):
    """fn's nodes, without those of the functions inside it."""
    for child in ast.iter_child_nodes(fn):
        if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield child
            yield from _own(child)


def _stored(node: ast.AST) -> set[str]:
    """The names a statement puts a value in: x = v, x["k"] = v, x.update(v), x.append(v)."""
    targets = (node.targets if isinstance(node, ast.Assign) else [node.target]
               if isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr, ast.For)) else
               [node.func.value] if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
               and node.func.attr in ("update", "append", "extend", "setdefault") else [])
    return {n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name)}


def _under_its_lock(w: ast.Call, nodes: list[ast.AST], path) -> set[int]:
    """What the function does holding the lock of the file w writes (run.json's is the worker's
    .run.lock), in the same `with` as w: read under it and written after it is lost all the same."""
    own = {path(w.args[0]), path(w.args[0]).replace("run.json", ".run.lock")}
    out: set[int] = set()
    for n in nodes:
        calls = [i.context_expr for i in n.items] if isinstance(n, ast.With) else []
        if any(isinstance(c, ast.Call) and c.args and ast.unparse(c.func) in ("jsonstate.locked", "jsonstate.update")
               and path(c.args[0]) in own for c in calls):
            inside = {id(c) for c in ast.walk(n)}
            out |= inside if id(w) in inside else set()
    return out


def written_back(source: str) -> list[tuple[str, int]]:
    """(function, line) of each jsonstate.write of something that came from a read of the same file in the
    same function, unless both were done holding that file's own lock."""
    found = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        nodes = list(_own(fn))
        named: dict[str, list[str]] = {}
        for n in nodes:
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                named.setdefault(n.targets[0].id, []).append(ast.unparse(n.value))

        def path(e: ast.AST, named=named) -> str:
            text = ast.unparse(e)
            return named[text][0] if len(named.get(text, [])) == 1 else text

        for w in nodes:
            if not (isinstance(w, ast.Call) and ast.unparse(w.func) == "jsonstate.write" and len(w.args) > 1):
                continue
            held = _under_its_lock(w, nodes, path)
            came: set[str] = set()   # the names holding something of this file's old content, read without the lock

            def old(e: ast.AST, came=came, w=w, held=held) -> bool:
                return any((isinstance(c, ast.Name) and c.id in came)
                           or (isinstance(c, ast.Call) and ast.unparse(c.func) in READS and c.args
                               and id(c) not in held and path(c.args[0]) == path(w.args[0])) for c in ast.walk(e))
            while True:
                more = set()
                for n in nodes:
                    value = n if isinstance(n, ast.Call) else getattr(n, "iter", None) or getattr(n, "value", None)
                    if (names := _stored(n)) and value is not None and old(value):
                        more |= names
                if more <= came:
                    break
                came |= more
            if old(w.args[1]):
                found.append((fn.name, w.lineno))
    return found


def test_a_change_to_a_json_file_is_made_under_its_lock():
    now = {}
    for path in sorted(CLIPPA.rglob("*.py")):
        name = path.relative_to(CLIPPA).as_posix()
        if name == "jsonstate.py":
            continue
        for fn, line in written_back(path.read_text(encoding="utf-8")):
            now.setdefault(name, {}).setdefault(fn, []).append(line)
    new = [f"clippa/{name}:{lines[-1]} ({fn})" for name, fns in now.items() for fn, lines in fns.items()
           if len(lines) > BEFORE.get(name, {}).get(fn, 0)]
    assert not new, ("change a JSON file with `with jsonstate.update(path, {}) as data:` (or jsonstate.merge for a "
                     "few keys), which reads it again under its lock: " + ", ".join(new))
    gone = [f"{name} {fn}" for name, fns in BEFORE.items() for fn, n in fns.items()
            if len(now.get(name, {}).get(fn, [])) < n]
    assert not gone, "fixed: take these out of BEFORE (or lower the count) so they can't come back: " + ", ".join(gone)


@pytest.mark.parametrize("body, flagged", [
    ("d = jsonstate.read(p, {})\n    d['a'] = 1\n    jsonstate.write(p, d)", True),
    ("d = jsonstate.load(x / 'a.json')\n    jsonstate.write(x / 'a.json', {**d, 'a': 1})", True),
    ("p = x / 'a.json'\n    old = jsonstate.read_or(p, {})\n    out = {}\n    out.update(old)\n"
     "    jsonstate.write(x / 'a.json', out)", True),
    ("with jsonstate.update(p, {}) as d:\n        d['a'] = 1", False),
    ("with jsonstate.locked(p):\n        d = jsonstate.read(p, {})\n        jsonstate.write(p, d)", False),
    ("with jsonstate.locked(q):\n        d = jsonstate.read(p, {})\n        jsonstate.write(p, d)", True),   # another file's
    ("d = jsonstate.read(p, {})\n    with jsonstate.locked(p):\n        jsonstate.write(p, d)", True),     # read before it
    ("with jsonstate.locked(p):\n        d = jsonstate.read(p, {})\n    jsonstate.write(p, d)", True),     # written after it
    ("with jsonstate.locked(x / '.run.lock'):\n        d = jsonstate.load(x / 'run.json')\n"
     "        jsonstate.write(x / 'run.json', d)", False),
    ("with jsonstate.locked(p):\n        d = jsonstate.read(p, {})\n    with jsonstate.locked(p):\n"
     "        jsonstate.write(p, d)", True),                                              # let go of in between
    ("if jsonstate.read(p, {}) != new:\n        jsonstate.write(p, new)", False),        # nothing old goes back
    ("d = jsonstate.read(p, {})\n    jsonstate.write(q, d)", False),                       # another file
])
def test_the_scan_tells_an_unlocked_write_back(body, flagged):
    assert bool(written_back(f"def f(p, q, x, new):\n    {body}\n")) is flagged


def test_a_name_set_by_hand_while_speakers_are_matched_stays(defaults, tmp_path, monkeypatch):
    sdir = tmp_path / "kick-1"
    sdir.mkdir()
    jsonstate.write(sdir / "diarization.json", {
        "model": "m", "turns": [[0, 60, "SPEAKER_00"]], "embeddings": {"SPEAKER_00": [1.0, 0.0]}})
    (sdir / "words.jsonl").write_text("", encoding="utf-8")
    voices = speakers.voices_path(defaults)
    voices.parent.mkdir(parents=True)
    jsonstate.write(voices, {"model": "m", "voices": {"PPP": [[1.0, 0.0]]}})
    speakers.apply(sdir, defaults)
    by_hand, real = [], speakers.cosine

    def slow(*a):   # the hand name comes in while apply is between its read and its write
        if not by_hand:
            by_hand.append(threading.Thread(target=speakers.set_names, args=(sdir, {"SPEAKER_00": "Andy"})))
            by_hand[0].start()
            by_hand[0].join(0.3)
        return real(*a)
    monkeypatch.setattr(speakers, "cosine", slow)
    speakers.apply(sdir, defaults)
    by_hand[0].join()
    assert jsonstate.load(sdir / "speakers.json")["speakers"]["SPEAKER_00"]["name"] == "Andy"


def test_the_transcript_is_labelled_before_another_apply_starts(defaults, tmp_path, monkeypatch):
    """Let go of in between, a newer hand name goes in both files and then out of the transcript."""
    sdir = tmp_path / "kick-1"
    sdir.mkdir()
    jsonstate.write(sdir / "diarization.json", {
        "model": "m", "turns": [[0, 60, "SPEAKER_00"]], "embeddings": {"SPEAKER_00": [1.0, 0.0]}})
    (sdir / "words.jsonl").write_text('{"w": "hi", "s": 1, "e": 2}\n', encoding="utf-8")
    held = []
    monkeypatch.setattr(speakers, "label_words", lambda words, turns: held.append(
        (sdir / "speakers.json.lock").exists()) or ["SPEAKER_00"])
    speakers.apply(sdir, defaults)
    assert held == [True]
