"""Lists of songs that mix together (core/lists.py)."""
import numpy as np

from djnext.core import lists, picker
from djnext.core.models import Track

RNG = np.random.default_rng(7)


def song(i, bpm, artist="Someone"):
    return Track(str(i), f"Song {i}", artist=f"{artist} {i}", bpm=bpm, key="8A", duration=360)


def evidence(sounds):
    ev = picker.Evidence()
    ev.set_sound({k: v / np.linalg.norm(v) for k, v in sounds.items()})
    return ev


def blob(centre, n):
    return [centre + 0.15 * RNG.standard_normal(32) for _ in range(n)]


def test_a_list_never_spans_more_than_a_few_bpm():
    tracks = [song(i, 124 + (i % 9) * 0.5) for i in range(18)] + [song(100 + i, 140 + i * 0.5) for i in range(14)]
    tracks.append(song(999, 160))
    centre = RNG.standard_normal(32)
    ev = evidence({t.id: v for t, v in zip(tracks, blob(centre, len(tracks)))})
    got = lists.build(tracks, ev, {t.id: {"Electronic---Techno": 1.0} for t in tracks})
    for m in got.lists:
        if m.id != lists.OTHER:
            assert m.hi <= m.lo * (1 + lists.SPAN) + 1e-9, (m.name, m.lo, m.hi)
    assert got.of["999"] == lists.OTHER  # 160 BPM mixes with nothing here
    assert got.of["0"] != got.of["100"]  # 124 and 140 never share a list


def test_songs_that_sound_alike_go_together():
    a, b = RNG.standard_normal(32), RNG.standard_normal(32)
    tracks = [song(i, 128) for i in range(24)]
    sounds = dict(zip([t.id for t in tracks], blob(a, 12) + blob(b, 12)))
    styles = {t.id: {"Electronic---Deep House" if int(t.id) < 12 else "Electronic---Speed Garage": 1.0} for t in tracks}
    got = lists.build(tracks, evidence(sounds), styles)
    first = {got.of[str(i)] for i in range(12)}
    second = {got.of[str(i)] for i in range(12, 24)}
    assert len(first) == 1 and len(second) == 1 and first != second
    names = {m.name for m in got.lists}
    assert {"Deep House", "Speed Garage"} <= names  # named after the style that sets each apart
    assert got.why["0"].startswith("goes with ")


def test_a_song_that_sounds_in_between_goes_where_djs_play_it():
    a, b = RNG.standard_normal(32), RNG.standard_normal(32)
    tracks = [song(i, 128) for i in range(26)]
    sounds = dict(zip([t.id for t in tracks[:24]], blob(a, 12) + blob(b, 12)))
    sounds["24"] = sounds["25"] = (a + b) / 2  # sounds like both lists
    ev = evidence(sounds)
    for x in range(12):  # DJs play 24 with the first list and 25 with the second
        ev.dj_same_set[frozenset(("24", str(x)))] = 3
        ev.dj_same_set[frozenset(("25", str(x + 12)))] = 3
    styles = {t.id: {"Electronic---Tech House": 1.0} for t in tracks}
    got = lists.build(tracks, ev, styles)
    assert got.of["0"] != got.of["12"]
    assert got.of["24"] == got.of["0"] and got.of["25"] == got.of["12"]


def test_your_moves_win_and_old_list_ids_still_find_their_songs():
    a, b = RNG.standard_normal(32), RNG.standard_normal(32)
    tracks = [song(i, 124 + i * 0.2) for i in range(12)] + [song(i, 140 + (i - 12) * 0.3) for i in range(12, 24)]
    ev = evidence(dict(zip([t.id for t in tracks], blob(a, 12) + blob(b, 12))))
    styles = {t.id: {"Electronic---Techno": 1.0} for t in tracks}
    before = lists.build(tracks, ev, styles)
    hard = before.of["20"]
    moved = lists.build(tracks, ev, styles, moves={"3": hard})
    assert moved.of["3"] == moved.resolve(hard) and moved.why["3"] == "you put it here"
    m = moved.named(moved.of["3"])
    assert m.lo >= 140  # a song you moved doesn't stretch the list's tempo range
    assert before.resolve("list:5") == before.of["5"] and before.resolve("list:nope") is None
    assert lists.build(tracks, ev, styles, moves={"3": "other"}).of["3"] == lists.OTHER
