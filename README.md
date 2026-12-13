# 🎧 djnext

**The next track, from your own SoundCloud likes, so the dance floor never stops.** Paste your SoundCloud profile: djnext sorts your likes into lists of songs that mix together (each within a few BPM, named after their style: deep house, speed garage, hard techno…), makes a playlist from the one you choose where every track mixes cleanly into the next, and puts it on your pendrive for **Traktor**, with hot cues already set.

- 🎯 **Only your likes:** it never suggests a track you haven't liked on SoundCloud.
- 🗂️ **Lists that mix:** djnext listens to each like once (streamed, audio deleted straight after) and groups songs that sound alike and that DJs play together. A list never spans more than 6% in tempo (about 128–135 BPM), so any two songs in it can be mixed. Songs that fit nowhere go to **Other**; move any song to another list and it stays there.
- 🔗 **Tested pairs first:** tracks professional DJs have played back to back (from public DJ tracklists) come first. Your own past sets are not used.
- 🎚️ **Smooth flow:** tempo within 5%, compatible keys, long intros to blend over, never the same artist twice in a row.
- 💾 **On your pendrive:** you bring the song files (djnext shows where to buy or download each one). djnext copies them to the pendrive with the playlist as a Traktor playlist file, and hot cues where to cue in, swap the bass and start the next track.

djnext never downloads songs for you, and keeps no audio.

---

## 📖 How to use it

djnext runs in **Google Chrome** (or Edge) on a computer: only those browsers let a web page write to your pendrive.

1. Paste **your SoundCloud profile link** (for example `https://soundcloud.com/your-name`; your likes must be public). The first time, djnext listens to each like once, so give it a few minutes.
2. Pick a **list** and press **Make playlist**. Don't like a pick? Swap it for one of the other options.
3. Press **Add song files** (or drag them onto the page). djnext matches each file to the right like by its name. For songs you don't have yet, use the **Get the file** links.
4. Plug in your pendrive and press **Put on pendrive**, then choose the pendrive itself (from the sidebar of the window that opens).
5. In Traktor: right-click **Playlists** → **Import Playlist** → your pendrive → **djnext** → **Playlists**, and pick the playlist.

Hot cues: **1** the first beat of a bar (the beat grid), **5** cue in (the song also loads there), **6** swap the bass, **7** start the next song.

---

## 👩‍💻 For developers

### Run from the code
```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/djnext site --port 7861    # then open http://127.0.0.1:7861 in Chrome
.venv/bin/pytest
```
Data goes to `data/site` (or the folder in `DJNEXT_DATA`); the listening model is downloaded once into `data/models`.

### How it works
- **Your likes:** read from the public SoundCloud likes page with yt-dlp (track list only); details and buy/download links in batches of 50 from SoundCloud's track API (`site/sc.py`).
- **Listening:** each like is streamed once into a temp folder and deleted after. `ingest/analyse.py` finds tempo, key (Camelot), beat grid, bars and phrases; `ingest/listen.py` runs the [Discogs-EffNet](https://essentia.upf.edu/models.html) model (Essentia + ONNX Runtime, 400 Discogs styles) over the whole track. Kept in `data/site/heard.json`: the numbers, never the audio.
- **Lists:** `core/lists.py` scores every pair of songs on how alike they sound, their Discogs styles, how often DJs play them together (MixesDB), tempo and genre family, then groups them (shared nearest neighbours, average linkage) so no list spans more than 6% in tempo. Each list is named after the style that sets it apart from the others; songs you move always stay where you put them.
- **DJ pairs:** each track is searched on [MixesDB](https://www.mixesdb.com)'s public API, and the tracklists that contain it are cached (`ingest/mixesdb.py`). A line only counts as the same track when the title **and** an artist or remixer match (`core/names.py`).
- **One move (A → B):** `core/picker.py: move` scores tempo, key, DJ back-to-back pairs, same-set and same-scene links, intro length and how alike they sound. `mixable` is the hard gate: within 5% tempo and at most one Camelot step.
- **The playlist:** a beam search over moves (`build`) plus flow rules: an energy shape, tempo that climbs rather than saw-tooths, no shared artist or remixer back to back, and a balance of well-known and deeper tracks.
- **Your song files:** matched to likes by file name (`site/files.py`), heard once on the server (then deleted) so tempo, phrases and cues follow your version of the song.
- **Hot cues:** `core/mix_points.py` lines up B's drop with a phrase change in A; `export/cues.py` plans them and `export/traktor_nml.py` writes the Traktor playlist (`.nml`) with the cues on hot cues 5, 6 and 7.
- **The pendrive:** the page writes `djnext/Tracks`, `djnext/Playlists` and `djnext/djnext.json` through Chrome's File System Access API.

### Hosting it for others
`Dockerfile` runs the site as a container; `packaging/hf/deploy.py` puts it on Hugging Face Spaces (Docker Spaces need a PRO plan there, so the GitHub workflow that runs it is switched off).

### Disclaimer and licence
djnext is an independent hobby project, **not affiliated with or endorsed by** Native Instruments, Traktor, SoundCloud or MixesDB.
- SoundCloud is read through public pages with [yt-dlp](https://github.com/yt-dlp/yt-dlp): the list of your likes, their details, and each track streamed once so djnext can listen to it. **No audio is kept.**
- djnext doesn't download songs. You bring your own files, bought or downloaded where the artist allows it.
- The listening model (Discogs-EffNet, Music Technology Group, Universitat Pompeu Fabra) is free for non-commercial use (CC BY-NC-ND 4.0).
- DJ pairs come from MixesDB's public search, one request per second.
- Licence: MIT (see [LICENSE](LICENSE)).
