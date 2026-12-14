"""`clippa doctor`: check that this machine can run Clippa, and say what to fix.

Usage:
    clippa doctor [--offline] [--role all|gpu|serve|bot|nas|agent|claude|control]

Checks Python, the config and prompt files, ffmpeg (filters and the configured encoders),
fonts, the GPU stack (torch + WhisperX, only needed where transcribe runs), API keys and
tokens, and, unless --offline, that Anthropic, Kitsu, Discord and Kick answer. Each line is
OK, WARN (works, but something is missing or slow) or FAIL (a stage will break); the exit
code is 1 when anything fails. --role skips what that machine doesn't run: gpu (a worker:
everything but serve and the bot), serve (`clippa serve`: the war room, uploads, pre-shows,
retakes, the daily jobs), bot (the Discord bot, which needs serve to answer), nas (the
recorder only), agent (the NAS agent container, deploy/agent: the [agent] config, its CLI,
the OpenRouter key file, and the clone), claude (the same check; the old name),
control (a dev/control station: the keys, the war room, and ssh to the hub for `clippa services`).
"""

from __future__ import annotations

import importlib.util
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

from . import buildinfo, jsonstate, prompts, wiki
from .config import base, for_show
from .errors import ClipperError

RESULTS: list[tuple[str, str, str, str]] = []  # (status, area, what, hint)


def ok(area: str, what: str, hint: str = "") -> None:
    RESULTS.append(("OK", area, what, ""))


def warn(area: str, what: str, hint: str = "") -> None:
    RESULTS.append(("WARN", area, what, hint))


def fail(area: str, what: str, hint: str = "") -> None:
    RESULTS.append(("FAIL", area, what, hint))


def run(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, check=False)


def collect(check, *args, **kwargs) -> list[tuple[str, str, str, str]]:
    """Run one check and return its result lines, leaving RESULTS as it was (`clippa setup`)."""
    start = len(RESULTS)
    check(*args, **kwargs)
    out = RESULTS[start:]
    del RESULTS[start:]
    return out


def report(results: list[tuple[str, str, str, str]]) -> dict[str, int]:
    """Print result lines with their hints; the count of each status."""
    width = max((len(a) for _, a, _, _ in results), default=0)
    for status, area, what, hint in results:
        print(f"{status:<4}  {area:<{width}}  {what}")
        if hint and status != "OK":
            print(f"{'':<4}  {'':<{width}}  -> {hint}")
    return {s: sum(r[0] == s for r in results) for s in ("OK", "WARN", "FAIL")}


def encoder_works(codec: str) -> tuple[bool, str]:
    """Test-encode a fraction of a second of black with this ffmpeg encoder."""
    vf = ["-vf", "format=nv12"] if codec == "h264_qsv" else []
    if codec == "h264_vaapi":   # as cut.encode_args gives it: the frames go up to the device
        vf = ["-vaapi_device", "/dev/dri/renderD128", "-vf", "format=nv12,hwupload"]
    r = run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
             "color=c=black:s=320x240:d=0.2", *vf, "-c:v", codec, "-f", "null", "-"])
    return r.returncode == 0, r.stderr.strip()


# ---------- checks ----------

def check_python() -> None:
    v = sys.version_info
    if (v.major, v.minor) == (3, 12):
        ok("python", f"{platform.python_version()} ({sys.executable})")
    else:
        fail("python", f"{platform.python_version()}: Clippa needs 3.12",
             "uv python install 3.12, then uv sync")
    if sys.platform == "win32" and len(sys.prefix) > 86:  # the folder + \.venv over ~80 characters
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem") as k:
                long_paths = winreg.QueryValueEx(k, "LongPathsEnabled")[0] == 1
        except OSError:
            long_paths = False
        if not long_paths:
            warn("python", f"the venv's path is {len(sys.prefix)} characters and Windows long paths are off",
                 "some packages (anthropic) fail to load past 260 characters: move Clippa to a short "
                 "folder such as C:\\clipper, or turn long paths on")


def check_version() -> None:
    """Which copy this is (clippa/buildinfo.py): the release, and the commit past it."""
    ok("version", f"clippa {buildinfo.version()}")


def check_command() -> None:
    """`clippa` (and the old `clipper`, #286) typed bare: the bootstrap puts commands in
    ~/.local/bin that run this venv's."""
    found = {name: shutil.which(name) for name in ("clippa", "clipper")}
    if all(found.values()):
        ok("command", ", ".join(f"{n} -> {p}" for n, p in found.items()))
    else:
        missing = " and ".join(f"`{n}`" for n, p in found.items() if not p)
        warn("command", f"{missing} not on PATH (only the venv's own command works)",
             "run the bootstrap again (deploy\\bootstrap.ps1 or deploy/bootstrap.sh): it adds the "
             "clippa and clipper commands to ~/.local/bin, then open a new terminal")


# Settings whose old values the rename's pass 3 (#286) gave new names: a clipper.toml that still
# sets the old one keeps using it (a cut on a recorder image nothing rebuilds any more).
OLD_VALUES = {("cut", "nas_image"): ("clipper-record:latest", "clippa-record:latest"),
              ("transcribe", "modal_app"): ("clipper-whisperx", "clippa-whisperx"),
              ("perform", "latentsync_app"): ("clipper-lipsync", "clippa-lipsync"),
              ("record", "compose_dir"): ("clipper-record", "clippa-record")}


def old_names_set(cfg: dict) -> list[tuple[str, str, str]]:
    """(section.key, the old value, the new one) for each OLD_VALUES setting still at its old
    value. [serve] hub has its own warning, in the online check."""
    return [(f"[{s}] {k}", old, new) for (s, k), (old, new) in OLD_VALUES.items()
            if cfg.get(s, {}).get(k) == old]


def check_config(cfg: dict, role: str = "all") -> None:
    root = base(cfg)
    if root.get("_file"):
        ok("config", f"{root['_file']}")
    else:
        fail("config", "no clipper.toml found", "clippa setup (or copy clipper.example.toml to clipper.toml)")
    from .config import old_env_in_use, problems
    for msg in problems(cfg):
        fail("config", msg, "fix the name (clippa/defaults.toml lists every setting) or remove it")
    if old := old_env_in_use():  # #286: still read, so a note, not a warning, until the fallback goes
        ok("config", f"old-spelling variables, still read (CLIPPA_* is the new one): {', '.join(old)}")
    for where, value, new in old_names_set(root):
        warn("config", f"{where} = {value!r}, its name before #286 pass 3",
             f"set it to {new!r} in clipper.toml once that one is deployed (or remove the line for the default)")
    if root.get("_local_file"):
        ok("config", f"this machine: {root['_local_file'].name} sets " + ", ".join(
            f"{s}.{k}" for s, v in root["_local"].items() for k in v))
    shows = root["shows"]
    if shows:
        ok("config", f"{len(shows)} shows: " + ", ".join(
            f"{k} ({', '.join(s['channels'])})" for k, s in shows.items()))
    else:
        warn("config", "no [shows.<key>] tables; every stream uses the base settings",
             "add a [shows.<key>] table per show (see clipper.example.toml)")
    from .config import for_show
    from .shorts import layouts_of, pickable, with_examples
    for key in shows:  # Shorts scene detection reads its layouts off reference screenshots
        sc = for_show(cfg, key)  # (pick = false layouts are chosen by hand: no screenshot)
        lays = {n: lay for n, lay in with_examples(pickable(layouts_of(sc["shorts"])), sc).items()
                if n != "center"}
        missing = [n for n, lay in lays.items() if not lay.get("example")]
        if len(lays) > 1 and missing:
            warn("shorts", f"{key}: no reference screenshot for layout(s) {', '.join(missing)}; "
                 "Short scene detection is less reliable without them",
                 f"clippa shorts <a {key} stream> --save-example <layout> --at <seconds>")
        elif len(lays) > 1:
            ok("shorts", f"{key}: reference screenshots for {', '.join(lays)}")
    streams: Path = cfg["paths"]["streams"]
    if not streams.exists():
        (warn if role == "control" else fail)("paths", f"streams folder {streams} doesn't exist",
             "create it, or point [paths] streams at the NAS share")
    else:
        probe = streams / ".doctor_write_test"
        try:
            probe.write_text("x")
            probe.unlink()
            free = shutil.disk_usage(streams).free / 1e9
            n = sum(1 for _ in streams.glob("*/meta.json"))
            (ok if free > 100 else warn)(
                "paths", f"streams {streams}: writable, {n} streams, {free:.0f} GB free",
                "" if free > 100 else "a stream needs ~20-30 GB for source + cuts")
        except OSError as e:
            fail("paths", f"can't write to {streams}: {e}", "check the share login / permissions")


def prompt_files(cfg: dict) -> list[str]:
    """Every prompt file this (show's) config reads: each prompt in prompts.VERSIONS at
    the version its config key sets, the [scoring] rule files for that version, and the weekly
    article example."""
    sc, v = cfg["scoring"], cfg["scoring"]["prompt_version"]
    enquirer = cfg["thumbnail"]["style"] == "enquirer"
    # Prompts a config may never read: the other thumbnail style's, and the cast and news
    # labellers' when those features are off (Copilot on #174).
    unread = {"thumbnail": enquirer, "thumbnail_retry": enquirer,
              "thumbnail_enquirer": not enquirer, "thumbnail_enquirer_retry": not enquirer,
              "cast_label": not cfg["cast"]["label_model"], "news_judge": not cfg["news"]["judge_model"]}
    names = [f"{name}_{prompts.version_of(cfg, name)}" for name in prompts.VERSIONS if not unread.get(name)]
    # The scan and rule files came in v3/v4; before v4 they are read only if present.
    if int(v.lstrip("v") or 0) < 4:
        names.remove(f"scan_{v}")
    else:
        names += [f"third_party_{sc['third_party_audio']}_{v}", f"audience_{sc['audience_knowledge']}_{v}"]
    if int(v.lstrip("v") or 0) >= 7:
        names.append(f"gambling_{sc['gambling']}_{v}")
    return [f"{n}.md" for n in names] + [cfg["weekly"]["article_example"]]


def check_prompts(cfg: dict) -> None:
    """Each show can set its own prompt versions, so every show's files are checked. The files
    ship in the package (clippa/prompts/); [paths] prompts, when set, is read first."""
    shows = list(base(cfg)["shows"])
    users: dict[Path, list[str]] = {}   # file -> the configs that read it
    extras: dict[Path, list[str]] = {}  # [paths] prompts folder -> the configs that name it (a show has its own)
    for key in ["", *shows]:
        c = for_show(cfg, key)
        if (d := prompts.extra_dir(c)) is not None:
            extras.setdefault(d, []).append(key or "base")
        for name in prompt_files(c):
            users.setdefault(prompts.find(c, name), []).append(key or "base")
    missing = [(p, who) for p, who in users.items() if not p.exists()]
    absent = [(d, who) for d, who in extras.items() if not d.is_dir()]
    if missing:
        fail("prompts", f"missing in {prompts.PACKAGED}" + "".join(f" and {d}" for d in extras) + ": " + ", ".join(
            p.name if len(who) == len(shows) + 1 else f"{p.name} ({', '.join(who)})"
            for p, who in missing),
             "fix the prompt version keys, or put the file in the folder [paths] prompts names")
    elif absent:
        warn("prompts", "[paths] prompts names a folder that isn't there: "
             + ", ".join(f"{d} ({', '.join(who)})" for d, who in absent)
             + "; the prompts that ship with the code are read instead",
             "drop the key, or create the folder for prompt files of your own")
    else:
        ok("prompts", f"{len(users)} prompt files for the configured versions"
           + (f" (base and {len(shows)} shows)" if shows else "")
           + (f", {', '.join(str(d) for d in extras)} read first" if extras else ""))


def check_ffmpeg(cfg: dict, role: str) -> None:
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            fail("ffmpeg", f"{tool} not on PATH",
                 "Windows: winget install Gyan.FFmpeg; macOS: brew install ffmpeg-full, then put "
                 "\"$(brew --prefix ffmpeg-full)/bin\" first on PATH (bash deploy/bootstrap.sh does both); "
                 "Linux: apt install ffmpeg")
            return
    ver = run(["ffmpeg", "-hide_banner", "-version"]).stdout.splitlines()[0]
    ok("ffmpeg", ver[:80])
    filters = run(["ffmpeg", "-hide_banner", "-filters"]).stdout
    need = {"loudnorm": "Shorts loudness", "asendcmd": "bleeps", "subtitles": "Shorts captions (libass)"}
    for f, why in need.items():
        if f" {f} " in filters:
            ok("ffmpeg", f"filter {f} ({why})")
        else:
            (warn if role == "control" else fail)(
                "ffmpeg", f"no {f} filter: {why} won't work",
                "install a full ffmpeg build (Windows: gyan.dev 'full'; macOS: brew install ffmpeg-full, "
                "then put \"$(brew --prefix ffmpeg-full)/bin\" first on PATH: it's keg-only)")
    if role in ("nas", "control"):
        return  # nothing encodes there
    codecs = {cfg["cut"]["clip_codec"], cfg["shorts"]["codec"] or cfg["cut"]["clip_codec"],
              cfg["review"]["preview_codec"] or cfg["cut"]["clip_codec"],
              cfg["broll"]["codec"] or cfg["cut"]["clip_codec"]}
    for codec in sorted(c for c in codecs if c and c != "copy"):
        works, err = encoder_works(codec)
        if works:
            ok("ffmpeg", f"encoder {codec} works")
        else:
            hint = {"h264_qsv": "needs an Intel GPU; clippa setup --step machine picks one that works here",
                    "h264_nvenc": "needs an NVIDIA driver new enough for this ffmpeg (610+ for 8.1)",
                    }.get(codec, "pick another [cut] clip_codec (clippa setup --step machine)")
            fail("ffmpeg", f"encoder {codec} failed: {err[:120]}", hint)


# Linux has none of the fonts Windows and macOS come with; deploy/bootstrap.sh installs these.
# A declined (or unanswered) license leaves the package installed without the fonts, where
# apt-get install does nothing: dpkg-reconfigure asks again.
LINUX_FONTS = ("sudo apt-get install ttf-mscorefonts-installer fonts-roboto-unhinted; already installed: "
               "sudo dpkg-reconfigure ttf-mscorefonts-installer")


def font_hint(hint: str) -> str:
    return f"{hint} (Linux: {LINUX_FONTS})" if sys.platform.startswith("linux") else hint


def check_fonts(cfg: dict) -> None:
    from .draw import first_font, font_dirs

    tc = cfg["thumbnail"]
    found = first_font([tc["font"], *tc["fonts"]])
    if found:
        ok("fonts", f"thumbnail font {found}")
    else:
        fail("fonts", "none of [thumbnail] fonts exist", font_hint("install Impact or set [thumbnail] font"))
    if tc["style"] == "enquirer":
        cond = first_font(tc["condensed_fonts"])
        (ok if cond else warn)("fonts", f"condensed font {cond}" if cond else "no condensed font for enquirer covers",
                               "" if cond else font_hint("install Bahnschrift / Roboto Condensed or set "
                                                         "[thumbnail] condensed_fonts"))
    wc = cfg["weekly"]
    from .weekly import style as weekly_style
    if weekly_style.masthead(wc) is None:
        warn("config", "[weekly] masthead is not set: `clippa weekly` refuses until it has the cover's two words",
             'masthead = ["DAILY", "PLANET"] (red word, chrome word; "WEEKLY" follows)')
    missing = [k for k in ("headline", "condensed", "serif_italic", "serif_bold_italic", "black", "bold")
               if not first_font(wc[f"{k}_fonts"])]
    if missing:
        warn("fonts", f"weekly issue fonts missing: {', '.join(missing)}",
             font_hint("install Impact, Bahnschrift (or Roboto Condensed), Georgia and Arial, or set [weekly] *_fonts"))
    else:
        ok("fonts", "weekly issue fonts (Impact, condensed, Georgia italic, Arial)")
    look = Path(cfg["paths"]["weekly"]) / "style.toml"
    if look.exists():
        try:
            weekly_style.load(cfg)
            ok("fonts", f"weekly look: {look}")
        except ClipperError as e:
            fail("fonts", str(e), "fix or remove it: its tables and keys are clippa/weekly/style.py's; "
                 + wiki.page("Weekly-issue", "style"))
    sc = cfg["shorts"]
    name = sc["caption_font"].lower().replace(" ", "")
    dirs = [Path(sc["caption_fontsdir"])] if sc["caption_fontsdir"] else font_dirs()
    hit = next((p for d in dirs if d.exists() for p in d.rglob("*")
                if p.suffix.lower() in (".ttf", ".otf") and name in p.stem.lower().replace(" ", "")), None)
    if hit:
        ok("fonts", f"caption font {sc['caption_font']!r}: {hit}")
    else:
        warn("fonts", f"caption font {sc['caption_font']!r} not found; libass falls back to another font",
             font_hint("install it, or set [shorts] caption_fontsdir to a folder with the .ttf"))


def diarizing(cfg: dict) -> list[str]:
    """Shows (or "base") with [transcribe] diarize on."""
    return [k or "base" for k in ["", *base(cfg)["shows"]] if for_show(cfg, k)["transcribe"]["diarize"]]


def check_gpu(cfg: dict, role: str = "all") -> None:
    tc = cfg["transcribe"]
    if diarizing(cfg) and tc["backend"] == "whisperx":
        if os.environ.get("HF_TOKEN"):
            ok("gpu", "HF_TOKEN set for diarization")
        else:
            fail("gpu", f"[transcribe] diarize is on ({', '.join(diarizing(cfg))}) but HF_TOKEN isn't set",
                 "a Hugging Face read token with the pyannote terms accepted; " + wiki.page("Speakers"))
    if tc["backend"] == "mlx":
        try:
            import mlx_whisper  # noqa: F401
            ok("gpu", f"mlx-whisper installed ({tc['mlx_model']})")
        except ImportError:
            fail("gpu", "[transcribe] backend = mlx but mlx-whisper isn't installed",
                 "on an Apple Silicon Mac: uv sync --extra mac")
        return
    if tc["backend"] == "modal":
        try:
            import modal
            ok("gpu", f"modal {modal.__version__} installed (transcribe on a cloud {tc['modal_gpu'] or 'GPU'})")
        except ImportError:
            fail("gpu", "[transcribe] backend = modal but modal isn't installed", "uv sync --extra modal")
            return
        if os.environ.get("MODAL_TOKEN_ID") and os.environ.get("MODAL_TOKEN_SECRET"):
            ok("gpu", "Modal token in MODAL_TOKEN_ID / MODAL_TOKEN_SECRET")
        elif (Path.home() / ".modal.toml").exists():
            ok("gpu", "Modal token in ~/.modal.toml")
        else:
            fail("gpu", "no Modal token",
                 "modal.com -> Settings -> API Tokens, then clippa setup --step keys "
                 "(it saves MODAL_TOKEN_ID and MODAL_TOKEN_SECRET)")
        return
    try:
        import torch
    except ImportError:    # the GPU worker's whole job: a fail there, a note on any other machine
        (fail if role == "gpu" else warn)("gpu", "torch not installed: this machine can't transcribe",
                                          "only the GPU worker needs it: uv sync --extra gpu")
        return
    if tc["device"] == "cuda":
        if torch.cuda.is_available():
            p = torch.cuda.get_device_properties(0)
            ok("gpu", f"CUDA {torch.version.cuda}: {p.name}, {p.total_memory / 2**30:.0f} GB "
                      f"(torch {torch.__version__})")
            if p.total_memory / 2**30 < 7:
                warn("gpu", "under 8 GB VRAM", "set [transcribe] compute_type = \"int8_float16\", batch_size = 4")
        else:
            fail("gpu", f"[transcribe] device = cuda but torch {torch.__version__} sees no CUDA GPU",
                 "CPU-only torch: reinstall torch/torchaudio/torchvision from the cu128 index (uv sync --extra gpu), "
                 "or update the NVIDIA driver")
    else:
        ok("gpu", f"transcribe device {tc['device']} (torch {torch.__version__})")
    try:
        import whisperx  # noqa: F401
        ok("gpu", "whisperx importable")
    except Exception as e:  # noqa: BLE001
        fail("gpu", f"whisperx import failed: {e}", "uv sync --extra gpu")


def llm_providers(cfg: dict) -> dict[str, list[str]]:
    """Non-Claude providers the config's models use: {provider: ["section.key = model", ...]}."""
    from . import llm

    out: dict[str, list[str]] = {}
    for where, model in llm.configured(cfg).items():
        prov = llm.split(model)[0]
        if prov != "anthropic":
            out.setdefault(prov, []).append(f"{where} = {model}")
    return out


def check_llm_keys(cfg: dict, need=None) -> None:
    from . import llm

    need = need or fail

    for prov, uses in llm_providers(cfg).items():
        env = llm.PROVIDERS[prov][1]
        what = f"{prov} models ({'; '.join(uses[:3])}{'...' if len(uses) > 3 else ''})"
        if prov == "local":
            if cfg["llm"]["local_base_url"]:
                ok("keys", f"{what}: [llm] local_base_url = {cfg['llm']['local_base_url']}")
            else:
                need("keys", f"{what}: [llm] local_base_url not set",
                     "set it in clipper.toml to the server's OpenAI-compatible /v1 URL")
        elif os.environ.get(env):
            ok("keys", f"{what}: {env} set")
        elif llm.provider_key(prov, cfg["paths"]):
            ok("keys", f"{what}: key in {cfg['paths'][f'{prov}_key']}")
        else:
            need("keys", f"{what}: {env} not set",
                 f"set it as a user environment variable, or put the key in {cfg['paths'].get(f'{prov}_key')}")


def check_llm_fallback(cfg: dict, need=None) -> None:
    """[llm] fallback (#454): which provider a bare claude-* model uses, and with the OpenRouter
    fallback on, its key. Nothing to say when no stage calls Anthropic itself."""
    from . import llm

    need = need or fail
    if not llm.uses_bare_claude(cfg):
        return
    if cfg["llm"].get("fallback") != "openrouter":
        ok("keys", "bare claude-* models use Anthropic; a stage stops if it is out of credits "
                   "([llm] fallback is off)")
    elif llm.provider_key("openrouter", cfg["paths"]):
        ok("keys", "bare claude-* models use Anthropic, then OpenRouter when Anthropic is out of "
                   "credits ([llm] fallback = \"openrouter\")")
    else:
        need("keys", "[llm] fallback = \"openrouter\" but OPENROUTER_API_KEY is not set",
             f"set it as a user environment variable, or put the key in "
             f"{cfg['paths'].get('openrouter_key')} (or set [llm] fallback = \"\")")


def check_llm_prices(cfg: dict) -> None:
    """Every configured model has an [llm] prices entry, else `clippa costs` counts it as $0."""
    from . import llm

    table = llm.prices(cfg)  # the defaults plus [llm.prices], as the client accounts
    # OpenRouter reports each call's cost, so its models need no entry.
    unpriced = sorted({m for m in llm.configured(cfg).values()
                       if llm.price_of(table, m) is None and llm.split(m)[0] != "openrouter"})
    if unpriced:
        warn("keys", f"no [llm] prices entry for {', '.join(unpriced)}: costs count them as $0",
             'add [llm.prices] "<model>" = [<$ per 1M in>, <$ per 1M out>] to clipper.toml')
    else:
        ok("keys", "every configured model has a price")


def check_llm_online(cfg: dict) -> None:
    """Each non-Claude provider in use lists its models, and has the configured ones."""
    import requests

    from . import llm

    for prov, uses in llm_providers(cfg).items():
        base, env = llm.PROVIDERS[prov]
        base = (cfg["llm"]["local_base_url"] if prov == "local" else base).rstrip("/")
        key = llm.provider_key(prov, cfg["paths"]) if prov != "local" else os.environ.get(env, "")
        if not base or (prov != "local" and not key):
            continue  # already a failure under keys
        try:
            r = requests.get(f"{base}/models", timeout=15,
                             headers={"Authorization": f"Bearer {key}"} if key else {})
        except requests.RequestException as e:
            fail("online", f"{prov}: {base} unreachable ({type(e).__name__})")
            continue
        if not r.ok:
            fail("online", f"{prov}: HTTP {r.status_code} from {base}/models", f"check {env}")
            continue
        if prov == "openrouter":  # its /models answers anyone; /key only a good key
            try:
                k = requests.get(f"{base}/key", timeout=15, headers={"Authorization": f"Bearer {key}"})
            except requests.RequestException as e:
                fail("online", f"openrouter: {base}/key unreachable ({type(e).__name__})")
                continue
            if not k.ok:
                fail("online", f"openrouter refused the key (HTTP {k.status_code})",
                     f"check {env} or {cfg['paths'].get('openrouter_key')}")
                continue
            ok("online", "openrouter key accepted")
        have = {m.get("id", "").removeprefix("models/") for m in r.json().get("data", [])}
        for use in uses:
            name = llm.split(use.split(" = ", 1)[1])[1]
            (ok if name in have else warn)("online", f"{prov} model {name}"
                                           + ("" if name in have else " not listed by the server"))


KITSU_ROLES = ("all", "serve", "bot")  # the war room and the bot review through Kitsu


def check_kitsu_keys(cfg: dict, role: str, need) -> None:
    """[review] host and the Kitsu token. An empty host is no Kitsu (#434): runs skip the review
    stages, so only a role that reviews through it fails without one."""
    rc = cfg["review"]
    if not rc["host"] and role not in KITSU_ROLES:
        warn("keys", "[review] host not set: no review; `clippa run` leaves the videos in the stream folder",
             "set it to your Kitsu URL + /api to review in Kitsu (clippa setup --step keys)")
        return
    if rc["host"] and "<" not in rc["host"]:
        ok("keys", f"[review] host = {rc['host']}")
    else:
        need("keys", "[review] host not set", "clippa setup --step keys, or set it to your Kitsu URL + /api in clipper.toml")
    have = bool(os.environ.get(rc["token_env"]))
    (ok if have else need)("keys", f"${rc['token_env']} (Kitsu bot token) " + ("set" if have else "not set"),
                           "" if have else "Kitsu > Bots > new token; clippa setup --step keys")


def check_keys(cfg: dict, role: str) -> None:
    # a control station runs no stage and uses Kitsu in the browser: missing keys only warn there
    need = warn if role == "control" else fail
    if role != "nas":
        from .llm import claude_model, provider_key

        if os.environ.get("ANTHROPIC_API_KEY"):
            ok("keys", "ANTHROPIC_API_KEY set")
        elif provider_key("anthropic", cfg["paths"]):
            ok("keys", f"Anthropic key in {cfg['paths']['anthropic_key']}")
        elif not claude_model(cfg):
            ok("keys", "ANTHROPIC_API_KEY not set; no stage uses Claude")
        else:
            need("keys", "ANTHROPIC_API_KEY not set", "clippa setup --step keys (or set it as a user env var)")
        check_llm_keys(cfg, need)
        check_llm_fallback(cfg, need)
        check_llm_prices(cfg)
        check_kitsu_keys(cfg, role, need)
    if (cfg["discord"]["enabled"] and role != "control") or role == "bot":
        from .notify import token
        try:
            token(cfg)
            ok("keys", "Discord bot token found")
        except ClipperError as e:
            fail("keys", f"Discord: {e}", f"put the bot token in {cfg['paths']['discord_token']}")
        try:
            import discord  # noqa: F401
            ok("keys", "discord.py installed")
        except ImportError:
            (fail if role == "bot" else warn)("keys", "discord.py not installed (needed for `clippa bot`)",
                                              "uv sync --extra discord")
    if role in ("all", "serve"):
        p = cfg["paths"]
        if p["youtube_token"].exists():
            ok("keys", f"YouTube sign-in token {p['youtube_token'].name}")
        elif p["youtube_client_secret"].exists():
            warn("keys", "YouTube client secret present but not signed in", "clippa upload --sign-in")
        else:
            warn("keys", "no YouTube client secret: `clippa upload` won't work here",
                 f"copy {p['youtube_client_secret'].name} and {p['youtube_token'].name} into secrets/")
        check_tiktok(cfg)
        check_x(cfg)
        from .llm import uses_bare_claude
        from .usage import ADMIN_ENV, admin_key

        if admin_key(cfg):
            ok("keys", "Anthropic Admin key found (the war room's API usage panel reads Claude's bill)")
        elif not uses_bare_claude(cfg):
            ok("keys", "Anthropic Admin key not configured; no stage uses a bare claude- model")
        else:
            warn("keys", "no Anthropic Admin key: the API usage panel shows our log for Claude, not its bill",
                 f"Console -> Settings -> Admin keys (organizations only); set {ADMIN_ENV} "
                 f"or put it in {cfg['paths'].get('anthropic_admin_key')}")


COOKIES_STALE_HOURS = 24  # the laptop's clipper-cookies task exports every 4 h


def check_youtube_cookies_file(cfg: dict, now: float | None = None) -> None:
    """No browser here (the NAS hub): the cookies file the signed-in retries copy, when there is
    one, still holds a YouTube sign-in, and the laptop's export task has written it lately. Only
    the export writes it: yt-dlp gets a private copy (11-09)."""
    from . import ytdl

    f = ytdl.cookies_file(cfg)
    if not f.is_file():
        return  # optional: no signed-in retries
    hint = wiki.page("Archives", "keeping-the-nas-hubs-cookies-fresh")
    try:
        names = ytdl.session_names(ytdl.read_cookies(f), now)
    except (OSError, ValueError, KeyError) as e:
        fail("keys", f"YouTube cookies {f.name} unreadable: {e}", hint)
        return
    if not names:
        fail("keys", f"YouTube cookies {f.name} hold no live sign-in",
             "sign in again in the laptop's firefox:clipper profile, close it, run "
             "deploy\\cookies\\cookies-task.ps1 -Run; " + hint)
        return
    hours = ((time.time() if now is None else now) - f.stat().st_mtime) / 3600
    if hours > COOKIES_STALE_HOURS:
        warn("keys", f"YouTube cookies {f.name} last exported {hours:.0f} h ago",
             "is the laptop on and its clipper-cookies task running? "
             "deploy\\cookies\\cookies-task.ps1 -Status; " + hint)
    else:
        ok("keys", f"YouTube cookies {f.name} signed in, exported {hours:.0f} h ago")


def check_hei_cookies(cfg: dict, now: float | None = None) -> None:
    """[paths] hei_cookies, when there is one (`clippa archive add` of heinetwork.tv): it still
    holds a live member sign-in. No file: nothing to check, the source is optional."""
    from . import hei, ytdl

    f = cfg["paths"]["hei_cookies"]
    if not f.is_file():
        return
    hint = wiki.page("Archives", "hei-network-on-cinema")
    try:
        names = [c.name for c in hei.site_cookies(ytdl.live(ytdl.read_cookies(f), now))]
    except (OSError, ValueError, KeyError) as e:
        fail("keys", f"HEI cookies {f.name} unreadable: {e}", hint)
        return
    if any(n.startswith(hei.SIGNED_IN) for n in names):
        ok("keys", f"HEI cookies {f.name} signed in")
    else:
        warn("keys", f"HEI cookies {f.name} hold no live heinetwork.tv sign-in",
             "sign in at heinetwork.tv (Remember me) and export the cookies again; " + hint)


def check_twitch_cookies(cfg: dict) -> None:
    """[paths] twitch_cookies, when there is a file (a subscriber-only VOD for `clippa fetch`):
    it is a readable Netscape cookies file. No file: nothing to check, the cookies are optional."""
    from . import ytdl

    f = cfg["paths"]["twitch_cookies"]
    if not f.is_file():
        return
    try:
        live = [c for c in ytdl.live(ytdl.read_cookies(f), None) if "twitch.tv" in c.domain]
    except (OSError, ValueError, KeyError) as e:
        fail("keys", f"Twitch cookies {f.name} unreadable: {e}", wiki.page("Fetching-VODs", "notes"))
        return
    if live:
        ok("keys", f"Twitch cookies {f.name}: {len(live)} live twitch.tv cookies")
    else:
        warn("keys", f"Twitch cookies {f.name} hold no live twitch.tv cookie",
             "sign in at twitch.tv and export the cookies again; " + wiki.page("Fetching-VODs", "notes"))


def check_youtube_cookies(cfg: dict) -> None:
    """[youtube] cookies_from_browser, when set: the profile is there and still signed in to
    YouTube (its cookie database on disk, no network). Unset: the cookies file instead."""
    from . import ytdl

    if not (spec := ytdl.browser(cfg)):
        check_youtube_cookies_file(cfg)
        return
    hint = wiki.page("Archives", "signed-in-through-a-browser-profile")
    try:
        names = ytdl.browser_session(spec)
    except ClipperError as e:
        fail("keys", str(e), hint)
        return
    except ImportError:
        warn("keys", "yt-dlp not installed: YouTube browser cookies not checked", "uv sync")
        return
    if names:
        ok("keys", f"YouTube signed in through the browser ({spec})")
    else:
        fail("keys", f"the browser profile {spec} isn't signed in to YouTube",
             "open that profile, sign in to YouTube, close it; " + hint)


def check_tiktok(cfg: dict) -> None:
    """Optional: only `clippa tiktok` needs it (parked since 2026-11-01, so a stale sign-in warns)."""
    p = cfg["paths"]
    if not p["tiktok_client"].exists():
        warn("keys", "no TikTok client key: `clippa tiktok` won't work here (optional)",
             f"save the app's key and secret in {p['tiktok_client']}; {wiki.page('TikTok')}")
        return
    try:
        c = json.loads(p["tiktok_client"].read_text(encoding="utf-8-sig"))
        assert c.get("client_key") and c.get("client_secret")
    except (ValueError, AssertionError, AttributeError):
        fail("keys", f"{p['tiktok_client'].name} is not JSON with client_key and client_secret",
             '{"client_key": "...", "client_secret": "..."}')
        return
    if not p["tiktok_token"].exists():
        warn("keys", "TikTok client key present but not signed in", "clippa tiktok --sign-in")
        return
    tok = jsonstate.load(p["tiktok_token"])
    days = (tok.get("refresh_expires_at", 0) - time.time()) / 86400
    if days <= 0:
        warn("keys", "TikTok sign-in expired (optional)", "clippa tiktok --sign-in")
    elif "video.upload" not in tok.get("scope", ""):
        warn("keys", f"TikTok token lacks video.upload (has {tok.get('scope')!r})",
             "add the scope to the app, then clippa tiktok --sign-in")
    else:
        (warn if days < 14 else ok)("keys", f"TikTok sign-in token {p['tiktok_token'].name} "
                                    f"(renew within {days:.0f} days)", "clippa tiktok --sign-in")


def check_x(cfg: dict) -> None:
    """Optional: only `clippa x` needs it."""
    from .xpost import SCOPES

    p = cfg["paths"]
    if not p["x_client"].exists():
        warn("keys", "no X client id: `clippa x` won't work here (optional)",
             f"save the app's client id in {p['x_client']}; {wiki.page('X-posts')}")
        return
    try:
        c = json.loads(p["x_client"].read_text(encoding="utf-8-sig"))
        assert c.get("client_id")
    except (ValueError, AssertionError, AttributeError):
        fail("keys", f"{p['x_client'].name} is not JSON with client_id", '{"client_id": "..."}')
        return
    if not p["x_token"].exists():
        warn("keys", "X client id present but not signed in", "clippa x --sign-in")
        return
    tok = jsonstate.load(p["x_token"])
    missing = set(SCOPES.split()) - set(tok.get("scope", "").split())
    if missing:
        fail("keys", f"X token lacks {' '.join(sorted(missing))}", "clippa x --sign-in")
    elif not tok.get("refresh_token"):
        warn("keys", "X token has no refresh token: it lapses in 2 h", "clippa x --sign-in")
    else:
        ok("keys", f"X sign-in token {p['x_token'].name}")


def check_narrate(cfg: dict) -> None:
    """Optional: only `clippa narrate`, receipts' voice-over and story narration need it."""
    from .narrate import find_key, settings

    nc = settings(cfg)
    where = f"${nc['key_env']} or {nc['key_file']}"
    # a show can set its own narrator (and key), so each show's story settings are checked
    unread = []   # each with where its own key would be
    for key in ["", *base(cfg)["shows"]]:
        c = for_show(cfg, key)
        sn = settings(c)
        if c["story"]["narrate"] and c["story"]["voice_id"] and not find_key(sn):
            unread.append(f"{key or 'base'}: ${sn['key_env']} or {sn['key_file']}")
    if unread:
        fail("keys", f"[story] voice_id is set but there's no ElevenLabs key ({'; '.join(unread)}): "
             "story narration can't be read", wiki.page("Story-dossiers", "narration"))
    if not find_key(nc):
        if nc["voice_id"]:
            fail("keys", f"[narrate] voice_id is set but there's no ElevenLabs key ({where})",
                 wiki.page("Character-pieces", "narration-voice-elevenlabs"))
        else:
            warn("keys", f"no ElevenLabs key ({where}): `clippa narrate` won't work here (optional)",
                 wiki.page("Character-pieces", "narration-voice-elevenlabs"))
        return
    if not nc["voice_id"]:
        warn("keys", "ElevenLabs key found but no [narrate] voice_id", "clippa narrate voices")
    else:
        ok("keys", f"ElevenLabs key found, voice {nc['voice_id']}")


def check_online(cfg: dict, role: str) -> None:
    """That the services this role uses answer, in this order."""
    online_elevenlabs(cfg)
    if role in ("all", "serve"):
        online_youtube(cfg)
    if role != "nas":
        check_llm_online(cfg)
        online_anthropic(cfg)
        online_kitsu(cfg)
    if (cfg["discord"]["enabled"] and role != "control") or role == "bot":
        online_discord(cfg)
    if role in ("all", "bot", "control"):
        online_serve(cfg, role)
    if role == "control":
        online_hub(cfg)
    if role in ("all", "gpu", "claude"):
        online_modal(cfg)
        online_music(cfg)
        online_nas_cut(cfg)
        online_preshow_feeds(cfg)  # the worker grabs pre-shows
    if role == "claude":
        online_hindsight()
    online_kick(cfg)


def online_hindsight() -> None:
    """The claude container's memory (#435): its `hindsight-check` script, which knows the
    server's endpoints. Nothing to check where memory is off or the script isn't there."""
    script = shutil.which("hindsight-check")
    if os.environ.get("HINDSIGHT_API_URL", "") in ("", "off") or not script:   # deploy.sh ships "off"
        return
    try:
        r = run([script], timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        fail("hindsight", f"hindsight-check didn't run: {e}", wiki.page("Claude-on-the-NAS", "memory"))
        return
    if r.returncode == 0:
        ok("hindsight", "the memory bank answers and takes the key")
    else:
        fail("hindsight", (r.stdout or r.stderr).strip() or f"hindsight-check exited {r.returncode}",
             wiki.page("Claude-on-the-NAS", "memory"))


def online_elevenlabs(cfg: dict) -> None:
    import requests

    from .narrate import find_key, settings

    nc = settings(cfg)
    if not (el_key := find_key(nc)):
        return
    try:
        r = requests.get("https://api.elevenlabs.io/v1/user", headers={"xi-api-key": el_key}, timeout=15)
        if not r.ok:
            fail("online", f"ElevenLabs refused the key (HTTP {r.status_code})",
                 f"check ${nc['key_env']} / {nc['key_file']}")
            return
        tier = (r.json().get("subscription") or {}).get("tier", "?")
        ok("online", f"ElevenLabs answers (plan {tier})")
        if nc["voice_id"]:
            v = requests.get(f"https://api.elevenlabs.io/v1/voices/{nc['voice_id']}",
                             headers={"xi-api-key": el_key}, timeout=15)
            (ok if v.ok else fail)("online", f"ElevenLabs voice {nc['voice_id']}: "
                                   + (v.json().get("name", "?") if v.ok else f"HTTP {v.status_code}"),
                                   "" if v.ok else "clippa narrate voices --add OWNER:VOICE_ID")
    except requests.RequestException as e:  # unreachable is a finding, not a doctor crash
        fail("online", f"ElevenLabs didn't answer: {type(e).__name__}", "check the network")


def online_youtube(cfg: dict) -> None:
    """The YouTube sign-in still refreshes (the token file can be there long after the
    sign-in stopped working)."""
    if not cfg["paths"]["youtube_token"].exists():
        return
    try:
        from . import youtube
        youtube.credentials(cfg["paths"], force_refresh=True)
        ok("online", "YouTube sign-in works (token refreshed)")
    except ClipperError as e:
        fail("online", str(e).split("; run:")[0], "clippa upload --sign-in; " + wiki.page("YouTube-channel"))
    except ImportError as e:
        warn("online", f"YouTube sign-in not checked: {e}", "uv sync")


def online_anthropic(cfg: dict) -> None:
    from .llm import Claude, claude_model, provider_key

    model = claude_model(cfg)  # [scoring] model_a may be another provider's
    if not provider_key("anthropic", cfg["paths"]) or not model:
        return
    try:
        Claude(cfg).client.models.retrieve(model)
        ok("online", f"Anthropic API answers ({model} available)")
    except Exception as e:  # noqa: BLE001
        fail("online", f"Anthropic API: {type(e).__name__}: {str(e)[:120]}",
             "check the key, or set [scoring] workspace_id / $ANTHROPIC_WORKSPACE_ID")


def online_kitsu(cfg: dict) -> None:
    """Kitsu, and each show's production in it."""
    rc = cfg["review"]
    if not (os.environ.get(rc["token_env"]) and rc["host"] and "<" not in rc["host"]):
        return
    try:
        from . import review
        gazu = review.connect(rc)
        ok("online", f"Kitsu answers at {rc['host']}")
        for key in base(cfg)["shows"] or [""]:
            name = review.project_name(for_show(cfg, key))
            if gazu.project.get_project_by_name(name):
                ok("online", f"Kitsu production {name!r}")
            else:
                warn("online", f"Kitsu production {name!r} doesn't exist yet",
                     "created by the first `clippa review publish` of that show")
    except Exception as e:  # noqa: BLE001
        fail("online", f"Kitsu: {e}", "is the NAS up, and this machine on its network?")


def online_discord(cfg: dict) -> None:
    import requests

    try:
        from .notify import token
        r = requests.get("https://discord.com/api/v10/users/@me",
                         headers={"Authorization": f"Bot {token(cfg)}"}, timeout=15)
        (ok if r.ok else fail)("online", f"Discord bot {r.json().get('username', '?')}" if r.ok
                               else f"Discord refused the token ({r.status_code})",
                               "" if r.ok else "reset the bot token in the Developer Portal")
    except Exception as e:  # noqa: BLE001
        fail("online", f"Discord: {e}")


def online_serve(cfg: dict, role: str) -> None:
    """That `clippa serve` answers at [serve] url: the bot asks it to replan after a decision
    and to start a retake (a decision still lands in Kitsu without it)."""
    from . import serve

    try:
        serve.health(cfg)
        ok("online", f"clippa serve answers at {serve.url(cfg)}")
    except Exception as e:  # noqa: BLE001
        hint = ("start it: clippa serve, or its container (deploy/hub); set [serve] url when it "
                "runs on another machine")
        if role == "control":
            hint = ("set [serve] url to the hub's tailnet address: clippa setup --step machine ("
                    + wiki.page("Phone-access") + ")")
        (fail if role == "bot" else warn)("online", f"{e}", hint)


def online_hub(cfg: dict) -> None:
    """With [serve] hub: ssh to the NAS works and finds the compose project, which
    `clippa services` and deploy/hub/deploy.sh need."""
    from .services import OLD_COMPOSE_DIRS, cd_compose, recorder_ssh, ssh

    folder = cfg["serve"]["hub"]
    if not folder:
        warn("online", "[serve] hub not set: `clippa services` runs Windows tasks, not the NAS containers",
             "set [serve] hub in clipper.toml (the compose folder on the NAS): " + wiki.page("NAS-hub"))
        return
    host, _, sudo = recorder_ssh(cfg)
    r = ssh(host, f"{cd_compose(folder)} && {sudo} docker compose ps --services".strip())
    if r.returncode == 0:
        ok("online", f"hub on {host}:{folder}: " + (", ".join(r.stdout.split()) or "no containers up"))
        if new := OLD_COMPOSE_DIRS.get(folder):
            warn("online", f"[serve] hub says {folder!r}, the compose folder's name before #286 pass 3",
                 f"set [serve] hub = \"{new}\" in clipper.toml once deploy/hub/deploy.sh has run")
    else:
        fail("online", f"hub on {host}:{folder}: {(r.stderr or r.stdout).strip()[-160:] or 'ssh failed'}",
             f"key login to the NAS (ssh -o BatchMode=yes {host}; ~/.ssh/config Host {host}): "
             + wiki.page("NAS-hub"))


def online_modal(cfg: dict) -> None:
    """The deployed transcription app (and the diarization secret), with backend = "modal"."""
    if cfg["transcribe"]["backend"] != "modal":
        return
    try:
        import modal

        from .transcribe import modal_found
        app = cfg["transcribe"]["modal_app"]
        if (used := modal_found(modal.Cls.from_name, app, "WhisperX")[1]) != app:
            warn("online", f"Modal app {app!r} isn't deployed: transcription uses the old {used!r} (#286)",
                 f"clippa transcribe --deploy, then modal app stop {used}")
        else:
            ok("online", f"Modal app {app!r} deployed")
    except ImportError:
        pass  # check_gpu already failed it
    except Exception as e:  # noqa: BLE001
        fail("online", f"Modal app {cfg['transcribe']['modal_app']!r}: {type(e).__name__}: {str(e)[:120]}",
             "clippa transcribe --deploy (after setting the Modal token)")
    if diarizing(cfg):
        secret = "?"  # (named before the try: modal_app itself can fail to import)
        try:
            import modal

            from .modal_app import HF_SECRET as secret
            modal.Secret.from_name(secret).hydrate()
            ok("online", f"Modal secret {secret!r} for diarization")
        except ImportError:
            pass
        except Exception as e:  # noqa: BLE001
            fail("online", f"diarize is on but the Modal secret {secret!r}: {type(e).__name__}",
                 "modal secret create huggingface HF_TOKEN=..., then clippa transcribe --deploy; "
                 + wiki.page("Speakers"))


def online_nas_cut(cfg: dict) -> None:
    """With [cut] backend = "nas": ssh to the NAS works, and it has the image and the streams."""
    cc = cfg["cut"]
    if cc["backend"] != "nas":
        return
    missing = [k for k in ("nas_host", "nas_data") if not cc[k]]
    if missing:
        fail("online", f"[cut] backend = \"nas\" without [cut] {', '.join(missing)}",
             "set them in clipper.toml (the ssh alias, and the recorder's CLIPPER_DATA)")
        return
    from .cut import OLD_IMAGES
    image, old = cc["nas_image"], OLD_IMAGES.get(cc["nas_image"])
    has = f"docker image inspect --format '{{{{.Id}}}}' {image} >/dev/null && echo {image}"
    if old:  # cut.on_nas falls back to it until deploy/record builds the new one (#286 pass 3)
        has = f"{{ {has} || {{ docker image inspect --format '{{{{.Id}}}}' {old} >/dev/null && echo {old}; }}; }}"
    probe = f"{has} && test -d {cc['nas_data']}/streams"
    r = run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", cc["nas_host"], probe])
    found = (r.stdout or "").strip().splitlines()[-1:] or [""]
    if r.returncode == 0 and found[0] == old:
        warn("online", f"cut on the NAS: {cc['nas_host']} has only the old {old}, which the cuts use for now",
             "bash deploy/record/deploy.sh (when nothing is live) builds " + image)
    elif r.returncode == 0:
        ok("online", f"cut on the NAS: {cc['nas_host']} has {image} and {cc['nas_data']}/streams")
    else:
        fail("online", f"cut on the NAS: {(r.stderr or r.stdout).strip()[-160:]}",
             "key login to the NAS (ssh -o BatchMode=yes <host>), and deploy the recorder once "
             "(bash deploy/record/deploy.sh): its image does the cutting")


def online_preshow_feeds(cfg: dict) -> None:
    from . import preshow
    for key, sc in preshow.watched(base(cfg)):
        ch = sc["preshow"]["youtube_channel"]
        try:
            hits = [e for e in preshow.feed(ch, sc["kick"]["user_agent"])
                    if re.search(sc["preshow"]["title_pattern"], e["title"])]
            ok("online", f"pre-show feed for {key} ({ch}): {len(hits)} recent pre-shows")
        except Exception as e:  # noqa: BLE001
            fail("online", f"pre-show feed for {key} ({ch}): {e}",
                 "check [shows.<key>.preshow] youtube_channel (a UC... channel id)")


def online_kick(cfg: dict) -> None:
    import requests

    chans = [c for s in base(cfg)["shows"].values() for c in s["channels"]] or [cfg["kick"]["channel"]]
    chans = [c for c in chans if c]
    if not chans:
        return
    try:
        r = requests.get(f"https://kick.com/api/v2/channels/{chans[0]}",
                         headers={"User-Agent": cfg["kick"]["user_agent"]}, timeout=15)
        (ok if r.ok else warn)("online", f"Kick API ({chans[0]}): HTTP {r.status_code}",
                               "" if r.ok else "Kick may be blocking this IP or user agent")
    except Exception as e:  # noqa: BLE001
        warn("online", f"Kick API: {e}")


# ---------- command ----------

def check_photos(cfg: dict) -> None:
    tc = cfg["thumbnail"]
    if not tc["photos"]:
        return
    d = Path(tc["photos"])
    if not d.is_dir():
        fail("photos", f"[thumbnail] photos folder {d} not found",
             "create it (or mount the share), or set [thumbnail] photos = \"\"")
        return
    from .thumbs import photos
    names = list(photos(tc))
    ok("photos", f"{len(names)} in {d}: {', '.join(names)}" if names else f"none yet in {d}")
    check_cast(cfg)


def check_cast(cfg: dict) -> None:
    """#41: the cast library: anyone with a folder or an enrolled face and fewer than [cast]
    min_photos kept photos; the prompt and image search key it uses."""
    from . import cast

    cc = cfg["cast"]
    people = cast.overview(cfg)["people"]
    few = [f"{p['name']} {p['kept']}" for p in people if p["kept"] < cc["min_photos"]]
    if few:
        warn("cast", f"fewer than {cc['min_photos']} photos kept: " + ", ".join(few),
             "war room > Cast (or clippa cast find <Person>, clippa cast grab <stream>)")
    elif people:
        ok("cast", f"{len(people)} people, {cc['min_photos']}+ photos each")
    if not cast.search_key(cfg):
        warn("cast", f"no $BRAVE_API_KEY or {cfg['paths']['brave_key']}: cast image search is off "
             "(Commons, channels and streams still work)",
             "optional: a Brave Search API key (api-dashboard.search.brave.com) in that file or $BRAVE_API_KEY")


def check_people(cfg: dict) -> None:
    """#138: people.json readable, and no name two records answer to (a lookup by it fails)."""
    from . import people

    try:
        everyone = people.load(cfg)
    except Exception as e:  # noqa: BLE001  # a broken people.json: say so, don't stop doctor
        fail("people", f"{people.path(cfg)}: {e}", "fix the JSON, or move it aside and run clippa people import")
        return
    clash = people.conflicts(everyone)
    if clash:
        warn("people", "a name of two people: " + "; ".join(f"{n} ({', '.join(ids)})" for n, ids in clash.items()),
             "clippa people set <id> --unalias NAME, or fix the name in streamers.json / the cast library")
    else:
        own = len(people.stored(cfg))
        ok("people", f"{len(everyone)} people, {own} in {people.path(cfg).name}"
           + ("" if own else " (clippa people import writes them there)"))


def check_backup(cfg: dict, now: float | None = None) -> None:
    """#204: the newest `clippa backup` zip, warned past [backup] max_age_days."""
    from . import backup

    bc = cfg["backup"]
    if not bc["folder"]:
        warn("backup", "no [backup] folder: nothing backs up the config, faces, cast and review state",
             f"set [backup] folder (e.g. \"backups/taste\"), then clippa backup ({wiki.page('Backups')})")
        return
    p = backup.newest(cfg)
    auto = f"serve makes one every {bc['every_days']} days" if bc["every_days"] else "[backup] every_days is 0"
    if p is None:
        warn("backup", f"no backup yet in {backup.folder(cfg)} ({auto})", "clippa backup")
        return
    age = ((now or time.time()) - p.stat().st_mtime) / 86400
    (warn if age > bc["max_age_days"] else ok)(
        "backup", f"newest {p.name}, {age:.0f} days old ({auto})",
        "clippa backup; check serve's backup job (clippa services status serve)")


def check_claims(cfg: dict) -> None:
    """#396: claims read from Studio by a weekly browser task need a recent import."""
    from . import claims
    from .timefmt import age_s

    how = cfg["music"]["claims_from"]
    if how != "studio_pane":
        ok("claims", f'[music] claims_from = "{how}"' + (": by hand, clippa claims import <file>" if how == "file" else ""))
        return
    last = claims.last_import(cfg)
    (warn if age_s(last) > 8 * 86400 else ok)(
        "claims", f"last Studio claims import: {last or 'never'}",
        f"run the weekly claims task in the app's browser pane ({wiki.page('YouTube-channel', 'claims')})")


def check_music(cfg: dict) -> None:
    """#396: the music check's settings, and what it needs to run where [music] run_on says."""
    from . import music

    mc = cfg["music"]
    if mc["detector"] == "off":
        ok("music", 'music check off ([music] detector = "off")')
        return
    if bad := [k for k, allowed in music.ALLOWED.items() if mc[k] not in allowed]:
        fail("music", "[music] " + ", ".join(f"{k} = {mc[k]!r}" for k in bad) + " isn't a choice",
             ", ".join(f"{k}: {' | '.join(music.ALLOWED[k])}" for k in bad))
        return
    if mc["detector"] != "tagger":
        fail("music", f"[music] detector = {mc['detector']!r}", 'detector = "tagger" or "off"')
        return
    need = ("modal",) if mc["run_on"] == "modal" else ("panns_inference",) + (
        ("demucs",) if music.may_split(mc) else ())
    missing = [m for m in need if importlib.util.find_spec(m) is None]
    if missing:
        extra = "modal" if mc["run_on"] == "modal" else "music"
        fail("music", f"[music] run_on = {mc['run_on']!r} needs {', '.join(missing)}, not installed",
             f"uv sync --extra {extra} ({wiki.page('Pipeline', 'music')})")
        return
    ok("music", f'music check on, run on {mc["run_on"]}, strip = "{mc["strip"]}"'
       + ("" if mc["strip"] != "off" else ": listed in music.json, the sound left as it is"))
    if (mc["run_on"] == "local" and mc["separator"] == "demucs" and not music.may_split(mc)
            and importlib.util.find_spec("demucs") is None):
        warn("music", "demucs isn't installed: these settings never split, but a stretch set to erase or "
                      "replace by hand would", f"uv sync --extra music ({wiki.page('Pipeline', 'music')})")
    check_song_library(cfg)


def check_song_library(cfg: dict) -> None:
    """#396 step 4: the song library [music] matcher names stretches from."""
    from . import songs

    mc = cfg["music"]
    if mc["matcher"] == "off":
        if mc["strip"] == "identified":
            fail("songs", '[music] strip = "identified" with matcher = "off": nothing is ever identified',
                 'matcher = "local", or strip = "all"')
        return
    try:
        rs = songs.refs(cfg)
    except ValueError as e:   # refs.json broken: one line, not a traceback
        fail("songs", f"{songs.store_path(cfg)} can't be read ({e})", "fix or remove the file")
        return
    missing = [r["id"] for r in rs if not (songs.folder(cfg) / f"{r['id']}.flac").exists()]
    if missing:
        warn("songs", f"{len(missing)} references have no clip and are left out: {', '.join(missing[:5])}",
             "clippa songs remove <id>, or learn them again")
    if not rs:
        line = f"the song library is empty ({songs.folder(cfg)})"
        if mc["strip"] == "identified":
            warn("songs", line + ': strip = "identified" strips nothing until it has songs',
                 "clippa songs learn (from imported claims), or clippa songs add")
        else:
            ok("songs", line + ": stretches stay unnamed; clippa songs learn fills it from claims")
        return
    titles = {songs.name(r) for r in rs}
    ok("songs", f"song library: {len(titles)} songs, {len(rs)} references ({songs.folder(cfg)})")


def online_music(cfg: dict) -> None:
    """The deployed music app, with the check on and run on Modal."""
    mc = cfg["music"]
    if mc["detector"] == "off" or mc["run_on"] != "modal":
        return
    try:
        import modal

        from .transcribe import modal_deployed
        modal_deployed(modal.Cls.from_name, mc["modal_app"], "Music")
        ok("online", f"Modal app {mc['modal_app']!r} deployed")
    except ImportError:
        pass  # check_music already failed it
    except Exception as e:  # noqa: BLE001
        fail("online", f"Modal app {mc['modal_app']!r}: {type(e).__name__}: {str(e)[:120]}",
             "clippa music --deploy (after setting the Modal token)")


def check_news(cfg: dict, offline: bool) -> None:
    """#110: where the bot posts news, the judge's prompt, and (online) whether the feeds answer."""
    nc = cfg["news"]
    if nc["check_minutes"] <= 0:
        return
    from . import news

    if not news.watchlist(cfg):
        ok("news", "nothing to watch ([news] watch is empty): no feeds are read")
        return
    if not (nc["channel"] or nc["channel_id"] or cfg["discord"]["review_channel_id"]):
        fail("news", "[news] check_minutes is on but there is no channel to post to",
             "set [news] channel (a name the bot makes) or channel_id, or [news] check_minutes = 0")
    if offline:
        return
    bad = []
    for f in nc["feeds"][:4]:
        try:
            body, _, _ = news.fetch(f["url"])
            news.parse_feed(body or b"<rss/>")
        except Exception as e:  # noqa: BLE001 - any failure is the finding
            bad.append(f"{f.get('name') or f['url']}: {type(e).__name__}")
    if bad:
        warn("news", "feeds not answering: " + "; ".join(bad), "check the address in [news] feeds")
    else:
        ok("news", f"every {nc['check_minutes']} min, {len(nc['feeds'])} feeds, {len(nc['reddit'])} subreddits"
           + (", Google News" if nc["google_news"] else ""))


def check_blinds(cfg: dict, offline: bool) -> None:
    """#111: the [[blinds.sources]] settings, the alerts', and (online) whether each feed answers."""
    if not cfg["blinds"]["sources"]:
        return
    from . import blinds, news

    try:
        srcs = blinds.source_list(cfg)
    except ClipperError as e:
        fail("blinds", str(e), "fix the entry in clipper.toml (wiki Blind-items)")
        return
    check_blind_alerts(cfg)
    if offline:
        ok("blinds", f"{len(srcs)} source(s): {', '.join(s['name'] for s in srcs)}")
        return
    bad = []
    for s in srcs:
        try:
            body, _, _ = news.fetch(blinds.page_url(s["feed"], s["kind"], 0))
            blinds.entries(body or b"<rss/>")
        except Exception as e:  # noqa: BLE001 - any failure is the finding
            bad.append(f"{s['name']}: {type(e).__name__}")
    if bad:
        warn("blinds", "feeds not answering: " + "; ".join(bad), "check the feed in [[blinds.sources]]")
    else:
        ok("blinds", f"{len(srcs)} source(s) answer: {', '.join(s['name'] for s in srcs)}")


def check_blind_alerts(cfg: dict) -> None:
    """With serve's check on: the alert mode, the digest's time and the channel the bot asks in."""
    from . import blinds

    bc = cfg["blinds"]
    if bc["check_minutes"] <= 0:
        return
    bad = []
    if bc["alert"] not in blinds.ALERTS:
        bad.append((f"[blinds] alert {bc['alert']!r}", f"use one of {', '.join(blinds.ALERTS)}"))
    try:
        blinds.digest_time(cfg)
    except ClipperError as e:
        bad.append((str(e), 'like digest_at = "20:00" ([schedule] timezone)'))
    if bc["alert"] != "off" and not (str(bc["channel"]).strip() or bc["channel_id"]):
        bad.append(("[blinds] alert is on but there is no channel to ask in",
                    'set [blinds] channel (a name the bot makes, private) or channel_id, or alert = "off"'))
    for what, hint in bad:
        fail("blinds", what, hint)
    if bad:
        return
    how = {"digest": f"a digest at {bc['digest_at']}, alerts for ones that could be ours",
           "all": "an alert for each", "ours": "alerts for ones that could be ours", "off": "no alerts"}[bc["alert"]]
    ok("blinds", f"checked every {bc['check_minutes']} min; {how}"
       + ("; sensitive ones too" if bc["sensitive_alerts"] and bc["alert"] != "off" else ""))


def check_broll(cfg: dict) -> None:
    """#229: the b-roll library's settings; DVIDS and Pixabay need a key."""
    from . import broll

    bc = cfg["broll"]
    bad = [s for s in bc["sources"] if s not in broll.SOURCES]
    if bad:
        fail("broll", f"[broll] sources: unknown {', '.join(bad)}", f"use some of {', '.join(broll.SOURCES)}")
    bad = [c for c in bc["licences"] if c not in broll.LICENCES]
    if bad:
        fail("broll", f"[broll] licences: unknown {', '.join(bad)}", f"use some of {', '.join(broll.LICENCES)}")
    if "dvids" in bc["sources"] and not broll.dvids_key(cfg):
        warn("broll", f"no $DVIDS_API_KEY or {cfg['paths']['dvids_key']}: DVIDS is skipped",
             "optional: register at dvidshub.net (API keys under your account), public key on the first line")
    if bc["pixabay_type"] not in ("film", "animation", ""):
        fail("broll", f"[broll] pixabay_type {bc['pixabay_type']!r}", 'use film, animation or "" (both)')
    if "pixabay" in bc["sources"] and not broll.pixabay_key(cfg):
        warn("broll", f"no $PIXABAY_API_KEY or {cfg['paths']['pixabay_key']}: Pixabay is skipped",
             "optional: sign up at pixabay.com, copy the key from pixabay.com/api/docs into that file")
    if not cfg["paths"]["broll"]:
        return
    lib = broll.load(cfg)
    n = {s: sum(e["status"] == s for e in lib["clips"].values()) for s in broll.STATUSES}
    ok("broll", f"{cfg['paths']['broll']}: {n['kept']} kept, {n['new']} new, {n['long']} long")


def check_clipart(cfg: dict) -> None:
    """The clip art library's settings; Pixabay is the one source with a key."""
    from . import clipart

    cc = cfg["clipart"]
    bad = [s for s in cc["sources"] if s not in clipart.SOURCES]
    if bad:
        fail("clipart", f"[clipart] sources: unknown {', '.join(bad)}", f"use some of {', '.join(clipart.SOURCES)}")
    bad = [c for c in cc["licences"] if c not in clipart.LICENCES]
    if bad:
        fail("clipart", f"[clipart] licences: unknown {', '.join(bad)}", f"use some of {', '.join(clipart.LICENCES)}")
    if cc["pixabay_type"] not in ("vector", "illustration", "all"):
        fail("clipart", f"[clipart] pixabay_type {cc['pixabay_type']!r}", "use vector, illustration or all")
    if "pixabay" in cc["sources"] and not clipart.pixabay_key(cfg):
        warn("clipart", f"no $PIXABAY_API_KEY or {cfg['paths']['pixabay_key']}: Pixabay is skipped",
             f"optional: sign up at pixabay.com, copy the key from pixabay.com/api/docs into that file "
             f"({wiki.page('Clip-art', 'sources')})")
    if not cfg["paths"]["clipart"]:
        return
    lib = clipart.load(cfg)
    n = {s: sum(e["status"] == s for e in lib["art"].values()) for s in clipart.STATUSES}
    ok("clipart", f"{cfg['paths']['clipart']}: {n['kept']} kept, {n['new']} new")


def check_doc(cfg: dict) -> None:
    """`clippa doc`, once a piece exists: Resolve's scripting module and the local Whisper."""
    import importlib.util

    from .doc import PLAN
    from .doc_resolve import api_paths

    root = cfg["paths"]["documentaries"]
    pieces = sorted(p.parent.name for p in root.glob(f"*/{PLAN}")) if root.is_dir() else []
    if not pieces:
        return
    api, _ = api_paths(cfg["doc"])
    if (Path(api) / "Modules").is_dir():
        ok("doc", f"{len(pieces)} piece(s) in {root}; Resolve's scripting module found")
    else:
        warn("doc", f"Resolve's scripting module isn't at {api}: `clippa doc build` and `master` can't reach Resolve "
             "here", wiki.page("Documentaries", "resolve"))
    if not importlib.util.find_spec("faster_whisper"):
        warn("doc", "faster-whisper isn't installed: `clippa doc voice` can't time a take's words",
             "uv sync --extra gpu, or uv pip install faster-whisper")


def check_cast_serve(cfg: dict) -> None:
    """serve's daily `cast auto` and the war room's Cast window check faces with OpenCV."""
    import importlib.util

    if cfg["thumbnail"]["photos"] and cfg["cast"]["auto_hours"] > 0 and not importlib.util.find_spec("cv2"):
        warn("cast", "OpenCV not installed: serve's daily cast find and the Cast window can't add photos",
             "uv sync --extra faces, or [cast] auto_hours = 0")


def check_faces(cfg: dict) -> None:
    from . import faces

    try:
        import cv2
    except ImportError:
        if "faces" in cfg["worker"]["stages"]:
            fail("faces", "OpenCV not installed, and [worker] stages runs faces on every stream",
                 "uv sync --extra faces, or take \"faces\" out of [worker] stages")
        else:
            warn("faces", "OpenCV not installed: `clippa faces` can't run here, and review check "
                 "can't look at a cover", "uv sync --extra faces")
        return
    missing = [n for n in faces.MODELS if not (faces.model_dir(cfg) / n).exists()]
    ok("faces", f"OpenCV {cv2.__version__}" + (f"; models download on the first scan into {faces.model_dir(cfg)}"
                                               if missing else ", face models in place"))
    known = faces.load_known(cfg)
    if known["people"]:
        ok("faces", f"{len(known['people'])} known: " + ", ".join(sorted(known["people"])))
    else:
        warn("faces", f"no known faces in {faces.known_path(cfg)}",
             "clippa faces <stream>, then --name F01=Name --enroll (or --enroll-photos)")


def check_review_cams(cfg: dict) -> None:
    """`clippa review check` looks for a face in a Short's webcam panels: those marked cam =
    true (or focus = "face") in the show's layouts. A show with none isn't checked (#259)."""
    from . import review_check, shorts
    from .config import for_show

    if not cfg["review"]["checks"]:
        return
    for key in cfg["shows"]:
        lays = {n: lay for n, lay in shorts.layouts_of(for_show(cfg, key)["shorts"]).items() if n != "center"}
        if lays and not any(review_check.cam_panels(lay) for lay in lays.values()):
            warn("review", f"[shows.{key}] marks no webcam panel: the review checks don't look at its Shorts' cams",
                 f"cam = true on the webcam panels of [shows.{key}.shorts.layouts.*] (it renders nothing again)")


def check_auto_approve(cfg: dict) -> None:
    """[review] auto_approve (#259 B): which shows approve by silence, and that serve, which
    does it every 10 minutes, is up."""
    from . import daemon, review_auto
    from .config import for_show

    if not review_auto.enabled_anywhere(cfg):
        return
    on = []
    for key in cfg["shows"] or {"": None}:
        rc = for_show(cfg, key)["review"]
        if rc["auto_approve"]:
            floors = ", ".join(f"{k}s from {f:g}" for k, f in review_auto.summary(rc)["kinds"].items())
            on.append(f"{key or 'all'} ({floors or 'pre-shows only'}; {rc['auto_grace_minutes']} min)")
    ok("review", "auto-approve on: " + "; ".join(on))
    hb = daemon.heartbeat(cfg, "serve")
    if not hb["up"]:
        warn("review", f"auto-approve is on but serve isn't running ({daemon.state(hb)[1]}): nothing approves itself",
             "clippa services status serve")


def repo_state(porcelain: str) -> tuple[str, int, int]:
    """`git status --porcelain --branch` → (branch, commits ahead of upstream, changed files);
    branch "" when HEAD is detached."""
    head, *changed = porcelain.splitlines() or [""]
    m = re.match(r"## (?:No commits yet on )?(\S+?)(?:\.\.\.\S+)?(?: \[(.*)\])?$", head)
    branch = m.group(1) if m and m.group(1) != "HEAD" else ""
    ahead = re.search(r"ahead (\d+)", m.group(2) or "") if m else None
    return branch, int(ahead.group(1)) if ahead else 0, len([c for c in changed if c.strip()])


def claude_auth(stdout: str, returncode: int) -> tuple[bool, str]:
    """`claude auth status` (JSON, exit 0 when signed in) → (signed in, its authMethod)."""
    try:
        data = json.loads(stdout)
    except ValueError:
        data = {}
    method = data.get("authMethod", "") if isinstance(data, dict) else ""
    return returncode == 0, str(method)


def opencode_json_path() -> Path:
    """The repo's opencode.json, next to the package."""
    return Path(__file__).resolve().parent.parent / "opencode.json"


def openrouter_key_file(cfg: dict) -> Path | None:
    """A readable, non-empty OpenRouter key file: [paths] openrouter_key, else the container's."""
    seen: list[Path] = []
    for raw in (cfg["paths"].get("openrouter_key"), "/run/secrets/openrouter_key"):
        if not raw:
            continue
        path = Path(raw)
        if path in seen:
            continue
        seen.append(path)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if text.strip():
            return path
    return None


def _key_file_private(path: Path) -> bool:
    """POSIX key files are mode 0600. Windows has no Unix mode, same as the prompt file."""
    if os.name != "posix":
        return True
    return stat.S_IMODE(path.stat().st_mode) == 0o600


def _needs_openrouter_file(cfg: dict, resolved: dict | None) -> bool:
    source = (resolved or {}).get("source_model") or cfg["agent"].get("model") or ""
    model = (resolved or {}).get("model") or ""
    return str(source).startswith("openrouter:") or str(model).startswith("openrouter/")


def _cli_run(path: str, *args: str) -> tuple[subprocess.CompletedProcess | None, str]:
    """Run a CLI by the path shutil.which found. On Windows that is how an npm shim
    (`opencode.cmd`) starts: the bare name can't. (result, "") or (None, what went wrong)."""
    try:
        return run([path, *args]), ""
    except subprocess.TimeoutExpired:
        return None, "didn't answer within 30 s"
    except (OSError, subprocess.SubprocessError):
        return None, "won't start"


def _cli_version(name: str, path: str, hint: str) -> bool:
    """OK with the CLI's version, or a FAIL that says why; True when it answered."""
    r, why = _cli_run(path, "--version")
    if r is not None and (r.returncode or not r.stdout.strip()):
        err = (r.stderr or "").strip().splitlines()
        why = f"--version failed (exit {r.returncode})" + (f": {err[0][:200]}" if err else "")
        r = None
    if r is None:
        fail("agent", f"{name} ({path}) {why}", "reinstall it; " + hint)
        return False
    ok("agent", f"{name} {r.stdout.strip()}")
    return True


def check_agent_cli(cli: str, hint: str) -> None:
    """The CLI [agent] names: installed, and Claude Code signed in when that is the CLI."""
    if cli == "opencode":
        path = shutil.which("opencode")
        if not path:
            fail("agent", "OpenCode (`opencode`) not on PATH", "deploy/agent installs it; " + hint)
            return
        _cli_version("OpenCode", path, hint)
        return
    if cli != "claude":
        return
    path = shutil.which("claude")
    if not path:
        fail("agent", "Claude Code (`claude`) not on PATH", "deploy/claude installs it; " + hint)
        return
    if not _cli_version("Claude Code", path, hint):
        return
    status, why = _cli_run(path, "auth", "status")
    if status is None:  # it answered --version, so this is not a missing login
        fail("agent", f"`claude auth status` {why}", hint)
        return
    signed_in, method = claude_auth(status.stdout, status.returncode)
    if not signed_in:
        fail("agent", "Claude Code isn't signed in",
             "docker compose exec claude claude auth login; " + wiki.page("Claude-on-the-NAS", "sign-in"))
    else:
        (ok if method in ("", "claude.ai") else warn)(
            "agent", f"Claude Code signed in ({method or 'method not given'})",
            "" if method in ("", "claude.ai") else "Remote Control needs a claude.ai login: claude auth login")
    for env in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        if os.environ.get(env):
            fail("agent", f"{env} is set: Remote Control refuses to start with it",
                 "deploy/claude/deploy.sh passes the Anthropic key as a file ([paths] anthropic_key); "
                 f"take {env} out of the container's environment")


def check_agent_repo(cfg: dict) -> None:
    """The clone is a branch, and the streams folder (and /data, when this is the container) is writable."""
    root = Path(__file__).resolve().parent.parent
    r = run(["git", "-C", str(root), "status", "--porcelain", "--branch"]) if shutil.which("git") else None
    if r is None or r.returncode:
        fail("agent", f"{root} isn't a git clone", "deploy/agent clones the repo into /app on first start")
    else:
        branch, ahead, changed = repo_state(r.stdout)
        (ok if branch else fail)("agent", f"repo on {branch}" if branch else "repo HEAD detached",
                                 "" if branch else "git switch main (or the branch you were on)")
        if changed or ahead:
            warn("agent", f"repo has {changed} changed file(s), {ahead} unpushed commit(s)",
                 "commit and push, or git stash, before leaving it")
    streams = Path(cfg["paths"]["streams"])
    probe = streams / f".doctor-{os.getpid()}"
    try:
        probe.write_text("", encoding="utf-8")
        probe.unlink()
        ok("agent", f"streams writable at {streams}")
    except OSError as e:
        fail("agent", f"can't write to {streams} ({type(e).__name__})",
             "the container mounts CLIPPA_DATA at /data as PUID:PGID, the owner of the NAS folder")
    data = Path("/data")
    if data.is_dir():
        marker = data / f".doctor-{os.getpid()}"
        try:
            marker.write_text("", encoding="utf-8")
            marker.unlink()
            ok("agent", "/data is writable")
        except OSError as e:
            fail("agent", f"can't write to /data ({type(e).__name__})",
                 "the container mounts CLIPPA_DATA at /data as PUID:PGID")


def check_agent(cfg: dict) -> None:
    """--role agent, and --role claude (the same check): [agent] translates, the CLI it names
    is installed, the OpenRouter key is a file, and that key is not also in the environment."""
    from . import agent as agent_mod

    hint = wiki.page("Agent-on-the-NAS")
    resolved = audit = None
    try:
        resolved = agent_mod.resolve(cfg, "checkup")
        audit = agent_mod.resolve(cfg, "audit")
        ok("agent", f"[agent] cli = {resolved['cli']}; checkup {resolved['model']}; audit {audit['model']}")
    except ClipperError as e:
        fail("agent", str(e), hint)
    cli = (resolved or {}).get("cli") or cfg["agent"].get("cli") or ""
    check_agent_cli(cli, hint)
    leaked = ["OPENROUTER_API_KEY", "OPENCODE_PASSWORD"]
    if cli == "opencode":
        leaked.append("ANTHROPIC_API_KEY")
    for env in leaked:
        if os.environ.get(env, "").strip():
            fail("agent", f"{env} is set in the environment",
                 "deploy/agent keeps API keys in files, not the environment; " + hint)
    if _needs_openrouter_file(cfg, resolved) or (audit and _needs_openrouter_file(cfg, audit)):
        found = openrouter_key_file(cfg)
        if not found:
            fail("agent", "OpenRouter key file is missing or empty",
                 "deploy/agent mounts it at /run/secrets/openrouter_key ([paths] openrouter_key); " + hint)
        elif not _key_file_private(found):
            fail("agent", f"OpenRouter key file {found} is not mode 600",
                 "chmod 600 the file deploy/agent writes; " + hint)
        else:
            ok("agent", f"OpenRouter key file {found} is readable")
    if cli == "opencode":
        path = opencode_json_path()
        try:
            text = path.read_text(encoding="utf-8")
            data = json.loads(text)
        except FileNotFoundError:
            fail("agent", f"no {path.name} next to the package", hint)
        except (OSError, json.JSONDecodeError) as e:
            fail("agent", f"{path.name} is not valid JSON ({type(e).__name__})", hint)
        else:
            (ok if isinstance(data, dict) else fail)(
                "agent", f"{path.name} is valid JSON" if isinstance(data, dict) else f"{path.name} is not an object",
                "" if isinstance(data, dict) else hint)
    check_agent_repo(cfg)


def check_tailnet(cfg: dict, offline: bool) -> None:
    """[warroom] tailnet: the phone reaches the war room through `tailscale serve` here."""
    if not cfg["warroom"]["tailnet"]:
        return
    from .warroom import tailnet_status, token

    hint = wiki.page("Phone-access")
    st = tailnet_status(cfg)
    if not st["installed"]:
        return fail("warroom", "[warroom] tailnet is on but Tailscale isn't installed", hint)
    if st["state"] != "Running":
        return fail("warroom", f"Tailscale is {st['state'] or 'not running'}",
                    "sign in from its tray icon" if sys.platform in ("win32", "darwin") else
                    "the tailscale container's sign-in link: docker compose logs tailscale (deploy/hub); "
                    + wiki.page("Phone-access", "on-the-nas"))
    if not st["served"]:
        return fail("warroom", f"Tailscale is up as {st['name']}, but the war room isn't served",
                    "clippa warroom --tailnet on" if sys.platform in ("win32", "darwin") else
                    "the tailscale container serves it from deploy/hub/tailscale-serve.json (TS_SERVE_CONFIG): "
                    "redeploy, then docker compose logs tailscale")
    if not token(cfg):
        warn("warroom", "no war room token: any device on the tailnet can open it",
             "clippa warroom --tailnet on makes one in secrets/")
    if offline:
        return ok("warroom", f"on the tailnet at {st['served']}")
    import requests
    # Through the tailnet proxy to the running war room. Userspace Tailscale (the NAS hub)
    # can't route this machine's own requests onto the tailnet: try the proxy's target.
    url = (f"http://127.0.0.1:{cfg['warroom']['port']}/" if st.get("userspace") else st["served"].rstrip("/") + "/")
    try:
        r = requests.get(url + "manifest.webmanifest", timeout=10)
        r.raise_for_status()
        ok("warroom", f"on the tailnet at {st['served']} (answers"
           + (f"; checked at {url}, the address tailscale serve proxies to)" if st.get("userspace") else ")"))
    except Exception as e:  # noqa: BLE001
        fail("warroom", f"{url} doesn't answer ({type(e).__name__})", "is clippa serve running here?")


def serve_elsewhere(cfg: dict) -> bool:
    """[serve] url names another machine (not this one by a local name)."""
    from urllib.parse import urlparse

    host = urlparse(cfg["serve"]["url"] or "").hostname or ""
    return bool(host) and host not in ("localhost", "127.0.0.1", "::1")


def check_shared_with_serve(cfg: dict) -> None:
    """With serve on another machine, the bot still reads what serve writes: schedule.json
    (cards, /schedule) and the news database (what to post). Both must be on the share."""
    if not serve_elsewhere(cfg):
        return
    streams = Path(cfg["paths"]["streams"]).resolve()
    for key in ("schedule", "news"):
        p = Path(cfg["paths"][key]).resolve()
        # under streams, or beside it (the default layout: streams/, schedule.json, news/ in one folder)
        shared = streams == p or streams.parent in p.parents
        where = "on the streams share" if shared else "is local to this checkout"
        (ok if shared else fail)(
            "config", f"[paths] {key} {where}: {p}",
            "" if shared else f"serve on another machine writes it: put [paths] {key} in the folder that holds "
                              "[paths] streams, or under it, on both machines (the same path)")


def check_role_settings(cfg: dict, role: str) -> None:
    """Settings whose absence makes a role exit at start (#77 L12)."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        ZoneInfo(cfg["schedule"]["timezone"])
        ok("config", f"[schedule] timezone {cfg['schedule']['timezone']}")
    except (ZoneInfoNotFoundError, ValueError):
        fail("config", f"[schedule] timezone {cfg['schedule']['timezone']!r} isn't a time zone",
             'an IANA name, e.g. "America/Los_Angeles"')
    dc = cfg["discord"]
    # --role bot always (the bot needs them even with card posting off); "all" when Discord is on
    if role == "bot" or (role == "all" and dc["enabled"]):
        for k, why in (("guild_id", "the bot refuses to start without it"),
                       ("allowed_user_ids", "the bot refuses to start without it"),
                       ("review_channel_id", "review cards have nowhere to go")):
            (ok if dc[k] else fail)("config", f"[discord] {k}" + (" set" if dc[k] else " not set"),
                                    "" if dc[k] else f"{why}; see {wiki.page('Install')}")
    ic = cfg["investigate"]
    if ic["discord"] and not (dc["guild_id"] and str(ic["discord_channel"]).strip()):
        fail("config", "[investigate] discord is on but [discord] guild_id or [investigate] discord_channel "
             "is empty", "set both, or [investigate] discord = false")
    if role in ("all", "serve"):
        wc = cfg["warroom"]
        local = wc["host"] in ("127.0.0.1", "localhost", "::1")
        from .warroom import token
        (ok if local or token(cfg) else fail)(
            "config", f"[warroom] host {wc['host']}" + ("" if local or token(cfg) else " with no token"),
            "" if local or token(cfg) else "set [warroom] token (serve refuses to start without it off localhost)")
    if role in ("all", "serve"):
        m = cfg["youtube"]["auto_upload_minutes"]
        (ok if m else warn)("config", f"[youtube] auto_upload_minutes {m}" + ("" if m else ": nothing uploads by itself"),
                            "" if m else "set it (60 is usual): `clippa serve` then replans and uploads approved items on "
                                         "that timer; 0 leaves it to `clippa upload` by hand")
    if role == "bot" and not dc["enabled"]:
        warn("config", "[discord] enabled = false on a bot machine: `review publish` posts no cards, so the bot "
                       "has none to show", "set [discord] enabled = true (with the ids above), or don't run `clippa bot` here")
    if role in ("all", "bot"):
        u = cfg["serve"]["url"]
        (ok if not u or u.startswith(("http://", "https://")) else fail)(
            "config", f"[serve] url {u or '(this machine)'}", "" if not u or u.startswith("http") else "an http(s) URL")
        check_shared_with_serve(cfg)
    if role in ("all", "nas"):
        chans = cfg["record"].get("channels")
        (ok if chans else warn)("config", "[record] channels " + ("set" if chans else "empty: the recorder has nothing to watch"),
                                "" if chans else "add the Kick channel slugs to record")


def main(cfg: dict, offline: bool = False, role: str = "all") -> int:
    RESULTS.clear()
    check_python()
    check_version()
    check_command()
    check_config(cfg, role)
    check_role_settings(cfg, role)
    if role != "nas":
        check_prompts(cfg)
    check_ffmpeg(cfg, role)
    if role in ("all", "gpu", "claude", "agent"):
        check_fonts(cfg)
        check_photos(cfg)
        check_faces(cfg)
        check_review_cams(cfg)
        check_gpu(cfg, role)
        check_music(cfg)
    check_keys(cfg, role)
    if role not in ("nas", "control"):
        check_youtube_cookies(cfg)  # archive fetches; a control station doesn't run them
        check_hei_cookies(cfg)
        check_twitch_cookies(cfg)
    if role in ("all", "gpu", "claude", "agent"):
        check_narrate(cfg)
        check_broll(cfg)
        check_clipart(cfg)
        check_doc(cfg)
    if role in ("all", "serve"):
        check_tailnet(cfg, offline)
    if role == "serve":
        check_cast_serve(cfg)
    if role in ("all", "serve"):
        check_people(cfg)
        check_auto_approve(cfg)
        check_backup(cfg)
        check_claims(cfg)
    if role in ("all", "serve", "bot"):
        check_news(cfg, offline)
        check_blinds(cfg, offline)
    if role in ("claude", "agent"):
        check_agent(cfg)
    if not offline:
        check_online(cfg, role)
    n = report(RESULTS)
    print(f"\n{n['OK']} ok, {n['WARN']} warnings, {n['FAIL']} failures")
    return 1 if n["FAIL"] else 0
