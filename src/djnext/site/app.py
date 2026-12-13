"""djnext on the web: paste a SoundCloud profile, get playlists from its likes, put them on a pendrive for Traktor.

The visitor gets the songs themselves (free downloads, stores). The page sends each song file here once to find
its beats and drops (deleted straight away), copies it to the pendrive (in Chrome/Edge, which let a page write
into a folder the visitor picks) and writes a Traktor playlist file with hot cues next to it.

Run locally:  djnext site            (http://127.0.0.1:7860)
On Hugging Face Spaces the Dockerfile starts it the same way.
"""
from __future__ import annotations

import dataclasses
import logging
import math
import os
import re
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from .. import __version__
from ..core import lists as mixlists
from ..core import names, picker
from ..core.structure import fmt
from ..export import traktor_nml
from ..export.cues import plan_cues
from . import files as song_files
from . import sc
from .engine import Choices, Engine, Library
from .store import MAX_S, Store
from .worker import Worker

STATIC = Path(__file__).parent / "static"
SECONDS_PER_TRACK = 12  # listening, on the website's computer (for the "about N minutes" estimate)
MAX_FILE_MB = 300  # a 10-minute WAV is about 100 MB
log = logging.getLogger("djnext.site")

app = FastAPI(title="djnext", docs_url=None, redoc_url=None)
STATE: dict = {"store": None, "worker": None, "engine": None}


def setup(store: Optional[Store] = None, start_worker: bool = True, worker: Optional[Worker] = None) -> None:
    store = store or Store()
    STATE["store"] = store
    STATE["worker"] = worker or Worker(store)
    STATE["engine"] = Engine(store)
    if start_worker:
        from . import sync

        STATE["worker"].start(after_save=sync.push if sync.enabled() else None)


def _parts():
    if STATE["store"] is None:
        setup()
    return STATE["store"], STATE["worker"], STATE["engine"]


@app.on_event("shutdown")
def _on_shutdown():
    """The Space is going to sleep or restarting: save what's new and copy it to the dataset."""
    store = STATE.get("store")
    if store is None:
        return
    try:
        from . import sync

        if store.save() or sync.enabled():
            sync.push(force=True)
    except Exception as e:
        log.warning("saving on shutdown: %r", e)


@app.exception_handler(Exception)
async def _unexpected(request, exc):
    log.exception("error in %s", request.url.path)
    return JSONResponse({"detail": f"Something went wrong on djnext's side ({type(exc).__name__}). Try again in a "
                                   "moment."}, status_code=500)


# ---------- requests ----------

class Base(BaseModel):
    user: str
    choices: dict = {}


class OpenIn(BaseModel):
    link: str


class MakeIn(Base):
    genre: str
    length: int = 12
    shape: str = "build"
    start_id: Optional[str] = None


class ListIn(Base):
    ids: List[str]
    genre: str = ""
    shape: str = "build"
    position: int = 0
    track_id: str = ""
    name: str = ""


class MatchIn(Base):
    names: List[str]


class TraktorIn(ListIn):
    volume: str  # the pendrive's name
    paths: Dict[str, dict] = {}  # track id -> {"path": "djnext/Tracks/Song.mp3", "size": bytes}


def _user(raw: str) -> str:
    u = sc.user_from_link(raw)
    if not u:
        raise HTTPException(400, "Paste your SoundCloud profile link, for example https://soundcloud.com/your-name.")
    return u.lower()


def _lib(user: str) -> Library:
    _, worker, engine = _parts()
    worker.want(user)
    lib = engine.library(user)
    if lib is None or not lib.tracks:
        raise HTTPException(409, "djnext hasn't listened to enough of your likes yet. Give it a few minutes.")
    return lib


# ---------- what the page shows ----------

def _track(t, ev: picker.Evidence, verdicts=None) -> dict:
    v = (verdicts or {}).get(t.id)
    artist, title = names.display(t)
    return {"id": t.id, "label": t.label, "artist": artist, "title": title, "url": t.comments,
            "genre": v.genre if v else "", "genre_sure": bool(v and v.sure), "genre_why": v.why if v else "",
            "bpm": round(t.bpm, 1), "key": t.key or "?", "known": ev.dj_plays.get(t.id, 0) >= picker.KNOWN_SETS,
            "dj_sets": ev.dj_plays.get(t.id, 0), "intro_bars": picker.intro_bars(t),
            "hot": ev.hot.get(t.id, 0.0) >= picker.HOT_SHOWN, "hot_why": ev.hot_why.get(t.id, "")}


def _playlist_json(pl: picker.Playlist, lib: Library, ch: Choices, genre: str, verdicts=None) -> dict:
    _, engine = STATE["store"], STATE["engine"]
    ev = engine.view(lib, ch)[3]
    try:
        genre = engine.list_id(lib, ch, genre, [s.track.id for s in pl.steps])
    except ValueError:
        genre = ""
    named = engine.lists_for(lib, ch).named(genre)
    cues = {}
    for c in plan_cues(pl.tracks, engine.config(ch)):
        cues.setdefault(c.content_id, []).append({"slot": c.slot, "pad": traktor_nml.HOTCUE.get(c.slot, 0) + 1,
                                                  "at": fmt(c.seconds), "s": round(c.seconds, 2),
                                                  "what": c.comment.replace("djnext ", "")})
    steps = [{**_track(s.track, ev, verdicts), "why": s.why, "get": lib.links.get(s.track.id, []),
              "mine": s.track.id in ch.files,
              "cues": sorted(cues.get(s.track.id, []), key=lambda c: c["slot"])} for s in pl.steps]
    return {"steps": steps, "ids": [s.track.id for s in pl.steps], "shape": pl.shape, "genre": genre,
            "shape_name": picker.SHAPES.get(pl.shape, pl.shape),
            "name": f"{named.name if named else 'djnext'} {datetime.now():%d %b %H.%M}"}


@app.get("/")
def index():
    return FileResponse(str(STATIC / "index.html"), headers={"Cache-Control": "no-cache"})


@app.get("/healthz")
def healthz():
    return {"ok": True, "version": __version__}


@app.post("/api/open")
def open_profile(body: OpenIn):
    user = _user(body.link)
    _, worker, _ = _parts()
    worker.want(user)
    return {"user": user}


@app.post("/api/status")
def status(body: Base):
    store, worker, engine = _parts()
    user = _user(body.user)
    worker.want(user)
    out = {"user": user, "version": __version__, "reading": user in worker.reading and not worker.reading[user],
           "error": worker.reading.get(user) or "", "now": dict(worker.now)}
    lib = engine.library(user)
    if lib is None:
        return out
    ch = Choices.of(body.choices)
    pool, pc, verdicts, ev = engine.view(lib, ch)
    lists = engine.lists_for(lib, ch)
    c = lib.counts
    ahead = 0
    for other in worker.waiting:
        if other == user:
            break
        ahead += len(worker.todo_listen(other))
    left = len(worker.todo_listen(user))
    out.update({
        "counts": {**c, "removed": pc["removed"], "duplicate": pc["duplicate"], "clips": pc["not_a_track"],
                   "left": left, "minutes": math.ceil((left + min(ahead, 4 * left)) * SECONDS_PER_TRACK / 60) if left else 0},
        "pool": len(pool),
        "genres": [{"id": m.id, "name": m.name, "count": sum(1 for t in pool if verdicts[t.id].genre == m.id),
                    "guessed": 0, "lo": 0 if m.id == mixlists.OTHER else round(m.lo),
                    "hi": 0 if m.id == mixlists.OTHER else round(m.hi), "artists": m.artists}
                   for m in lists.lists],
        "tracks": sorted((_track(t, ev, verdicts) for t in pool), key=lambda d: d["label"].lower()),
        "removed": [_track(t, ev) for t in lib.tracks if t.id in set(ch.removed)],
    })
    return out


@app.post("/api/playlist")
def make_playlist(body: MakeIn):
    lib = _lib(_user(body.user))
    ch = Choices.of(body.choices)
    try:
        pl, verdicts, genre = STATE["engine"].make(lib, ch, body.genre, body.length, body.shape, body.start_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return _playlist_json(pl, lib, ch, genre, verdicts)


@app.post("/api/playlist/view")
def view_playlist(body: ListIn):
    lib = _lib(_user(body.user))
    ch = Choices.of(body.choices)
    try:
        pl = STATE["engine"].restep(lib, ch, body.ids, body.shape)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return _playlist_json(pl, lib, ch, body.genre, STATE["engine"].view(lib, ch)[2])


@app.post("/api/playlist/options")
def options(body: ListIn):
    lib = _lib(_user(body.user))
    ch = Choices.of(body.choices)
    try:
        alts = STATE["engine"].options(lib, ch, body.ids, body.position, body.genre)
    except ValueError as e:
        raise HTTPException(400, str(e))
    ev = STATE["engine"].view(lib, ch)[3]
    return {"options": [{**_track(m.track, ev), "why": m.why} for m in alts]}


@app.post("/api/playlist/replace")
def replace(body: ListIn):
    lib = _lib(_user(body.user))
    ch = Choices.of(body.choices)
    if not 0 <= body.position < len(body.ids) or body.track_id not in {t.id for t in lib.tracks}:
        raise HTTPException(400, "That track can't go there.")
    ids = list(body.ids)
    ids[body.position] = body.track_id
    pl = STATE["engine"].restep(lib, ch, ids, body.shape)
    return _playlist_json(pl, lib, ch, body.genre, STATE["engine"].view(lib, ch)[2])


@app.post("/api/playlist/rebuild_from")
def rebuild_from(body: ListIn):
    lib = _lib(_user(body.user))
    ch = Choices.of(body.choices)
    try:
        pl = STATE["engine"].rebuild_from(lib, ch, body.ids, body.position, body.genre, body.shape)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return _playlist_json(pl, lib, ch, body.genre, STATE["engine"].view(lib, ch)[2])


@app.post("/api/playlist/outside")
def outside(body: ListIn):
    import urllib.parse

    lib = _lib(_user(body.user))
    try:
        found, checked = STATE["engine"].outside(lib, body.ids, body.position)
    except ValueError as e:
        raise HTTPException(400, str(e))
    out = []
    for o in found:
        bits = []
        if o.after:
            bits.append(f"played straight after this in {o.after} DJ set{'s' if o.after > 1 else ''}")
        if o.near:
            bits.append(f"close after it in {o.near} more")
        if o.into_next:
            bits.append("and it led into your next track")
        q = urllib.parse.quote(f"{o.artist} {o.title.split('[')[0]}".strip())
        out.append({"artist": o.artist, "title": o.title.split(" [")[0], "why": ", ".join(bits),
                    "example": o.sets[0], "soundcloud": f"https://soundcloud.com/search/sounds?q={q}"})
    return {"tracks": out, "checked": checked}


@app.post("/api/match")
def match_files(body: MatchIn):
    """Which liked track each of these song files is (from the file names only), and every like to choose from."""
    lib = _lib(_user(body.user))
    heard = {t.id for t in lib.tracks}
    likes = sorted(lib.likes, key=lambda x: x[0] not in heard)  # a second upload of a song: the heard one
    got = song_files.match([n for n in body.names[:500] if n.lower().endswith(song_files.AUDIO)], likes)
    return {"matches": got, "likes": sorted(({"id": i, "label": f"{a} – {t}" if a else t} for i, a, t in lib.likes),
                                            key=lambda x: x["label"].lower())}


@app.post("/api/file")
async def song_file(request: Request, user: str, sid: str, name: str = ""):
    """One song file from the visitor's computer (the request body): what djnext hears in it. The file is
    deleted as soon as it's read. If SoundCloud never let djnext hear this track (copy-protected), what's heard
    here is kept for it (the tempo, key and phrases, never the audio), so it can go in playlists from now on."""
    store, worker, _ = _parts()
    u = _user(user)
    p = store.profile(u) or {}
    if sid not in {x["id"] for x in p.get("likes", [])}:
        raise HTTPException(400, "That song isn't one of your SoundCloud likes.")
    ext = Path(name).suffix.lower()
    if ext not in song_files.AUDIO:
        raise HTTPException(400, "djnext reads MP3, WAV, AIFF, FLAC, M4A and OGG files.")
    folder = tempfile.mkdtemp(prefix="djnext-file-")
    path = os.path.join(folder, "song" + ext)
    size = 0
    try:
        with open(path, "wb") as f:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_FILE_MB * 1024 * 1024:
                    raise HTTPException(413, f"That file is over {MAX_FILE_MB} MB.")
                f.write(chunk)
        if size < 50_000:
            raise HTTPException(400, "That file is too small to be a song.")

        def hear():
            with worker.file_lock:
                return worker.hear_file(path)
        entry = await run_in_threadpool(hear)
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        log.warning("file %s (%s): %r", sid, name, e)
        raise HTTPException(422, "djnext couldn't read that file. Is it a song (MP3, WAV, AIFF, FLAC)?")
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    is_set = ((store.tracks.get(sid) or {}).get("duration") or 0) > MAX_S  # DJ sets and mixes never go in playlists
    with store.lock:
        if not store.analysed(sid) and not is_set:
            store.heard[sid] = {**entry, "from_file": True, "checked": datetime.now().isoformat(timespec="seconds")}
            store.touch("heard")
    an = entry["an"]
    return {"an": an, "bitrate": int(size * 8 / an["duration"]) if an.get("duration") else 0}


@app.post("/api/traktor")
def traktor(body: TraktorIn):
    """The playlist as a Traktor playlist file, with the songs that are on the pendrive, in playlist order.
    Hot cues come from the visitor's own files: 5 cue in, 6 swap the bass, 7 start the next song."""
    lib = _lib(_user(body.user))
    ch = Choices.of(body.choices)
    volume = (body.volume or "").strip()
    if not volume or len(volume) > 80 or "/" in volume or ":" in volume:
        raise HTTPException(400, "Choose your pendrive first.")
    pl = STATE["engine"].restep(lib, ch, body.ids, body.shape)
    songs: Dict[str, traktor_nml.SongFile] = {}
    for t in pl.tracks:
        info, an = body.paths.get(t.id) or {}, ch.files.get(t.id) or {}
        path = str(info.get("path") or "")
        if an and traktor_nml.safe_path(path):
            songs[t.id] = traktor_nml.SongFile(path, int(info.get("size") or 0), float(an.get("first_downbeat") or 0))
    keep = [t for t in pl.tracks if t.id in songs]
    if not keep:
        raise HTTPException(400, "None of this playlist's songs are on your pendrive yet.")
    name = (body.name or "").strip()[:80] or f"djnext {datetime.now():%d %b %H.%M}"
    cues = plan_cues(keep, STATE["engine"].config(ch))
    shown = []  # Traktor shows the real artist and title, not the label's upload name
    for t in keep:
        artist, title = names.display(t)
        shown.append(dataclasses.replace(t, artist=artist, title=title))
    text = traktor_nml.playlist_nml(name, shown, songs, cues, volume)
    fname = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "", name).strip(" .") or "djnext"
    return {"nml": text, "file": f"{fname}.nml", "count": len(keep),
            "left_out": [t.id for t in pl.tracks if t.id not in songs]}


def serve(port: int = 7860, host: str = "127.0.0.1") -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    setup()
    uvicorn.run(app, host=host, port=port, log_level="warning")
