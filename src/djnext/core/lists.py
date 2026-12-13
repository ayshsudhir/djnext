"""Your likes in lists of songs that mix together.

A list is a crate you could play a set from: every song in it is within a few percent of the others' tempo,
and the songs go together. "Go together" adds up, for every pair of songs:
  - how alike they sound (groove, texture: the sound fingerprint djnext heard, see ingest/listen.py)
  - how alike their styles are (Tech House 0.6, Speed Garage 0.3 ...)
  - real DJs playing them back to back, close together or in the same set (MixesDB)
  - how close their tempos are
  - a little: the genre the clues point to (core/genres.py)
Songs are then grouped by their closest matches: two songs belong together when the songs that suit one also suit
the other. That works the same in a busy corner of your likes (lots of tech house) as in a quiet one (a few hard
techno tracks). A list keeps growing while it holds together, and a group too small to play a set from joins the
list it fits best. Songs that fit no list (too fast, too slow, too different) go to "Other".
Each list is named after the style that sets it apart from the rest of your likes, plus its tempo range.

You can move a song to another list: it then stays with that list's songs, whatever its tempo.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Optional, Sequence

import numpy as np

from . import names
from .models import Track

SPAN = 0.06  # a list's fastest song is at most 6% faster than its slowest (124 -> 131 BPM, 140 -> 148 BPM)
NEIGHBOURS = 12  # how many closest matches of each song count
STOP = 0.30  # two big groups stay apart when they share fewer closest matches than this
JOIN = 0.10  # a song from a group too small for a set joins a list only if it shares at least this much with it
LIST_SIZE = 12  # enough songs for a 12-track set
# "(LOWJESS Rework)", "[CHASKE EDIT]": for an edit or remix, the DJ who made it is what a list is known by
_REMIXER = re.compile(r"[(\[]([^()\[\]]+?)\s+(?:remix|edit|rework|flip|bootleg|re-?edit|twist)\b[^)\]]*[)\]]", re.I)
OTHER = "other"
OTHER_NAME = "Other"
WEIGHTS = {"sound": 1.0, "style": 1.0, "dj": 1.5, "tempo": 0.5, "family": 0.3}
# styles too common in house and techno to tell lists apart (used in a name only if nothing else stands out)
GENERIC = {"House", "Tech House"}
# styles a list can be named after: names DJs use for crates. Others the model hears ("Hands Up", "Freestyle")
# are too rare or too odd to call a list by.
NAMEABLE = {
    "Deep House", "Progressive House", "Electro House", "Tech House", "House", "Bassline", "Speed Garage",
    "UK Garage", "Garage House", "Ghetto House", "Tribal House", "Acid House", "Hip-House", "Euro House",
    "Italo House", "Disco", "Nu-Disco", "Italo-Disco", "Minimal", "Minimal Techno", "Techno", "Deep Techno",
    "Dub Techno", "Acid", "Tech Trance", "Trance", "Progressive Trance", "Psy-Trance", "Hard Trance", "Hard Techno",
    "Schranz", "Industrial", "EBM", "Electro", "Breakbeat", "Breaks", "Drum n Bass", "Jungle", "Dubstep",
    "Hardcore", "Gabber", "Hardstyle", "Jumpstyle", "Downtempo", "Synth-pop", "Electroclash", "Leftfield",
    "Juke", "Footwork", "Afrobeat", "Latin", "Baile Funk", "Dancehall", "Eurodance", "Hard House",
}


@dataclass
class MixList:
    id: str  # "list:<track id>" (the song most typical of the list) or "other"
    name: str
    tracks: List[str]
    lo: float = 0.0
    hi: float = 0.0
    artists: List[str] = field(default_factory=list)  # the artists most typical of the list


@dataclass
class Lists:
    lists: List[MixList]  # slowest first, "Other" last
    of: Dict[str, str]  # track id -> list id
    why: Dict[str, str]  # track id -> why it's in its list

    def named(self, list_id: str) -> Optional[MixList]:
        return next((m for m in self.lists if m.id == list_id), None)

    def resolve(self, list_id: str) -> Optional[str]:
        """A list id, also one from before the lists changed: "list:123" is the list that holds song 123 now."""
        if self.named(list_id):
            return list_id
        if list_id.startswith("list:"):
            return self.of.get(list_id[5:])
        return None


def _scaled(m: np.ndarray, iu) -> np.ndarray:
    """-1 .. 1.2 against this library: 0 = a typical pair, 1 = as alike as the closest tenth of pairs."""
    vals = m[iu]
    if not len(vals):
        return np.zeros_like(m)
    mid, high = float(np.median(vals)), float(np.percentile(vals, 90))
    return np.clip((m - mid) / max(1e-6, high - mid), -1.0, 1.2)


def affinity(tracks: Sequence[Track], ev, styles: Mapping[str, Mapping[str, float]],
             family: Optional[Mapping[str, str]] = None, span: float = SPAN) -> np.ndarray:
    """How well each pair of songs goes together (higher = better), about -1 .. 1."""
    ids = [t.id for t in tracks]
    n = len(ids)
    if n < 2:
        return np.zeros((n, n))
    ix = {i: a for a, i in enumerate(ids)}
    iu = np.triu_indices(n, 1)
    keys = sorted({k for i in ids for k in (styles.get(i) or {})})
    col = {k: j for j, k in enumerate(keys)}
    st = np.zeros((n, max(1, len(keys))))
    for a, i in enumerate(ids):
        for k, v in (styles.get(i) or {}).items():
            st[a, col[k]] = v
    st /= np.linalg.norm(st, axis=1, keepdims=True) + 1e-9
    style = _scaled(st @ st.T, iu)
    sound = np.zeros((n, n))
    have = [a for a, i in enumerate(ids) if ev.sound.get(i) is not None]
    if len(have) > 2:
        v = np.stack([np.asarray(ev.sound[ids[a]], dtype=float) for a in have])
        sound[np.ix_(have, have)] = _scaled(v @ v.T, np.triu_indices(len(have), 1))
    dj = np.zeros((n, n))
    for (x, y), c in ev.dj_direct.items():
        if x in ix and y in ix:
            dj[ix[x], ix[y]] += c
            dj[ix[y], ix[x]] += c
    for pairs, w in ((ev.dj_near, 1.0), (ev.dj_same_set, 0.5)):
        for fs, c in pairs.items():
            x, y = tuple(fs)
            if x in ix and y in ix:
                dj[ix[x], ix[y]] += w * c
                dj[ix[y], ix[x]] += w * c
    dj = np.minimum(1.0, dj / 2)  # a pair DJs play together twice counts fully
    bpm = np.array([t.bpm for t in tracks], dtype=float)
    gap = np.abs(bpm[:, None] - bpm[None, :]) / np.minimum(bpm[:, None], bpm[None, :])
    tempo = 1 - 2 * np.minimum(1.0, gap / span)  # 1 = same tempo, -1 = as far apart as a list allows
    fam = np.zeros((n, n))
    if family:
        f = np.array([family.get(i, "") for i in ids])
        fam = ((f[:, None] == f[None, :]) & (f[:, None] != "")).astype(float)
    w = WEIGHTS
    a = (w["sound"] * sound + w["style"] * style + w["dj"] * dj + w["tempo"] * tempo + w["family"] * fam) / sum(w.values())
    np.fill_diagonal(a, 0.0)
    return a


def shared_neighbours(a: np.ndarray, bpm: np.ndarray, k: int = NEIGHBOURS, span: float = SPAN) -> np.ndarray:
    """0..1: how many of their closest matches (within the tempo span) two songs share, and whether they're each
    other's. Measured against each song's own neighbourhood, so thin and busy corners of your likes count alike."""
    n = len(bpm)
    gap = np.abs(bpm[:, None] - bpm[None, :]) / np.minimum(bpm[:, None], bpm[None, :])
    g = np.where(gap <= span, a, -np.inf)
    np.fill_diagonal(g, -np.inf)
    near = np.zeros((n, n), dtype=bool)
    for i in range(n):
        cand = np.flatnonzero(np.isfinite(g[i]))
        near[i, cand[np.argsort(-g[i, cand], kind="stable")][:k]] = True
    nf = near.astype(float)
    s = (nf @ nf.T + nf + nf.T) / (k + 2)
    np.fill_diagonal(s, 0.0)
    return s


def group(s: np.ndarray, bpm: np.ndarray, span: float = SPAN, stop: float = STOP, size: int = LIST_SIZE) -> List[List[int]]:
    """Average-linkage grouping. Two groups merge when the result stays within the tempo span and they go together
    (link >= stop), or when one of them is still too small for a set (it then takes its best partner)."""
    n = len(bpm)
    link = s.astype(float).copy()
    np.fill_diagonal(link, -np.inf)
    lo, hi = bpm.astype(float).copy(), bpm.astype(float).copy()
    count = np.ones(n)
    members: Dict[int, List[int]] = {i: [i] for i in range(n)}
    alive = list(range(n))
    while len(alive) > 1:
        idx = np.array(alive)
        sub = link[np.ix_(idx, idx)]
        ok = np.maximum(hi[idx][:, None], hi[idx][None, :]) <= np.minimum(lo[idx][:, None], lo[idx][None, :]) * (1 + span)
        small = count[idx] < size
        ok &= (sub >= stop) | small[:, None] | small[None, :]
        cand = np.where(ok, sub, -np.inf)
        np.fill_diagonal(cand, -np.inf)
        best = int(np.argmax(cand))
        i, j = divmod(best, len(idx))
        if not np.isfinite(cand[i, j]):
            break
        p, q = int(idx[i]), int(idx[j])
        merged = (count[p] * link[p] + count[q] * link[q]) / (count[p] + count[q])
        link[p, :] = merged
        link[:, p] = merged
        link[p, p] = -np.inf
        count[p] += count[q]
        lo[p], hi[p] = min(lo[p], lo[q]), max(hi[p], hi[q])
        members[p] += members.pop(q)
        alive.remove(q)
    return list(members.values())


def _join_small(s: np.ndarray, bpm: np.ndarray, groups: List[List[int]], size: int, span: float):
    """Groups too small for a set break up: each song joins the list it shares most with, if it shares enough and
    the tempo fits; the rest is left over."""
    lists = [list(g) for g in groups if len(g) >= size]
    loose = [a for g in groups if len(g) < size for a in g]
    left: List[int] = []
    while loose:
        best = (-1.0, -1, -1)
        for a in loose:
            for k, m in enumerate(lists):
                b = bpm[m + [a]]
                if b.max() > b.min() * (1 + span):
                    continue
                v = float(s[a, m].mean())
                if v > best[0]:
                    best = (v, a, k)
        v, a, k = best
        if a < 0 or v < JOIN:
            left += loose
            break
        lists[k].append(a)
        loose.remove(a)
    return lists, left


def _artist(t: Track) -> str:
    """Who a song is known by in a crate: the remixer or editor if there is one, else the artist."""
    artist, title = names.display(t)
    m = _REMIXER.search(title)
    return m.group(1).strip() if m else artist


def _name(members: Sequence[str], styles: Mapping[str, Mapping[str, float]], overall: Mapping[str, float],
          taken: set) -> str:
    """The style that sets these songs apart from the rest of your likes ("Speed Garage"), or two if needed."""
    mean: Dict[str, float] = {}
    for i in members:
        for k, v in (styles.get(i) or {}).items():
            mean[k] = mean.get(k, 0.0) + v / len(members)
    scored = sorted(((m * np.log(m / max(1e-9, overall.get(k, m))), k) for k, m in mean.items() if m >= 0.04),
                    reverse=True)
    words = [k.partition("---")[2] or k for _, k in scored]
    words = ([w for w in words if w in NAMEABLE and w not in GENERIC] + [w for w in words if w in GENERIC]
             or words)
    if not words:
        return "Mixed"
    for name in [words[0]] + [f"{words[0]} & {w}" for w in words[1:3]]:
        if name not in taken:
            return name
    return words[0]


def build(tracks: Sequence[Track], ev, styles: Mapping[str, Mapping[str, float]],
          family: Optional[Mapping[str, str]] = None, moves: Optional[Mapping[str, str]] = None,
          span: float = SPAN) -> Lists:
    """tracks: your likes that can be played (see picker.pool). moves: track id -> list id the visitor put it in."""
    moves = dict(moves or {})
    by_id = {t.id: t for t in tracks}
    placed = [t for t in tracks if t.id not in moves]
    n = len(placed)
    size = max(4, min(LIST_SIZE, n // 6))
    bpm = np.array([t.bpm for t in placed], dtype=float)
    a = affinity(placed, ev, styles, family, span)
    if n >= 2:
        s = shared_neighbours(a, bpm, min(NEIGHBOURS, n - 1), span)
        groups, left = _join_small(s, bpm, group(s, bpm, span, STOP, size), size, span)
    else:
        groups, left = [], list(range(n))

    overall: Dict[str, float] = {}
    for t in tracks:
        for k, v in (styles.get(t.id) or {}).items():
            overall[k] = overall.get(k, 0.0) + v / max(1, len(tracks))
    out: List[MixList] = []
    of: Dict[str, str] = {}
    why: Dict[str, str] = {}
    taken: set = set()
    for g in sorted(groups, key=lambda g: (float(np.median(bpm[g])), placed[g[0]].id)):
        inner = a[np.ix_(g, g)].sum(axis=1)
        anchor = placed[g[int(np.argmax(inner))]].id
        ids = [placed[i].id for i in g]
        name = _name(ids, styles, overall, taken)
        taken.add(name)
        # the artists most typical of the list: most songs in it, then the most central songs
        who: Dict[str, float] = {}
        for pos, i in enumerate(g):
            artist = _artist(placed[i])
            if artist:
                who[artist] = who.get(artist, 0.0) + 10.0 + float(inner[pos])
        out.append(MixList(f"list:{anchor}", name, ids, float(bpm[g].min()), float(bpm[g].max()),
                           sorted(who, key=lambda x: -who[x])[:3]))
        for pos, i in enumerate(g):
            others = [j for j in g if j != i]
            mates = sorted(others, key=lambda j: -a[i, j])[:2]
            of[placed[i].id] = out[-1].id
            why[placed[i].id] = ("goes with " + ", ".join(" – ".join(names.display(placed[j])) for j in mates)
                                 if mates else "")
    other = MixList(OTHER, OTHER_NAME, [placed[i].id for i in left])
    for i in left:
        of[placed[i].id] = OTHER
        why[placed[i].id] = "doesn't mix well with any list (tempo or sound)"

    # the visitor's own moves: a moved song stays with the songs of the list it was put in
    lists_by_id = {m.id: m for m in out}
    lists_by_id[OTHER] = other
    for _ in range(3):  # a song moved next to a song that was moved itself: follow it (a few steps at most)
        for tid in list(moves):
            target = moves[tid]
            where = OTHER if target == OTHER else of.get(target[5:]) if target.startswith("list:") else None
            if tid not in by_id or where is None:
                continue
            of[tid] = where
            why[tid] = "you put it here"
            lists_by_id[where].tracks.append(tid)
            del moves[tid]
    for tid in moves:  # its list is gone: back where djnext would put it... it isn't placed, so: Other
        if tid in by_id:
            of[tid] = OTHER
            why[tid] = "the list you put it in is gone"
            other.tracks.append(tid)
    b = [by_id[i].bpm for i in other.tracks]  # a list's range is its own songs'; songs you moved don't stretch it
    if b:
        other.lo, other.hi = min(b), max(b)
    return Lists(out + ([other] if other.tracks else []), of, why)
