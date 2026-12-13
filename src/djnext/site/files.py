"""Which liked track is this song file? From the file's name only, the way stores and download pages name them:

  Beatport     "Beltran - Smack Yo (Extended Mix).wav"
  Bandcamp     "Beltran - Smack Yo EP - 01 Smack Yo.flac"
  downloads    "01. Beltran - Smack Yo [FREE DOWNLOAD].mp3", "Smack_Yo_Beltran.mp3"

The title's words must all be in the name, and an artist (or the remixer) too, as for DJ tracklists. When a
name fits more than one like (the original and a remix), the version named in the file decides; when it still
can't tell, the page asks. Two uploads of the same song (an artist's and a label's) go to the first one in
`likes`, so the caller puts the ones djnext has heard first.
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional, Sequence, Tuple

from ..core import names

AUDIO = (".mp3", ".wav", ".aif", ".aiff", ".flac", ".m4a", ".ogg")
_TRACK_NO = re.compile(r"^\s*(?:\d{1,3}\s*[-.)]\s*|\d{2}\s+)")
_ALBUM_TRACK = re.compile(r"^.* - (?:\d{1,3}\s*[-.]?\s*)?(?P<title>[^-]+)$")  # Bandcamp: "Album - 01 Title"
_REMIX = re.compile(r"\b(remix|rework|bootleg|edit|flip|refix|vip)\b", re.IGNORECASE)


def _split(file_name: str) -> Tuple[str, str]:
    stem = re.sub(r"\.[A-Za-z0-9]{2,4}$", "", file_name.strip())
    stem = stem.replace("_", " ").strip()
    stem = _TRACK_NO.sub("", stem)
    line = names.clean_line(stem)
    if not line:
        return "", stem
    artist, title = line
    m = _ALBUM_TRACK.match(title)
    if m:
        title = _TRACK_NO.sub("", m.group("title")).strip() or title
    return artist, title


def match(file_names: Sequence[str], likes: Sequence[Tuple[str, str, str]]) -> Dict[str, Optional[str]]:
    """{file name: liked track id, or None}. likes: (id, artist, title) as shown on the page."""
    parsed = [(sid, names.parse(artist, title)) for sid, artist, title in likes]
    out: Dict[str, Optional[str]] = {}
    for fn in file_names:
        artist, title = _split(fn)
        every = set(names.words(f"{artist} {title}"))
        remix_named = bool(_REMIX.search(title))
        scored: List[Tuple[float, int, str, names.Name]] = []
        for i, (sid, n) in enumerate(parsed):
            if not n.title:
                continue
            ok = names.matches(n, artist, title)
            if not ok and not artist:  # "Smack Yo.mp3": the title alone, if it's the whole name
                ok = set(n.title) == set(names.words(re.sub(r"[(\[].*?[)\]]", "", title)))
            if not ok:
                continue
            score = len(n.title)
            if n.version:
                if not set(n.version) <= every:
                    continue  # a remix, and the file doesn't name that remixer: another version
                score += 3
            elif remix_named:
                score -= 2
            scored.append((score, i, sid, n))
        scored.sort(key=lambda x: (-x[0], x[1]))
        top = [x for x in scored if scored and x[0] == scored[0][0]]
        same_song = len({(x[3].title, x[3].main_artist, x[3].version) for x in top}) == 1
        out[fn] = top[0][2] if top and same_song else None
    return out
