"""The website: its own audio analysis, the Traktor playlist file, song files, the shared work queue and the pages."""
import xml.etree.ElementTree as ET
from datetime import datetime

import numpy as np
import pytest
from conftest import LIKED

from djnext.export import traktor_nml
from djnext.export.cues import CuePlan
from djnext.ingest import analyse
from djnext.site import files as song_files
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


# ---------- the Traktor playlist file ----------

def test_traktor_file_has_songs_on_the_pendrive_grid_and_hot_cues():
    tracks = LIKED[:3]
    songs = {t.id: traktor_nml.SongFile(f"djnext/Tracks/Song {i} & co.mp3", 9_000_000, 0.5)
             for i, t in enumerate(tracks)}
    cues = [CuePlan(tracks[0].id, "G", 200.5, "djnext NEXT > start B"),
            CuePlan(tracks[1].id, "E", 12.25, 'djnext IN (play on A\'s 3:20) & "more"'),
            CuePlan(tracks[1].id, "F", 40.0, "djnext SWAP: swap the bass here")]
    text = traktor_nml.playlist_nml("My <set>", tracks, songs, cues, "PENDRIVE")
    root = ET.fromstring(text)
    assert root.tag == "NML" and root.get("VERSION") == "19"
    entries = root.findall("COLLECTION/ENTRY")
    assert len(entries) == 3 and root.find("COLLECTION").get("ENTRIES") == "3"
    loc = entries[1].find("LOCATION")
    assert (loc.get("VOLUME"), loc.get("DIR"), loc.get("FILE")) == ("PENDRIVE", "/:djnext/:Tracks/:", "Song 1 & co.mp3")
    assert entries[1].find("MUSICAL_KEY").get("VALUE") == "16"  # 9A = E minor
    assert entries[1].find("INFO").get("FILESIZE") == str(9_000_000 // 1024)
    marks = {(c.get("TYPE"), c.get("HOTCUE")): float(c.get("START")) for c in entries[1].findall("CUE_V2")}
    assert marks[("4", "0")] == 500.0  # the grid on the first downbeat, in milliseconds, on hot cue 1
    assert marks[("0", "4")] == 12250.0 and marks[("0", "5")] == 40000.0  # hot cues 5 and 6
    assert marks[("3", "-1")] == 12250.0  # loads where it's cued in
    assert entries[0].find("CUE_V2[@HOTCUE='6']").get("NAME") == "djnext NEXT > start B"
    pl = root.find("PLAYLISTS/NODE/SUBNODES/NODE")
    assert pl.get("TYPE") == "PLAYLIST" and pl.get("NAME") == "My <set>"
    keys = [k.get("KEY") for k in pl.findall("PLAYLIST/ENTRY/PRIMARYKEY")]
    assert keys == [f"PENDRIVE/:djnext/:Tracks/:Song {i} & co.mp3" for i in range(3)]
    assert "/>" not in text  # Traktor writes every tag with its own end tag


def test_traktor_keys_cover_every_camelot_key():
    assert sorted(traktor_nml.TRAKTOR_KEY.values()) == list(range(24))
    assert traktor_nml.TRAKTOR_KEY["8A"] == 21 and traktor_nml.TRAKTOR_KEY["8B"] == 0  # A minor, C major
    assert traktor_nml.TRAKTOR_KEY["5A"] == 12  # C minor


@pytest.mark.parametrize("path,ok", [("djnext/Tracks/a.mp3", True), ("a.mp3", True), ("/abs/a.mp3", False),
                                     ("djnext/../a.mp3", False), ("x:/a.mp3", False), ("a\\b.mp3", False),
                                     ("", False), ("djnext//a.mp3", False)])
def test_only_paths_inside_the_pendrive(path, ok):
    assert traktor_nml.safe_path(path) is ok


# ---------- which like is this file? ----------

LIKES = [("1", "Beltran", "Smack Yo'"), ("2", "Chris Lake", "Turn Off The Lights"),
         ("3", "Chris Lake", "Turn Off The Lights (Deeper Purpose & BRN Remix)"), ("4", "Odd Mob", "System"),
         ("5", "Label Records", "Odd Mob - Left To Right"), ("6", "Odd Mob", "Left To Right")]


@pytest.mark.parametrize("name,sid", [
    ("Beltran - Smack Yo (Extended Mix).wav", "1"),
    ("01. Beltran - Smack Yo [FREE DOWNLOAD].mp3", "1"),
    ("Beltran - Smack Yo EP - 01 Smack Yo.flac", "1"),
    ("Chris Lake - Turn Off The Lights (Extended Mix).aiff", "2"),
    ("Chris Lake - Turn Off The Lights (Deeper Purpose & BRN Remix).wav", "3"),
    ("System.mp3", "4"),
    ("Odd Mob - Left To Right.mp3", "5"),  # two uploads of one song: the first in the list
    ("Fisher - Losing It.mp3", None), ("Track 01.wav", None),
])
def test_file_names_find_their_like(name, sid):
    assert song_files.match([name], LIKES)[name] == sid


def test_where_to_get_a_track():
    free = sc.links({"buy": "https://hypeddit.com/x/y", "buy_label": "FREE DL"}, "A", "B")
    assert free == [{"label": "Free download", "url": "https://hypeddit.com/x/y", "free": True}]
    shop = sc.links({"buy": "https://www.beatport.com/release/x/1", "buy_label": "Buy"}, "A", "B")
    assert shop[0]["label"] == "Buy on Beatport" and len(shop) == 1
    none = sc.links({}, "Odd Mob", "Left To Right")
    assert [l["label"] for l in none] == ["Find on Beatport", "Bandcamp"] and "Odd%20Mob%20Left" in none[0]["url"]
    sc_dl = sc.links({"sc_download": True, "url": "https://soundcloud.com/a/b"}, "A", "B")
    assert sc_dl[0]["free"] and sc_dl[0]["url"] == "https://soundcloud.com/a/b"
    assert sc._api_track({"purchase_url": "javascript:alert(1)", "duration": 1000})["buy"] == ""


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

    w = Worker(s, listen_fn=listen, details_fn=lambda sid: {"title": sid, "artist": "x", "duration": 300.0},
               meta_fn=lambda ids: {})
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

    w = Worker(s, listen_fn=listen, details_fn=details, meta_fn=lambda ids: {})
    w.want("a")
    w.listen_step()
    assert s.heard["1"]["protected"] and s.gave_up("1")
    assert s.heard["2"]["not_a_track"] and s.gave_up("2")
    assert s.heard["3"]["failed"] == 1 and not s.gave_up("3") and s.tried_today("3")
    assert w.todo_listen("a") == []  # tried today: again tomorrow


def test_go_plus_songs_wait_for_your_file(tmp_path):
    """SoundCloud Go+ tracks: others only hear a 30-second preview. Not a clip, and not analysed from the preview."""
    from djnext.site.engine import Engine

    s = store_with(tmp_path, {"a": ["1", "2"]})
    streamed = []

    def listen(sid, info):
        streamed.append(sid)
        return {"v": 1, "styles": {}, "an": {"bpm": 128}, "av": ANALYSIS_VERSION, "heard_s": 30.0, "preview": True}

    meta = {"1": {"title": "Nazareth", "duration": 211.6, "preview_only": True, "buy": ""}}
    w = Worker(s, listen_fn=listen, details_fn=lambda sid: {"title": sid, "duration": 211.6},
               meta_fn=lambda ids: {i: meta[i] for i in ids if i in meta})
    w.want("a")
    w.listen_step()
    assert s.heard["1"]["protected"] and s.heard["1"]["preview_only"] and streamed == ["2"]  # SoundCloud said so
    assert s.heard["2"]["preview_only"] and not s.analysed("2")  # only a preview came through: not used
    assert Engine(s).library("a").counts["preview_only"] == 2


def test_misfiled_go_plus_songs_are_looked_at_again_but_sets_stay_out(tmp_path):
    s = store_with(tmp_path, {"a": ["song", "set"]})
    s.tracks["song"] = {"title": "Nazareth", "duration": 211.6, "checked": "x", "buy": ""}  # full length known now
    s.tracks["set"] = {"title": "Sunrise Set @ Club Space", "duration": 179 * 60.0, "checked": "x", "buy": ""}
    for sid in ("song", "set"):
        s.heard[sid] = {"not_a_track": True, "last_try": "2026-12-11"}  # filed when SoundCloud gave a preview's 30 s
    assert not s.gave_up("song") and s.gave_up("set")
    w = Worker(s, listen_fn=lambda sid, info: {"v": 1, "an": {"bpm": 128}, "av": ANALYSIS_VERSION, "preview": True},
               meta_fn=lambda ids: {})
    w.want("a")
    assert w.todo_listen("a") == ["song"]
    w.listen_step()
    assert s.heard["song"]["preview_only"] and s.heard["set"] == {"not_a_track": True, "last_try": "2026-12-11"}


def test_likes_read_earlier_get_their_download_links(tmp_path):
    import time

    s = store_with(tmp_path, {"a": ["1", "2", "3"]})
    s.tracks["1"] = {"title": "old", "checked": "x"}  # from before djnext asked where to get tracks
    asked = []

    def meta(ids):
        asked.append(list(ids))
        return {"1": {"title": "One", "buy": "https://hypeddit.com/x", "buy_label": "Free download"},
                "2": {"title": "Two", "buy": ""}}

    w = Worker(s, meta_fn=meta, likes_fn=lambda u: [])
    w.want("a")
    for _ in range(100):
        if asked and not w.filling:
            break
        time.sleep(0.02)
    assert asked == [["1", "2", "3"]]
    assert s.tracks["1"]["buy"] == "https://hypeddit.com/x" and s.tracks["1"]["title"] == "One"
    assert s.tracks["3"] == {"buy": ""}  # SoundCloud didn't know it: not asked again
    w.want("a")
    time.sleep(0.05)
    assert len(asked) == 1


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
    w = Worker(s, likes_fn=lambda u: (_ for _ in ()).throw(AssertionError("no SoundCloud in tests")),
               meta_fn=lambda ids: {})
    site.setup(s, start_worker=False, worker=w)
    c = TestClient(site.app)
    c.store, c.worker = s, w
    return c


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

    # two of the songs are on the pendrive: the Traktor playlist has just those, in order
    an = {i: client.store.heard[i]["an"] for i in ids[:2]}
    paths = {i: {"path": f"djnext/Tracks/{i}.mp3", "size": 5_000_000} for i in ids[:2]}
    r = client.post("/api/traktor", json={**me(ids=ids, genre=genre, name="Fri night / test", volume="STICK",
                                                paths=paths), "choices": {"files": an}}).json()
    assert r["file"] == "Fri night  test.nml" and r["count"] == 2 and r["left_out"] == ids[2:]
    root = ET.fromstring(r["nml"])
    assert [k.get("KEY") for k in root.findall("PLAYLISTS/NODE/SUBNODES/NODE/PLAYLIST/ENTRY/PRIMARYKEY")] == \
           [f"STICK/:djnext/:Tracks/:{i}.mp3" for i in ids[:2]]
    assert client.post("/api/traktor", json=me(ids=ids, genre=genre, volume="STICK", paths=paths)).status_code == 400
    assert client.post("/api/traktor", json={**me(ids=ids, genre=genre, volume="", paths=paths),
                                             "choices": {"files": an}}).status_code == 400


def test_genre_moves_come_from_the_browser(client):
    s = client.post("/api/status", json=me()).json()
    t = s["tracks"][0]
    target = next(g["id"] for g in s["genres"] if g["id"] != t["genre"])
    moved = client.post("/api/status", json={**me(), "choices": {"genres": {t["id"]: target}}}).json()
    assert next(x for x in moved["tracks"] if x["id"] == t["id"])["genre"] == target


def test_a_longer_file_moves_the_hot_cues(client):
    """The visitor's file is an extended mix: 8 bars more intro than the SoundCloud upload. The cue to start it
    moves with the music (8 bars later), and its tempo and phrases come from the file."""
    s = client.post("/api/status", json=me()).json()
    genre = max(s["genres"], key=lambda g: g["count"])["id"]
    p = client.post("/api/playlist", json=me(genre=genre, length=4)).json()
    ids = p["ids"]
    b = ids[1]
    an = dict(client.store.heard[b]["an"])
    shift = 8 * 4  # beats
    period = 60.0 / an["bpm"]
    longer = {**an, "first_beat": an["first_beat"], "beats": an["beats"] + shift,
              "duration": an["duration"] + shift * period,
              "phrases": [["Intro", 1, 1 + shift]] + [[lab, a + shift, e + shift] for lab, a, e in an["phrases"]]}
    plain = client.post("/api/playlist/view", json=me(ids=ids, genre=genre)).json()
    mine = client.post("/api/playlist/view", json={**me(ids=ids, genre=genre), "choices": {"files": {b: longer}}}).json()
    cue = lambda pl: next(c["s"] for c in pl["steps"][1]["cues"] if c["slot"] == "E")
    assert mine["steps"][1]["mine"] and not plain["steps"][1]["mine"]
    assert abs(cue(mine) - cue(plain) - shift * period) < 0.05
    assert {c["pad"] for st in mine["steps"] for c in st["cues"]} <= {5, 6, 7}


def test_pendrive_only_playlists(client):
    s = client.post("/api/status", json=me()).json()
    genre = max(s["genres"], key=lambda g: g["count"])["id"]
    mine = [t["id"] for t in s["tracks"] if t["genre"] == genre][:4]
    st = client.post("/api/status", json={**me(), "choices": {"only": mine}}).json()
    assert st["pool"] == 4
    p = client.post("/api/playlist", json={**me(genre=genre, length=8), "choices": {"only": mine}}).json()
    assert set(p["ids"]) <= set(mine)


def test_song_files_are_matched_heard_and_shared(client, monkeypatch):
    from djnext.core.names import display

    lib_tracks = LIKED[:3]
    names = ["%s - %s (Extended Mix).wav" % display(t) for t in lib_tracks] + ["Nobody - Nothing.mp3", "notes.txt"]
    m = client.post("/api/match", json=me(names=names)).json()
    assert [m["matches"][n] for n in names[:3]] == [t.soundcloud_id for t in lib_tracks]
    assert m["matches"]["Nobody - Nothing.mp3"] is None and "notes.txt" not in m["matches"]
    assert len(m["likes"]) == len(LIKED)

    # a liked track SoundCloud wouldn't play (copy-protected): the file's analysis is kept for it
    sid = LIKED[0].soundcloud_id
    store = client.store
    store.heard[sid] = {"protected": True}
    heard_an = dict(entry(LIKED[0])["an"], bpm=126.0)
    seen = {}

    def hear_file(path, info=None):
        import os
        seen["size"] = os.path.getsize(path)
        seen["path"] = path
        return {"v": 1, "styles": {}, "an": heard_an, "av": ANALYSIS_VERSION}

    monkeypatch.setattr(client.worker, "hear_file", hear_file)
    r = client.post(f"/api/file?user=me&sid={sid}&name=Song.WAV", content=b"x" * 60_000)
    assert r.status_code == 200 and r.json()["an"]["bpm"] == 126.0
    assert seen["size"] == 60_000
    import os
    assert not os.path.exists(seen["path"])  # deleted straight away
    assert store.analysed(sid) and store.heard[sid]["from_file"]

    assert client.post(f"/api/file?user=me&sid=999&name=a.mp3", content=b"x" * 60_000).status_code == 400
    assert client.post(f"/api/file?user=me&sid={sid}&name=a.exe", content=b"x" * 60_000).status_code == 400
    assert client.post(f"/api/file?user=me&sid={sid}&name=a.mp3", content=b"x" * 10).status_code == 400


def test_likes_listing_entries():
    e = sc._entry_track({"url": "https://soundcloud.com/waxmotif/age-of-love-remix", "id": 123, "title": "Age"})
    assert e == {"id": "123", "title": "Age", "artist": "", "url": "https://soundcloud.com/waxmotif/age-of-love-remix"}
    assert sc._entry_track({"url": "https://api.soundcloud.com/tracks/456"})["id"] == "456"
    assert sc._entry_track({"url": "https://soundcloud.com/u/sets/my-list", "id": 9}) is None  # a liked playlist


def test_dj_sets_stay_out_even_with_a_song_file(client, monkeypatch):
    dj_set = next(t for t in LIKED if t.duration > 15 * 60)
    sid = dj_set.soundcloud_id
    six_min = dict(entry(dj_set)["an"], duration=360.0)
    st = client.post("/api/status", json={**me(), "choices": {"files": {sid: six_min}}}).json()
    assert sid not in {t["id"] for t in st["tracks"]}

    client.store.heard[sid] = {"not_a_track": True, "last_try": "2026-12-11"}
    monkeypatch.setattr(client.worker, "hear_file", lambda path, info=None: {"v": 1, "an": six_min, "av": ANALYSIS_VERSION})
    assert client.post(f"/api/file?user=me&sid={sid}&name=set.mp3", content=b"x" * 60_000).status_code == 200
    assert client.store.heard[sid] == {"not_a_track": True, "last_try": "2026-12-11"}  # not kept for a set
