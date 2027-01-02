"""`clippa backup` (#204): one dated zip of the taste layer, the files months of editorial
judgement live in and the code can't rebuild (HANDOFF "Back up the taste layer").

    clippa backup [--to DIR] [--with-secrets] [--dry-run]

What goes in, each relative to the config file's folder (the NAS share's /data):
    clipper.toml and clipper.local.toml, backups/ (the hand-edit copies; not this folder),
    schedule.json, people.json, logs/costs.jsonl, faces/ (not the downloaded models),
    voices/, layouts/, [thumbnail] photos, [paths] prompts if set, and each stream's
    config.toml, meta.json, review.json, review_state.json, review_left_out.json, thumbnails.json, retakes.json
secrets/ only with --with-secrets ([backup] with_secrets for serve's run), and the blinds
store as blinds/blinds.sqlite: a snapshot of the blind items, your answers and the reveals
(#111), checked with integrity_check before it goes in.

Not in it: the recordings and cuts (prune keeps their JSON; the videos are on YouTube), the
transcripts (Modal can redo them), the Kitsu database (its Docker volumes on the NAS: wiki
Backups), and deploy/*/env.local on the machine you deploy from. The zip lands in [backup]
folder as taste-<date>-<time>.zip; the newest [backup] keep stay. Copy them off the NAS now and
then: a backup on the same disk doesn't survive the disk. serve runs it every [backup]
every_days (0 = only by hand); `clippa audit` and doctor say when the newest is old."""
from __future__ import annotations

import os
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

from . import blinds, jsonstate, wiki
from .config import base, for_show, for_stream
from .errors import ClipperError

STREAM_FILES = ("config.toml", "meta.json", "review.json", "review_state.json", "review_left_out.json", "thumbnails.json",
                "retakes.json")
PREFIX = "taste-"
SKIP_DIRS = {"models", "__pycache__"}   # faces/models: downloaded again by `clippa faces`


def folder(cfg: dict, to: str | Path | None = None) -> Path:
    """Where backups land: --to, else [backup] folder, relative to the config file's folder."""
    cfg = base(cfg)   # `clippa --show kino backup`: the install's, not a show's (no _dir there)
    name = to or cfg["backup"]["folder"]
    if not name:
        raise ClipperError("no backup folder: set [backup] folder or pass --to")
    p = Path(name).expanduser()
    return p if p.is_absolute() else Path(cfg["_dir"]) / p


UNREAD = "could not read"


def _walk(top: Path, notes: list[str] | None = None):
    def onerror(e: OSError) -> None:   # a share that refuses a listing: say so, never a silent gap
        if notes is not None:
            notes.append(f"{UNREAD} {e.filename} ({e.strerror or e}); left out of this backup")

    for dirpath, dirnames, filenames in os.walk(top, onerror=onerror):
        dirnames[:] = [n for n in dirnames if n not in SKIP_DIRS]
        for n in filenames:
            yield Path(dirpath) / n


def is_archive(name: str) -> bool:
    """A backup zip (or one being written), wherever it is: never inside another backup, so
    a --to folder doesn't take the secrets of a --with-secrets zip in [backup] folder."""
    return name.startswith(PREFIX) and (name.endswith(".zip") or name.endswith(".zip.part"))


def photo_dirs(cfg: dict) -> list[str]:
    """[thumbnail] photos of the base config, every show, and every stream with a config.toml
    of its own (kino_photos, night_photos, ...)."""
    out = [base(cfg)["thumbnail"].get("photos")]
    out += [for_show(cfg, key)["thumbnail"].get("photos") for key in cfg["shows"]]
    streams: Path = cfg["paths"]["streams"]
    for d in sorted(streams.iterdir()) if streams.is_dir() else []:
        if (d / "config.toml").is_file():
            try:
                out.append(for_stream(cfg, d)["thumbnail"].get("photos"))
            except (ClipperError, ValueError):   # a broken config.toml: the file itself is still backed up
                continue
    return [str(p) for p in dict.fromkeys(out) if p]


def plan(cfg: dict, with_secrets: bool = False, dest: Path | None = None,
         snap_dir: Path | None = None, notes: list[str] | None = None) -> list[tuple[str, Path]]:
    """(name in the zip, file) for everything a backup takes. The blinds store is copied into
    snap_dir first (a consistent snapshot); without one (a dry run), its live file is listed for
    sizing. What went wrong with it is added to notes."""
    cfg = base(cfg)
    root = Path(cfg["_dir"])
    paths = cfg["paths"]
    seen: set[Path] = set()
    out: list[tuple[str, Path]] = []
    skip = dest.resolve() if dest else None

    def add(p: Path | str | None) -> None:
        if not p:
            return
        p = Path(p)
        if not p.exists():
            return
        for f in _walk(p, notes) if p.is_dir() else [p]:
            f = f.resolve()
            if f in seen or not f.is_file() or is_archive(f.name) or (skip and skip in f.parents):
                continue
            seen.add(f)
            try:
                name = f.relative_to(root.resolve()).as_posix()
            except ValueError:   # outside the config folder: a photos share of its own, say
                name = f"outside/{f.parent.name}/{f.name}" if p.is_file() else \
                    f"outside/{p.name}/{f.relative_to(p.resolve()).as_posix()}"
            out.append((name, f))

    add(cfg.get("_file"))
    add(cfg.get("_local_file"))
    add(root / "backups")
    for key in ("schedule", "people", "costs", "faces", "voices", "layouts"):
        add(paths[key])
    add(paths["prompts"] or None)
    for photos in photo_dirs(cfg):
        add(photos)
    streams: Path = paths["streams"]
    if streams.is_dir():
        for d in sorted(streams.iterdir()):
            if d.is_dir() and not d.name.startswith("."):
                for name in STREAM_FILES:
                    add(d / name)
    if with_secrets:
        add(root / "secrets")
    out += _blinds_store(cfg, snap_dir, [] if notes is None else notes)
    return out


BUSY = "the blinds store was busy"


def _blinds_store(cfg: dict, snap_dir: Path | None, notes: list[str]) -> list[tuple[str, Path]]:
    """The blind items' store: your answers and the reveals, research nothing can rebuild."""
    if snap_dir is not None:   # a damaged store still goes in, under a name that says so
        try:
            snap = blinds.snapshot(cfg, snap_dir)
        except blinds.BlindsBusy as e:
            notes.append(f"{BUSY} ({e}); left out of this backup: run `clippa backup` again soon to take it")
            return []
        if not snap:
            return []
        path, problem = snap
        if problem:
            notes.append(f"WARNING: the blinds store failed its check ({problem}); it went in as "
                         f"blinds.damaged.sqlite. An older zip may hold a good copy: "
                         f"{wiki.page('Blind-items', 'where-it-lives')}")
        return [(f"blinds/blinds{'.damaged' if problem else ''}.sqlite", path)]
    store = blinds.store_path(cfg)
    return [("blinds/blinds.sqlite", store)] if store.is_file() else []


def run(cfg: dict, to: str | Path | None = None, with_secrets: bool | None = None,
        dry_run: bool = False) -> list[str]:
    """Write the zip (or, with dry_run, say what would go in it) and drop the old ones."""
    with tempfile.TemporaryDirectory(prefix="clippa-backup-") as tmp:
        return _run(cfg, to, with_secrets, dry_run, Path(tmp))


def _run(cfg: dict, to: str | Path | None, with_secrets: bool | None, dry_run: bool,
         snap_dir: Path) -> list[str]:
    cfg = base(cfg)
    dest = folder(cfg, to)
    root = Path(cfg["_dir"]).resolve()
    if dest.resolve() == root or dest.resolve() in root.parents:
        # every file under dest is skipped (no backup inside a backup), so this one would be empty
        raise ClipperError(f"--to {dest} holds the config folder {root}; pick a folder outside it, "
                           f"or one inside it such as {root / 'backups'}")
    secrets = cfg["backup"]["with_secrets"] if with_secrets is None else with_secrets
    notes: list[str] = []
    files = plan(cfg, secrets, dest, None if dry_run else snap_dir, notes)
    if not files:
        raise ClipperError(f"nothing to back up under {cfg['_dir']}")
    size = sum(f.stat().st_size for _, f in files)
    groups: dict[str, list[int]] = {}
    for name, f in files:
        top = name.split("/", 1)[0] if "/" in name else name
        g = groups.setdefault(top, [0, 0])
        g[0] += 1
        g[1] += f.stat().st_size
    lines = [f"  {top:<22} {n:>5} files {_mb(b):>9}" for top, (n, b) in sorted(groups.items())]
    stamp = datetime.now().strftime("%Y-%m-%d-%H%M%S")   # seconds: serve's and a hand run in one minute
    target = dest / f"{PREFIX}{stamp}.zip"
    if dry_run:
        return [f"would write {target} ({len(files)} files, {_mb(size)} before compression"
                + (", secrets included" if secrets else ", no secrets") + "):", *lines]
    dest.mkdir(parents=True, exist_ok=True)
    try:
        # one backup at a time per folder (serve's and one by hand): a .part left behind is
        # then a killed run's, and the newest-keep count sees every finished zip
        with jsonstate.locked(dest / "backup", wait_s=5):
            # a damaged or busy store: drop no older zip, one of them may hold the last good copy
            hold = ("the blinds store is damaged" if any(n == "blinds/blinds.damaged.sqlite" for n, _ in files)
                    else "the blinds store was left out" if any(x.startswith(BUSY) for x in notes)
                    else "a folder could not be read" if any(x.startswith(UNREAD) for x in notes) else "")
            return _write(cfg, dest, target, files, secrets, hold=hold) + notes
    except TimeoutError:
        raise ClipperError(f"another backup is writing to {dest} now; try again when it is done") from None


def _write(cfg: dict, dest: Path, target: Path, files: list[tuple[str, Path]], secrets: bool,
           hold: str = "") -> list[str]:
    """hold: why no older zip may go this time (it says so); "" rotates past [backup] keep."""
    for left in dest.glob(f"{PREFIX}*.zip.part"):   # a run killed mid-write
        left.unlink(missing_ok=True)
    tmp = target.with_suffix(".zip.part")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for name, f in files:
            z.write(f, name)
    tmp.replace(target)
    lines = [f"wrote {target} ({len(files)} files, {_mb(target.stat().st_size)}"
             + (", secrets included" if secrets else ", no secrets") + ")"]
    keep = cfg["backup"]["keep"]
    old = sorted(dest.glob(f"{PREFIX}*.zip"))[:-keep] if keep > 0 and not hold else []
    if hold:
        lines.append(f"kept every older backup: {hold}, an older zip may hold a good copy")
    for p in old:
        p.unlink()
    if old:
        lines.append(f"removed {len(old)} older backup{'s' if len(old) != 1 else ''} ([backup] keep = {keep})")
    return lines


def newest(cfg: dict) -> Path | None:
    """The newest backup zip in [backup] folder, if any."""
    try:
        dest = folder(cfg)
    except ClipperError:
        return None
    zips = sorted(dest.glob(f"{PREFIX}*.zip")) if dest.is_dir() else []
    return zips[-1] if zips else None


def _mb(n: int) -> str:
    return f"{n / 1e6:.1f} MB"
