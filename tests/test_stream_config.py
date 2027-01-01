"""A stream's settings come from its own config (config.for_stream): its show's [shows.<key>]
tables and its streams/<id>/config.toml. Reading them from the config the command started with
works until a show sets one, which is why it came back in review 14 times (#117, #118, #123, #172,
#189, #476, #523, ...) with a rule in AGENTS.md that said not to."""
import ast
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from clippa import cast, jsonstate, rumble, schedule, warroom

CLIPPA = Path(__file__).resolve().parents[1] / "clippa"
# calls that turn an id into a stream's folder, or list the folders
FINDERS, LISTS = {"stream_dir", "stream_path"}, {"review_dirs", "_stream_dirs"}
NOT_SETTINGS = {"paths", "shows"}   # where things are, and the shows themselves


def _name(node: ast.AST) -> str:
    return node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else ""


def _functions(node: ast.AST):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield child   # the functions in it count as part of it
        elif isinstance(child, ast.ClassDef):
            yield from _functions(child)


def _finds_a_stream(fn: ast.AST) -> bool:
    nodes = list(ast.walk(fn))

    def is_root(e: ast.AST, names=()) -> bool:
        return ast.unparse(e).rstrip(")").endswith("['paths']['streams']") or _name(e) in names

    roots = {t.id for n in nodes if isinstance(n, (ast.Assign, ast.AnnAssign)) and n.value and is_root(n.value)
             for t in (n.targets if isinstance(n, ast.Assign) else [n.target]) if isinstance(t, ast.Name)}
    for n in nodes:
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Div) and is_root(n.left, roots):
            return True
        if isinstance(n, ast.Call) and (_name(n.func) in FINDERS | LISTS or _name(n.func) in ("iterdir", "glob", "rglob")
                                        and is_root(n.func.value, roots)):
            return True
    return False


def _sections(node: ast.AST):
    """(line, section) of each cfg["section"] or cfg.get("section") in an expression or statement."""
    for n in ast.walk(node):
        section = None
        if isinstance(n, ast.Subscript) and isinstance(n.value, ast.Name) and n.value.id == "cfg":
            section = n.slice
        elif (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get"
              and isinstance(n.func.value, ast.Name) and n.func.value.id == "cfg" and n.args):
            section = n.args[0]
        if (isinstance(section, ast.Constant) and section.value not in NOT_SETTINGS
                and not str(section.value).startswith("_")):
            yield n.lineno, section.value


def _unresolved(stmts: list[ast.stmt], resolved: bool, found: list) -> bool:
    """Adds to found what these statements read from cfg before a `cfg = for_stream(cfg, ...)` or
    `cfg = base(cfg)` that every way there has passed. Returns whether cfg is resolved after them
    (also when nothing gets past them: a return, a raise)."""
    for s in stmts:
        blocks = [getattr(s, f) for f in ("body", "orelse", "finalbody") if isinstance(getattr(s, f, None), list)]
        blocks += [x.body for x in (*getattr(s, "handlers", ()), *getattr(s, "cases", ()))]
        if not blocks:
            if not resolved:
                found += _sections(s)
            if (isinstance(s, ast.Assign) and isinstance(s.value, ast.Call) and _name(s.value.func) in ("for_stream", "base")
                    and any(_name(t) == "cfg" for t in s.targets)):
                resolved = True
            elif isinstance(s, (ast.Return, ast.Raise, ast.Continue, ast.Break)):
                return True
            continue
        if not resolved:   # the statement's own expressions: an if's test, a for's iterable, a with's items
            own = [c for c in ast.iter_child_nodes(s) if not isinstance(c, (ast.stmt, ast.excepthandler, ast.match_case))]
            found += [x for c in own for x in _sections(c)]
        if isinstance(s, (ast.With, ast.AsyncWith)):
            resolved = _unresolved(s.body, resolved, found)
        elif isinstance(s, ast.If):
            both = [_unresolved(s.body, resolved, found), _unresolved(s.orelse, resolved, found)]
            resolved = all(both)
        elif isinstance(s, ast.Try):
            tried = _unresolved(s.orelse, _unresolved(s.body, resolved, found), found)
            handled = [_unresolved(h.body, resolved, found) for h in s.handlers]
            resolved = _unresolved(s.finalbody, resolved, found) or all([tried, *handled])
        else:   # a loop may not run, a match may not match, a function inside runs when it's called
            for block in blocks:
                _unresolved(block, resolved, found)
    return resolved


def base_settings(source: str) -> list[tuple[str, int, str]]:
    """(function, line, section) of each cfg["section"] in a function that finds a stream itself, where
    cfg may not be resolved yet (_unresolved). One handed a stream's folder isn't looked at: its
    caller hands it that stream's config too."""
    out = []
    for fn in _functions(ast.parse(source)):
        if _finds_a_stream(fn):
            found: list[tuple[int, str]] = []
            _unresolved(fn.body, False, found)
            out += [(fn.name, line, section) for line, section in found]
    return out


def test_a_streams_settings_come_from_its_own_config():
    found = [f"clippa/{p.relative_to(CLIPPA).as_posix()}:{line} ({fn}) [{section}]"
             for p in sorted(CLIPPA.rglob("*.py"))
             for fn, line, section in base_settings(p.read_text(encoding="utf-8"))]
    assert not found, ("read a stream's settings with config.for_stream(cfg, sdir)[\"section\"]; for a setting that "
                       "is the whole install's (the schedule's timezone, the channel's daily cap) say so with "
                       "config.base(cfg)[\"section\"]: " + ", ".join(found))


@pytest.mark.parametrize("body, sections", [
    ('d = stream_dir(cfg, x)\n    return cfg["discord"]', ["discord"]),
    ('d = cfg["paths"]["streams"] / x\n    return cfg.get("meta")', ["meta"]),
    ('root = Path(cfg["paths"]["streams"])\n    for d in root.iterdir():\n        print(cfg["checkup"])', ["checkup"]),
    ('for d in review_dirs(cfg):\n        print(cfg["checkup"])', ["checkup"]),
    ('d = stream_dir(cfg, x)\n    if cfg["faces"]:\n        pass\n    cfg = for_stream(cfg, d)\n    return cfg["cast"]',
     ["faces"]),                                                    # #118: read before it was resolved
    ('d = stream_dir(cfg, x)\n    if x:\n        cfg = for_stream(cfg, d)\n    return cfg["discord"]', ["discord"]),
    ('d = stream_dir(cfg, x)\n    for _ in x:\n        cfg = for_stream(cfg, d)\n    return cfg["discord"]', ["discord"]),
    ('d = stream_dir(cfg, x)\n    try:\n        cfg = for_stream(cfg, d)\n    except OSError:\n        pass\n'
     '    return cfg["discord"]', ["discord"]),
    ('d = stream_dir(cfg, x)\n    if x:\n        cfg = for_stream(cfg, d)\n    else:\n        cfg = base(cfg)\n'
     '    return cfg["discord"]', []),
    ('d = stream_dir(cfg, x)\n    if not d:\n        return None\n    cfg = for_stream(cfg, d)\n    return cfg["discord"]', []),
    ('d = stream_dir(cfg, x)\n    return for_stream(cfg, d)["discord"]', []),
    ('d = stream_dir(cfg, x)\n    return base(cfg)["schedule"]', []),
    ('cfg = base(cfg)\n    d = stream_dir(cfg, x)\n    return cfg["backup"]', []),
    ('return cfg["discord"]', []),                                  # knows no stream, or was handed one
])
def test_the_scan_tells_a_base_setting(body, sections):
    assert [s for _, _, s in base_settings(f"def f(cfg, x):\n    {body}\n")] == sections


@pytest.fixture
def slow_lead(defaults, tmp_path):
    """Two streams; a's own config asks for five days between the upload and the release."""
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
        jsonstate.write(tmp_path / name / "meta.json", {"channel": "x", "started_at": "2026-12-01T00:00:00+00:00"})
    (tmp_path / "a" / "config.toml").write_text("[youtube]\nmin_lead_minutes = 7200\n", encoding="utf-8")
    jsonstate.write(tmp_path / "schedule.json", {"entries": []})
    return {**defaults, "paths": {**defaults["paths"], "streams": tmp_path, "schedule": tmp_path / "schedule.json"}}


def test_an_automatic_slot_waits_for_its_own_shows_lead_and_no_others(slow_lead):
    for s in ("a", "b"):
        d = slow_lead["paths"]["streams"] / s
        jsonstate.write(d / "meta.json", {"channel": "x", "started_at": "2026-12-01T00:00:00+00:00", "duration_s": 3600})
        jsonstate.write(d / "segments.json", {"segments": []})
        jsonstate.write(d / "review_state.json", {"v01": {"entity_id": "e"}})
        jsonstate.write(d / "review.json", {"v01": {"kind": "short", "id": "v01", "file": "shorts/v01.mp4",
                                                    "decision": "approved", "fields": {}}})
    sc = {**slow_lead["schedule"], "stale_days": 0}
    tz = ZoneInfo(sc["timezone"])
    items, _ = schedule.candidates(slow_lead, slow_lead["paths"]["streams"], sc, tz)
    now = datetime.now(tz)
    placed, _ = schedule.plan(items, [], {}, {}, sc, tz, now, now.date(), False, lead=timedelta(minutes=30))
    at = {k: datetime.fromisoformat(e["publish_at"]) for k, e in placed.items()}
    assert at["b/v01"] < now + timedelta(days=3) and at["a/v01"] > now + timedelta(days=5)


def test_next_slot_waits_for_its_own_shows_lead(slow_lead, monkeypatch):
    """Sooner than the show's lead, the upload calls it missed (or puts it out at once)."""
    row = {"kind": "segment", "decision": "approved", "hold": False, "scheduled": "", "uploaded": False}
    monkeypatch.setattr(warroom.review, "all_rows",
                        lambda c: [{**row, "ref": f"{s}/x", "stream": s, "title": s} for s in ("a", "b")])
    monkeypatch.setattr(schedule, "with_pins", lambda c, pins: ({}, []))
    now = datetime.now(UTC)
    monkeypatch.setattr(schedule, "release_window", lambda c, sdir, meta: (now - timedelta(days=1), None))
    at = {p["ref"]: datetime.fromisoformat(p["at"]) for p in warroom.slot_plan(slow_lead, ["a/x", "b/x"])["plan"]}
    assert at["a/x"] >= now + timedelta(days=5) > at["b/x"]


def test_a_lead_over_the_spring_clock_change_is_not_an_hour_short(slow_lead, monkeypatch):
    """Local time plus five days is 119 hours that week, and the upload counts 120: it called the slot missed."""
    tz = ZoneInfo("America/Los_Angeles")
    now = datetime(2027, 3, 13, 12, 0, tzinfo=tz)   # the clocks change on the 14th
    sc = {**slow_lead["schedule"], "timezone": str(tz), "horizon_days": 7, "min_gap_minutes": 0, "max_per_day": 10,
          **{f"{k}_times": ["12:30", "18:00"] for k in ("short", "segment")}, "stale_days": 0,
          **{f"{k}_days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"] for k in ("short", "segment")}}
    it = {"kind": "short", "show": "", "title": "", "stream": "a", "id": "x", "file": "", "earliest": now, "expires": None,
          "lead": timedelta(minutes=7200), "key": "a/x"}
    p = schedule.Placed({}, {})
    schedule.fill(p, {"short": [it]}, schedule.slots(sc, tz, now.date()), ("short",), sc, now)
    planned = datetime.fromisoformat(p.entries["a/x"]["publish_at"])

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)
    monkeypatch.setattr(warroom.review, "datetime", Clock)
    monkeypatch.setattr(warroom.review, "all_rows", lambda c: [{
        "kind": "segment", "decision": "approved", "hold": False, "scheduled": "", "uploaded": False, "ref": "a/x",
        "stream": "a", "title": "a"}])
    monkeypatch.setattr(schedule, "with_pins", lambda c, pins: ({}, []))
    monkeypatch.setattr(schedule, "release_window", lambda c, sdir, meta: (now - timedelta(days=1), None))
    row = warroom.slot_plan({**slow_lead, "schedule": sc}, ["a/x"])["plan"][0]
    missed, _ = schedule.upload_window(slow_lead, {"youtube": {"min_lead_minutes": 7200}}, now)
    assert planned == datetime.fromisoformat(row["at"]) == datetime(2027, 3, 18, 18, 0, tzinfo=tz) > missed


def test_a_rumble_offset_over_the_spring_clock_change(defaults):
    cfg = {**defaults, "schedule": {**defaults["schedule"], "timezone": "America/Los_Angeles"},
           "rumble": {**defaults["rumble"], "schedule": "youtube", "offset_minutes": 60}}
    assert "03:30 PDT" in rumble.release_time({"publish_at": "2099-03-08T01:30:00-08:00"}, cfg)


def test_a_cast_grab_uses_its_streams_config(slow_lead, monkeypatch):
    (slow_lead["paths"]["streams"] / "a" / "config.toml").write_text(
        '[cast]\nlabel_model = ""\ntarget = 3\n[thumbnail]\nphotos = "its-own"\n', encoding="utf-8")
    slow_lead["thumbnail"] = {**slow_lead["thumbnail"], "photos": slow_lead["paths"]["streams"] / "photos"}
    got = {}
    monkeypatch.setattr(cast, "grab", lambda c, sdir, person, n, claude, say: got.update(
        target=c["cast"]["target"], claude=claude, photos=c["thumbnail"]["photos"]) or 0)
    monkeypatch.setattr(threading.Thread, "start", lambda self: self.run())
    warroom.cast_run(slow_lead, {"person": "Jer", "what": "grab", "stream": "a"})
    # into the library the window lists, marks and serves: another one's photos it couldn't show
    assert got == {"target": 3, "claude": None, "photos": slow_lead["thumbnail"]["photos"]}
