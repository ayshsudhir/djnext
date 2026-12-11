"""A rekordbox XML file with one playlist and its hot cues, for the website's Download button.

rekordbox reads it under Preferences > Advanced > Database > rekordbox xml, and shows it in the sidebar's
"rekordbox xml" section, from where the playlist can be imported. Streamed SoundCloud tracks are written with
the same address rekordbox uses for them in its own library ("soundcloud:tracks:<id>"), so rekordbox can
match them with the tracks it already knows.

Hot cues are POSITION_MARK entries (Num 0-7 = pads A-H, Start in seconds).
"""
from __future__ import annotations

from typing import Dict, List, Optional, Sequence
from xml.sax.saxutils import quoteattr

from ..core.models import Track

PAD_NUM = {s: i for i, s in enumerate("ABCDEFGH")}
PAD_RGB = {"E": (40, 226, 20), "F": (230, 40, 40), "G": (48, 90, 255)}

_CAMELOT_TO_KEY = {
    "1A": "G#m", "2A": "D#m", "3A": "A#m", "4A": "Fm", "5A": "Cm", "6A": "Gm", "7A": "Dm", "8A": "Am",
    "9A": "Em", "10A": "Bm", "11A": "F#m", "12A": "C#m",
    "1B": "B", "2B": "F#", "3B": "C#", "4B": "G#", "5B": "D#", "6B": "A#", "7B": "F", "8B": "C",
    "9B": "G", "10B": "D", "11B": "A", "12B": "E",
}

LOCATION_STYLES = ("plain", "file")


def location(t: Track, style: str = "plain") -> str:
    """How the track is addressed. rekordbox keeps streamed SoundCloud tracks as 'soundcloud:tracks:<id>'."""
    sid = t.soundcloud_id
    if sid is None:
        return t.path
    if style == "file":
        return f"file://localhost/soundcloud:tracks:{sid}"
    return f"soundcloud:tracks:{sid}"


def _attr(**kv) -> str:
    return " ".join(f"{k}={quoteattr(str(v))}" for k, v in kv.items() if v is not None and v != "")


def playlist_xml(name: str, tracks: Sequence[Track], cues: Sequence, version: str = "",
                 style: str = "plain", extra_playlists: Optional[Dict[str, Sequence[Track]]] = None) -> str:
    """cues: CuePlan-like objects with content_id, slot, seconds, comment (from export.rekordbox_cues.plan_cues)."""
    playlists: Dict[str, Sequence[Track]] = {name: tracks, **(extra_playlists or {})}
    all_tracks: List[Track] = []
    seen = set()
    for ts in playlists.values():
        for t in ts:
            if t.id not in seen:
                seen.add(t.id)
                all_tracks.append(t)
    num = {t.id: i + 1 for i, t in enumerate(all_tracks)}
    by_track: Dict[str, list] = {}
    for c in cues:
        by_track.setdefault(c.content_id, []).append(c)

    out = ['<?xml version="1.0" encoding="UTF-8"?>', '<DJ_PLAYLISTS Version="1.0.0">',
           f"  <PRODUCT {_attr(Name='djnext', Version=version or '0', Company='djnext')}/>",
           f'  <COLLECTION Entries="{len(all_tracks)}">']
    for t in all_tracks:
        head = _attr(TrackID=num[t.id], Name=t.title, Artist=t.artist, Genre=t.genre,
                     TotalTime=int(round(t.duration or 0)), AverageBpm=f"{t.bpm:.2f}" if t.bpm else None,
                     Tonality=_CAMELOT_TO_KEY.get(t.key or ""), Location=location(t, style))
        marks = sorted(by_track.get(t.id, []), key=lambda c: c.slot)
        if not marks:
            out.append(f"    <TRACK {head}/>")
            continue
        out.append(f"    <TRACK {head}>")
        for c in marks:
            r, g, b = PAD_RGB.get(c.slot, (255, 140, 0))
            out.append("      <POSITION_MARK " + _attr(Name=c.comment, Type=0, Start=f"{max(0.0, c.seconds):.3f}",
                                                       Num=PAD_NUM.get(c.slot, -1), Red=r, Green=g, Blue=b) + "/>")
        out.append("    </TRACK>")
    out.append("  </COLLECTION>")
    out.append("  <PLAYLISTS>")
    out.append(f'    <NODE Type="0" Name="ROOT" Count="1">')
    out.append(f"      <NODE {_attr(Type=0, Name='djnext', Count=len(playlists))}>")
    for pname, ts in playlists.items():
        out.append(f"        <NODE {_attr(Name=pname, Type=1, KeyType=0, Entries=len(ts))}>")
        out.extend(f'          <TRACK Key="{num[t.id]}"/>' for t in ts)
        out.append("        </NODE>")
    out.append("      </NODE>")
    out.append("    </NODE>")
    out.append("  </PLAYLISTS>")
    out.append("</DJ_PLAYLISTS>")
    return "\n".join(out) + "\n"
