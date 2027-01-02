"""Audio fingerprints for the song library (#396 step 4): find a known stretch of music again,
under talk and in another stream.

Landmarks, as Shazam and audfprint do it: the loudest points of a spectrogram (peaks), paired
with a few later peaks near them in pitch; each pair is a hash of (pitch, pitch step, time
step) at the first peak's time. A song played again gives many of the same hashes at one
steady offset; talk over it adds hashes that line up with nothing. So a match is a count of
hashes agreeing on one offset, and the offset says where in the reference the query is.

Pure numpy and scipy, on the CPU: a minute of audio is a fraction of a second. VERSION
changes whenever the hashes would, so a library's cached prints are made again.

Tuned 2026-11-30 on the 37 music claims of the 11-23 Studio read: Free Bird from one stream
against Free Bird from another scores 26 to 300, two different songs at most 9, and the test
stream's two claimed Free Bird stretches (under talk, read from the stream) 88 and 52 against
references from other streams. Hence [music] match_min = 20.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np

from . import media

VERSION = 1
SR = 11025          # the audio is read at this rate, mono
N_FFT = 512         # ~46 ms frames
HOP = 256           # ~23 ms steps: FPS frames a second
FPS = SR / HOP
PEAK_T, PEAK_F = 15, 21   # a peak is the loudest point in this many frames x bins around it
DENSITY = 30        # peaks kept a second, at most: the loudest
FAN_OUT = 8         # each peak is paired with this many later ones
MAX_DT = 63         # frames: how far ahead a pair reaches (~1.5 s)
MAX_DF = 31         # bins: how far in pitch
ALIGN = 1           # frames: offsets this close count as one


def decode(path: Path, start: float = 0.0, dur: float | None = None) -> np.ndarray:
    """Mono float32 samples at SR from any file ffmpeg reads (start/dur in seconds)."""
    length = [] if dur is None else ["-t", f"{dur:.3f}"]
    raw = media.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", f"{max(0.0, start):.3f}",
                     "-protocol_whitelist", "file", "-i", str(path), "-vn", "-af", "aresample=async=1:first_pts=0",
                     *length, "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"], f"read {path.name}",
                    capture_output=True).stdout
    return np.frombuffer(raw, dtype=np.float32)


def spectrogram(x: np.ndarray) -> np.ndarray:
    """Log magnitude, (frames, N_FFT // 2) bins, each bin's median taken off (a hum or a
    steady bass doesn't fill the peaks)."""
    if len(x) < N_FFT:
        return np.zeros((0, N_FFT // 2), dtype=np.float32)
    n = 1 + (len(x) - N_FFT) // HOP
    frames = np.lib.stride_tricks.as_strided(x, shape=(n, N_FFT), strides=(x.strides[0] * HOP, x.strides[0]))
    mag = np.abs(np.fft.rfft(frames * np.hanning(N_FFT).astype(np.float32), axis=1))[:, : N_FFT // 2]
    floor = max(float(mag.max()) * 1e-5, 1e-9)
    s = np.log(np.maximum(mag, floor))
    return (s - np.median(s, axis=0)).astype(np.float32)


def peaks(s: np.ndarray) -> np.ndarray:
    """(frame, bin) of the spectrogram's landmarks, in time order: local maxima above the
    floor, at most DENSITY a second (the loudest in each second)."""
    from scipy.ndimage import maximum_filter

    if not len(s):
        return np.zeros((0, 2), dtype=np.int32)
    local = (s == maximum_filter(s, size=(PEAK_T, PEAK_F), mode="constant", cval=-np.inf)) & (s > 1.0)
    t, f = np.nonzero(local)
    v = s[t, f]
    keep = []
    sec = (t // FPS).astype(np.int64)
    for k in np.unique(sec):
        idx = np.nonzero(sec == k)[0]
        keep.append(idx[np.argsort(-v[idx])[:DENSITY]])
    if not keep:
        return np.zeros((0, 2), dtype=np.int32)
    idx = np.sort(np.concatenate(keep))
    order = np.lexsort((f[idx], t[idx]))
    return np.stack([t[idx][order], f[idx][order]], axis=1).astype(np.int32)


def hashes(pk: np.ndarray) -> np.ndarray:
    """(hash, frame) pairs, unique: each peak with the next FAN_OUT within MAX_DT frames and
    MAX_DF bins. hash = bin (8 bits) | bin step (6) | frame step (6)."""
    out = []
    n = len(pk)
    for i in range(n):
        t1, f1 = pk[i]
        found = 0
        for j in range(i + 1, n):
            t2, f2 = pk[j]
            dt = t2 - t1
            if dt > MAX_DT:
                break
            if dt < 1 or abs(f2 - f1) > MAX_DF:
                continue
            h = ((int(f1) & 255) << 12) | ((int(f2 - f1) & 63) << 6) | (int(dt) & 63)
            out.append((h, int(t1)))
            found += 1
            if found == FAN_OUT:
                break
    if not out:
        return np.zeros((0, 2), dtype=np.int32)
    return np.unique(np.array(out, dtype=np.int32), axis=0)


def prints(x: np.ndarray) -> np.ndarray:
    """Samples -> (hash, frame) pairs."""
    return hashes(peaks(spectrogram(x)))


@dataclass
class Match:
    ref: int            # index into the Index's refs
    score: int          # hashes agreeing on the offset
    offset_s: float     # where the query's start is in the reference (negative: before it)
    start_s: float      # the matched stretch, in the query's own time
    end_s: float


class Index:
    """Every reference's prints in one sorted table, to look a query up against all at once."""

    def __init__(self, refs: list[np.ndarray]):
        self.n = len(refs)
        if refs and any(len(r) for r in refs):
            h = np.concatenate([r[:, 0] for r in refs])
            t = np.concatenate([r[:, 1] for r in refs])
            ref = np.concatenate([np.full(len(r), i, dtype=np.int32) for i, r in enumerate(refs)])
        else:
            h = t = ref = np.zeros(0, dtype=np.int32)
        order = np.argsort(h, kind="stable")
        self.h, self.t, self.ref = h[order], t[order], ref[order]

    def match(self, query: np.ndarray, min_score: int) -> list[Match]:
        """The references the query's prints line up with, best first, each scoring at least
        min_score hashes on one offset (ALIGN frames either side counted with it)."""
        if not len(query) or not len(self.h):
            return []
        qh, qt = query[:, 0], query[:, 1]
        lo = np.searchsorted(self.h, qh, "left")
        n = np.searchsorted(self.h, qh, "right") - lo
        has = n > 0
        if not has.any():
            return []
        qi = np.repeat(np.nonzero(has)[0], n[has])
        first = np.repeat(lo[has], n[has])
        within = np.arange(len(qi)) - np.repeat(np.cumsum(n[has]) - n[has], n[has])
        ri = first + within
        ref, off = self.ref[ri].astype(np.int64), (self.t[ri] - qt[qi]).astype(np.int64)
        out = []
        for r in np.unique(ref):
            sel = ref == r
            o = off[sel]
            vals, counts = np.unique(o, return_counts=True)
            near = {int(v): int(c) for v, c in zip(vals, counts)}
            best_v, best = None, 0
            for v in near:
                c = sum(near.get(v + d, 0) for d in range(-ALIGN, ALIGN + 1))
                if c > best or (c == best and best_v is not None and near[v] > near[best_v]):
                    best_v, best = v, c
            if best < min_score:
                continue
            at = qt[qi[sel]][np.abs(o - best_v) <= ALIGN]
            out.append(Match(int(r), best, round(best_v / FPS, 2), round(float(at.min()) / FPS, 2),
                             round(float(at.max()) / FPS, 2)))
        return sorted(out, key=lambda m: -m.score)
