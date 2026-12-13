"""Hot cues for the mix points, so you see them on the waveform and can hit them on your controller's pads
(export/traktor_nml.py puts E, F and G on Traktor's hot cues 5, 6 and 7).

  E  "djnext IN"        on the incoming track: where to cue it
  F  "djnext SWAP"      on the incoming track: its drop, swap the basses here
  G  "djnext NEXT > ..."  on the outgoing track: press play on the next track here
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Sequence

from ..config import Config
from ..core.mix_advice import advise
from ..core.mix_points import plan as plan_points
from ..core.models import Track

TAG = "djnext"


@dataclass
class CuePlan:
    content_id: str
    slot: str
    seconds: float
    comment: str
    track_label: str = ""


def _short(t: Track, n: int = 28) -> str:
    s = t.title or t.label
    return s if len(s) <= n else s[: n - 1] + "…"


def plan_cues(tracks: Sequence[Track], cfg: Config) -> List[CuePlan]:
    cues: List[CuePlan] = []
    for a, b in zip(tracks, tracks[1:]):
        technique = advise(a, b, cfg).technique
        mp = plan_points(a, b, technique, cfg)
        if mp is None:
            continue
        verb = "ECHO OUT, then" if technique == "echo_out" else "start"
        cues.append(CuePlan(a.id, "G", mp.play_b_at_s, f"{TAG} NEXT > {verb} {_short(b)}", a.label))
        cues.append(CuePlan(b.id, "E", mp.cue_b_s, f"{TAG} IN (play on A's {mp.play_b_at_s // 60:.0f}:"
                                                   f"{mp.play_b_at_s % 60:02.0f})", b.label))
        if mp.blend_bars > 0 and mp.swap_at_b_s - mp.cue_b_s > 1:
            what = "swap the bass here" if technique != "wash_out" else "B takes over"
            cues.append(CuePlan(b.id, "F", mp.swap_at_b_s, f"{TAG} SWAP: {what}", b.label))
    return cues
