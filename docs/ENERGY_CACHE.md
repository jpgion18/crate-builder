# Energy analysis cache (for other tools, e.g. LiteBoard)

The Energy tab stores its results in a SQLite file in Crate Builder's own
data folder. It never writes to audio files or `_Serato_`.

**Location:** `~/.crate_builder/energy_analysis.sqlite`
(`crate_builder/energy_store.py`, `STORE_PATH`)

**Table `energy`** (one row per audio file):

| column        | type    | meaning |
|---------------|---------|---------|
| `path`        | text PK | absolute file path, as Serato's database V2 resolves it (`/Users/...`) |
| `size`        | integer | file size in bytes when analyzed |
| `mtime`       | real    | file modified time (seconds, rounded to 3 dp) when analyzed |
| `status`      | text    | `ok`, `error` (couldn't decode) or `skipped` (unsupported format, e.g. `.m4a`) |
| `features`    | text    | JSON, only when `status = ok` (see below) |
| `error`       | text    | reason for `error` / `skipped` |
| `analyzed_at` | real    | Unix time of the analysis |
| `version`     | integer | `ANALYZER_VERSION` from `energy_analysis.py` (currently 1) |

A row is current only if `size`, `mtime` and `version` all still match;
otherwise treat it as missing.

**`features` JSON** (from a ~60 s excerpt out of the middle of the track):

```json
{"loudness_db": -11.8, "brightness": 0.0912, "centroid_hz": 2875.4,
 "onset_rate": 4.21, "duration": 243.6}
```

- `loudness_db`: mean RMS level in dBFS, silent frames ignored
- `brightness`: share of spectral power above 4 kHz (0-1)
- `centroid_hz`: spectral centroid
- `onset_rate`: detected hits per second
- `duration`: full track length in seconds

**The 1-10 score is not stored.** The Energy tab computes it when results
are shown: `energy_analysis.fit_model()` calibrates on the selected tracks
that also have a Mixed In Key Energy (needs 30+), else
`energy_analysis.default_score()`. Serato's BPM (folded into 70-140 by
`parse_bpm`) is an input to both.

**Per-window measurements** (not cached): `energy_analysis.windowed_features(samples, sr, window_seconds)`
returns `start`, `loudness_db`, `brightness`, `bass` (<150 Hz share),
`centroid_hz` and `onset_rate` for each window. `load_excerpt()` /
`frame_features()` / `summarize()` are importable on their own.

Open the database read-only from other tools
(`sqlite3.connect("file:...?mode=ro", uri=True)`); Crate Builder may be
writing to it during a run.

## Score export: `~/.crate_builder/energy_scores.json`

Written at the end of every Analyze run (including a stopped one), atomically
(temp file in the same folder + rename), so a reader never sees half a file.
It covers every analyzed track in that Serato library, scored with one
calibration over the whole library. Tracks not yet analyzed, or that failed,
are left out.

```json
{
  "schema_version": 1,
  "generated_at": "2026-12-11T17:50:00Z",
  "analyzer_version": 1,
  "calibration": {"calibrated": true, "trained_on": 812, "min_needed": 30},
  "tracks": [
    {"path": "/Users/me/Music/Song.mp3", "size": 9812345, "mtime": 1733900000.123,
     "artist": "Artist", "title": "Song", "bpm": "124", "mik_energy": 7, "score": 7.4}
  ]
}
```

- `path`: absolute, exactly as Serato's database V2 resolves it; no normalization.
- `size` / `mtime`: the file's current size and modified time (seconds) when
  the export was written. If they differ from the file on disk, the score is stale.
- `score`: 1-10, one decimal. `mik_energy` is Mixed In Key's integer, or null.
- `bpm`: Serato's BPM text as stored (may be empty).
