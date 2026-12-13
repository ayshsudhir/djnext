"""A Traktor playlist file (.nml): the playlist's songs on the pendrive, their beat grid and djnext's hot cues.

Import it in Traktor: right-click Playlists > Import Playlist, and pick the file on the pendrive.

Traktor finds a song by the drive it's on (VOLUME: the pendrive's name, e.g. "PENDRIVE") and the folders inside
that drive, written "/:djnext/:Tracks/:". The playlist's PRIMARYKEY is the same three joined:
"PENDRIVE/:djnext/:Tracks/:Song.mp3".

Cues are CUE_V2 entries, START in milliseconds:
  TYPE 4  grid marker, on the first downbeat (hot cue 1, as Traktor's own analysis does it)
  TYPE 3  load marker: a song loads at the point to cue it in
  TYPE 0  hot cues, HOTCUE 0-7 = buttons 1-8: djnext's IN (5), SWAP (6) and NEXT (7)
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Sequence, Tuple
from xml.sax.saxutils import escape

from ..core.models import Track

HOTCUE = {"B": 1, "C": 2, "D": 3, "E": 4, "F": 5, "G": 6, "H": 7}  # 0 is the grid marker
TYPE_CUE, TYPE_LOAD, TYPE_GRID = 0, 3, 4

# Traktor's key numbers: 0-11 are the major keys from C up, 12-23 the minor keys from C up
TRAKTOR_KEY = {
    "8B": 0, "3B": 1, "10B": 2, "5B": 3, "12B": 4, "7B": 5, "2B": 6, "9B": 7, "4B": 8, "11B": 9, "6B": 10, "1B": 11,
    "5A": 12, "12A": 13, "7A": 14, "2A": 15, "9A": 16, "4A": 17, "11A": 18, "6A": 19, "1A": 20, "8A": 21,
    "3A": 22, "10A": 23,
}


@dataclass
class SongFile:
    path: str  # inside the pendrive, with "/" between folders: "djnext/Tracks/Artist - Title.mp3"
    size: int = 0  # bytes
    first_downbeat: float = 0.0  # seconds: where the grid marker goes


_BAD = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _a(value) -> str:
    return '"' + escape(_BAD.sub("", str(value)), {'"': "&quot;"}) + '"'


def _attrs(**kv) -> str:
    return " ".join(f"{k}={_a(v)}" for k, v in kv.items() if v is not None)


def location(volume: str, path: str) -> Tuple[str, str]:
    """('/:djnext/:Tracks/:', 'Song.mp3') for 'djnext/Tracks/Song.mp3'."""
    parts = [p for p in path.split("/") if p]
    folders = parts[:-1]
    return "/:" + "".join(f"{f}/:" for f in folders), parts[-1] if parts else ""


def primary_key(volume: str, path: str) -> str:
    folder, name = location(volume, path)
    return f"{volume}{folder}{name}"


def safe_path(path: str) -> bool:
    """A path inside the pendrive that the page wrote: relative, no '..', no Traktor separators."""
    parts = (path or "").split("/")
    return (bool(path) and not path.startswith("/") and "\\" not in path and ":" not in path
            and all(p and p not in (".", "..") for p in parts))


def playlist_nml(name: str, tracks: Sequence[Track], files: Dict[str, SongFile], cues: Sequence,
                 volume: str) -> str:
    """tracks: in playlist order, each with a file in `files` (by track id). cues: CuePlan-like objects
    (content_id, slot, seconds, comment) from export.rekordbox_cues.plan_cues."""
    now = datetime.now()
    date = f"{now.year}/{now.month}/{now.day}"
    secs = now.hour * 3600 + now.minute * 60 + now.second
    by_track: Dict[str, List] = {}
    for c in cues:
        by_track.setdefault(c.content_id, []).append(c)

    out = ['<?xml version="1.0" encoding="UTF-8" standalone="no" ?>',
           '<NML VERSION="19">',
           '<HEAD COMPANY="www.native-instruments.com" PROGRAM="Traktor"></HEAD>',
           "<MUSICFOLDERS></MUSICFOLDERS>",
           f'<COLLECTION ENTRIES="{len(tracks)}">']
    for t in tracks:
        f = files[t.id]
        folder, fname = location(volume, f.path)
        out.append(f"<ENTRY {_attrs(MODIFIED_DATE=date, MODIFIED_TIME=secs, TITLE=t.title, ARTIST=t.artist)}>")
        out.append(f"<LOCATION {_attrs(DIR=folder, FILE=fname, VOLUME=volume)}></LOCATION>")
        out.append('<MODIFICATION_INFO AUTHOR_TYPE="user"></MODIFICATION_INFO>')
        dur = float(t.duration or 0)
        info = {"GENRE": t.genre or None, "COMMENT": t.comments or None, "KEY": t.key if t.key in TRAKTOR_KEY else None,
                "PLAYTIME": int(round(dur)) if dur else None, "PLAYTIME_FLOAT": f"{dur:.6f}" if dur else None,
                "IMPORT_DATE": date, "FILESIZE": max(1, f.size // 1024) if f.size else None,
                "BITRATE": int(f.size * 8 / dur) if f.size and dur else None}
        out.append(f"<INFO {_attrs(**info)}></INFO>")
        if t.bpm:
            out.append(f'<TEMPO BPM="{t.bpm:.6f}" BPM_QUALITY="100.000000"></TEMPO>')
        if t.key in TRAKTOR_KEY:
            out.append(f'<MUSICAL_KEY VALUE="{TRAKTOR_KEY[t.key]}"></MUSICAL_KEY>')
        marks = [("AutoGrid", TYPE_GRID, f.first_downbeat, 0)]
        mine = sorted(by_track.get(t.id, []), key=lambda c: c.slot)
        cue_in = next((c for c in mine if c.slot == "E"), None)
        if cue_in is not None:
            marks.append(("djnext load", TYPE_LOAD, cue_in.seconds, -1))
        marks += [(c.comment, TYPE_CUE, c.seconds, HOTCUE.get(c.slot, -1)) for c in mine]
        for label, kind, at, hot in marks:
            out.append("<CUE_V2 " + _attrs(NAME=label, DISPL_ORDER=0, TYPE=kind, START=f"{max(0.0, at) * 1000:.6f}",
                                           LEN="0.000000", REPEATS=-1, HOTCUE=hot) + "></CUE_V2>")
        out.append("</ENTRY>")
    out.append("</COLLECTION>")
    out.append('<SETS ENTRIES="0"></SETS>')
    out.append('<PLAYLISTS><NODE TYPE="FOLDER" NAME="$ROOT"><SUBNODES COUNT="1">')
    out.append(f"<NODE {_attrs(TYPE='PLAYLIST', NAME=name)}>")
    out.append(f"<PLAYLIST {_attrs(ENTRIES=len(tracks), TYPE='LIST', UUID=uuid.uuid4().hex)}>")
    for t in tracks:
        out.append(f"<ENTRY><PRIMARYKEY {_attrs(TYPE='TRACK', KEY=primary_key(volume, files[t.id].path))}>"
                   "</PRIMARYKEY></ENTRY>")
    out.append("</PLAYLIST></NODE>")
    out.append("</SUBNODES></NODE></PLAYLISTS>")
    out.append("<INDEXING></INDEXING>")
    out.append("</NML>")
    return "\n".join(out) + "\n"
