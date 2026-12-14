"""Topic segments: split a stream into long subject-level clips ("the DSP segment").

One call over the whole transcript returns contiguous segments with a title, topic,
kind, how much played-video audio they contain, and whether they stand alone. Segments
that pass the [segments] filters are marked `cut: true`. Topics with at least
compile_min_segments cut segments also get a compilation (every segment on that topic,
in order) with its own title and description.

The split is cached in segments.json; rerunning re-applies the filters and fills in any
missing compilation text without paying for a new split (--force re-splits).
"""

from __future__ import annotations

import re
from itertools import pairwise
from pathlib import Path

from . import jsonstate
from .config import for_stream
from .errors import ClipperError
from .llm import Claude, estimate_lines, preflight, tokens
from .prompts import Prompts
from .states import is_preshow
from .timefmt import hms
from .transcript import load_words, snap, transcript_lines

KINDS = ["intro", "commentary", "reaction", "call", "gambling", "ad_read", "break",
         "outro", "other"]

SCHEMA = {
    "type": "object",
    "properties": {
        "segments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "start_s": {"type": "number"},
                    "end_s": {"type": "number"},
                    "title": {"type": "string"},
                    "topic": {"type": "string"},
                    "figures": {"type": "array", "items": {"type": "string"}},
                    "kind": {"type": "string", "enum": KINDS},
                    "source_share": {"type": "string", "enum": ["none", "some", "most"]},
                    "standalone": {"type": "boolean"},
                    "summary": {"type": "string"},
                    "description": {"type": "string"},
                },
                "required": ["start_s", "end_s", "title", "topic", "figures", "kind",
                             "source_share", "standalone", "summary", "description"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["segments"],
    "additionalProperties": False,
}

COMPILATION_SCHEMA = {
    "type": "object",
    "properties": {"title": {"type": "string"}, "description": {"type": "string"}},
    "required": ["title", "description"],
    "additionalProperties": False,
}


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:50]


def _split_limit(seg_cfg: dict) -> float:
    """[segments] split_over_s in seconds. Missing, 0 and negative are off (0.0).

    bool is rejected on purpose: it is an int, so float(True) would be 1.0 and flag
    every segment longer than a second."""
    raw = seg_cfg.get("split_over_s")
    if raw is None:
        return 0.0
    limit = None
    if not isinstance(raw, bool):
        try:
            limit = float(raw)
        except (TypeError, ValueError):
            limit = None
    if limit is None:
        raise ClipperError(f"[segments] split_over_s must be a number of seconds, not {raw!r}")
    return limit if limit > 0 else 0.0


def apply_filters(segs: list[dict], seg_cfg: dict) -> None:
    """Mark each segment cut, or say why not. With [segments] split_over_s set, one longer
    than that is `resplit` (skip reason "re-split") instead of the length drop, so the
    footage stays visible for a re-split. 0 (the default) and a negative leave the length
    drop as it is. A value that is not a number is an error."""
    allowed = set(seg_cfg["source_share"])
    limit = _split_limit(seg_cfg)
    for s in segs:
        reasons = []
        s.pop("resplit", None)  # a rerun with the setting off clears a flag from before
        if not s["standalone"]:
            reasons.append("not standalone")
        if s["kind"] in seg_cfg["skip_kinds"]:
            reasons.append(f"kind {s['kind']}")
        if s["source_share"] not in allowed:
            reasons.append(f"source_share {s['source_share']}")
        if limit and s["duration_s"] > limit:
            reasons.append("re-split")
            s["resplit"] = True
        elif not seg_cfg["min_s"] <= s["duration_s"] <= seg_cfg["max_s"]:
            reasons.append(f"{s['duration_s'] / 60:.0f} min")
        s["cut"] = not reasons
        s["skip_reasons"] = reasons


RETAKE_FIELDS = ("start_s", "end_s", "duration_s", "orig_start_s", "orig_end_s")


def keep_retake_edits(data: dict, now: dict) -> None:
    """Into `data` (this run's segments.json, read before its model calls), what a retake
    (retake.py) wrote to the file since: a segment's in and out points and a compilation's
    parts_override, as `now` (the file as it is) has them."""
    segs = {s["id"]: s for s in now.get("segments", [])}
    for s in data.get("segments", []):
        cur = segs.get(s["id"])
        if cur is None:
            continue
        for k in RETAKE_FIELDS:
            if k in cur:
                s[k] = cur[k]
            else:
                s.pop(k, None)
    overs = {c["file"]: c.get("parts_override") for c in now.get("compilations", [])}
    for c in data.get("compilations", []):
        if c["file"] in overs:
            if overs[c["file"]]:
                c["parts_override"] = overs[c["file"]]
            else:
                c.pop("parts_override", None)


def report_resplits(segs: list[dict], limit: float) -> None:
    """One line per segment flagged for a re-split. Stages print; the worker copies stdout
    into the stage log, which is where this is read."""
    if not limit:
        return
    for s in segs:
        if s.get("resplit"):
            print(f"RESPLIT {s['id']} is {s['duration_s'] / 60:.0f} min, over "
                  f"[segments] split_over_s ({limit / 60:.0f} min): flagged for a re-split")


def words_or_raise(stream_dir: Path) -> list[dict]:
    """The stream's words; a transcript with none (no speech recognized) has nothing to split."""
    words = load_words(stream_dir)
    if not words:
        raise ClipperError(f"segments: {stream_dir.name} has no words in words.jsonl "
                           "(no speech recognized): nothing to split")
    return words


def split(stream_dir: Path, cfg: dict, claude: Claude, prompts: Prompts) -> dict:
    seg_cfg = cfg["segments"]
    words = words_or_raise(stream_dir)
    transcript = "\n".join(transcript_lines(words, 0, words[-1]["end"] + 1))
    out, meta = claude.json_call(seg_cfg["model"], prompts.get("segments"), transcript, SCHEMA,
                                 seg_cfg["effort"], fallback=True, stream=True)
    if out is None:
        raise ClipperError(f"segments: model refused ({meta.get('refusal')})")
    segs = sorted(out["segments"], key=lambda s: s["start_s"])
    for i, s in enumerate(segs, 1):
        s["id"] = f"s{i:02d}"
        s["start_s"] = snap(words, s["start_s"], "start")
        s["end_s"] = snap(words, s["end_s"], "end")
        s["duration_s"] = round(s["end_s"] - s["start_s"], 1)
        s["file"] = f"{s['id']}_{slug(s['topic'])}.mp4"
    gaps = [(a["id"], b["id"], round(b["start_s"] - a["end_s"], 1))
            for a, b in pairwise(segs) if abs(b["start_s"] - a["end_s"]) > 30]
    return {"stream_id": stream_dir.name, "model": seg_cfg["model"],
            "prompt_version": prompts.version_of("segments"), "api": meta, "gaps": gaps, "segments": segs}


def compilations(data: dict, cfg: dict, claude: Claude, prompts: Prompts) -> list[dict]:
    seg_cfg = cfg["segments"]
    known = {c["topic"]: c for c in data.get("compilations", [])}
    by_topic: dict[str, list[dict]] = {}
    for s in data["segments"]:
        if s["cut"]:
            by_topic.setdefault(s["topic"], []).append(s)
    out = []

    def unique_file(topic: str) -> str:
        """<slug>.mp4, or <slug>-2.mp4 ... when another topic has that file (it is the Kitsu key)."""
        used = {c["file"] for t, c in known.items() if t != topic} | {c["file"] for c in out}
        base, n = slug(topic), 2
        name = f"{base}.mp4"
        while name in used:
            name, n = f"{base}-{n}.mp4", n + 1
        return name
    for topic, segs in by_topic.items():
        if len(segs) < seg_cfg["compile_min_segments"]:
            continue
        ids = [s["id"] for s in segs]
        prev = known.get(topic)
        if prev and prev["segments"] == ids:
            out.append(prev)
            continue
        user = f"Subject: {topic}\n\n" + "\n\n".join(
            f"<segment id=\"{s['id']}\" minutes=\"{s['duration_s'] / 60:.0f}\">\n"
            f"title: {s['title']}\ndescription: {s['description']}\n</segment>" for s in segs)
        text, _ = claude.json_call(seg_cfg["model"], prompts.get("compilation"), user,
                                   COMPILATION_SCHEMA, seg_cfg["effort"], fallback=True)
        if text is None:
            text = {"title": f"{topic}: every segment", "description": ""}
        out.append({"topic": topic, "segments": ids, "file": unique_file(topic), **text})
    return out


def estimate(stream_dir: Path, cfg: dict, prompts: Prompts, split: bool) -> list[str]:
    """`--dry-run`: the split call priced with [llm] prices, nothing called. The compilation
    calls come after the split (one per topic with enough segments) and are small."""
    seg_cfg = cfg["segments"]
    tail = f"  plus one small call (~$0.02) per topic with {seg_cfg['compile_min_segments']}+ segments to cut"
    if not split:
        return ["  segments.json is kept (no --force): no split call", tail]
    words = words_or_raise(stream_dir)
    transcript = "\n".join(transcript_lines(words, 0, words[-1]["end"] + 1))
    rows = [("split", seg_cfg["model"], 1, tokens(prompts.get("segments") + transcript), 4000)]
    return estimate_lines(cfg, rows) + [tail]


def score_estimate(stream_dir: Path, cfg: dict, path: Path | None) -> list[str]:
    """`--dry-run` with scoring: the score call priced over segments.json, or a note when the
    split comes first (its segments aren't known yet)."""
    if path is None:
        return ["  plus one segment score call after the split (a few cents on summaries; "
                "~100k tokens more with [segments] score_transcript)"]
    from . import lift, segscore

    segs = segscore.to_score(jsonstate.load(path)["segments"])
    if not segs:
        return ["  no cut segments to score"]
    from datetime import UTC, datetime

    sc = cfg["segments"]
    row = segscore.estimate_row(stream_dir, cfg, segs, lift.rows(cfg, heat=False), datetime.now(UTC),
                                sc["score_transcript"])
    return estimate_lines(cfg, [row])


def run(stream_dir: Path, cfg: dict, force: bool = False, dry_run: bool = False,
        score_now: bool = False) -> list[dict]:
    """Split (or reuse segments.json), filter, compilations; with [segments] score or score_now
    (`--score`: again, over what has a score), the segments' model score (segscore.py)."""
    from . import preshow

    if is_preshow(stream_dir):  # one whole-video segment, no split
        if score_now:
            print("a pre-show is one whole video: nothing to rank, no score")
        if dry_run:
            print("estimate: a pre-show is one whole-video segment, no model call")
            return []
        return preshow.write_segments(stream_dir, cfg, force=force)
    cfg = for_stream(cfg, stream_dir)
    seg_cfg = cfg["segments"]
    prompts = Prompts(cfg)
    prompts.vars["min_aside_s"] = seg_cfg["min_aside_s"]
    path = stream_dir / "segments.json"
    scoring = seg_cfg["score"] or score_now
    if scoring and (jsonstate.read(stream_dir / "meta.json", {}) or {}).get("kind") == "story":
        if score_now:  # one whole narrated video, like a pre-show (Copilot, #261)
            print("a story is one whole video: nothing to rank, no score")
        scoring = False
    if dry_run:
        lines = estimate(stream_dir, cfg, prompts, split=force or not path.exists())
        if scoring:
            lines += score_estimate(stream_dir, cfg, path if path.exists() and not force else None)
        print("\n".join(["estimate:"] + lines))
        return []
    claude = Claude(cfg)

    fresh = force or not path.exists()
    if not fresh:
        data = jsonstate.load(path)
    else:
        preflight(claude, seg_cfg["model"])
        data = split(stream_dir, cfg, claude, prompts)
    segs = data["segments"]
    apply_filters(segs, seg_cfg)
    report_resplits(segs, _split_limit(seg_cfg))
    data["compilations"] = compilations(data, cfg, claude, prompts)
    if scoring:
        from .segscore import score_stream

        score_stream(stream_dir, cfg, data, claude, force=score_now)
    data["cost_usd"] = round(data.get("cost_usd", 0) + claude.cost, 4)
    if fresh:
        jsonstate.write(path, data)
    else:   # a retake may have moved a segment's points while the calls ran: keep them
        with jsonstate.update(path, {}) as now:
            keep_retake_edits(data, now)
            now.clear()
            now.update(data)

    print(f"{len(segs)} segments, {sum(s['cut'] for s in segs)} to cut; "
          f"this run ${claude.cost:.3f}")
    if data["gaps"]:
        print(f"gaps/overlaps over 30 s: {data['gaps']}")
    for s in segs:
        mark = "CUT " if s["cut"] else "    "
        why = "" if s["cut"] else f"  ({', '.join(s['skip_reasons'])})"
        rated = f" [score {s['score']}: {s['score_why']}]" if "score" in s else ""
        print(f"{mark}{s['id']} {hms(s['start_s'])}-{hms(s['end_s'])} {s['duration_s'] / 60:5.1f}m "
              f"[{s['kind']}, src {s['source_share']}] {s['topic']}: {s['title']}{why}{rated}")
    for c in data["compilations"]:
        mins = sum(s["duration_s"] for s in segs if s["id"] in c["segments"]) / 60
        print(f"COMPILATION {c['topic']} ({', '.join(c['segments'])}, {mins:.0f} min): {c['title']}")
    return segs
