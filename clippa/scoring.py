"""Stage 4: Claude highlight scoring -> candidates.json.

  summary  Pass A model condenses the transcript into a 15-minute-block timeline (for Pass B).
  Pass A   one call per window: is there a self-contained clip? Short + horizontal cuts,
           hook, title, score; hard-rejects other creators' video audio and casino play.
  Pass B   one call over every kept candidate: dedupe, spread, rank the final picks.

Prompts ship in clippa/prompts/ as <name>_<version>.md with {placeholders} filled from
[scoring]. Every candidate records model and prompt_version so prompt changes can be
compared. --dry-run writes the Pass A requests to scoring_requests/ without calling the API.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from . import jsonstate
from .config import for_length, for_stream, stream_hours
from .errors import ClipperError, OpenRouterLimit
from .llm import Claude, estimate_lines, preflight, tokens
from .prompts import Prompts
from .states import carry_numbers, number_history, numbered_picks
from .transcript import load_words, snap, transcript_lines

CATEGORIES = ["fail", "win", "joke", "insight", "reaction", "hot_take"]

PASS_A_SCHEMA = {
    "type": "object",
    "properties": {
        "has_clip": {"type": "boolean"},
        "third_party_audio": {"type": "boolean"},
        "casino_gameplay": {"type": "boolean"},
        "in_s": {"type": "number"},
        "out_s": {"type": "number"},
        "short_in_s": {"type": "number"},
        "short_out_s": {"type": "number"},
        "category": {"type": "string", "enum": CATEGORIES},
        "hook": {"type": "string"},
        "title": {"type": "string"},
        "score": {"type": "integer"},
        "why": {"type": "string"},
        "source_audio_s": {"type": "number"},
        "needs_context": {"type": "boolean"},
    },
    "required": ["has_clip", "third_party_audio", "casino_gameplay", "in_s", "out_s",
                 "short_in_s", "short_out_s", "category", "hook", "title", "score", "why",
                 "source_audio_s", "needs_context"],
    "additionalProperties": False,
}
# v9 and on: why first. The answer is written in schema order, so the reasoning comes before
# the verdict and the cuts instead of justifying them afterwards.
# (Claude and OpenAI keep the order; a provider on JSON mode or Gemini may not.)
PASS_A_SCHEMA_WHY_FIRST = {**PASS_A_SCHEMA,
                           "properties": {"why": PASS_A_SCHEMA["properties"]["why"], **PASS_A_SCHEMA["properties"]}}


def pass_a_schema(version: str) -> dict:
    """The Pass A schema for a prompt version: why first from v9 ("v9", "v10"; a name that isn't
    v<number> keeps the old order)."""
    n = version[1:]
    return PASS_A_SCHEMA_WHY_FIRST if version[:1] == "v" and n.isdigit() and int(n) >= 9 else PASS_A_SCHEMA


PASS_B_SCHEMA = {
    "type": "object",
    "properties": {
        "picks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "title": {"type": "string"},
                    "hook": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["id", "title", "hook", "reason"],
                "additionalProperties": False,
            },
        },
        "rejected": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"id": {"type": "string"}, "reason": {"type": "string"}},
                "required": ["id", "reason"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["picks", "rejected"],
    "additionalProperties": False,
}

SCAN_SCHEMA = {
    "type": "object",
    "properties": {
        "moments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "start_s": {"type": "number"},
                    "end_s": {"type": "number"},
                    "summary": {"type": "string"},
                    "why": {"type": "string"},
                },
                "required": ["start_s", "end_s", "summary", "why"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["moments"],
    "additionalProperties": False,
}

SUMMARY_BLOCK_S = 900


# ---------- inputs ----------

def signal_table(sig: dict, a: int, b: int, bin_s: int = 10) -> str:
    rows = ["t_start  chat/min  react  clip  loud_z  heat"]
    for s in range(a, b, bin_s):
        e = min(b, s + bin_s)
        chat = sig["chat_msgs"][s:e].sum() * 60 / (e - s)
        loud = np.nanmax(sig["loud_z"][s:e])
        heat = np.nanmax(sig["heat"][s:e])
        rows.append(f"{s:>7}  {chat:8.0f}  {int(sig['react'][s:e].sum()):5d}  "
                    f"{int(sig['clip'][s:e].sum()):4d}  {loud:6.1f}  {heat:4.1f}")
    return "\n".join(rows)


def load_signals(stream_dir: Path) -> dict:
    import pyarrow.parquet as pq

    t = pq.read_table(stream_dir / "signals.parquet")
    return {c: t[c].to_numpy(zero_copy_only=False) for c in t.column_names}


def load_chat(stream_dir: Path, meta: dict) -> list[dict]:
    from .signals import load_chat as _load

    msgs, _ = _load(stream_dir, meta, int(np.ceil(meta["duration_s"])))
    return msgs


def pass_a_user(w: dict, words: list[dict], sig: dict, lead_in_s: int) -> str:
    lead = transcript_lines(words, max(0, w["start_s"] - lead_in_s), w["start_s"])
    body = transcript_lines(words, w["start_s"], w["end_s"])
    peaks = ", ".join(str(p) for p in sorted(w["peaks"]))
    chat = "\n".join(f"- {m}" for m in w.get("chat_sample", []))
    origin = (f"Found by a transcript scan, not by chat: {w['scan_summary']}\n"
              if w.get("scan_summary") else "")
    return (
        f"Window {w['start_s']}-{w['end_s']} s (chat peaks at {peaks} s).\n{origin}\n"
        f"<lead_in>\n" + "\n".join(lead) + "\n</lead_in>\n\n"
        "<window>\n" + "\n".join(body) + "\n</window>\n\n"
        f"<signals>\n{signal_table(sig, w['start_s'], w['end_s'])}\n</signals>\n\n"
        f"<chat_at_peak>\n{chat}\n</chat_at_peak>"
    )


# ---------- API ----------


# ---------- passes ----------

def stream_summary(stream_dir: Path, words: list[dict], n: int, cfg: dict,
                   claude: Claude, prompts: Prompts) -> list[dict]:
    path = stream_dir / f"summary_{prompts.version}.json"
    # the transcript it summed up: a stream transcribed again since needs a new summary (a
    # summary from before this was kept has none, and is used as before)
    digest, side = words_sha(words), summary_side(path)
    if path.exists() and (jsonstate.read(side) or {}).get("words_sha", digest) == digest:
        return jsonstate.load(path)
    sc = cfg["scoring"]
    system = prompts.get("summary")
    halt: list[OpenRouterLimit] = []

    def one(a: int) -> dict:
        if halt:  # a spending limit already stopped a block: don't call again
            raise halt[0]
        lines = transcript_lines(words, a, a + SUMMARY_BLOCK_S)
        if not lines:
            return {"start_s": a, "summary": "(no speech)"}
        try:
            text, _ = claude.text_call(sc["model_a"], system, "\n".join(lines), sc["effort_a"])
        except OpenRouterLimit as e:
            halt.append(e)
            raise
        except ClipperError:  # no key, or the API down after retries: stop the stage
            raise
        except Exception as e:  # noqa: BLE001  # one bad block shouldn't sink the run
            print(f"summary block {a}: {type(e).__name__}: {e}")
            return {"start_s": a, "summary": "(unavailable)", "failed": True}
        return {"start_s": a, "summary": text} if text else {"start_s": a, "summary": "(refused)", "failed": True}

    with ThreadPoolExecutor(sc["concurrency"]) as pool:
        blocks = list(pool.map(one, range(0, n, SUMMARY_BLOCK_S)))
    failed = sum(1 for b in blocks if b.pop("failed", False))
    if failed:  # #75: not cached, so the next run asks for those blocks again
        print(f"summary: {failed} block(s) failed; not cached")
    else:
        jsonstate.write(path, blocks)
        jsonstate.write(side, {"words_sha": digest})
    return blocks


def summary_side(path: Path) -> Path:
    """summary_<v>.json's record of the transcript it was made from (not summary_v*: pick.py
    reads every file named so as a summary)."""
    return path.with_name(path.name.replace("summary_", "summary_words_", 1))


def words_sha(words: list[dict]) -> str:
    """A short digest of the transcript's words and times (not the speaker names a later
    `clippa speakers` adds): a stream transcribed again changes it."""
    return prompt_sha(" ".join(f"{w['start']:.2f}:{w['word']}" for w in words))


def transcript_scan(stream_dir: Path, words: list[dict], n: int, cfg: dict,
                    claude: Claude, prompts: Prompts) -> list[dict]:
    """Find own-voice moments block by block, independent of chat heat."""
    path = stream_dir / f"scan_{prompts.version}.json"
    sc = cfg["scoring"]
    system = prompts.get("scan")
    sha = prompt_sha(system)
    cached = cached_scan(path, sha, words_sha(words))
    if cached is not None:
        return cached
    halt: list[OpenRouterLimit] = []

    def one(a: int) -> list[dict]:
        if halt:
            raise halt[0]
        lines = transcript_lines(words, a, a + SUMMARY_BLOCK_S)
        if not lines:
            return []
        try:
            out, _ = claude.json_call(sc["model_a"], system, "\n".join(lines), SCAN_SCHEMA,
                                      sc["effort_a"])
        except OpenRouterLimit as e:
            halt.append(e)
            raise
        except ClipperError:  # no key, or the API down after retries: stop the stage
            raise
        except Exception as e:  # noqa: BLE001  # one bad block shouldn't sink the scan
            print(f"scan block {a}: {type(e).__name__}: {e}")
            return None
        if out is None:
            return None
        moments = out.get("moments", [])[:sc["scan_max_per_block"]]
        return [m for m in moments if a - 60 <= m["start_s"] < m["end_s"] <= a + SUMMARY_BLOCK_S + 60]

    with ThreadPoolExecutor(sc["concurrency"]) as pool:
        blocks = list(pool.map(one, range(0, n, SUMMARY_BLOCK_S)))
    moments = [m for block in blocks if block for m in block]
    failed = sum(1 for b in blocks if b is None)
    if failed:  # #75: not cached, so the next run scans those blocks again
        print(f"scan: {failed} block(s) failed or refused; not cached")
    else:
        jsonstate.write(path, {"prompt_sha": sha, "words_sha": words_sha(words), "moments": moments})
    return moments


def prompt_sha(*texts: str) -> str:
    """A short digest of rendered prompts: a show setting that changes them changes this."""
    import hashlib

    return hashlib.sha1("|".join(texts).encode("utf-8")).hexdigest()[:12]


def cached_scan(path: Path, sha: str = "", words: str = "") -> list[dict] | None:
    """The moments in a scan cache, or None when there is none or (with `sha`) it was made
    from other prompts, or (with `words`, words_sha) from another transcript. A scan cached
    before the digest was kept is a bare list: current."""
    data = jsonstate.read(path)
    if isinstance(data, list):
        return data
    if not data or (sha and data.get("prompt_sha") != sha) or (words and data.get("words_sha", words) != words):
        return None
    return data["moments"]


def scan_windows(moments: list[dict], windows: list[dict], sig: dict, msgs: list[dict],
                 sc: dict, lag: int) -> list[dict]:
    """Turn scanned moments into Pass A windows, skipping ones a chat window already covers."""
    from .signals import EMOTE

    n = len(sig["heat"])
    out = []
    mt = np.array([m["t"] for m in msgs])
    for m in sorted(moments, key=lambda m: m["start_s"]):
        a = max(0, int(m["start_s"]) - sc["scan_pad_s"])
        b = min(n, int(m["end_s"]) + sc["scan_pad_s"])
        overlap = max((max(0, min(b, w["end_s"]) - max(a, w["start_s"])) for w in windows + out),
                      default=0)
        if b <= a or overlap / (b - a) > sc["scan_max_overlap"]:
            continue
        heat = np.nan_to_num(sig["heat"][a:b], nan=0.0)
        p = a + int(np.argmax(heat))
        lo, hi = np.searchsorted(mt, [p + lag - 5, p + lag + 15])
        out.append({
            "id": f"t{len(out) + 1:02d}", "source": "transcript", "rank": None,
            "start_s": a, "end_s": b, "peak_s": p, "peaks": [p], "heat": float(heat.max()),
            "scan_summary": m["summary"],
            "chat_sample": [" ".join(EMOTE.sub(r" \1 ", x["content"]).split())
                            for x in msgs[lo:hi]][:10],
        })
    return out


def run_pass_a(windows: list[dict], words: list[dict], sig: dict, cfg: dict,
               claude: Claude, prompts: Prompts) -> list[dict]:
    sc = cfg["scoring"]
    system = prompts.get("score_a")
    schema = pass_a_schema(prompts.version)
    halt: list[OpenRouterLimit] = []

    def one(w: dict) -> dict:
        if halt:
            raise halt[0]
        rec = {"id": w.get("id") or f"w{w['rank']:02d}", "source": w.get("source", "chat"),
               "window_rank": w["rank"], "window": [w["start_s"], w["end_s"]],
               "heat": w["heat"], "pass": "A", "model": sc["model_a"],
               "prompt_version": prompts.version}
        user = pass_a_user(w, words, sig, sc["lead_in_s"])
        try:
            out, meta = claude.json_call(sc["model_a"], system, user, schema, sc["effort_a"])
        except OpenRouterLimit as e:
            halt.append(e)
            raise
        except ClipperError:  # no key, or the API down after retries: stop the stage
            raise
        except Exception as e:  # noqa: BLE001  # one bad window shouldn't sink the stream
            return {**rec, "status": "error", "error": f"{type(e).__name__}: {e}"}
        rec["api"] = meta
        if out is None:
            return {**rec, "status": "refused"}
        rec.update(out)
        rec["third_party_mode"] = sc["third_party_audio"]
        too_much_source = (sc["third_party_audio"] == "allow_reactions"
                           and out["source_audio_s"] > sc["max_source_audio_s"])
        if out["third_party_audio"] or out["casino_gameplay"] or too_much_source:
            rec["status"] = "rejected"
            rec["has_clip"] = False
        elif not out["has_clip"]:
            rec["status"] = "no_clip"
        elif out["needs_context"]:
            rec["status"] = "rejected"
        else:
            rec["status"] = "kept"
        if rec["status"] == "kept":
            lo = max(0, w["start_s"] - sc["lead_in_s"])
            span = [x for x in words if lo <= x["start"] < w["end_s"] + 30]
            if not span:  # #75: music or a break with chat heat; nothing to snap to
                return {**rec, "status": "error", "error": "no transcript words in the window"}
            for a, b in (("in_s", "out_s"), ("short_in_s", "short_out_s")):
                rec[a], rec[b] = snap(span, out[a], "start"), snap(span, out[b], "end")
            if rec["out_s"] <= rec["in_s"]:
                return {**rec, "status": "error",
                        "error": f"clip ends before it starts ({out['in_s']}-{out['out_s']})"}
            if rec["short_out_s"] <= rec["short_in_s"]:  # the Short falls back to the clip
                rec["short_in_s"], rec["short_out_s"] = rec["in_s"], rec["out_s"]
            rec["duration_s"] = round(rec["out_s"] - rec["in_s"], 2)
            rec["short_duration_s"] = round(rec["short_out_s"] - rec["short_in_s"], 2)
        return rec

    with ThreadPoolExecutor(sc["concurrency"]) as pool:
        return list(pool.map(one, windows))


def length_note(cfg: dict) -> str:
    """#430: for a long stream (config.for_length scaled it), its length and the raised cap, so
    "by quality, not by count" isn't read as one night's worth of picks. Empty otherwise: a
    usual stream's Pass B input is as before."""
    length = cfg.get("_length")
    if not length:
        return ""
    # No "N.Nx" multiplier: 1.04 printed as "1.0x" next to a raised cap contradicted itself (Grok, #432)
    return (f"<stream_length>\nThis stream ran {length['hours']:.1f} hours, longer than the usual "
            f"{length['usual_hours']:g}, so the cap is {cfg['scoring']['max_picks']} picks instead of "
            f"{length['usual_picks']}. Still pick by quality, but judge it against its length, not as "
            "one usual stream's worth of moments.\n</stream_length>\n\n")


def run_pass_b(kept: list[dict], summary: list[dict], words: list[dict], cfg: dict,
               claude: Claude, prompts: Prompts) -> dict:
    sc = cfg["scoring"]
    timeline = "\n".join(f"[{b['start_s'] // 60:>3} min] {b['summary']}" for b in summary)
    cands = []
    for c in kept:
        text = " ".join(transcript_lines(words, c["in_s"], c["out_s"]))
        cands.append(
            f"<candidate id=\"{c['id']}\">\n"
            f"time {c['in_s']:.1f}-{c['out_s']:.1f} s (short {c['short_in_s']:.1f}-"
            f"{c['short_out_s']:.1f}), category {c['category']}, score {c['score']}, "
            f"heat {c['heat']:.1f}\nhook: {c['hook']}\ntitle: {c['title']}\nwhy: {c['why']}\n"
            f"transcript: {text}\n</candidate>")
    from .analytics import feedback_block

    user = (feedback_block(cfg, cfg["show"]["key"]) + length_note(cfg)
            + f"<stream_timeline>\n{timeline}\n</stream_timeline>\n\n" + "\n\n".join(cands))
    out, meta = claude.json_call(sc["model_b"], prompts.get("score_b"), user, PASS_B_SCHEMA,
                                 sc["effort_b"], fallback=True)
    result = {"pass": "B", "model": sc["model_b"], "prompt_version": prompts.version, "api": meta}
    if out is None:
        return {**result, "status": "refused"}
    ids = {c["id"] for c in kept}
    seen = [p["id"] for p in out["picks"]] + [r["id"] for r in out["rejected"]]
    result["unaccounted"] = sorted(ids - set(seen))
    result["unknown_ids"] = sorted(set(seen) - ids)
    # Only candidates Pass A kept, each once: B naming a window A rejected (third-party
    # audio) or an id twice used to reach the cut and the review.
    picks, had, dropped = [], set(), []
    for p in out["picks"]:
        if p["id"] in ids and p["id"] not in had:
            picks.append(p)
            had.add(p["id"])
        else:
            dropped.append(p["id"] + ("" if p["id"] in ids else " (not a kept candidate)"))
    if len(picks) > sc["max_picks"]:   # the prompt asks for the cap; nothing else held it
        over = [p["id"] for p in picks[sc["max_picks"]:]]
        picks = picks[:sc["max_picks"]]
        dropped += [f"{i} (over max_picks {sc['max_picks']})" for i in over]
    if dropped:
        print(f"Pass B: {len(dropped)} pick(s) dropped: {', '.join(dropped)}")
        result["dropped"] = dropped
    return {**result, "status": "ok", **out, "picks": picks}


def estimate(stream_dir: Path, cfg: dict, prompts: Prompts, windows: list[dict], words: list[dict],
             sig: dict, n: int) -> list[str]:
    """`--dry-run`: what a run would send, priced with [llm] prices, nothing called. The summary
    and the scan are left out when cached; after a run that failed past Pass A (a valid
    checkpoint, #75) only the windows that errored are counted again; Pass B is an upper bound
    (every window kept), and a fresh run's scan would add windows to Pass A."""
    sc = cfg["scoring"]
    blocks = ["\n".join(transcript_lines(words, a, a + SUMMARY_BLOCK_S)) for a in range(0, n, SUMMARY_BLOCK_S)]
    blocks = [b for b in blocks if b]
    block_in = sum(tokens(b) for b in blocks)
    rows, notes = [], []
    summary_path = stream_dir / f"summary_{prompts.version}.json"
    if not summary_path.exists() or (jsonstate.read(summary_side(summary_path)) or {}).get(
            "words_sha", words_sha(words)) != words_sha(words):
        rows.append(("summary", sc["model_a"], len(blocks),
                     len(blocks) * tokens(prompts.get("summary")) + block_in, 150 * len(blocks)))
    scan_system = prompts.get("scan") if sc["transcript_scan"] else ""
    ckpt_sha = prompt_sha(prompts.get("score_a"), scan_system)
    saved = jsonstate.read(stream_dir / f"pass_a_{prompts.version}.json")
    wsha = file_sha(stream_dir / "windows.json")
    if saved and (saved.get("prompt_sha", ckpt_sha) != ckpt_sha or saved.get("windows_sha", wsha) != wsha):
        saved = None
    if saved:
        by_id = {w.get("id") or f"w{w['rank']:02d}": w for w in windows + saved.get("scan_windows", [])}
        redo = [by_id[r["id"]] for r in saved["pass_a"] if r["status"] == "error" and r["id"] in by_id]
        kept = [by_id[r["id"]] for r in saved["pass_a"] if r["status"] == "kept" and r["id"] in by_id]
        a_windows, b_windows = redo, kept + redo
        notes.append(f"  Pass A from the saved checkpoint: {len(redo)} errored window(s) asked again, "
                     f"{len(saved['pass_a']) - len(redo)} kept as they are; no scan")
    else:
        if scan_system and cached_scan(stream_dir / f"scan_{prompts.version}.json", prompt_sha(scan_system),
                                       words_sha(words)) is None:
            rows.append(("scan", sc["model_a"], len(blocks), len(blocks) * tokens(scan_system) + block_in,
                         300 * len(blocks)))
        a_windows = b_windows = windows
        notes.append("  Pass B as if every window were kept (fewer are); the scan's new windows would add to Pass A")
    system = prompts.get("score_a")
    if a_windows:
        rows.append(("Pass A", sc["model_a"], len(a_windows),
                     sum(tokens(system + pass_a_user(w, words, sig, sc["lead_in_s"])) for w in a_windows),
                     300 * len(a_windows)))
    b_in = tokens(prompts.get("score_b")) + 60 * len(blocks) + sum(
        tokens(" ".join(transcript_lines(words, w["start_s"], w["end_s"]))) + 120 for w in b_windows)
    rows.append(("Pass B", sc["model_b"], 1, b_in, 2500))
    return estimate_lines(cfg, rows) + notes


def run(stream_dir: Path, cfg: dict, dry_run: bool = False, force: bool = False) -> dict:
    if not dry_run and not force and (stream_dir / "candidates.json").exists():
        raise ClipperError(f"{stream_dir.name} is scored (candidates.json); scoring again pays every Pass A "
                           "window again: clippa score <stream> --force (or clippa run <stream> --from score)")
    cfg = for_length(for_stream(cfg, stream_dir), stream_hours(stream_dir))
    sc = cfg["scoring"]
    prompts = Prompts(cfg)
    meta = jsonstate.load(stream_dir / "meta.json")
    windows = jsonstate.load(stream_dir / "windows.json")["windows"]
    words = load_words(stream_dir)
    sig = load_signals(stream_dir)

    if dry_run:
        d = stream_dir / "scoring_requests"
        d.mkdir(exist_ok=True)
        system = prompts.get("score_a")
        for w in windows:
            user = pass_a_user(w, words, sig, sc["lead_in_s"])
            (d / f"pass_a_w{w['rank']:02d}.md").write_text(
                f"# system\n\n{system}\n\n# user\n\n{user}\n", encoding="utf-8")
        print(f"wrote {len(windows)} Pass A requests to {d}")
        print("\n".join(["estimate:"] + estimate(stream_dir, cfg, prompts, windows, words, sig,
                                                 int(np.ceil(meta["duration_s"])))))
        return {}

    claude = Claude(cfg)
    preflight(claude, sc["model_a"])
    t0 = time.time()
    n = int(np.ceil(meta["duration_s"]))
    # #75: Pass A is saved here before Pass B, so a Pass B failure (or a crash) doesn't mean
    # paying for every window again; the next run re-asks only windows that errored.
    ckpt = stream_dir / f"pass_a_{prompts.version}.json"
    ckpt_sha = prompt_sha(prompts.get("score_a"), prompts.get("scan") if sc["transcript_scan"] else "")
    saved = jsonstate.read(ckpt)
    windows_sha = file_sha(stream_dir / "windows.json")
    if saved and saved.get("prompt_sha", ckpt_sha) != ckpt_sha:
        print(f"{ckpt.name} was saved with other prompt settings: scoring every window again")
        saved = None
    elif saved and saved.get("windows_sha", windows_sha) != windows_sha:
        print(f"{ckpt.name} was saved for another windows.json (signals ran again): scoring every window again")
        saved = None
    if saved:
        summary = stream_summary(stream_dir, words, n, cfg, claude, prompts)
        redo = [r for r in saved["pass_a"] if r["status"] == "error"]
        by_id = {w.get("id") or f"w{w['rank']:02d}": w for w in windows + saved.get("scan_windows", [])}
        fresh = {r["id"]: r for r in run_pass_a([by_id[r["id"]] for r in redo if r["id"] in by_id],
                                                words, sig, cfg, claude, prompts)}
        results = [fresh.get(r["id"], r) for r in saved["pass_a"]]
        print(f"Pass A from {ckpt.name} (saved before a failed run); {len(redo)} errored window(s) asked again")
        prior = float(saved.get("cost_usd") or 0)   # what the earlier runs paid for Pass A
        # the windows asked again kept too, so another Pass B failure doesn't pay for them again
        jsonstate.write(ckpt, {**saved, "pass_a": results, "cost_usd": round(prior + claude.cost, 4)})
        return _finish(stream_dir, cfg, meta, prompts, claude, summary, words, results, ckpt, t0, prior)
    extra: list[dict] = []
    with ThreadPoolExecutor(3) as pool:
        f_sum = pool.submit(stream_summary, stream_dir, words, n, cfg, claude, prompts)
        f_scan = pool.submit(transcript_scan, stream_dir, words, n, cfg, claude, prompts) \
            if sc["transcript_scan"] else None
        f_a = pool.submit(run_pass_a, windows, words, sig, cfg, claude, prompts)
        summary, results = f_sum.result(), f_a.result()
        if f_scan:
            moments = f_scan.result()
            extra = scan_windows(moments, windows, sig, load_chat(stream_dir, meta), sc,
                                 cfg["signals"]["chat_lag_s"])
            print(f"transcript scan: {len(moments)} moments, {len(extra)} new windows")
            results += run_pass_a(extra, words, sig, cfg, claude, prompts)
    jsonstate.write(ckpt, {"prompt_version": prompts.version, "prompt_sha": ckpt_sha, "windows_sha": windows_sha,
                           "pass_a": results, "scan_windows": extra, "cost_usd": round(claude.cost, 4)})
    return _finish(stream_dir, cfg, meta, prompts, claude, summary, words, results, ckpt, t0)


def _finish(stream_dir: Path, cfg: dict, meta: dict, prompts: Prompts, claude: Claude,
            summary: list[dict], words: list[dict], results: list[dict], ckpt: Path, t0: float,
            prior_cost: float = 0.0) -> dict:
    """Pass B over the kept Pass A results, then candidates.json (the stage's done marker).
    prior_cost: what earlier runs paid for the Pass A in the checkpoint. A refused Pass B
    writes nothing and keeps the checkpoint: the next run asks Pass B again, not Pass A."""
    kept = [r for r in results if r["status"] == "kept"]
    counts = {s: sum(r["status"] == s for r in results)
              for s in ("kept", "no_clip", "rejected", "refused", "error")}
    print(f"Pass A: {counts} in {time.time() - t0:.0f}s")

    pass_b = run_pass_b(kept, summary, words, cfg, claude, prompts) if kept else {
        "pass": "B", "status": "skipped", "picks": [], "rejected": []}
    if pass_b["status"] == "refused":
        saved = jsonstate.read(ckpt) or {}
        if not saved.get("pass_b_refused"):   # once: a refusal may not happen twice, but each try is paid
            jsonstate.write(ckpt, {**saved, "pass_b_refused": True})
            raise ClipperError(f"{stream_dir.name}: the model refused Pass B; Pass A is kept in {ckpt.name}, "
                               "so scoring again asks only Pass B (clippa score <stream>, --force on a re-score)")
        # refused again: the stream is scored with no picks (as before), not retried at a cost
        print(f"Pass B refused again: {stream_dir.name} is scored with no picks")
    # A re-score keeps hand picks (`clippa pick`) and the numbers in existing keys (#77 L13).
    old = jsonstate.read(stream_dir / "candidates.json", {})
    old_b = old.get("pass_b") or {}
    scored = {r["id"] for r in results}
    hand = [r for r in old.get("pass_a", []) if r.get("source") == "hand" and r["id"] not in scored]
    hand_ids = {r["id"] for r in hand}
    results = results + hand
    windows_sha = file_sha(stream_dir / "windows.json")
    moved = moved_ids(old.get("pass_a", []), results)
    if old and (old.get("windows_sha") not in (None, windows_sha) or moved):
        # Pick ids are positional (t03 = the third transcript window): after a signals rerun,
        # or a rescan with other prompts, the same id is a different moment, so no id keeps
        # its number. The history stays, so the new numbers never collide with keys already
        # in Kitsu or schedule.json.
        why = "windows.json changed" if not moved else f"the scan moved {', '.join(moved)}"
        print(f"{why} since the last score: picks get new numbers (old keys keep theirs)")
        # Retired ids stay in the history under RETIRED, so their numbers stay reserved for
        # good and a later re-score can't hand v02_t02 to yet another moment; hand picks
        # (`clippa pick`, not positional) keep their ids, numbers and places in the list.
        old_b = retire_numbers(old_b, hand_ids)
    pass_b["picks"], pass_b["numbers"] = carry_numbers(
        old_b, pass_b.get("picks", []) + [p for p in old_b.get("picks", []) if p["id"] in hand_ids])
    out = {"stream_id": stream_dir.name, "title": meta.get("title"),
           "prompt_version": prompts.version, "cost_usd": round(prior_cost + claude.cost, 4),
           "windows_sha": windows_sha, "pass_a": results, "pass_b": pass_b,
           "length": cfg.get("_length")}  # #430: set when max_picks was scaled for a long stream
    jsonstate.write(stream_dir / "candidates.json", out)
    ckpt.unlink(missing_ok=True)

    by_id = {r["id"]: r for r in results}
    print(f"Pass B: {len(pass_b.get('picks', []))} picks"
          + (f" ({len(hand)} kept hand picks)" if hand else "") + f"; cost ${claude.cost:.3f}")
    for i, p in numbered_picks(pass_b["picks"]):
        c = by_id.get(p["id"], {})
        print(f"{i:>2}. {p['id']} {c.get('in_s', 0):8.1f}-{c.get('out_s', 0):8.1f}s "
              f"[{c.get('category')}, A={c.get('score')}] {p['title']}")
    return out


RETIRED = "retired:"  # pass_b "numbers" prefix for ids whose moment changed (windows.json rewritten)


def retire_numbers(old_b: dict, hand_ids: set[str]) -> dict:
    """pass_b as the next carry_numbers should see it after windows.json changed: every
    positional id's number stays reserved under RETIRED (so no later re-score can hand it to
    another moment), hand picks keep their ids, numbers and places in the list."""
    return {"numbers": {k if k in hand_ids or k.startswith(RETIRED) else RETIRED + k: v
                        for k, v in number_history(old_b).items()},
            "picks": [p for p in old_b.get("picks", []) if p["id"] in hand_ids]}


def moved_ids(old_a: list[dict], new_a: list[dict]) -> list[str]:
    """Ids that name a different window than in the last score, or are gone from it (a
    rescan's t01 can be another moment, or come back as one later)."""
    was = {r["id"]: r["window"] for r in old_a if r.get("source") != "hand" and r.get("window")}
    now = {r["id"]: r.get("window") for r in new_a if r.get("source") != "hand"}
    return [i for i, w in was.items() if now.get(i) != w]


def file_sha(path: Path) -> str:
    """A short digest of a file's bytes ("" if it isn't there)."""
    import hashlib

    try:
        return hashlib.sha1(path.read_bytes()).hexdigest()[:12]
    except OSError:
        return ""
