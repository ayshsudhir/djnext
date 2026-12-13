"""The playlist side of the website: one visitor's likes -> lists of songs that mix together (core/lists.py)
-> a playlist with hot cues.

Nothing about a visitor is kept on the server except their public likes list. Their own choices (tracks they
don't want, tracks they moved to another list, transitions that didn't work, their last few playlists)
live in their browser and come with every request as `Choices`. So do the songs on their pendrive: which ones
(`only`, when playlists should use just those) and what djnext heard in each file (`files`), so tempo, phrases
and hot cues follow the version they actually play (often a longer "extended mix" than the SoundCloud upload).
"""
from __future__ import annotations

import dataclasses
import random
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from ..config import Config
from ..core import genres, names, picker
from ..core import lists as mixlists
from ..core.energy import assign_all
from ..core.models import Track
from ..core.popularity import hotness
from ..ingest import listen, mixesdb
from ..ingest.analyse import structure_from
from . import sc
from .store import MAX_S, Store

RECENT_KEEP = 3
MAX_FILES = 3000
TRACK_REST = (1.5, 1.0, 0.5)
PAIR_REST = (2.5, 1.5, 0.8)
LISTS_KEEP = 8  # lists kept per library for different choices (moves, "don't use")
_LIST_ID = re.compile(r"^(list:[0-9A-Za-z_-]{1,40}|other)$")


def _list_id(v) -> bool:
    return isinstance(v, str) and bool(_LIST_ID.match(v))


@dataclass
class Choices:
    removed: List[str] = field(default_factory=list)
    genres: Dict[str, str] = field(default_factory=dict)  # track id -> the list the visitor put it in
    blocked: List[Tuple[str, str]] = field(default_factory=list)
    recent: Dict[str, List[List[str]]] = field(default_factory=dict)  # list id -> last playlists (ids)
    skill: str = "beginner"
    only: List[str] = field(default_factory=list)  # use just these tracks (the ones on the pendrive), if any
    files: Dict[str, dict] = field(default_factory=dict)  # track id -> what djnext heard in the visitor's file

    @classmethod
    def of(cls, d: Optional[dict]) -> "Choices":
        d = d or {}
        files = d.get("files") if isinstance(d.get("files"), dict) else {}
        return cls(only=[str(x) for x in d.get("only") or []][:MAX_FILES],
                   files={str(k): v for k, v in list(files.items())[:MAX_FILES]
                          if isinstance(v, dict) and v.get("bpm") and v.get("phrases")},
                   removed=[str(x) for x in d.get("removed") or []][:2000],
                   genres={str(k): v for k, v in list((d.get("genres") or {}).items())[:2000] if _list_id(v)},
                   blocked=[(str(a), str(b)) for a, b in (d.get("blocked") or [])][:2000],
                   recent={g: [[str(i) for i in ids][:40] for ids in (v or [])][:RECENT_KEEP]
                           for g, v in list((d.get("recent") or {}).items())[:50] if _list_id(g)},
                   skill="advanced" if d.get("skill") == "advanced" else "beginner")


@dataclass
class Library:
    """One profile's likes as tracks, with everything shared between requests (rebuilt when the store changes)."""
    user: str
    tracks: List[Track]  # analysed likes, newest first
    counts: Dict[str, int]
    base: picker.Evidence  # without the visitor's own "doesn't work" pairs
    cats: Dict[str, List[List[str]]]
    heard: Dict[str, Dict[str, float]]
    version: int
    built_at: float = 0.0
    links: Dict[str, List[dict]] = field(default_factory=dict)  # where to get each track as a file
    likes: List[Tuple[str, str, str]] = field(default_factory=list)  # every like: (id, artist, title) as shown
    lists: Dict[tuple, mixlists.Lists] = field(default_factory=dict)  # per (don't use, moves): the lists


class Engine:
    def __init__(self, store: Store):
        self.store = store
        self._libs: Dict[str, Library] = {}
        self._lock = threading.Lock()

    # ---------- the visitor's likes ----------

    REBUILD_S = 20.0  # while tracks are still being listened to, rebuild at most this often

    def library(self, user: str) -> Optional[Library]:
        key = user.lower()

        def fresh(lib: Optional[Library]) -> bool:
            return lib is not None and (lib.version == self.store.version
                                        or time.time() - lib.built_at < self.REBUILD_S)
        lib = self._libs.get(key)
        if fresh(lib):
            return lib
        with self._lock:
            lib = self._libs.get(key)
            if fresh(lib):
                return lib
            built = self._build(key)
            if built is not None:
                self._libs[key] = built
            return built

    def _build(self, key: str) -> Optional[Library]:
        s = self.store
        with s.lock:
            version = s.version
            p = s.profile(key)
            if p is None:
                return None
            likes = list(p.get("likes", []))
            infos = {x["id"]: dict(s.tracks.get(x["id"]) or {}) for x in likes}
            heard = {x["id"]: dict(s.heard.get(x["id"]) or {}) for x in likes}
        counts = {"likes": len(likes), "analysed": 0, "protected": 0, "preview_only": 0, "not_a_track": 0, "failed": 0,
                  "waiting": 0}
        tracks: List[Track] = []
        for x in likes:
            sid, h, info = x["id"], heard[x["id"]], infos[x["id"]]
            if h.get("protected"):
                counts["preview_only" if h.get("preview_only") else "protected"] += 1
            elif h.get("not_a_track"):
                counts["not_a_track"] += 1
            elif h.get("failed", 0) >= 3:
                counts["failed"] += 1
            elif not h.get("an"):
                counts["waiting"] += 1
            if not h.get("an"):
                continue
            an = h["an"]
            t = Track(id=sid, title=info.get("title") or x.get("title", ""), artist=info.get("artist", ""),
                      bpm=float(an["bpm"]), key=an.get("key"), genre=info.get("genre", ""),
                      duration=float(info.get("duration") or an.get("duration") or 0),
                      path=f"soundcloud:tracks:{sid}", source="soundcloud",
                      comments=info.get("url") or x.get("url", ""))
            t.structure = structure_from(an)
            tracks.append(t)
            counts["analysed"] += 1
        assign_all(tracks)
        with s.lock:
            dj = mixesdb.pairs(tracks, s.dj)
            cats = {t.id: [list(s.dj.categories.get(st, [])) for st in s.dj.tracks.get(t.id, {}).get("sets", [])]
                    for t in tracks}
            dj_checked = sum(1 for t in tracks if t.id in s.dj.tracks)
        stats = {sid: i for sid, i in infos.items() if i.get("plays")}
        hot, why = hotness(tracks, stats, dj.recent_plays)
        ev = picker.Evidence.build(dj, (), hot, why)
        sound = {t.id: listen.sound_of(heard[t.id]) for t in tracks}
        ev.set_sound({k: v for k, v in sound.items() if v is not None})
        counts["dj_checked"] = dj_checked
        counts["dj_found"] = sum(1 for t in tracks if dj.plays.get(t.id))
        styles = {t.id: listen.styles_of(heard[t.id]) for t in tracks}
        shown, links = [], {}
        for x in likes:
            info = infos[x["id"]]
            artist, title = names.display(Track(id=x["id"], title=info.get("title") or x.get("title", ""),
                                                artist=info.get("artist", "")))
            shown.append((x["id"], artist, title))
            n = names.parse(artist, title)
            links[x["id"]] = sc.links(info, n.main_artist or artist, n.title_text or title)
        return Library(key, tracks, counts, ev, cats, {k: v for k, v in styles.items() if v}, version, time.time(),
                       links, shown)

    # ---------- per request ----------

    @staticmethod
    def tracks(lib: Library, ch: Choices) -> List[Track]:
        """The likes as this visitor has them: a track whose file they have takes its tempo, key and phrases
        from that file."""
        if not ch.files:
            return lib.tracks
        out = []
        for t in lib.tracks:
            an = ch.files.get(t.id)
            st = None
            if an and t.duration <= MAX_S:  # a DJ set on SoundCloud stays a set, whatever file is matched to it
                try:
                    st = structure_from(an)
                except (KeyError, TypeError, ValueError):
                    st = None
            if st is None:
                out.append(t)
                continue
            mine = dataclasses.replace(t, bpm=float(an["bpm"]), key=an.get("key") or t.key,
                                       duration=float(an.get("duration") or t.duration))
            mine.structure = st
            out.append(mine)
        return out

    @staticmethod
    def lists_for(lib: Library, ch: Choices) -> mixlists.Lists:
        """The visitor's likes in lists of songs that mix together. Made from all their likes (not just the songs
        on the pendrive, so the lists don't change when they switch), and kept until the likes change."""
        key = (tuple(sorted(set(ch.removed))), tuple(sorted(ch.genres.items())))
        got = lib.lists.get(key)
        if got is None:
            pool, _ = picker.pool(lib.tracks, ch.removed)
            family = {k: v.genre for k, v in genres.sort_likes(pool, lib.cats, {}, lib.heard).items()}
            got = mixlists.build(pool, lib.base, lib.heard, family, ch.genres)
            if len(lib.lists) >= LISTS_KEEP:
                lib.lists.pop(next(iter(lib.lists)))
            lib.lists[key] = got
        return got

    def list_id(self, lib: Library, ch: Choices, wanted: str, ids: Sequence[str] = ()) -> str:
        """The list the visitor means, now. A list id from before the lists changed still finds its songs; failing
        that, a playlist's list is the one most of its songs are in."""
        lists = self.lists_for(lib, ch)
        got = lists.resolve(wanted or "")
        if got is None:
            where = Counter(lists.of[i] for i in ids if i in lists.of)
            got = where.most_common(1)[0][0] if where else None
        if got is None:
            raise ValueError("Pick a list first.")
        return got

    def view(self, lib: Library, ch: Choices):
        """(pool, pool counts, each track's list as a Verdict, evidence with this visitor's blocked pairs)"""
        tracks = self.tracks(lib, ch)
        if ch.only:
            only = set(ch.only)
            tracks = [t for t in tracks if t.id in only]
        pool, counts = picker.pool(tracks, ch.removed)
        lists = self.lists_for(lib, ch)
        verdicts = {t.id: genres.Verdict(lists.of.get(t.id, mixlists.OTHER), True, lists.why.get(t.id, ""))
                    for t in pool}
        ev = lib.base
        if ch.blocked:
            ev = picker.Evidence(**{**ev.__dict__, "blocked": set(map(tuple, ch.blocked))})
        return pool, counts, verdicts, ev

    @staticmethod
    def genre_pool(pool: Sequence[Track], verdicts, genre: str) -> List[Track]:
        return [t for t in pool if verdicts[t.id].genre == genre]

    def recent_penalties(self, lib: Library, ch: Choices, genre: str, hot: Dict[str, float]):
        tracks: Dict[str, float] = {}
        pairs: Dict[Tuple[str, str], float] = {}
        lists = self.lists_for(lib, ch)
        mine = [ids for key, v in ch.recent.items() if lists.resolve(key) == genre for ids in v]
        for age, ids in enumerate(mine[:RECENT_KEEP]):
            for tid in ids:
                tracks[tid] = max(tracks.get(tid, 0.0), TRACK_REST[age] * (1.0 - hot.get(tid, 0.0)))
            for a, b in zip(ids, ids[1:]):
                pairs[(a, b)] = max(pairs.get((a, b), 0.0), PAIR_REST[age])
        return tracks, pairs

    def make(self, lib: Library, ch: Choices, genre: str, length: int, shape: str,
             start_id: Optional[str] = None) -> Tuple[picker.Playlist, dict, str]:
        """(playlist, each track's list, the list's id now)"""
        genre = self.list_id(lib, ch, genre)
        if genre == mixlists.OTHER:
            raise ValueError("The songs in Other don't mix well with each other. Pick a list, or move a song to one.")
        pool, _, verdicts, ev = self.view(lib, ch)
        gp = self.genre_pool(pool, verdicts, genre)
        if len(gp) < 3:
            named = self.lists_for(lib, ch).named(genre)
            raise ValueError(f"Only {len(gp)} songs in {named.name if named else 'that list'} so far. Pick another list.")
        start = next((t for t in gp if t.id == start_id), None) if start_id else None
        recent, recent_pairs = self.recent_penalties(lib, ch, genre, ev.hot)
        pl = picker.build(gp, ev, length=max(2, min(30, length)), start=start,
                          shape=shape if shape in picker.SHAPES else "build", recent=recent,
                          recent_pairs=recent_pairs, rng=random.Random())
        return pl, verdicts, genre

    def restep(self, lib: Library, ch: Choices, ids: Sequence[str], shape: str) -> picker.Playlist:
        _, _, _, ev = self.view(lib, ch)
        by_id = {t.id: t for t in self.tracks(lib, ch)}
        tracks = [by_id[i] for i in ids if i in by_id]
        if not tracks:
            raise ValueError("That playlist's tracks aren't in your likes any more. Make a new one.")
        steps = [picker.Step(tracks[0], "opener", known=ev.dj_plays.get(tracks[0].id, 0) >= picker.KNOWN_SETS)]
        for a, b in zip(tracks, tracks[1:]):
            m = picker.move(a, b, ev)
            why = m.why if picker.mixable(a, b) else "⚠ hard mix: " + m.why
            steps.append(picker.Step(b, why, m.score, ev.dj_plays.get(b.id, 0) >= picker.KNOWN_SETS))
        return picker.Playlist(steps, shape)

    def options(self, lib: Library, ch: Choices, ids: Sequence[str], position: int, genre: str):
        genre = self.list_id(lib, ch, genre, ids)
        pool, _, verdicts, ev = self.view(lib, ch)
        gp = self.genre_pool(pool, verdicts, genre)
        by_id = {t.id: t for t in self.tracks(lib, ch)}
        if not 0 < position < len(ids) or ids[position - 1] not in by_id:
            raise ValueError("Pick a track after the first one.")
        prev = by_id[ids[position - 1]]
        nxt = by_id.get(ids[position + 1]) if position + 1 < len(ids) else None
        return picker.alternatives(prev, nxt, gp, ev, set(ids))

    def rebuild_from(self, lib: Library, ch: Choices, ids: Sequence[str], position: int, genre: str,
                     shape: str) -> picker.Playlist:
        """Keep the tracks before `position`, never play ids[position] after ids[position-1], pick the rest again.
        (The page adds that pair to the visitor's blocked list itself.)"""
        if not 0 < position < len(ids):
            raise ValueError("Pick a track after the first one.")
        ch.blocked = list(ch.blocked) + [(ids[position - 1], ids[position])]
        genre = self.list_id(lib, ch, genre, ids)
        pool, _, verdicts, ev = self.view(lib, ch)
        gp = self.genre_pool(pool, verdicts, genre)
        by_id = {t.id: t for t in self.tracks(lib, ch)}
        keep = [by_id[i] for i in ids[:position] if i in by_id]
        if not keep:
            raise ValueError("Make a new playlist.")
        recent, recent_pairs = self.recent_penalties(lib, ch, genre, ev.hot)
        rest = picker.build(gp + [t for t in keep if t not in gp], ev, length=len(ids) - len(keep) + 1,
                            start=keep[-1], shape=shape, avoid={t.id for t in keep[:-1]}, recent=recent,
                            recent_pairs=recent_pairs, rng=random.Random())
        return self.restep(lib, ch, [t.id for t in keep] + [t.id for t in rest.tracks[1:]], shape)

    def outside(self, lib: Library, ids: Sequence[str], position: int):
        by_id = {t.id: t for t in lib.tracks}
        if not 0 <= position < len(ids) or ids[position] not in by_id:
            raise ValueError("Make a playlist first.")
        t = by_id[ids[position]]
        nxt = by_id.get(ids[position + 1]) if position + 1 < len(ids) else None
        with self.store.lock:
            found = mixesdb.outside_neighbours(t, self.store.dj, lib.tracks, nxt)
            checked = t.id in self.store.dj.tracks
        return found, checked

    @staticmethod
    def config(ch: Choices) -> Config:
        cfg = Config()
        cfg.skill = ch.skill
        return cfg
