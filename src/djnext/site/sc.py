"""SoundCloud for the website: a profile's likes, each track's details, and the stream to listen to once.

All public: the likes page anyone can open, and the track pages. Text through yt-dlp; audio only into a
temporary folder that's deleted right after listening.
"""
from __future__ import annotations

import re
from typing import List, Optional

from ..ingest.soundcloud import _entry_track

MAX_LIKES = 500  # newest first; plenty for a few hours of sets, and keeps one visitor from filling the queue
_USER_RE = re.compile(r"^[a-z0-9_-]{2,64}$", re.IGNORECASE)


class Protected(Exception):
    """The label copy-protects this track (DRM): djnext can't listen to it."""


def user_from_link(raw: str) -> Optional[str]:
    """'https://soundcloud.com/some-one/likes?x' or 'some-one' -> 'some-one' (None if it can't be a profile)."""
    s = (raw or "").strip()
    if "soundcloud.com/" in s:
        s = s.split("soundcloud.com/", 1)[1]
    s = s.split("?")[0].split("#")[0].strip("/").split("/")[0]
    return s if _USER_RE.match(s) else None


def _ydl(**extra):
    import yt_dlp

    return yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "noprogress": True, "socket_timeout": 20,
                             "retries": 2, **extra})


def likes(user: str, limit: int = MAX_LIKES) -> List[dict]:
    """The profile's liked tracks, newest first: [{id, title, url}]. Raises if the profile doesn't exist."""
    with _ydl(extract_flat="in_playlist", skip_download=True, playlistend=limit) as y:
        info = y.extract_info(f"https://soundcloud.com/{user}/likes", download=False) or {}
    out, seen = [], set()
    for e in info.get("entries") or []:
        t = _entry_track(e)
        if t and t["id"] not in seen:
            seen.add(t["id"])
            out.append({"id": t["id"], "title": t["title"], "url": t["url"]})
    return out[:limit]


def details(sid: str) -> dict:
    """What SoundCloud says about one track (text only)."""
    try:
        with _ydl(skip_download=True, ignore_no_formats_error=True) as y:
            info = y.extract_info(f"https://api.soundcloud.com/tracks/{sid}", download=False, process=False) or {}
    except Exception as e:
        if "DRM" in str(e):
            raise Protected(str(e)) from e
        raise
    return {"title": info.get("title") or "", "artist": info.get("uploader") or "", "genre": info.get("genre") or "",
            "duration": float(info.get("duration") or 0), "plays": int(info.get("view_count") or 0),
            "likes": int(info.get("like_count") or 0), "uploaded": int(info.get("timestamp") or 0),
            "url": info.get("webpage_url") or ""}


def stream(sid: str, folder: str) -> str:
    """Stream one track into `folder` (a temporary folder the caller deletes straight after)."""
    from ..ingest.listen import stream as _stream

    try:
        return _stream(sid, folder)
    except Exception as e:
        if "DRM" in str(e):
            raise Protected(str(e)) from e
        raise
