"""Slur bleeping: find listed words in the WhisperX word timings, cover them in the audio
with a tone (or silence), and mask them in captions and text. The audio itself is
changed by clippa/audioedit.py, which the music check (#396) feeds too.

Patterns in [bleep] patterns are regexes matched against whole words, lowercased with
punctuation stripped ("Retarded," -> "retarded"), so a stem pattern like
"retard(s|ed)?" catches its forms without hitting longer, innocent words.
"""

from __future__ import annotations

import re

from .audioedit import Edit, Tone

PUNCT = re.compile(r"[^\w'*@$-]+")


class Bleeper:
    def __init__(self, bc: dict):
        self.mode = bc["mode"]
        self.pad = bc["pad_s"]
        self.freq = bc["tone_hz"]
        self.level = bc["tone_level"]
        # Slurs always; swearing too when [bleep] profanity is on.
        pats = list(bc["patterns"]) + (list(bc.get("profanity_patterns") or [])
                                       if bc.get("profanity") else [])
        self.rx = re.compile("|".join(f"(?:{p})" for p in pats), re.IGNORECASE) if pats else None
        self.patterns = pats

    @property
    def policy(self) -> dict | None:
        """What a cut's audio depends on (None when off): a pick cut under another one is redone."""
        if not self.on:
            return None
        return {"mode": self.mode, "pad_s": self.pad, "tone_hz": self.freq, "tone_level": self.level,
                "patterns": self.patterns}

    @property
    def on(self) -> bool:
        return self.mode in ("bleep", "mute") and self.rx is not None

    def hit(self, word: str) -> bool:
        # Curly apostrophe to straight first, so PUNCT keeps it for the possessive strip.
        token = re.sub(r"'s$", "", PUNCT.sub("", word.replace("’", "'")).strip("'-").lower())
        return bool(self.rx and token and self.rx.fullmatch(token))

    def mask(self, text: str) -> str:
        """Mask listed words in free text: first letter kept, rest starred."""
        if not self.rx:
            return text

        def sub(m: re.Match) -> str:
            w = m.group(0)
            return w[0] + "*" * (len(w) - 1) if self.hit(w) else w

        return re.sub(r"[\w'@$*-]+", sub, text)

    def intervals(self, words: list[dict], a: float, b: float, t0: float) -> list[tuple]:
        """Spans to cover for source range [a, b), on a timeline where source time t0 is 0
        (the point ffmpeg seeks to, which is what its filters see as t=0)."""
        spans = [(max(w["start"] - self.pad, t0) - t0, w["end"] + self.pad - t0)
                 for w in words if w["end"] + self.pad > a and w["start"] < b and self.hit(w["word"])]
        spans = [(s, e) for s, e in spans if e > s]  # a word ending before the cut point
        merged: list[list[float]] = []
        for s, e in sorted(spans):
            if merged and s <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        return [tuple(x) for x in merged]

    @property
    def tone(self) -> Tone:
        return Tone(self.freq, self.level)

    def edits(self, spans: list[tuple]) -> list[Edit]:
        """intervals' spans as audio edits, in this bleeper's mode."""
        return [Edit(s, e, self.mode, "bleep") for s, e in spans]
