"""The website's background work, shared fairly by everyone waiting:

  listen  for each like: SoundCloud's details, then stream it once, work out tempo / key / beat grid / phrases
          and what it sounds like, and delete the audio straight away (about 10 seconds a track)
  dj      look each analysed like up in pro DJ tracklists (MixesDB), about 15 seconds a track, politely
  likes   read a profile's likes again when it's opened and the list is over a day old, with SoundCloud's
          details of every track (50 at a time, including where to download or buy it)
  files   a song file the visitor sends from their computer: heard the same way, then deleted

Profiles take turns a few tracks at a time, newest likes first, so nobody waits for someone else's 500 likes.
"""
from __future__ import annotations

import logging
import shutil
import tempfile
import threading
import time
from collections import OrderedDict
from datetime import datetime
from typing import Dict, List, Optional

from ..core.models import Track
from ..ingest import mixesdb
from . import sc
from .store import ANALYSIS_VERSION, MAX_S, MIN_S, Store

log = logging.getLogger("djnext.site")
TURN = 4  # tracks per profile per turn
LISTENERS = 2  # tracks listened to at once: one downloads while the other is analysed (the free Space has 2 CPUs)
LIKES_MAX_AGE_H = 24
FILL_AGAIN_S = 600  # if SoundCloud didn't answer about the likes' details, ask again after 10 minutes


class Worker:
    def __init__(self, store: Store, listen_fn=None, details_fn=None, dj_fn=None, likes_fn=None, meta_fn=None):
        self.store = store
        self.waiting: "OrderedDict[str, float]" = OrderedDict()  # user -> when last asked for
        self.reading: Dict[str, str] = {}  # user -> "" while reading likes, or an error message
        self.filling: set = set()  # users whose likes' details are being asked for right now
        self._filled_at: Dict[str, float] = {}
        self.now: Dict[str, str] = {}  # "listen"/"dj" -> what's happening right now
        self._ear = None
        self._listen = listen_fn or self._listen_one
        self._details = details_fn or sc.details
        self._dj = dj_fn or (lambda t: mixesdb.lookup(t, self.store.dj))
        self._likes = likes_fn or sc.likes
        self._meta = meta_fn or sc.meta
        self.busy: set = set()  # tracks being listened to right now (so two listeners never take the same one)
        self._busy_lock = threading.Lock()
        self._ear_lock = threading.Lock()
        self.file_lock = threading.Lock()  # one visitor's file at a time (the free Space has 2 CPUs)
        self._wake = threading.Event()
        self._stop = False
        self.threads: List[threading.Thread] = []

    # ---------- asking for work ----------

    def want(self, user: str) -> None:
        """Someone has this profile open: make sure its likes are read and its tracks get done."""
        key = user.lower()
        self.waiting[key] = time.time()
        self.waiting.move_to_end(key)
        p = self.store.profile(key)
        stale = True
        if p and p.get("synced_at"):
            try:
                stale = (datetime.now() - datetime.fromisoformat(p["synced_at"])).total_seconds() > LIKES_MAX_AGE_H * 3600
            except ValueError:
                pass
        if (p is None or stale) and key not in self.reading:
            self.reading[key] = ""
            threading.Thread(target=self._read_likes, args=(user,), daemon=True).start()
        elif p and key not in self.reading and key not in self.filling \
                and time.time() - self._filled_at.get(key, 0) > FILL_AGAIN_S:
            need = [x["id"] for x in p.get("likes", []) if "buy" not in (self.store.tracks.get(x["id"]) or {})]
            if need:  # likes read before djnext asked SoundCloud where to get each track
                self.filling.add(key)
                threading.Thread(target=self._fill_later, args=(key, need), daemon=True).start()
        self._wake.set()

    def _fill_later(self, key: str, ids: List[str]) -> None:
        self._filled_at[key] = time.time()
        try:
            self._fill_meta(ids)
        finally:
            self.filling.discard(key)

    def _read_likes(self, user: str) -> None:
        key = user.lower()
        try:
            got = self._likes(user)
            if got or self.store.profile(key) is None:
                self.store.set_likes(user, got)
            self._fill_meta([x["id"] for x in got])
            self.reading.pop(key, None)
        except Exception as e:  # unknown profile, SoundCloud hiccup
            log.warning("likes of %s: %r", user, e)
            self.reading[key] = ("Couldn't find that SoundCloud profile. Check the link."
                                 if "404" in str(e) or "Unable to download" in str(e) else
                                 f"Couldn't read the likes from SoundCloud just now ({type(e).__name__}). Try again in a minute.")
        self._wake.set()

    def _fill_meta(self, ids: List[str]) -> None:
        """SoundCloud's details for likes that don't have them yet (or were looked at the old, one-by-one way,
        which didn't ask where to get the track)."""
        s = self.store
        need = [sid for sid in ids if "buy" not in (s.tracks.get(sid) or {})]
        if not need:
            return
        try:
            got = self._meta(need)
        except Exception as e:  # SoundCloud hiccup: the one-by-one way still works while listening
            log.warning("details of %d tracks: %r", len(need), e)
            return
        now = datetime.now().isoformat(timespec="seconds")
        with s.lock:
            for sid, info in got.items():
                s.tracks[sid] = {**(s.tracks.get(sid) or {}), **info, "checked": now}
            for sid in need:
                if sid not in got:  # gone or private: don't ask again every time
                    s.tracks[sid] = {**(s.tracks.get(sid) or {}), "buy": ""}
            s.touch("tracks")

    # ---------- what's left to do ----------

    def todo_listen(self, user: str) -> List[str]:
        p = self.store.profile(user) or {}
        s = self.store
        return [x["id"] for x in p.get("likes", [])
                if not s.analysed(x["id"]) and not s.gave_up(x["id"]) and not s.tried_today(x["id"])
                and x["id"] not in self.busy]

    def todo_dj(self, user: str) -> List[str]:
        p = self.store.profile(user) or {}
        s = self.store
        return [x["id"] for x in p.get("likes", []) if s.analysed(x["id"]) and x["id"] not in s.dj.tracks]

    def _next(self, todo) -> Optional[tuple]:
        """Round robin: the profile asked for longest ago with work left gets its next few tracks."""
        for user in list(self.waiting):
            ids = todo(user)
            if ids:
                self.waiting.move_to_end(user)
                return user, ids[:TURN]
        return None

    # ---------- the work ----------

    def _ear_ready(self):
        with self._busy_lock:
            if self._ear is None:
                from ..ingest import listen

                self._ear = listen.Ear(listen.ensure_model())
        return self._ear

    def _listen_one(self, sid: str, info: dict) -> dict:
        """Stream, analyse, hear, delete. Returns the heard entry."""
        from ..ingest import analyse

        folder = tempfile.mkdtemp(prefix="djnext-listen-")
        try:
            path = sc.stream(sid, folder)
            audio = analyse.load_audio(path)
        finally:
            shutil.rmtree(folder, ignore_errors=True)  # the audio is gone before any analysis starts
        return self._hear(audio, info)

    def hear_file(self, path: str, info: Optional[dict] = None) -> dict:
        """A song file the visitor sent (the caller deletes it): the same analysis as a streamed track."""
        from ..ingest import analyse

        audio = analyse.load_audio(path)
        if len(audio) < 30 * analyse.SR:
            raise ValueError("That file is shorter than 30 seconds.")
        if len(audio) > 20 * 60 * analyse.SR:
            raise ValueError("That file is longer than 20 minutes: a DJ mix, not a track?")
        return self._hear(audio, info or {})

    def _hear(self, audio, info: dict) -> dict:
        import essentia.standard as es

        from ..ingest import analyse

        an = analyse.from_features(analyse.features(audio)).as_dict()
        audio16 = es.Resample(inputSampleRate=analyse.SR, outputSampleRate=16000, quality=4)(audio)
        del audio
        ear = self._ear_ready()
        with self._ear_lock:  # the model's input step keeps state: one track at a time
            got = ear.hear_audio(audio16)
        got.update(an=an, av=ANALYSIS_VERSION)
        if info.get("duration") and got["heard_s"] < 0.5 * info["duration"]:
            got["preview"] = True
        return got

    def listen_step(self, slot: str = "listen") -> bool:
        with self._busy_lock:
            nxt = self._next(self.todo_listen)
            if nxt is None:
                return False
            _, ids = nxt
            self.busy.update(ids)
        try:
            self._listen_these(ids, slot)
        finally:
            with self._busy_lock:
                self.busy.difference_update(ids)
        return True

    def _listen_these(self, ids: List[str], slot: str) -> None:
        s = self.store
        for sid in ids:
            old = s.heard.get(sid) or {}
            today = datetime.now().date().isoformat()
            try:
                info = s.tracks.get(sid)
                if not info or not info.get("checked"):
                    self._fill_meta([sid])
                    info = s.tracks.get(sid)
                if not info or not info.get("checked"):
                    info = {**self._details(sid), "checked": datetime.now().isoformat(timespec="seconds")}
                    with s.lock:
                        s.tracks[sid] = info
                        s.touch("tracks")
                self.now[slot] = f"{info.get('artist', '')} - {info.get('title', '')}".strip(" -")
                if info.get("duration") and not MIN_S <= info["duration"] <= MAX_S:
                    entry = {"not_a_track": True, "last_try": today}
                elif info.get("preview_only"):
                    entry = {"protected": True, "preview_only": True, "last_try": today}
                else:
                    entry = self._listen(sid, info)
                    entry["checked"] = datetime.now().isoformat(timespec="seconds")
                    if entry.get("preview"):  # only a preview came through: a 30-second analysis would be wrong
                        entry = {"protected": True, "preview_only": True, "last_try": today}
            except sc.Protected:
                entry = {"protected": True, "last_try": today}
            except Exception as e:  # removed, private, network: try again another day (3 times)
                log.warning("listen %s: %r", sid, e)
                entry = {"failed": old.get("failed", 0) + 1, "last_try": today, "error": f"{type(e).__name__}: {str(e)[:120]}"}
            with s.lock:
                s.heard[sid] = entry
                s.touch("heard")
        self.now.pop(slot, None)

    def track(self, sid: str) -> Track:
        """A track with the names MixesDB lookups need."""
        info = self.store.tracks.get(sid) or {}
        return Track(id=sid, title=info.get("title", ""), artist=info.get("artist", ""),
                     path=f"soundcloud:tracks:{sid}", source="soundcloud")

    def dj_step(self) -> bool:
        nxt = self._next(self.todo_dj)
        if nxt is None:
            return False
        _, ids = nxt
        for sid in ids:
            t = self.track(sid)
            self.now["dj"] = t.label
            try:
                with self.store.lock:  # the saver mustn't write the file while a lookup adds to it
                    self._dj(t)
            except Exception as e:
                log.warning("mixesdb %s: %r", sid, e)
                with self.store.lock:
                    self.store.dj.tracks[sid] = {"checked": datetime.now().isoformat(timespec="seconds"), "sets": []}
            self.store.touch("mixesdb")
        try:
            with self.store.lock:
                filled = mixesdb.fill_categories(self.store.dj)
            if filled:
                self.store.touch("mixesdb")
        except Exception as e:
            log.warning("mixesdb categories: %r", e)
        self.now.pop("dj", None)
        return True

    # ---------- running ----------

    def _loop(self, step, idle_s: float = 5.0) -> None:
        while not self._stop:
            try:
                busy = step()
            except Exception as e:  # never let one bad track stop the worker
                log.exception("worker step: %r", e)
                busy = False
            if not busy:
                self._wake.wait(idle_s)
                self._wake.clear()

    def _saver(self, every_s: float = 30.0, after_save=None) -> None:
        """Write changes to disk every 30 s; after_save (the copy to Hugging Face) returns True once it has run,
        and is tried again next time until it has."""
        pending = False
        while not self._stop:
            time.sleep(every_s)
            try:
                if self.store.save():
                    pending = True
                if pending and after_save and after_save():
                    pending = False
            except Exception as e:
                log.warning("save: %r", e)

    def start(self, after_save=None) -> None:
        if self.threads:
            return
        jobs = [(self._loop, (lambda slot=f"listen{i}" if i else "listen": self.listen_step(slot),))
                for i in range(LISTENERS)]
        jobs += [(self._loop, (self.dj_step,)), (self._saver, (30.0, after_save))]
        for target, args in jobs:
            th = threading.Thread(target=target, args=args, daemon=True)
            th.start()
            self.threads.append(th)

    def stop(self) -> None:
        self._stop = True
        self._wake.set()
