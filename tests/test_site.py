"""The website: its own audio analysis, the rekordbox file, the shared work queue and the pages."""
import xml.etree.ElementTree as ET
from datetime import datetime

import numpy as np
import pytest
from conftest import LIKED

from djnext.export.rekordbox_cues import CuePlan
from djnext.export.rekordbox_xml import playlist_xml
from djnext.ingest import analyse
from djnext.site import sc
from djnext.site.store import ANALYSIS_VERSION, Store
from djnext.site.worker import Worker


# ---------- analysis from the sound ----------

def synthetic(bpm=128.0, bars=96, intro_bars=16, first=0.25):
    """Six-band levels of a made-up house track: a kick on every beat, hats on the off-beats, and the bass and
    mids coming in after the intro (the 'drop'), dropping out again for an 8-bar breakdown in the middle."""
    fps = analyse.SR / analyse.HOP
    period = 60.0 / bpm
    duration = first + bars * 4 * period + 2
    n = int(duration * fps)
    b6 = np.full((6, n), 1e-4)
    t = np.arange(n) / fps
    for i in range(bars * 4):
        at = int((first + i * period) * fps)
        bar = i // 4
        loud = bar >= intro_bars and not (48 <= bar < 56)
        b6[0, at:at + 6] += 1.0  # kick
        b6[1, at:at + 6] += 0.8
        off = int((first + (i + 0.5) * period) * fps)
        b6[4, off:off + 3] += 0.5  # hats on the off-beat
        b6[5, off:off + 3] += 0.3
        if loud:
            b6[2, at:at + int(period * fps)] += 0.6  # bass
            b6[3, at:at + int(period * fps)] += 0.4  # mids
    return {"bands": b6.astype(np.float32), "tempo": bpm + 0.2, "key": "8A", "duration": float(t[-1])}


def test_analysis_finds_tempo_grid_and_drop():
    a = analyse.from_features(synthetic())
    assert a.bpm == 128.0  # snapped to the whole number
    assert abs(a.first_beat - 0.25) < 0.02  # on the kick, not the off-beat hats
    st = a.structure
    assert st.phrases[0].label == "Intro"
    drop = next(p for p in st.phrases if p.label == "Drop")
    bar = 4 * 60.0 / 128.0
    assert abs((drop.start_s - a.first_downbeat) / bar - 16) <= 1  # the bass comes in after 16 bars
    assert all(p.bars <= 11 for p in st.phrases)  # counted in 8-bar phrases (a short rest joins the last one)
    after = st.phrases[st.phrases.index(drop):]
    assert any(p.label in ("Breakdown", "Build") for p in after)  # the quiet 8 bars in the middle


def test_analysis_round_trips_through_the_cache():
    a = analyse.from_features(synthetic())
    st = analyse.structure_from(a.as_dict())
    assert [(p.label, p.start_beat, p.end_beat) for p in st.phrases] == \
           [(p.label, p.start_beat, p.end_beat) for p in a.structure.phrases]
    assert abs(st.phrases[3].start_s - a.structure.phrases[3].start_s) < 1e-3
    assert st.energy == [round(e, 3) for e in a.structure.energy]


def test_too_short_is_refused():
    with pytest.raises(ValueError):
        analyse.from_features(synthetic(bars=2))


# ---------- the rekordbox file ----------

def test_xml_has_playlist_tracks_and_hot_cues():
    tracks = LIKED[:3]
    cues = [CuePlan(tracks[0].id, "G", 200.5, "djnext NEXT > start B"),
            CuePlan(tracks[1].id, "E", 12.25, 'djnext IN (play on A\'s 3:20) & "more"'),
            CuePlan(tracks[1].id, "F", 40.0, "djnext SWAP: swap the bass here")]
    root = ET.fromstring(playlist_xml("My <set>", tracks, cues, version="9.9"))
    coll = root.find("COLLECTION")
    assert coll.get("Entries") == "3"
    t1 = coll.findall("TRACK")[1]
    assert t1.get("Location") == f"soundcloud:tracks:{tracks[1].soundcloud_id}"
    assert t1.get("Tonality") == "Em"  # 9A
    marks = t1.findall("POSITION_MARK")
    assert [(m.get("Num"), m.get("Start")) for m in marks] == [("4", "12.250"), ("5", "40.000")]
    pl = root.find("PLAYLISTS/NODE/NODE/NODE")
    assert pl.get("Name") == "My <set>" and [t.get("Key") for t in pl.findall("TRACK")] == ["1", "2", "3"]


# ---------- SoundCloud links ----------

@pytest.mark.parametrize("raw,user", [
    ("https://soundcloud.com/aysh-sudhir-636191153", "aysh-sudhir-636191153"),
    ("soundcloud.com/some_one/likes?si=abc", "some_one"),
    ("  dj-x  ", "dj-x"),
    ("has space", None), ("", None), ("https://soundcloud.com/", None),
])
def test_profile_links(raw, user):
    assert sc.user_from_link(raw) == user


# ---------- the shared queue ----------

def store_with(tmp_path, likes_by_user):
    s = Store(tmp_path)
    for user, ids in likes_by_user.items():
        s.set_likes(user, [{"id": i, "title": f"t{i}", "url": ""} for i in ids])
    return s


def test_profiles_take_turns_and_nothing_is_listened_to_twice(tmp_path):
    s = store_with(tmp_path, {"a": [str(i) for i in range(10)], "b": ["5", "50", "51"]})
    heard = []

    def listen(sid, info):
        heard.append(sid)
        return {"v": 1, "styles": {"Electronic---Techno": 1.0}, "an": {"bpm": 128}, "av": ANALYSIS_VERSION}

    w = Worker(s, listen_fn=listen, details_fn=lambda sid: {"title": sid, "artist": "x", "duration": 300.0})
    w.want("a")
    w.want("b")
    assert w.listen_step()  # a's first 4
    assert w.listen_step()  # then b's turn
    assert heard[:4] == ["0", "1", "2", "3"] and heard[4:7] == ["5", "50", "51"]
    while w.listen_step():
        pass
    assert sorted(heard) == sorted(set(heard))  # "5" is liked by both, heard once
    assert not w.todo_listen("a") and not w.todo_listen("b")


def test_protected_clips_and_failures(tmp_path):
    s = store_with(tmp_path, {"a": ["1", "2", "3"]})

    def details(sid):
        if sid == "1":
            raise sc.Protected("DRM")
        return {"title": sid, "duration": 30.0 if sid == "2" else 300.0}

    def listen(sid, info):
        raise RuntimeError("network")

    w = Worker(s, listen_fn=listen, details_fn=details)
    w.want("a")
    w.listen_step()
    assert s.heard["1"]["protected"] and s.gave_up("1")
    assert s.heard["2"]["not_a_track"] and s.gave_up("2")
    assert s.heard["3"]["failed"] == 1 and not s.gave_up("3") and s.tried_today("3")
    assert w.todo_listen("a") == []  # tried today: again tomorrow


def test_store_saves_and_loads(tmp_path):
    s = store_with(tmp_path, {"Someone": ["1"]})
    s.heard["1"] = {"an": {"bpm": 120}, "av": ANALYSIS_VERSION}
    s.touch("heard")
    assert set(s.save()) == {"profiles", "heard"}
    again = Store(tmp_path)
    assert again.profile("someone")["likes"][0]["id"] == "1" and again.analysed("1")


# ---------- the pages ----------

def entry(t):
    st = t.structure
    return {"v": 1, "styles": {}, "av": ANALYSIS_VERSION, "an": {
        "bpm": t.bpm, "key": t.key, "duration": t.duration, "first_beat": st.beat_times[0],
        "first_downbeat": st.beat_times[0], "beats": len(st.beat_times),
        "phrases": [[p.label, p.start_beat, p.end_beat] for p in st.phrases], "energy": []}}


@pytest.fixture()
def client(tmp_path):
    from fastapi.testclient import TestClient

    from djnext.site import app as site

    s = Store(tmp_path)
    tracks = [t for t in LIKED]
    s.set_likes("me", [{"id": t.soundcloud_id, "title": t.title, "url": f"https://soundcloud.com/x/{t.id}"}
                       for t in tracks])
    for t in tracks:
        sid = t.soundcloud_id
        s.tracks[sid] = {"title": t.title, "artist": t.artist, "genre": t.genre, "duration": t.duration,
                         "checked": datetime.now().isoformat()}
        s.heard[sid] = entry(t)
        s.dj.tracks[sid] = {"checked": "x", "sets": []}
    s.touch("heard")
    w = Worker(s, likes_fn=lambda u: (_ for _ in ()).throw(AssertionError("no SoundCloud in tests")))
    site.setup(s, start_worker=False, worker=w)
    return TestClient(site.app)


def me(**kw):
    return {"user": "https://soundcloud.com/me", "choices": {}, **kw}


def test_status_lists_genres_and_tracks(client):
    s = client.post("/api/status", json=me()).json()
    assert s["user"] == "me" and s["counts"]["likes"] == len(LIKED)
    assert s["pool"] >= 10
    by_genre = {g["id"]: g["count"] for g in s["genres"]}
    assert sum(by_genre.values()) == s["pool"]
    assert client.post("/api/status", json={"user": "has space"}).status_code == 400


def test_make_view_replace_redo_and_download(client):
    s = client.post("/api/status", json=me()).json()
    genre = max(s["genres"], key=lambda g: g["count"])["id"]
    p = client.post("/api/playlist", json=me(genre=genre, length=5)).json()
    assert len(p["ids"]) >= 3 and p["steps"][0]["why"] == "opener"
    assert any(c["slot"] == "E" for st in p["steps"][1:] for c in st["cues"])
    ids = p["ids"]

    o = client.post("/api/playlist/options", json=me(ids=ids, position=1, genre=genre)).json()
    if o["options"]:
        r = client.post("/api/playlist/replace", json=me(ids=ids, position=1, track_id=o["options"][0]["id"],
                                                          genre=genre)).json()
        assert r["ids"][1] == o["options"][0]["id"]

    redo = client.post("/api/playlist/rebuild_from", json=me(ids=ids, position=1, genre=genre)).json()
    assert redo["ids"][0] == ids[0] and redo["ids"][1] != ids[1]

    # the page keeps "Don't use" itself and asks for the playlist again without that track
    gone = ids[2]
    v = client.post("/api/playlist/view", json={**me(ids=[i for i in ids if i != gone], genre=genre),
                                                "choices": {"removed": [gone]}}).json()
    assert gone not in v["ids"]
    st = client.post("/api/status", json={**me(), "choices": {"removed": [gone]}}).json()
    assert gone not in {t["id"] for t in st["tracks"]} and st["removed"][0]["id"] == gone

    r = client.post("/api/xml", json=me(ids=ids, genre=genre, name="Fri night / test"))
    assert r.status_code == 200 and 'filename="Fri_night__test.xml"' in r.headers["content-disposition"]
    root = ET.fromstring(r.text)
    assert len(root.find("COLLECTION").findall("TRACK")) == len(ids)


def test_genre_moves_come_from_the_browser(client):
    s = client.post("/api/status", json=me()).json()
    t = s["tracks"][0]
    target = next(g["id"] for g in s["genres"] if g["id"] != t["genre"])
    moved = client.post("/api/status", json={**me(), "choices": {"genres": {t["id"]: target}}}).json()
    assert next(x for x in moved["tracks"] if x["id"] == t["id"])["genre"] == target
