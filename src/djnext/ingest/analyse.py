"""Work out what rekordbox's analysis gives, from the audio itself: tempo, key, beat grid, bars and phrases.

Used by the website, which has no rekordbox. One pass over the audio (streamed, then deleted), giving:
  - tempo: snapped to a whole BPM when it's that close (dance music is made on a whole-number grid)
  - beat grid: one steady grid, placed on the kicks (not the off-beat hi-hats)
  - bars: which beat is the 1, where things change (new sounds, the bass coming in) on bar starts
  - phrases: 8-bar blocks grouped into parts where the sound changes, each with how full it sounds
    (bass counts most), labelled Intro / Build / Drop / Breakdown / Outro from those levels
  - key: Camelot, with a key profile made for electronic dance music (agrees with rekordbox on about 9 in 10)
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Tuple

import numpy as np

from ..core.camelot import to_camelot
from ..core.structure import Phrase, TrackStructure

SR = 44100
HOP = 512  # 11.6 ms per frame
# six bands: three low ones to tell the kick (30-100 Hz) from the bass line, then mids, presence and air.
# low = the first three together, mid = the fourth, high = the last two (as in rekordbox's 3-band waveform)
EDGES = (30.0, 60.0, 100.0, 150.0, 2000.0, 6000.0, 16000.0)
LEVEL_POWER = 0.25  # loudness curve that matches rekordbox's waveform heights best (checked on 60 tracks)
# key profiles: the first one is used. "edmm" (made for electronic dance music) agreed with rekordbox most often
# on the test tracks; the others are kept too, so a later switch doesn't mean listening to everything again
KEY_PROFILES = ("edmm", "braw", "edma")
PHRASE_BARS = 8
CHANGE = 0.35  # how different two 8-bar blocks must sound (0..1) to start a new part


@dataclass
class Analysis:
    bpm: float
    key: Optional[str]
    duration: float
    structure: TrackStructure
    first_beat: float  # seconds
    first_downbeat: float  # seconds
    keys: Optional[dict] = None  # key by each profile in KEY_PROFILES

    def as_dict(self) -> dict:
        st = self.structure
        return {"bpm": self.bpm, "key": self.key, "keys": self.keys or {}, "duration": round(self.duration, 2),
                "first_beat": round(self.first_beat, 4), "first_downbeat": round(self.first_downbeat, 4),
                "phrases": [[p.label, p.start_beat, p.end_beat] for p in st.phrases],
                "energy": [round(e, 3) for e in st.energy], "beats": len(st.beat_times)}


def structure_from(d: dict) -> Optional[TrackStructure]:
    """Rebuild the structure from as_dict() (beat grid is steady, so first beat + tempo + count is enough)."""
    if not d or not d.get("bpm") or not d.get("phrases"):
        return None
    period = 60.0 / d["bpm"]
    times = [d["first_beat"] + i * period for i in range(int(d["beats"]))]
    st = TrackStructure(bpm=d["bpm"], beat_times=times)
    for label, a, b in d["phrases"]:
        st.phrases.append(Phrase(label, int(a), int(b), st.time_at_beat(int(a)), st.time_at_beat(int(b))))
    st.energy = list(d.get("energy") or [])
    return st


# ---------- the pieces ----------

def _bands(audio: np.ndarray) -> np.ndarray:
    """Energy per frame in the six bands: shape (6, frames)."""
    import essentia.standard as es

    window = es.Windowing(type="hann")
    spectrum = es.Spectrum()
    n = 2048
    freqs = np.fft.rfftfreq(n, 1.0 / SR)
    masks = [(freqs >= lo) & (freqs < hi) for lo, hi in zip(EDGES, EDGES[1:])]
    rows = []
    for frame in es.FrameGenerator(audio, frameSize=n, hopSize=HOP, startFromZero=True):
        s = spectrum(window(frame)) ** 2
        rows.append([float(s[m].sum()) for m in masks])
    m = np.array(rows, dtype=np.float64) if rows else np.zeros((1, len(EDGES) - 1))
    return m.T


def three(b6: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    return b6[0] + b6[1] + b6[2], b6[3], b6[4] + b6[5]


def _onsets(energy: np.ndarray) -> np.ndarray:
    """How much the band gets louder from one frame to the next (log scale, rises only)."""
    e = np.log1p(energy / (np.median(energy) + 1e-12))
    d = np.diff(e, prepend=e[0])
    return np.maximum(d, 0.0)


def _tempo(audio: np.ndarray) -> float:
    import essentia.standard as es

    most = 8 * 60 * SR  # the tempo detector runs out of room on very long audio: the middle 8 minutes is plenty
    if len(audio) > most:
        mid = (len(audio) - most) // 2
        audio = audio[mid:mid + most]
    bpm = float(es.RhythmExtractor2013(method="multifeature")(audio)[0])
    while 0 < bpm < 80:
        bpm *= 2
    while bpm > 200:
        bpm /= 2
    return bpm


def _grid(b6: np.ndarray, bpm: float) -> Tuple[float, float]:
    """(bpm, first beat seconds): the steady grid that lands on the kicks.
    Tries the whole-number tempo next to the estimate and the estimate itself, and every phase. A beat is where
    the kick band (30-100 Hz) and the low end (30-150 Hz) jump up, and not where the hi-hats are (they sit on the
    off-beat in house and techno): right on 27 of 31 test tracks, against rekordbox's own grid."""
    fps = SR / HOP
    k100, k150, hats = _onsets(b6[0] + b6[1]), _onsets(b6[0] + b6[1] + b6[2]), _onsets(b6[4])
    n = len(k100)
    candidates = {round(bpm, 2)}
    for whole in (np.floor(bpm), np.ceil(bpm)):
        if abs(bpm - whole) <= 0.75:
            candidates.add(float(whole))
    if abs(bpm - round(bpm * 2) / 2) <= 0.15:
        candidates.add(round(bpm * 2) / 2)

    def mean_at(sig: np.ndarray, pos: np.ndarray) -> float:
        lo = np.floor(pos).astype(int)
        frac = pos - lo
        return float(np.mean(sig[lo] * (1 - frac) + sig[lo + 1] * frac)) + 1e-9

    best = (-np.inf, bpm, 0.0)
    for b in sorted(candidates):
        period_f = 60.0 / b * fps
        beats_n = int((n - 1) / period_f)
        if beats_n < 8:
            continue
        idx0 = np.arange(beats_n) * period_f
        for ph in np.arange(0.0, period_f, 0.25):
            pos = idx0 + ph
            pos = pos[pos < n - 1]
            s = np.log(mean_at(k100, pos)) + 2 * np.log(mean_at(k150, pos)) - 0.5 * np.log(mean_at(hats, pos))
            if float(b).is_integer():
                s += 0.05  # a small head start for whole-number tempos: that's what the track was made at
            if s > best[0]:
                best = (s, b, ph / fps)
    _, b, first = best
    return float(b), float(first)


def _per_beat(rows: np.ndarray, times: List[float], period: float) -> np.ndarray:
    """Mean of each row (band) over each beat: shape (beats, rows)."""
    fps = SR / HOP
    n = rows.shape[1]
    out = []
    for a in times:
        i = int(a * fps)
        j = max(i + 1, int((a + period) * fps))
        out.append(rows[:, i:j].mean(axis=1) if i < n else np.zeros(rows.shape[0]))
    return np.array(out)


def _fullness_frames(b6: np.ndarray) -> np.ndarray:
    """How full the sound is in each frame, on the same scale as rekordbox's 3-band waveform:
    each band on a gentle loudness curve, bass counting most."""
    def norm(x: np.ndarray) -> np.ndarray:
        y = x ** LEVEL_POWER
        return y / (np.percentile(y, 90) + 1e-12)

    lo, mid, hi = three(b6)
    return 0.6 * norm(lo) + 0.2 * norm(mid) + 0.2 * norm(hi)


def _downbeat(levels: np.ndarray) -> int:
    """Which of the first four beats is the 1: changes in the sound happen on the 1 of a bar (and the strongest
    changes on the 1 of a phrase), so pick the offset where beat-to-beat changes pile up."""
    if len(levels) < 16:
        return 0
    change = np.abs(np.diff(levels, axis=0)).sum(axis=1)
    change = np.concatenate([[0.0], change])
    scores = []
    for off in range(4):
        bar_starts = change[off::4]
        phrase = change[off::32]  # every 8 bars counts extra: the 1 of a phrase is where new parts begin
        scores.append(float(np.sum(bar_starts) + 2.0 * np.sum(phrase)))
    return int(np.argmax(scores))


def _per_bar(per_beat: np.ndarray, first: int) -> np.ndarray:
    """One row per whole bar, starting at beat index `first`."""
    rows = [per_beat[i:i + 4].mean(axis=0) for i in range(first, len(per_beat) - 3, 4)]
    return np.array(rows) if rows else np.zeros((0, per_beat.shape[1] if per_beat.ndim == 2 else 1))


def _parts(bars: np.ndarray) -> List[int]:
    """Bar numbers (0-based) where a new part starts: on 8-bar boundaries where the sound changes enough.
    Also checks 4-bar steps, as some tracks shift by half a phrase."""
    n = len(bars)
    if n == 0:
        return [0]
    spread = bars.std(axis=0) + 1e-6
    z = (bars - bars.mean(axis=0)) / spread
    starts = [0]

    def diff_at(b: int, w: int = 4) -> float:
        a0, a1 = max(0, b - w), b
        b0, b1 = b, min(n, b + w)
        if a1 - a0 < 2 or b1 - b0 < 2:
            return 0.0
        return float(np.abs(z[a0:a1].mean(axis=0) - z[b0:b1].mean(axis=0)).mean())

    for b in range(PHRASE_BARS, n - 3, PHRASE_BARS):
        if diff_at(b) >= CHANGE * 2 and b - starts[-1] >= 4:
            starts.append(b)
            continue
        for alt in (b - 4, b + 4):  # a change half a phrase off the 8-bar grid
            if 4 <= alt < n - 3 and alt - starts[-1] >= 8 and diff_at(alt) >= CHANGE * 3:
                starts.append(alt)
                break
    return starts


def _phrases(parts: List[int], n_bars: int) -> List[Tuple[int, int, int]]:
    """(start bar, end bar, part index): each part cut into 8-bar phrases, as DJs count them
    (a last bit under 4 bars joins the phrase before it)."""
    out: List[Tuple[int, int, int]] = []
    for k, a in enumerate(parts):
        b = parts[k + 1] if k + 1 < len(parts) else n_bars
        cuts = list(range(a, b, PHRASE_BARS))
        if len(cuts) > 1 and b - cuts[-1] < 4:
            cuts.pop()
        for i, c in enumerate(cuts):
            out.append((c, cuts[i + 1] if i + 1 < len(cuts) else b, k))
    return [p for p in out if p[1] > p[0]]


def _label(energy: List[float]) -> List[str]:
    """Names for the parts from how full each one sounds (rekordbox 'high' mood names)."""
    n = len(energy)
    if n == 0:
        return []
    loud = [e >= 0.75 for e in energy]
    labels = []
    first_loud = next((i for i, x in enumerate(loud) if x), None)
    last_loud = max((i for i, x in enumerate(loud) if x), default=None)
    for i, e in enumerate(energy):
        if i == 0 and (first_loud is None or first_loud > 0):
            labels.append("Intro")
        elif loud[i]:
            labels.append("Drop")
        elif last_loud is not None and i > last_loud:
            labels.append("Outro")
        elif i + 1 < n and loud[i + 1] and e < energy[i + 1]:
            labels.append("Build")
        else:
            labels.append("Breakdown")
    return labels


# ---------- all of it ----------

def features(audio: np.ndarray) -> dict:
    """Everything the analysis needs from the audio (the audio itself isn't kept): band levels per frame,
    a first tempo estimate and the key. audio: mono float32 at 44.1 kHz."""
    import essentia.standard as es

    keys = {}
    for profile in KEY_PROFILES:
        k, scale, _ = es.KeyExtractor(profileType=profile)(audio)
        keys[profile] = to_camelot(k + ("m" if scale == "minor" else ""))
    return {"bands": _bands(audio).astype(np.float32), "tempo": _tempo(audio), "key": keys[KEY_PROFILES[0]],
            "keys": keys, "duration": len(audio) / SR}


def from_features(f: dict) -> Analysis:
    b6 = np.asarray(f["bands"], dtype=np.float64)
    duration = float(f["duration"])
    bpm, first = _grid(b6, float(f["tempo"]))
    period = 60.0 / bpm
    times = [float(t) for t in np.arange(first, duration, period)]
    if len(times) < 16:
        raise ValueError("too short to find bars and phrases")
    levels = np.log1p(_per_beat(b6, times, period) / (np.median(_per_beat(b6, times, period), axis=0) + 1e-12))
    off = _downbeat(levels)
    bars = _per_bar(levels, off)
    full_frames = _fullness_frames(b6)
    ref = float(np.sort(full_frames)[int(0.9 * (len(full_frames) - 1))]) or 1.0
    full_bars = _per_bar(_per_beat(full_frames[None, :], times, period), off)[:, 0] / ref
    n_bars = len(bars)
    parts = _parts(bars)
    part_energy = [float(np.mean(full_bars[a:(parts[k + 1] if k + 1 < len(parts) else n_bars)]))
                   for k, a in enumerate(parts)]
    part_label = _label([min(1.0, e) for e in part_energy])
    st = TrackStructure(bpm=bpm, beat_times=times)
    for a, b, k in _phrases(parts, n_bars):
        a_beat, b_beat = off + 4 * a + 1, off + 4 * b + 1  # 1-based beat numbers
        st.phrases.append(Phrase(part_label[k], a_beat, b_beat, st.time_at_beat(a_beat), st.time_at_beat(b_beat)))
        st.energy.append(min(1.0, float(np.mean(full_bars[a:b]))))
    return Analysis(bpm=round(bpm, 2), key=f["key"], duration=duration, structure=st, first_beat=float(first),
                    first_downbeat=times[off], keys=f.get("keys"))


def analyse(audio: np.ndarray) -> Analysis:
    """audio: mono float32 at 44.1 kHz."""
    return from_features(features(audio))


def load_audio(path: str) -> np.ndarray:
    import essentia.standard as es

    return es.MonoLoader(filename=path, sampleRate=SR)()
