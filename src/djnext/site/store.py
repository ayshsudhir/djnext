"""What the website knows, shared by everyone who uses it. Everything is keyed by SoundCloud track id, so a
track that's liked by many people is listened to and looked up once.

  profiles.json  SoundCloud user -> their likes (id, title, link), newest first
  tracks.json    track id -> what SoundCloud says (uploader, genre, length, plays, likes, upload date)
  heard.json     track id -> what djnext heard (tempo, key, beat grid, phrases, styles, sound fingerprint)
  mixesdb.json   DJ tracklists your tracks were found in (see ingest/mixesdb.py)

No audio is ever stored. Nothing here is private: SoundCloud likes are public.
On Hugging Face the folder is copied to a dataset now and then (sync.py), so a restart loses nothing.
"""
from __future__ import annotations

import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from ..ingest import mixesdb
from ..storage import read_json, write_json

DATA = Path(os.environ.get("DJNEXT_DATA", "data/site"))
ANALYSIS_VERSION = 1  # bump to analyse every track again (a better beat grid / phrase finder)
MIN_S, MAX_S = 120, 15 * 60  # shorter = a clip, longer = a DJ set or mix: never listened to, never in a playlist


class Store:
    def __init__(self, folder: Path = DATA):
        self.folder = Path(folder)
        self.lock = threading.RLock()
        self.profiles: Dict[str, dict] = read_json(self.folder / "profiles.json", {}) or {}
        self.tracks: Dict[str, dict] = read_json(self.folder / "tracks.json", {}) or {}
        self.heard: Dict[str, dict] = read_json(self.folder / "heard.json", {}) or {}
        self.dj = mixesdb.Store.load(self.folder / "mixesdb.json")
        self.version = 0  # goes up on every change, so cached evidence knows when to rebuild
        self.dirty: set = set()

    # ---------- saving ----------

    def touch(self, *names: str) -> None:
        with self.lock:
            self.version += 1
            self.dirty.update(names)

    def save(self) -> List[str]:
        """Write the changed files. Returns their names."""
        with self.lock:
            names, self.dirty = sorted(self.dirty), set()
            for n in names:
                if n == "mixesdb":
                    self.dj.save(self.folder / "mixesdb.json")
                else:
                    write_json(self.folder / f"{n}.json", getattr(self, n), indent=0)
        return names

    # ---------- profiles ----------

    def profile(self, user: str) -> Optional[dict]:
        return self.profiles.get(user.lower())

    def set_likes(self, user: str, likes: List[dict]) -> dict:
        with self.lock:
            p = self.profiles.setdefault(user.lower(), {"user": user})
            p.update(likes=likes, synced_at=datetime.now().isoformat(timespec="seconds"))
            self.touch("profiles")
            return p

    # ---------- tracks ----------

    def analysed(self, sid: str) -> bool:
        h = self.heard.get(sid) or {}
        return bool(h.get("an")) and h.get("av") == ANALYSIS_VERSION

    def gave_up(self, sid: str, max_tries: int = 3) -> bool:
        h = self.heard.get(sid) or {}
        if h.get("not_a_track"):
            # Go+ tracks once looked like 30-second clips (SoundCloud gave the preview's length): a track whose
            # full length is now known to be a normal song's is looked at again. DJ sets stay out.
            d = (self.tracks.get(sid) or {}).get("duration") or 0
            return not MIN_S <= d <= MAX_S
        return bool(h.get("protected")) or h.get("failed", 0) >= max_tries

    def tried_today(self, sid: str) -> bool:
        h = self.heard.get(sid) or {}
        return h.get("last_try") == datetime.now().date().isoformat()
