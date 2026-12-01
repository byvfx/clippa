"""One audio-edit layer for a cut: stretches of a clip's sound to change, from any stage that
asks (bleep, and the music check's fixes, #396), turned into one ffmpeg filtergraph.

An Edit is a stretch [start, end) on the filter's clock, where 0 is the point ffmpeg seeks
the input to (what its filters see as t=0), and what to do there:

- `bleep`: the speech goes silent and a tone plays over it ([bleep] mode = "bleep");
- `mute`: the speech goes silent ([bleep] mode = "mute"; a music fix);
- `erase`: the stretch's voice stem (Demucs, `clippa music`) plays instead of the sound, so the
  music goes and the voices stay. Each stem is an input of its own (1, 2, ...: stem_inputs gives
  them in order), placed on the clock and faded in and out over a few ms.

The source runs through volume@src (off where an erase is), the stems are mixed in after it,
and volume@dry (off where a bleep or mute is) comes after both, so a bleep inside an erased
stretch silences the stem too.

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

ACTIONS = ("bleep", "mute", "erase")
FADE_S = 0.02   # an erase's stem fades in and out over this (a quarter of a shorter stretch)


@dataclass(frozen=True)
class Edit:
    start: float
    end: float
    action: str
    source: str  # the stage that asked (bleep, music): what a count or a note says it was for
    stem: str = ""          # erase: the voice stem's file
    stem_at: float = 0.0    # erase: where the stem's first sample falls on the filter's clock

    def __post_init__(self):
        if self.action not in ACTIONS:
            raise ClipperError(f"unknown audio edit {self.action!r} (one of {', '.join(ACTIONS)})")
        if self.action == "erase" and not self.stem:
            raise ClipperError("an erase edit needs a voice stem")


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


def erases(edits: list[Edit]) -> list[Edit]:
    """The erase edits, in input order (the first one's stem is input 1)."""
    return [e for e in edits if e.action == "erase" and e.end > e.start]


def stem_inputs(edits: list[Edit]) -> list[str]:
    """The files the graph reads after the source (input 0), in order: one stem per erase."""
    return [e.stem for e in erases(edits)]


def filter_script(edits: list[Edit], duration: float, path: Path, tone: Tone | None = None) -> Path:
    """Write the filtergraph (input 0:a, then stem_inputs' -> [aout]) to path and its stretches
    to <path>.cmd. duration: the input's length from the seek point (the tone's source runs a
    second past it). tone: the bleep's pitch and level, needed when any edit is a bleep."""
    stretches = flatten(edits)
    beeps = any("bleep" in acts for _, _, acts in stretches)
    if beeps and tone is None:
        raise ClipperError("a bleep edit needs a tone")
    cmds = []
    for s, e, acts in stretches:
        steps = []
        if acts & {"bleep", "mute"}:   # both silence the speech
            steps += ["[enter] volume@dry volume 0", "[leave] volume@dry volume 1"]
        if "bleep" in acts:
            steps += [f"[enter] volume@tone volume {tone.level}", "[leave] volume@tone volume 0"]
        if "erase" in acts:
            steps += ["[enter] volume@src volume 0", "[leave] volume@src volume 1"]
        cmds.append(f"{s:.3f}-{e:.3f} " + ", ".join(steps) + ";")
    cmd = path.with_suffix(".cmd")
    cmd.write_text("\n".join(cmds) + "\n", encoding="utf-8")
    esc = cmd.resolve().as_posix().replace(":", "\\:")  # filtergraph-escaped (C\:/...)
    stems = erases(edits)
    if not stems:   # the graph bleep has always written
        graph = f"[0:a]asendcmd=f='{esc}',volume@dry=1"
    else:
        graph = f"[0:a]asendcmd=f='{esc}',volume@src=1[src];"
        for i, e in enumerate(stems, 1):
            n = e.end - e.start
            fade = min(FADE_S, n / 4)
            graph += (f"[{i}:a]atrim=start={e.start - e.stem_at:.3f}:duration={n:.3f},asetpts=PTS-STARTPTS,"
                      f"aresample=48000,aformat=channel_layouts=stereo,afade=t=in:d={fade:.3f},"
                      f"afade=t=out:st={n - fade:.3f}:d={fade:.3f},"
                      f"adelay=delays={round(e.start * 48000)}S:all=1[v{i}];")
        graph += ("[src]" + "".join(f"[v{i}]" for i in range(1, len(stems) + 1))
                  + f"amix=inputs={len(stems) + 1}:normalize=0:duration=first,volume@dry=1")
    if beeps:
        graph += (f"[dry];sine=frequency={tone.hz}:sample_rate=48000:duration={duration + 1:.3f},"
                  f"aformat=channel_layouts=stereo,volume@tone=0[tone];"
                  f"[dry][tone]amix=inputs=2:normalize=0:duration=first[aout]")
    else:
        graph += "[aout]"
    path.write_text(graph, encoding="utf-8")
    return path
