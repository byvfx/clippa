"""Hands-off processing of finished recordings.

`clippa run <stream>` chains the pipeline stages for one stream: signals, transcribe,
score, segments, cut, meta, thumbs, review publish. Each stage runs as its own
`clippa <stage>` process (so the GPU memory WhisperX holds is freed after transcribe),
logging to <stream>/run_<stage>.log. Progress goes to <stream>/run.json, so a failed or
interrupted run resumes at the stage that didn't finish. A stage that finished before
run.json existed (a stream processed by hand) counts as done when its output is there.

Clips first ([worker] fast_lane): cut, meta, thumbs and review each run twice. The fast
lane cuts only the picks (stage "clips"), drafts and covers them, renders their Shorts and
publishes those for review; the slow lane then cuts the long segments and compilations
("cut"), which take hours to cut and preview. The second meta and thumbs pass only fill
in what the first left out (--missing), so the clips under review keep their drafts.

`clippa worker` (the GPU machine, deploy/worker) polls paths.streams for recordings the
NAS recorder finished (live/state.json status "done") and runs them: every waiting
stream's fast lane first, then the slow lanes oldest first, and a slow lane steps aside
between stages when a newer stream's clips are waiting. paths.streams is the NAS share,
so nothing is copied. It also runs pre-shows the bot grabbed from YouTube
(streams/yt-<id>, clippa/preshow.py) with [preshow] stages instead.
<stream>/.run.lock (with a heartbeat in run.json) keeps two workers off the same stream.
"""

from __future__ import annotations

import copy
import ctypes
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import atomic, jsonstate, stages
from .config import base, for_stream, show_args, show_of_channel
from .errors import KEY_REJECTED, OUT_OF_CREDITS, ClipperError
from .llm import keys_fingerprint
from .states import PRESHOW_PREFIX, is_preshow
from .timefmt import age_s, now_iso

log = logging.getLogger("clippa.worker")

# The stage table lives in clippa/stages.py; these names stay for the war room and cli.
STAGES = stages.NAMES
FAST_LANE = stages.FAST_LANE
FAST_TWIN = stages.FAST_TWIN


def output_found(stream_dir: Path, stage: str) -> bool:
    return any(next(stream_dir.glob(m), None) is not None for m in stages.BY_NAME[stage].done)


def setup_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%Y-%m-%dT%H:%M:%S")


def cut_videos(stream_dir: Path, subs=("segments", "clips", "compilations")) -> list[Path]:
    return [v for sub in subs for v in (stream_dir / sub).glob("*.mp4")
            if not atomic.is_temp(v.name)]


def write_json(path: Path, data: dict) -> None:
    from . import jsonstate

    jsonstate.write(path, data)


def snapshot(data: dict) -> dict:
    """A copy of run.data to write. The heartbeat thread saves while the main thread
    edits run.data without the lock, so a copy can meet a dict changing size: retry."""
    for _ in range(4):
        try:
            return copy.deepcopy(data)
        except RuntimeError:
            time.sleep(0.01)
    return copy.deepcopy(data)


def stage_args(stage: str, stream: str, wc: dict, force: bool = False) -> list[str]:
    return stages.argv(stage, stream, wc, force)


def exit_text(code: int) -> str:
    """How a stage child ended: "exited 3", or "killed by SIGTERM (-15)" when a signal stopped it
    (a negative code; on the NAS earlyoom sends SIGTERM when memory runs out, #422)."""
    if code < 0:
        try:
            return f"killed by {signal.Signals(-code).name} ({code})"
        except ValueError:
            return f"killed by signal {-code} ({code})"
    return f"exited {code}"


def without_roots(cfg: dict, text: str) -> str:
    """text without the folders this install is in: ffmpeg's own error lines name their file whole,
    the share included, and a run's error goes to the DM and the war room."""
    roots = {str(Path(p)) for p in (cfg["paths"]["streams"], base(cfg).get("_dir")) if p}
    forms = {f for r in roots for f in (r, r.replace("\\", "/"), r.replace("\\", "\\\\"))}
    for f in sorted((f.rstrip("/\\") for f in forms), key=len, reverse=True):
        if f:
            text = re.sub(r"(?<![\w.-])" + re.escape(f) + r"[/\\]+", "", text)
    return text


def keep_awake(on: bool) -> None:
    """Stop Windows from sleeping while a run is going (no-op elsewhere)."""
    if sys.platform == "win32":
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(
            ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0))


class Busy(Exception):
    """Another worker holds the stream."""


class Run:
    """One stream's run.json plus its lock and heartbeat."""

    def __init__(self, stream_dir: Path, wc: dict):
        self.d = stream_dir
        self.wc = wc
        self.path = stream_dir / "run.json"
        self.lock = stream_dir / ".run.lock"
        self.data = jsonstate.read_or(self.path, {})
        self.data.setdefault("stream", stream_dir.name)
        self.data.setdefault("stages", {})
        self._stop = threading.Event()
        self._mu = threading.Lock()
        self._beat: threading.Thread | None = None
        self.me = f"{socket.gethostname()}:{os.getpid()}"
        self.lost = False

    def save(self, beat: bool = False) -> bool:
        """Write run.json, unless the lock was taken over (then False and lost is set).
        The ownership check and the write happen under the takeover lock, so a worker that
        lost the stream can't write over its new holder's run.json."""
        with self._mu, jsonstate.locked(self.lock):
            if not self.holds():
                self.lost = True
                return False
            if beat:
                self.data["heartbeat"] = now_iso()
            self.data["updated"] = now_iso()
            write_json(self.path, snapshot(self.data))
            return True

    def holds(self) -> bool:
        """Whether the lock is still this run's. A worker that finds our heartbeat stale
        takes the lock over; a read error (NAS blip) isn't taken for that."""
        try:
            return self.lock.read_text(encoding="utf-8").strip() == self.me
        except FileNotFoundError:
            return False
        except OSError:
            return True

    def acquire(self) -> None:
        # The stale check, the takeover and the first heartbeat all happen under the
        # takeover lock (<lock>.lock): a second taker waits, then finds a fresh heartbeat.
        with jsonstate.locked(self.lock):
            try:
                fd = os.open(self.lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                # Taken over only when its holder stopped writing heartbeats.
                held = jsonstate.read_or(self.path, {})
                stale = age_s(held.get("heartbeat")) > self.wc["stale_minutes"] * 60
                if not stale:
                    raise Busy(f"{self.d.name}: running on {held.get('worker', '?')}") from None
                log.warning("%s: taking over a stale lock from %s", self.d.name, held.get("worker"))
                self.lock.unlink(missing_ok=True)
                fd = os.open(self.lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, self.me.encode())
            os.close(fd)
            self.data = jsonstate.read_or(self.path, {}) or self.data
            self.data.setdefault("stages", {})
            self.data.update(worker=self.me, status="running", heartbeat=now_iso(), error="")
            self.data.pop("key_rejected", None)
            self.data.pop("out_of_credits", None)
            self.data["attempts"] = self.data.get("attempts", 0) + 1
            self.save()
        self._beat = threading.Thread(target=self._heartbeat, daemon=True)
        self._beat.start()

    def _heartbeat(self) -> None:
        while not self._stop.wait(60):
            self.beat()

    def beat(self) -> bool:
        """Write one heartbeat; False once the lock is someone else's. Never raises: a
        dead heartbeat thread looks stale and hands the stream to a second worker."""
        try:
            if not self.save(beat=True):
                log.error("%s: another worker took the lock over; heartbeat stopped", self.d.name)
                self._stop.set()
                return False
        except Exception as e:  # noqa: BLE001  # NAS blip or anything else; the next beat retries
            log.warning("%s: heartbeat not written: %s", self.d.name, e)
        return True

    def release(self) -> None:
        self._stop.set()
        if self._beat:
            self._beat.join(timeout=5)
        self.data.pop("worker", None)
        with jsonstate.locked(self.lock):
            if self.save():
                self.lock.unlink(missing_ok=True)
                return
        # Taken over: run.json and the lock are the new holder's now.
        log.warning("%s: lock was taken over; leaving run.json to %s", self.d.name,
                    jsonstate.read_or(self.path, {}).get("worker", "?"))

    def done(self, stage: str) -> bool:
        status = self.data["stages"].get(stage, {}).get("status")
        if status in ("done", "skipped"):
            return True
        if status in ("running", "failed", "todo"):
            return False  # interrupted or failed: its outputs may be partial; todo: due again
        return output_found(self.d, stage)


REVIEW_STAGES = ("clips_review", "review")  # `clippa review publish`: they need Kitsu
NO_KITSU = ("no Kitsu ([review] host is empty): the videos stay in the stream folder; "
            "once Kitsu is set up, `clippa run <stream>` sends them to review")


TO_REVIEW = "Kitsu is set up now: to be sent to review"


def sync_review_off(run: Run) -> None:
    """run.json's review_off: some of the stream's videos are in its folder and not in Kitsu,
    because a review stage was skipped for want of it or is due again now that it's set up and
    hasn't run yet. Worked out from both stages, so one lane's skip or send never ends the other's."""
    held = [run.data["stages"].get(s, {}) for s in REVIEW_STAGES]
    if any(st.get("note") == NO_KITSU or st.get("status") == "todo" for st in held):
        run.data["review_off"] = True
    else:
        run.data.pop("review_off", None)


def kitsu_on(cfg: dict, stream_dir: Path) -> bool:
    """Whether this stream's review goes to Kitsu: [review] host is set (#434)."""
    # a placeholder ("<...>") is a host someone meant to fill in: the stage runs and says so
    try:
        return bool(for_stream(cfg, stream_dir)["review"]["host"])
    except (ClipperError, OSError, ValueError):  # a broken stream config.toml: the stage's log says why
        return True


def default_stages(cfg: dict, stream_dir: Path) -> list[str]:
    """A pre-show (one whole video, no chat) skips signals, scoring and Shorts. With the
    fast lane, a scored stream also gets the clips twins of cut, meta, thumbs, review."""
    if is_preshow(stream_dir):
        return for_stream(cfg, stream_dir)["preshow"]["stages"]
    wanted = list(cfg["worker"]["stages"])
    if cfg["worker"]["fast_lane"] and "score" in wanted:
        wanted += [FAST_TWIN[s] for s in wanted if s in FAST_TWIN]
    return wanted


def plan(cfg: dict, stream_dir: Path, names: list[str] | None = None,
         lane: str | None = None) -> list[str]:
    """The stages to run, in order: `names` as given, or the stream's defaults; lane
    "fast" or "slow" keeps one side of FAST_LANE."""
    order = stages.order(names or default_stages(cfg, stream_dir), cfg["worker"])
    if lane:
        order = [s for s in order if (s in FAST_LANE) == (lane == "fast")]
    return order


def shorts_after_faces(cfg: dict, stream_dir: Path, wanted: list[str], order: list[str]) -> bool:
    """Render the Shorts again right after `faces` when a layout frames a panel on the face
    (focus = "face") and the Shorts came first: the fast lane's, or "shorts" before "faces"
    in this run. Only what the found faces move is re-rendered (the signature)."""
    if "faces" not in order or "shorts" not in wanted:
        return False
    if "shorts" in order and order.index("shorts") > order.index("faces"):
        return False
    from .shorts import layouts_of, wants_faces

    return wants_faces(layouts_of(for_stream(cfg, stream_dir)["shorts"]))


def cut_before(stage: str, wc: dict) -> tuple[str, tuple[str, ...]] | None:
    return stages.cut_before(stage, wc)


def short_sigs(stream_dir: Path) -> dict[str, str | None]:
    """Each Short's render signature (shorts.json): a rerun that changes one made a new video."""
    return {k: v.get("sig") for k, v in (jsonstate.read_or(stream_dir / "shorts.json", {}) or {}).items()
            if isinstance(v, dict)}


def review_due(cfg: dict, stream_dir: Path) -> bool:
    """A review stage was skipped for want of Kitsu, which is set up now: `clippa run` would send
    it, though waiting() reads the skip as done (#434)."""
    stages = jsonstate.read_or(stream_dir / "run.json", {}).get("stages") or {}
    return (any(stages.get(s, {}).get("note") == NO_KITSU for s in REVIEW_STAGES)
            and kitsu_on(cfg, stream_dir))


def waiting(cfg: dict, stream_dir: Path, lane: str | None = None) -> bool:
    """Has this stream stages left to run (in that lane)?"""
    run = Run(stream_dir, cfg["worker"])
    return any(not run.done(s) for s in plan(cfg, stream_dir, lane=lane))


def run_stream(cfg: dict, stream_dir: Path, config_path: str | None = None,  # noqa: C901
               stages: list[str] | None = None, force: bool = False, lane: str | None = None,
               step_aside=None) -> bool:
    """Run the stages that aren't done yet. False when a stage failed (run.json has why).
    step_aside(): checked before each slow-lane stage; when it returns a reason, stop
    there (run.json "partial") so other work can go first."""
    wc = cfg["worker"]
    wanted = default_stages(cfg, stream_dir)
    order = plan(cfg, stream_dir, stages, lane)
    run = Run(stream_dir, wc)
    run.acquire()
    keep_awake(True)
    name = stream_dir.name
    ok = False
    try:
        try:  # #110: news context queued for this show's next stream, before scoring reads it
            from . import news

            if "score" in order and (force or not run.done("score")):  # only a run that will score
                news.apply_pending(cfg, stream_dir, say=lambda m: log.info("%s: %s", name, m))
        except (ClipperError, OSError, ValueError, KeyError) as e:  # never worth failing a stream over
            log.warning("%s: news context not applied: %s", name, e)
        again = shorts_after_faces(cfg, stream_dir, wanted, order)
        if again:
            order = order[:order.index("faces") + 1] + ["shorts"] + order[order.index("faces") + 1:]
        ran = set()
        reshot = False   # the Shorts rerun after faces changed a Short already in review
        for i, stage in enumerate(order):
            if run.lost:  # the heartbeat found the lock taken over
                raise Busy(f"{name}: another worker took the stream over")
            rerun = again and stage == "shorts" and i > order.index("faces")
            if rerun and ("faces" not in ran or not run.done("shorts")):
                continue  # the scan didn't run now, or there are no Shorts to frame yet
            if run.data["stages"].get(stage, {}).get("note") == NO_KITSU and kitsu_on(cfg, stream_dir):
                # skipped for no Kitsu, which is set up now: review it. "todo", not dropped: with no
                # record, previews a failed publish left would count as done (Copilot on #466)
                run.data["stages"][stage] = {"status": "todo", "note": TO_REVIEW}
            if not force and not rerun and run.done(stage) and not (stage == "review" and reshot):
                run.data["stages"].setdefault(stage, {"status": "done", "note": "output found"})
                continue
            before = cut_before(stage, wc)
            if before and run.done(before[0]) and not cut_videos(stream_dir, before[1]) \
                    and not (stage == "review" and reshot):   # #64: the new Shorts go to review

                # No picks, or no segment long enough: nothing to describe or review.
                run.data["stages"][stage] = {"status": "skipped", "note": "nothing was cut"}
                sync_review_off(run)  # not for want of Kitsu any more (the other lane may still be)
                continue
            if stage in REVIEW_STAGES and not kitsu_on(cfg, stream_dir):
                # #434: no Kitsu here, so the run ends with the videos in the stream folder
                run.data["stages"][stage] = {"status": "skipped", "note": NO_KITSU}
                sync_review_off(run)
                log.info("%s: %s skipped: %s", name, stage, NO_KITSU)
                continue
            reason = step_aside() if step_aside and stage not in FAST_LANE else None
            if reason:
                log.info("%s: pausing before %s: %s", name, stage, reason)
                run.data["paused"] = f"before {stage}: {reason}"
                break
            log_path = stream_dir / f"run_{stage}.log"
            cmd = [sys.executable, "-m", "clippa.cli"]
            if config_path:
                cmd += ["--config", str(config_path)]
            cmd += show_args(cfg) + stage_args(stage, str(stream_dir), wc, force)  # --show carries over
            st = run.data["stages"][stage] = {"status": "running", "started": now_iso(),
                                              "log": log_path.name}
            if not run.save():  # taken over since the loop's check: the new holder runs it
                raise Busy(f"{name}: another worker took the stream over")
            log.info("%s: %s (stage %d of %d)", name, stage, i + 1, len(order))  # #205
            t = time.time()
            keys_then = stream_keys(cfg, stream_dir)  # the keys this stage starts with (Copilot, #281)
            sigs_then = short_sigs(stream_dir) if rerun else None
            env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
            with open(log_path, "a", encoding="utf-8") as out:
                out.write(f"\n=== {now_iso()} {' '.join(cmd[3:])}\n")
                out.flush()
                code = subprocess.call(cmd, stdout=out, stderr=subprocess.STDOUT, env=env,
                                       cwd=Path(config_path).resolve().parent if config_path else None)
            st.update(finished=now_iso(), seconds=round(time.time() - t), exit=code)
            if code:
                st["status"] = "failed"
                tail = log_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-3:]
                run.data.update(status="failed", error=f"{stage} {exit_text(code)}: "
                                + without_roots(cfg, " | ".join(tail)))
                if code == KEY_REJECTED:
                    # The same key would only be refused again: hold the stream until a key
                    # changes (pending) and give back the attempt, which wasn't the stream's fault.
                    # The fingerprint is the one the stage started with: a key replaced while it
                    # ran is a change, so the stream is tried again at once.
                    run.data["key_rejected"] = keys_then
                    run.data["attempts"] = max(0, run.data.get("attempts", 1) - 1)
                elif code == OUT_OF_CREDITS:
                    # #454: Anthropic refused for billing and nothing fell back. Every attempt
                    # would be refused the same way until the balance is topped up, so the stream
                    # is held (pending: every retry_minutes, or at once when a key changes) and
                    # the attempt given back, as for a rejected key.
                    run.data["out_of_credits"] = keys_then
                    run.data["attempts"] = max(0, run.data.get("attempts", 1) - 1)
                run.save()
                log.error("%s: %s failed (%s), see %s", name, stage, exit_text(code), log_path)
                return False
            st["status"] = "done"
            if rerun and short_sigs(stream_dir) != sigs_then:
                reshot = True
            clips = run.data["stages"].get("clips_review", {})
            if stage == "review" and (clips.get("note") == NO_KITSU or clips.get("status") == "todo"):
                # the slow lane's publish sends every kind, the clips too: their no-Kitsu skip is over
                run.data["stages"]["clips_review"] = {"status": "done", "note": "sent with review"}
            if stage in REVIEW_STAGES:  # sent to Kitsu now; not before, so a pause keeps review_off
                sync_review_off(run)
            log.info("%s: %s done in %ds", name, stage, st["seconds"])
            run.save()
            ran.add(stage)
        else:
            run.data.pop("paused", None)
        complete = all(run.done(s) for s in STAGES if s in wanted)
        # A lane that ran to its end clears the count of failed attempts (each lane takes one).
        run.data.update(status="done" if complete else "partial", error="", attempts=0)
        if "clips_review" in wanted and all(run.done(s) for s in FAST_LANE if s in wanted) \
                and not run.data.get("review_off"):
            run.data.setdefault("clips_ready", now_iso())  # when the clips went to review
        if complete:
            run.data["finished"] = now_iso()
            run.data["nothing_cut"] = not cut_videos(stream_dir)
        ok = True
        return True
    except BaseException as e:  # Ctrl+C or a crash: leave a resumable record
        run.data.update(status="failed", error=f"{type(e).__name__}: {e}")
        raise
    finally:
        keep_awake(False)
        run.release()
        if ok:
            log.info("%s: run %s", name, run.data["status"])


def stream_keys(cfg: dict, d: Path) -> str:
    """The fingerprint of the model keys a stage of this stream reads: its show's or its own
    [paths] (for_stream), as the stage resolves them. "unread" when a key file can't be read
    just now (a NAS blip)."""
    try:
        return keys_fingerprint(for_stream(cfg, d)["paths"])
    except (OSError, ValueError, ClipperError):  # a blip, or a stream config.toml mid-edit
        return "unread"


def takes(cfg: dict, channel: str) -> bool:
    """Whether the worker clips this channel's recordings ([worker] channels, a show for it)."""
    wc = cfg["worker"]
    if wc["channels"] and channel not in wc["channels"]:
        return False
    return not cfg["shows"] or bool(show_of_channel(cfg, channel))


def local_ready(cfg: dict, root: Path) -> list[Path]:
    """#434, [worker] take_local: imported files (meta.json is written once the video is in) of
    channels the worker takes; a meta.json that isn't an object (a hand-broken one) is skipped."""
    out = []
    for m in sorted(root.glob("local-*/meta.json")):
        meta = jsonstate.read_or(m, {})
        if isinstance(meta, dict) and takes(cfg, meta.get("channel", "")):
            out.append(m.parent)
    return out


def pending(cfg: dict) -> list[Path]:
    """Finished recordings whose run isn't done, oldest first, minus ones to wait on."""
    wc = base(cfg)["worker"]
    root: Path = cfg["paths"]["streams"]
    ready = []
    for state_path in sorted(root.glob("*/live/state.json")):
        d = state_path.parent.parent
        state = jsonstate.read_or(state_path, {})
        if state.get("status") != "done":
            continue
        if not takes(cfg, state.get("channel", "")):
            continue  # recorded only: add a [shows.<key>] profile for the channel to clip it
        ready.append(d)
    # Grabbed pre-shows: meta.json is written once the download is complete.
    ready += [m.parent for m in sorted(root.glob(f"{PRESHOW_PREFIX}*/meta.json"))]
    if wc["take_local"]:
        ready += local_ready(cfg, root)
    out = []
    for d in ready:
        run = jsonstate.read_or(d / "run.json", {})
        if run.get("status") in ("done", "skip"):
            continue
        if run.get("status") == "running" and age_s(run.get("heartbeat")) < wc["stale_minutes"] * 60:
            continue
        if run.get("status") == "failed" and run.get("key_rejected"):
            keys = stream_keys(cfg, d)
            if keys != "unread" and keys != run["key_rejected"]:
                out.append(d)  # a key changed (a fixed env.local, a new key file): try now
            continue  # (unreadable just now: stay held, look again next pass)
        if run.get("status") == "failed" and run.get("out_of_credits"):
            keys = stream_keys(cfg, d)
            # a key changed, or it's time to see whether the balance was topped up (#454); the
            # attempts were given back, so a hold never runs out of them
            if (keys != "unread" and keys != run["out_of_credits"])                     or age_s(run.get("updated")) >= wc["retry_minutes"] * 60:
                out.append(d)
            continue
        if run.get("status") == "failed":
            if run.get("attempts", 0) >= wc["max_attempts"]:
                continue
            if age_s(run.get("updated")) < wc["retry_minutes"] * 60:
                continue
        out.append(d)
    return out


def clips_waiting(cfg: dict) -> str | None:
    """Why a slow lane should step aside: a stream whose fast lane hasn't run."""
    try:
        d = next((d for d in pending(cfg) if waiting(cfg, d, "fast")), None)
    except OSError:
        return None
    return f"{d.name}'s clips go first" if d else None


def since_end(stream_dir: Path, t: float) -> str:
    ended = jsonstate.read_or(stream_dir / "meta.json", {}).get("ended_at")
    if ended:
        return f"{age_s(ended) / 60:.0f} min after the stream ended"
    return f"{(time.time() - t) / 60:.0f} min"


def ready_text(cfg: dict, d: Path, what: str) -> tuple[str, str]:
    """(sentence, show name) for the in-review DM. 'Kino Casino finished processing. 7 cuts in
    review.' After the fast lane (what says "segments next") the stream isn't finished: 'Kino
    Casino: clips and Shorts are in review. 7 cuts in review. Segments next.'"""
    meta = jsonstate.read_or(d / "meta.json", {})
    show = for_stream(cfg, d)["meta"]["show_name"] or meta.get("channel", d.name)
    n = len(jsonstate.read_or(d / "review_state.json", {}))
    count = f" {n} cuts in review." if n else ""
    if "segments next" in what:
        return f"{show}: clips and Shorts are in review.{count} Segments next.", show
    return f"{show} finished processing.{count}", show


def watch(cfg: dict, config_path: str | None = None, once: bool = False) -> None:  # noqa: C901
    from . import alerts

    wc = cfg["worker"]
    alert = alerts.Alerts(cfg)
    root: Path = cfg["paths"]["streams"]
    log.info("worker on %s: watching %s every %ss", socket.gethostname(), root, wc["poll_s"])

    def one(d: Path, lane: str | None, step_aside=None) -> None:
        try:
            t = time.time()
            run_stream(cfg, d, config_path, lane=lane, step_aside=step_aside)
            # (> 60 s: not just a stream processed earlier being marked done)
            run = jsonstate.read_or(d / "run.json", {})
            if time.time() - t <= 60:
                pass
            elif run.get("status") == "done":
                alert(f"clippa worker: {d.name} " + (
                    "had no picks or segments to cut; nothing to review"
                    if run.get("nothing_cut") else "is done; no Kitsu, so the videos are in its folder"
                    if run.get("review_off") else "is in review")
                    + f" ({since_end(d, t)})", level=logging.INFO, kind=None)
                if not run.get("nothing_cut") and not run.get("review_off"):
                    text, show = ready_text(cfg, d, "ready for review")
                    alerts.send(cfg, "ready", text, key=f"ready:{d.name}", title=show, short=d.name)
            elif lane == "fast" and run.get("clips_ready") and cut_videos(d, ("clips",)):
                alert(f"clippa worker: {d.name} clips and Shorts are in review ({since_end(d, t)});"
                      " segments next", level=logging.INFO, kind=None)
                text, show = ready_text(cfg, d, "clips and Shorts ready for review, segments next")
                alerts.send(cfg, "ready", text, key=f"clips:{d.name}", title=show, short=d.name)
        except Busy as e:
            log.info("%s", e)
        except Exception as e:
            log.exception("%s: run crashed", d.name)
            alert(f"clippa worker: {d.name} crashed: {e}", kind="failure", key=f"crash:{d.name}")
        run = jsonstate.read_or(d / "run.json", {})
        if run.get("status") == "failed" and run.get("key_rejected"):
            alert(f"clippa worker: {d.name} stopped, an API key was rejected: {run.get('error', '')[:500]}"
                  " (held, not retried, until a key changes: fix the key the error names, on the hub in"
                  " deploy/hub/env.local and then deploy.sh; the worker picks it up again by itself)",
                  # streams held by one key set share a DM: at most one per [notify] cooldown_hours
                  kind="failure", key=f"key_rejected:{run['key_rejected']}")
        elif run.get("status") == "failed" and run.get("out_of_credits"):
            alert(f"clippa worker: {d.name} stopped, Anthropic is out of credits: {run.get('error', '')[:400]}"
                  f" (held, tried again every {wc['retry_minutes']} min without spending its attempts: top"
                  " up the Anthropic balance, or set [llm] fallback = \"openrouter\")",
                  # every stream held for credits shares one DM, at most one per [notify] cooldown_hours
                  kind="failure", key="out_of_credits")
        elif run.get("status") == "failed":
            left = wc["max_attempts"] - run.get("attempts", 0)
            alert(f"clippa worker: {d.name} failed: {run.get('error', '')[:600]}"
                  + (f" (retry in {wc['retry_minutes']} min, {left} left)" if left > 0
                     else " (no retries left: fix it, then `clippa run " + d.name + "`)"),
                  kind=None if left > 0 else "failure", key=f"failed:{d.name}")  # DM once retries ran out

    reported_offline = False
    while True:
        stepped_aside = False
        try:
            todo = pending(cfg)
            reported_offline = False
        except OSError as e:  # share not mounted / NAS asleep
            if not reported_offline:
                alert(f"clippa worker ({socket.gethostname()}): can't read {root}: {e}", kind=None)
                reported_offline = True
            todo = []
        if wc["fast_lane"]:
            # Every waiting stream's clips and Shorts first, then the long segments, oldest
            # stream first; those step aside between stages when a newer stream's clips wait.
            for d in [d for d in todo if waiting(cfg, d, "fast")]:
                one(d, "fast")
            for d in todo:
                if not waiting(cfg, d, "fast"):  # (else its fast lane failed or is busy)
                    one(d, "slow", step_aside=lambda: clips_waiting(cfg))
                if clips_waiting(cfg):
                    stepped_aside = True
                    break
        else:
            for d in todo:
                one(d, None)
        if once:
            return
        if not stepped_aside:
            time.sleep(wc["poll_s"])


DONE = ("done", "skip")


def stream_rows(cfg: dict, recent_days: float | None = None) -> list[dict]:
    """A row per stream the worker has touched or the recorder is writing, with its show and
    date. recent_days: leave out runs that are done (or skipped) and older than that, which is
    most of the folder after a month (`clippa status`, #199); None keeps every one."""
    root: Path = cfg["paths"]["streams"]
    dirs = sorted(p for p in root.iterdir() if (p / "run.json").exists() or (p / "live").is_dir()) \
        if root.is_dir() else []
    old = recent_days * 86400 if recent_days is not None else None
    out = []
    for d in dirs:
        run = jsonstate.read_or(d / "run.json", {})
        if old is not None and run.get("status") in DONE and age_s(run.get("updated")) > old:
            continue   # an old run without "updated" is old too: age_s says inf
        live = jsonstate.read_or(d / "live" / "state.json", {}) if (d / "live").is_dir() else {}
        if old is not None and not run and time.time() - float(live.get("last_seen") or 0) > old \
                and (live.get("status") == "failed"
                     or (live.get("status") == "done" and not takes(cfg, live.get("channel", "")))):
            continue   # long over, and the worker never takes it (no show for its channel)
        meta = jsonstate.read_or(d / "meta.json", {})
        stages_ = run.get("stages", {})
        last = next((s for s in reversed(STAGES) if stages_.get(s, {}).get("status")), "")
        out.append({"stream": d.name, "show": show_of_channel(cfg, meta.get("channel") or live.get("channel", "")),
                    "date": (meta.get("started_at") or live.get("stream_started_at") or "")[:10],
                    "rec": live.get("status", "-"), "run": run.get("status", "new"),
                    "last": last, "last_status": stages_.get(last, {}).get("status", ""),
                    "clips_ready": run.get("clips_ready", ""), "attempts": run.get("attempts", 0),
                    "note": f"{run.get('error') or run.get('paused', '')}"[:80]})
    return out


def row_line(r: dict) -> str:
    return (f"{r['stream']:<18} {r['show'] or '-':<6} {r['date'][5:] or '-':<5} rec={r['rec']:<10} "
            f"run={r['run']:<8} last={r['last']}:{r['last_status']} "
            + (f"clips in review {r['clips_ready'][5:16]} " if r["clips_ready"] else "") + r["note"])


def status_lines(cfg: dict, recent_days: float | None = None) -> list[str]:
    """`worker --status` (every stream) and `clippa status` (recent ones)."""
    return [row_line(r) for r in stream_rows(cfg, recent_days)]


def status(cfg: dict) -> None:
    for line in status_lines(cfg):
        print(line)
