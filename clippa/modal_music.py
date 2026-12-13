"""The music check's two models (#396 step 3): a music/speech tagger and a voice/music splitter.

- Tagger: PANNs' CNN14 sound-event model (AudioSet's 527 classes, framewise) gives a music
  score and a speech score every HOP_S seconds of 32 kHz mono audio.
- Separator: Demucs (htdemucs) splits a stretch of 44.1 kHz stereo into a voice stem and a
  music stem (drums + bass + other), so the cut can keep the voices and drop the music.

They run on a Modal GPU (`[music] run_on = "modal"`: the `Music` class below, deployed with
`clippa music --deploy`) or on this machine (`"local"`, the `music` extra: CUDA if there is
one, else the CPU). Both paths use the same `Tagger` and `Splitter`, a window of the stream
at a time (clippa/music.py picks the windows), so a long stream never sits in memory whole.

This file is self-contained (no Clippa imports), since `modal deploy` loads it as a top-level
module, and it imports without `modal` installed (the local path).
"""

from __future__ import annotations

import subprocess
import time
import urllib.request
from pathlib import Path

try:
    import modal
except ImportError:  # the local path: no Modal client here
    modal = None

APP_NAME = "clippa-music"
DEFAULT_GPU = "L4"
GPU_PRICES = {"T4": 0.59, "L4": 0.80, "A10": 1.10, "A10G": 1.10, "L40S": 1.95}  # $ per hour, as modal_app.py
TAG_SR = 32000     # the tagger's sample rate
SPLIT_SR = 44100   # Demucs's
HOP_S = 0.5        # one music score and one speech score per half second
CHUNK_S = 60.0     # the tagger reads this much at a time
DEMUCS_MODEL = "htdemucs"

# panns_inference reads its class list from ~/panns_data whatever we pass it, and fetches its
# files with wget (not on Windows), so they're fetched here first.
PANNS_DIR = Path.home() / "panns_data"
LABELS = ("class_labels_indices.csv",
          "http://storage.googleapis.com/us_audioset/youtube_corpus/v1/csv/class_labels_indices.csv")
SED = ("Cnn14_DecisionLevelMax.pth",
       "https://zenodo.org/record/3987831/files/Cnn14_DecisionLevelMax_mAP%3D0.385.pth?download=1")


def fetch_models() -> Path:
    """The tagger's class list and weights in ~/panns_data (about 330 MB, once)."""
    PANNS_DIR.mkdir(parents=True, exist_ok=True)
    for name, url in (LABELS, SED):
        dst = PANNS_DIR / name
        if dst.exists() and dst.stat().st_size > 0:
            continue
        tmp = dst.with_name(dst.name + ".part")
        with urllib.request.urlopen(url, timeout=60) as r, open(tmp, "wb") as f:
            while chunk := r.read(1 << 20):
                f.write(chunk)
        tmp.replace(dst)
    return PANNS_DIR


# A recording with dropped segments has timestamp jumps, and raw samples have no timestamps:
# without this every gap closes up and what follows plays early against stream time (as
# transcribe.extract_audio). async=1 fills each gap with silence; first_pts=0 starts the output
# where the seek put it. -t after it bounds the output, gaps included.
GAPS = ["-af", "aresample=async=1:first_pts=0"]


def _pcm(inp: list[str], sr: int, channels: int, data: bytes | None = None):
    """ffmpeg's decode of one input as int16 samples, shape (channels, n)."""
    import numpy as np

    raw = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", *inp, "-vn", "-f", "s16le",
                          "-ac", str(channels), "-ar", str(sr), "-"], input=data, check=True,
                         capture_output=True).stdout
    return np.frombuffer(raw, dtype=np.int16).reshape(-1, channels).T


def to_float(pcm):
    """int16 samples as float32 in [-1, 1)."""
    import numpy as np

    return pcm.astype(np.float32) / 32768.0


def decode_span(path: str, start: float, dur: float, sr: int, channels: int):
    """[start, start + dur) of a file's audio as int16 samples, shape (channels, n): exactly
    dur long (silence past the file's end), so pieces read one after another line up in time."""
    import numpy as np

    pcm = _pcm(["-ss", f"{start:.3f}", "-protocol_whitelist", "file", "-i", path, *GAPS, "-t", f"{dur:.3f}"],
               sr, channels)
    want = int(round(dur * sr))
    if pcm.shape[1] < want:
        pcm = np.pad(pcm, ((0, 0), (0, want - pcm.shape[1])))
    return pcm[:, :want]


def decode_bytes(data: bytes, sr: int, channels: int):
    """Encoded audio (opus, flac) handed over as bytes, decoded through a pipe: int16 (channels, n)."""
    return _pcm(["-protocol_whitelist", "pipe", "-i", "pipe:0"], sr, channels, data)


def encode_flac(samples, sr: int) -> bytes:
    """(channels, n) float samples as FLAC bytes."""
    import numpy as np

    pcm = (np.clip(samples, -1, 1) * 32767).astype(np.int16).T.tobytes()
    return subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "s16le", "-ar", str(sr),
                           "-ac", str(samples.shape[0]), "-protocol_whitelist", "pipe", "-i", "pipe:0",
                           "-c:a", "flac", "-f", "flac", "-"],
                          input=pcm, check=True, capture_output=True).stdout


class Tagger:
    def __init__(self, device: str):
        import csv

        import torch

        fetch_models()
        from panns_inference.models import Cnn14_DecisionLevelMax

        with open(PANNS_DIR / LABELS[0], encoding="utf-8") as f:
            names = [row[2] for row in list(csv.reader(f))[1:]]
        self.music, self.speech = names.index("Music"), names.index("Speech")
        self.device = device
        self.model = Cnn14_DecisionLevelMax(sample_rate=TAG_SR, window_size=1024, hop_size=320, mel_bins=64,
                                            fmin=50, fmax=14000, classes_num=len(names))
        # The checkpoint holds more than tensors (its iteration count), so not weights_only.
        state = torch.load(PANNS_DIR / SED[0], map_location=device, weights_only=False)
        self.model.load_state_dict(state["model"])
        self.model.to(device).eval()

    def scores(self, samples) -> tuple[list[float], list[float]]:
        """Music and speech scores (0-1), one per HOP_S, for mono 32 kHz samples (int16 or float).
        Read in CHUNK_S chunks, so pieces of a window a whole number of chunks long score the
        same as the window in one go."""
        import numpy as np
        import torch

        hop = int(HOP_S * TAG_SR)
        music: list[float] = []
        speech: list[float] = []
        step = int(CHUNK_S * TAG_SR)
        for a in range(0, len(samples), step):
            chunk = samples[a:a + step]
            if chunk.dtype == np.int16:
                chunk = to_float(chunk)
            if len(chunk) < hop:  # a scrap shorter than one hop: scored with the one before
                break
            with torch.no_grad():
                out = self.model(torch.from_numpy(np.ascontiguousarray(chunk))[None].to(self.device))
            frames = out["framewise_output"][0].float().cpu().numpy()   # (frames, classes), 100 a second
            per = len(frames) / (len(chunk) / TAG_SR) * HOP_S
            for i in range(len(chunk) // hop):
                block = frames[int(i * per):max(int(i * per) + 1, int((i + 1) * per))]
                music.append(round(float(block[:, self.music].mean()), 3))
                speech.append(round(float(block[:, self.speech].mean()), 3))
        return music, speech


class Splitter:
    def __init__(self, device: str):
        from demucs.pretrained import get_model

        self.device = device
        self.model = get_model(DEMUCS_MODEL).to(device).eval()

    def split(self, samples):
        """(voice, music) stems of (2, n) 44.1 kHz samples (int16 or float), each (2, n) float."""
        import numpy as np
        import torch
        from demucs.apply import apply_model

        wav = torch.from_numpy(to_float(samples) if samples.dtype == np.int16 else samples).float()
        ref = wav.mean(0)
        mean, std = ref.mean(), ref.std() + 1e-8
        with torch.no_grad():
            out = apply_model(self.model, ((wav - mean) / std)[None].to(self.device), split=True,
                              overlap=0.25, progress=False, device=self.device)[0]
        out = (out * std + mean).cpu().numpy()
        voice = self.model.sources.index("vocals")
        music = sum(out[i] for i in range(len(self.model.sources)) if i != voice)
        return out[voice], music


def _device() -> str:
    import torch

    return "cuda" if torch.cuda.is_available() else "cpu"


if modal is not None:
    def _bake() -> None:
        from demucs.pretrained import get_model

        fetch_models()
        get_model(DEMUCS_MODEL)

    image = (
        modal.Image.from_registry("nvidia/cuda:12.8.1-cudnn-runtime-ubuntu22.04", add_python="3.12")
        .apt_install("ffmpeg")
        .pip_install("torch==2.8.0", "torchaudio==2.8.0", index_url="https://download.pytorch.org/whl/cu128")
        .pip_install("panns-inference==0.1.1", "demucs==4.0.1", "numpy==2.5.4", "torch==2.8.0", "torchaudio==2.8.0")
        .env({"TORCH_HOME": "/models/torch", "HOME": "/models"})
        .run_function(_bake)
    )
    app = modal.App(APP_NAME, image=image)

    @app.cls(gpu=DEFAULT_GPU, timeout=3600, scaledown_window=30, max_containers=4)
    class Music:
        @modal.enter()
        def load(self) -> None:
            self.tagger: Tagger | None = None
            self.splitter: Splitter | None = None

        @modal.method()
        def tag(self, parts: list[bytes]) -> dict:
            """Music and speech scores for each window, its audio as opus bytes (32 kHz mono)."""
            import torch

            t0 = time.time()
            self.tagger = self.tagger or Tagger("cuda")
            t1, dec, out = time.time(), 0.0, []
            for data in parts:
                d0 = time.time()
                pcm = decode_bytes(data, TAG_SR, 1)[0]
                dec += time.time() - d0
                music, speech = self.tagger.scores(pcm)
                out.append({"music": music, "speech": speech})
            return {"hop_s": HOP_S, "parts": out, "gpu": torch.cuda.get_device_name(0),
                    "timings": {"load_s": round(t1 - t0, 1), "decode_s": round(dec, 1),
                                "tag_s": round(time.time() - t1 - dec, 1)}}

        @modal.method()
        def split(self, spans: dict[str, bytes]) -> dict:
            """{name: flac bytes of (voice, music)} for {name: flac bytes (44.1 kHz stereo)}."""
            import torch

            t0 = time.time()
            self.splitter = self.splitter or Splitter("cuda")
            out, audio_s = {}, 0.0
            for name, data in spans.items():
                samples = decode_bytes(data, SPLIT_SR, 2)
                audio_s += samples.shape[1] / SPLIT_SR
                voice, music = self.splitter.split(samples)
                out[name] = (encode_flac(voice, SPLIT_SR), encode_flac(music, SPLIT_SR))
            return {"stems": out, "dur": audio_s, "gpu": torch.cuda.get_device_name(0),
                    "timings": {"split_s": round(time.time() - t0, 1)}}
