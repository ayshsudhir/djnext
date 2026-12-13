"""SoundCloud for the website: a profile's likes, each track's details, and the stream to listen to once.

All public: the likes page anyone can open, and the track pages. Text through yt-dlp; audio only into a
temporary folder that's deleted right after listening.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Dict, Iterable, List, Optional
from urllib.parse import quote, urlparse

MAX_LIKES = 500  # newest first; plenty for a few hours of sets, and keeps one visitor from filling the queue
_USER_RE = re.compile(r"^[a-z0-9_-]{2,64}$", re.IGNORECASE)
_TRACK_ID_RE = re.compile(r"/tracks/(\d+)")


class Protected(Exception):
    """The label copy-protects this track (DRM): djnext can't listen to it."""


def user_from_link(raw: str) -> Optional[str]:
    """'https://soundcloud.com/some-one/likes?x' or 'some-one' -> 'some-one' (None if it can't be a profile)."""
    s = (raw or "").strip()
    if "soundcloud.com/" in s:
        s = s.split("soundcloud.com/", 1)[1]
    s = s.split("?")[0].split("#")[0].strip("/").split("/")[0]
    return s if _USER_RE.match(s) else None


def _entry_id(entry: dict) -> Optional[str]:
    url = entry.get("url") or ""
    if "/sets/" in url or "/playlists/" in url:
        return None  # a liked playlist, not a track
    m = _TRACK_ID_RE.search(url)
    if m:
        return m.group(1)
    eid = entry.get("id")
    return str(eid) if eid is not None and str(eid).isdigit() else None


def _entry_track(entry: dict) -> Optional[dict]:
    """One entry of a likes listing -> {id, title, artist, url}; None for a liked playlist."""
    tid = _entry_id(entry)
    if tid is None:
        return None
    return {
        "id": tid,
        "title": entry.get("title") or "",
        "artist": entry.get("uploader") or entry.get("artist") or "",
        "url": entry.get("webpage_url") or entry.get("url") or "",
    }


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


META_BATCH = 50  # tracks per request to SoundCloud


def _api_track(t: dict) -> dict:
    """The fields djnext keeps from SoundCloud's own track data."""
    created = t.get("created_at") or ""
    try:
        uploaded = int(datetime.strptime(created[:19], "%Y-%m-%dT%H:%M:%S").timestamp()) if created else 0
    except ValueError:
        uploaded = 0
    buy = t.get("purchase_url") or ""
    return {"title": t.get("title") or "", "artist": (t.get("user") or {}).get("username") or "",
            "genre": t.get("genre") or "", "duration": float(t.get("full_duration") or t.get("duration") or 0) / 1000,
            "plays": int(t.get("playback_count") or 0), "likes": int(t.get("likes_count") or 0), "uploaded": uploaded,
            "url": t.get("permalink_url") or "", "buy": buy if buy.startswith(("https://", "http://")) else "",
            "buy_label": (t.get("purchase_title") or "").strip()[:40],
            "sc_download": bool(t.get("downloadable") and t.get("has_downloads_left")),
            "preview_only": t.get("policy") == "SNIP"}  # SoundCloud Go+ only: others hear a 30-second preview


def meta(ids: Iterable[str]) -> Dict[str, dict]:
    """What SoundCloud says about these tracks, 50 at a time (text only; works for copy-protected tracks too).
    Tracks that are gone or private are missing from the answer."""
    ids = [str(i) for i in ids]
    out: Dict[str, dict] = {}
    if not ids:
        return out
    with _ydl() as y:
        ie = y.get_info_extractor("Soundcloud")
        ie.initialize()
        for i in range(0, len(ids), META_BATCH):
            got = ie._call_api(ie._API_V2_BASE + "tracks", None, query={"ids": ",".join(ids[i:i + META_BATCH])},
                               note=False) or []
            for t in got:
                if t.get("id"):
                    out[str(t["id"])] = _api_track(t)
    return out


# where a track can be had: free download pages ("follow to download") and stores
_FREE_HOSTS = ("hypeddit", "droploud", "downloadgater", "toneden", "gate.fm", "save-it.cc", "drop.cobrand",
               "laylo", "fanlink.to/free")
_STORES = {"beatport.com": "Beatport", "bandcamp.com": "Bandcamp", "traxsource.com": "Traxsource",
           "junodownload.com": "Juno", "beatsource.com": "Beatsource"}


def links(info: dict, artist: str, title: str) -> List[dict]:
    """Where to get the track as a file: [{label, url, free}]. Only links the uploader gave, or a store search."""
    out: List[dict] = []
    if info.get("sc_download") and info.get("url"):
        out.append({"label": "Free download on SoundCloud", "url": info["url"], "free": True})
    buy, label = info.get("buy") or "", (info.get("buy_label") or "").lower()
    if buy:
        host = urlparse(buy).netloc.lower().removeprefix("www.")
        store = next((name for dom, name in _STORES.items() if host == dom or host.endswith("." + dom)), "")
        free = any(h in host for h in _FREE_HOSTS) or "free" in label or label in ("download", "free dl", "dl")
        if free:
            out.append({"label": "Free download", "url": buy, "free": True})
        elif store:
            out.append({"label": f"Buy on {store}", "url": buy, "free": False})
        else:
            out.append({"label": "Where to get it", "url": buy, "free": False})
    if not any(not o["free"] and o["label"].startswith("Buy") for o in out) and not any(o["free"] for o in out):
        q = quote(f"{artist} {title}".strip())
        out.append({"label": "Find on Beatport", "url": f"https://www.beatport.com/search?q={q}", "free": False})
        out.append({"label": "Bandcamp", "url": f"https://bandcamp.com/search?q={q}&item_type=t", "free": False})
    return out


def stream(sid: str, folder: str) -> str:
    """Stream one track into `folder` (a temporary folder the caller deletes straight after)."""
    from ..ingest.listen import stream as _stream

    try:
        return _stream(sid, folder)
    except Exception as e:
        if "DRM" in str(e):
            raise Protected(str(e)) from e
        raise
