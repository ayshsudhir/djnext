"""djnext on the web: paste a SoundCloud profile, get playlists from its likes with hot cues for rekordbox.

Run locally:  djnext site            (http://127.0.0.1:7860)
On Hugging Face Spaces the Dockerfile starts it the same way.
"""
from __future__ import annotations

import logging
import math
import re
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel

from .. import __version__
from ..core import genres, names, picker
from ..core.structure import fmt
from ..export.rekordbox_cues import plan_cues
from ..export.rekordbox_xml import playlist_xml
from . import sc
from .engine import Choices, Engine, Library
from .store import Store
from .worker import Worker

STATIC = Path(__file__).parent / "static"
SECONDS_PER_TRACK = 12  # listening, on the website's computer (for the "about N minutes" estimate)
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
    cues = {}
    for c in plan_cues(pl.tracks, engine.config(ch)):
        cues.setdefault(c.content_id, []).append({"slot": c.slot, "at": fmt(c.seconds), "s": round(c.seconds, 2),
                                                  "what": c.comment.replace("djnext ", "")})
    steps = [{**_track(s.track, ev, verdicts), "why": s.why,
              "cues": sorted(cues.get(s.track.id, []), key=lambda c: c["slot"])} for s in pl.steps]
    return {"steps": steps, "ids": [s.track.id for s in pl.steps], "shape": pl.shape, "genre": genre,
            "shape_name": picker.SHAPES.get(pl.shape, pl.shape),
            "name": f"{genres.NAMES.get(genre, 'djnext')} {datetime.now():%d %b %H.%M}"}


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
        "genres": [{"id": g, "name": name, "count": sum(1 for t in pool if verdicts[t.id].genre == g),
                    "guessed": sum(1 for t in pool if verdicts[t.id].genre == g and not verdicts[t.id].sure)}
                   for g, name in genres.GENRES],
        "tracks": sorted((_track(t, ev, verdicts) for t in pool), key=lambda d: d["label"].lower()),
        "removed": [_track(t, ev) for t in lib.tracks if t.id in set(ch.removed)],
    })
    return out


@app.post("/api/playlist")
def make_playlist(body: MakeIn):
    if body.genre not in genres.NAMES:
        raise HTTPException(400, "Pick a genre first.")
    lib = _lib(_user(body.user))
    ch = Choices.of(body.choices)
    try:
        pl, verdicts = STATE["engine"].make(lib, ch, body.genre, body.length, body.shape, body.start_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return _playlist_json(pl, lib, ch, body.genre, verdicts)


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


@app.post("/api/xml")
def xml(body: ListIn):
    """The playlist as a rekordbox XML file, with hot cues E (cue in), F (swap the bass), G (start the next)."""
    lib = _lib(_user(body.user))
    ch = Choices.of(body.choices)
    pl = STATE["engine"].restep(lib, ch, body.ids, body.shape)
    name = (body.name or "").strip()[:80] or f"djnext {datetime.now():%d %b %H.%M}"
    text = playlist_xml(name, pl.tracks, plan_cues(pl.tracks, STATE["engine"].config(ch)), version=__version__)
    fname = re.sub(r"[^A-Za-z0-9 ._-]+", "", name).strip().replace(" ", "_") or "djnext"
    return Response(text, media_type="application/xml",
                    headers={"Content-Disposition": f'attachment; filename="{fname}.xml"'})


def serve(port: int = 7860, host: str = "127.0.0.1") -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    setup()
    uvicorn.run(app, host=host, port=port, log_level="warning")
