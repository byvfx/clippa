"""One audio-edit layer for a cut: stretches of a clip's sound to change, from any stage that
asks (bleep today; the music check, #396, next), turned into one ffmpeg filtergraph.

An Edit is a stretch [start, end) on the filter's clock, where 0 is the point ffmpeg seeks
the input to (what its filters see as t=0), and what to do there:

- `bleep`: the speech goes silent and a tone plays over it ([bleep] mode = "bleep");
- `mute`: the speech goes silent ([bleep] mode = "mute").

Edits from different stages may overlap. They are flattened first into stretches that
don't, each doing everything asked of it (a bleep inside a muted stretch still beeps), since
asendcmd's [leave] of one stretch would otherwise switch the sound back on inside another.

The graph reads input 0:a and writes [aout]. The stretches go in a command file (<path>.cmd)
that asendcmd plays: one big between()+... expression instead breaks ffmpeg's parser past a
few dozen spans, and the graph stays one short line, which the NAS image's ffmpeg 5.1 needs
inline (it lacks -/filter_complex <file>).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .errors import ClipperError

ACTIONS = ("bleep", "mute")


@dataclass(frozen=True)
class Edit:
    start: float
    end: float
    action: str
    source: str  # the stage that asked (bleep, music): what a count or a note says it was for

    def __post_init__(self):
        if self.action not in ACTIONS:
            raise ClipperError(f"unknown audio edit {self.action!r} (one of {', '.join(ACTIONS)})")


@dataclass(frozen=True)
class Tone:
    hz: float
    level: float


def flatten(edits: list[Edit]) -> list[tuple[float, float, frozenset[str]]]:
    """Non-overlapping stretches, in time order, each with the set of actions over it.
    Neighbours doing the same are joined; a stretch with nothing to do is dropped."""
    cuts = sorted({t for e in edits if e.end > e.start for t in (e.start, e.end)})
    out: list[tuple[float, float, frozenset[str]]] = []
    for s, e in zip(cuts, cuts[1:]):
        acts = frozenset(x.action for x in edits if x.start <= s and x.end >= e and x.end > x.start)
        if not acts:
            continue
        if out and out[-1][1] == s and out[-1][2] == acts:
            out[-1] = (out[-1][0], e, acts)
        else:
            out.append((s, e, acts))
    return out


def filter_script(edits: list[Edit], duration: float, path: Path, tone: Tone | None = None) -> Path:
    """Write the filtergraph (input 0:a -> [aout]) to path and its stretches to <path>.cmd.
    duration: the input's length from the seek point (the tone's source runs a second past
    it). tone: the bleep's pitch and level, needed when any edit is a bleep."""
    stretches = flatten(edits)
    beeps = any("bleep" in acts for _, _, acts in stretches)
    if beeps and tone is None:
        raise ClipperError("a bleep edit needs a tone")
    cmds = []
    for s, e, acts in stretches:
        steps = ["[enter] volume@dry volume 0", "[leave] volume@dry volume 1"]  # both mute the speech
        if "bleep" in acts:
            steps += [f"[enter] volume@tone volume {tone.level}", "[leave] volume@tone volume 0"]
        cmds.append(f"{s:.3f}-{e:.3f} " + ", ".join(steps) + ";")
    cmd = path.with_suffix(".cmd")
    cmd.write_text("\n".join(cmds) + "\n", encoding="utf-8")
    esc = cmd.resolve().as_posix().replace(":", "\\:")  # filtergraph-escaped (C\:/...)
    graph = f"[0:a]asendcmd=f='{esc}',volume@dry=1"
    if beeps:
        graph += (f"[dry];sine=frequency={tone.hz}:sample_rate=48000:duration={duration + 1:.3f},"
                  f"aformat=channel_layouts=stereo,volume@tone=0[tone];"
                  f"[dry][tone]amix=inputs=2:normalize=0:duration=first[aout]")
    else:
        graph += "[aout]"
    path.write_text(graph, encoding="utf-8")
    return path
