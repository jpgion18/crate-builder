# Crate Builder

A free, local alternative to services like cratehackers.com: paste a CSV, a
Spotify playlist URL, a Dropbox/Google Drive share link, or a plain track
list, and it fuzzy-matches those tracks against your local music library and
writes a new Serato crate, a Rekordbox playlist, or both. Rekordbox-only DJs
don't need Serato at all.

Everything runs on your own machine — your music files, your Serato
database, and the matching all stay local. Nothing is uploaded anywhere
except the one API call needed to read a playlist or shared file's contents
(Spotify, or a Dropbox/Google Drive share link), if you use one of those
input methods.

## How it works

1. **Scan** — recursively walks a music folder and reads ID3/tag metadata
   (title/artist/album) via `mutagen`, falling back to parsing the filename
   when tags are missing. If a Serato `_Serato_` folder is also set, its
   `database V2` metadata is overlaid on top of the scan — Serato's own
   title/artist/album is usually more accurate than raw file tags (it's what
   you actually see and edit in Serato, and edits there don't always get
   written back to the file), so it wins wherever it has a value.
2. **Parse input** — auto-detects whether your pasted text is a Spotify
   playlist URL, a Dropbox/Google Drive/Docs/Sheets share link, a CSV (with
   or without a header row), or a plain `Artist - Title` list. A share link
   is only followed if it's public ("Anyone with the link") — no Dropbox or
   Google login involved, same as opening it in an incognito tab. A Google
   Doc is read as plain text and a Google Sheet as CSV; an uploaded Dropbox
   or Drive file needs to actually be a `.txt`/`.csv` (not a `.docx`/`.pdf`
   or other binary format).
3. **Match** — fuzzy-matches each input track against your library using
   `rapidfuzz`, stripping noise like "(Official Audio)" / "feat. ..." before
   scoring. Anything below the match threshold is flagged for manual review
   with a "Find match" search box instead of being silently dropped. When two
   or more library tracks are both genuine matches and too close in score to
   call — commonly different remixes/edits of the same track — the row is
   flagged "ambiguous" and lists the close candidates so you confirm which
   one instead of it silently picking one for you. Every listed track (a
   confirmed match, a "Find match" search result, or an ambiguous candidate)
   has a ▶ button that loads it into a preview player docked at the bottom of
   the page, so you can actually listen before committing — especially useful
   for telling remixes apart by ear. Matching isn't strictly 1:1, either — a
   "+ Add another version" button on every row lets one input line add more
   than one library track to the crate (e.g. a Jump Off edit alongside the
   Extended Version of the same song, to mix one into the other).
4. **Build** — depending on **Build for**: writes a new `.crate` file into
   your Serato `_Serato_/Subcrates` folder, so it shows up as a new crate
   next time you open Serato; and/or saves a **Rekordbox playlist** as an
   XML file to import into Rekordbox (see the Rekordbox tab's **?** for the
   steps). The Rekordbox playlist needs no Serato folder, and keeps any
   Serato cues, loops and beatgrids the files already have. Your choice is
   remembered.

### Year/Genre Breakdown

When the pasted input is a Spotify playlist URL, a "Get Year/Genre
Breakdown (CSV)" button pulls each track's release year and genre,
downloads a per-track CSV, and shows an on-page summary — how many tracks
fall into each decade and each genre — so you can eyeball what era/genre
a client's playlist actually leans toward (e.g. a bride's requests)
without opening a spreadsheet, before deciding what else from your own
library fits alongside the must-plays. A track missing year/genre data
counts toward an explicit "Unknown" bucket rather than being silently
dropped, and a track with more than one genre tag (an artist can have
several) counts toward each of them. Year comes free with the normal
playlist fetch; genre only exists at the *artist* level in Spotify's API
(never per-track), so this makes one extra API call per unique artist in
the playlist — for a big playlist that can take a few seconds, and a
lookup failing for one artist just leaves that artist's tracks with an
empty genre rather than failing the whole export.

## Discover tab

A separate **Discover** page (nav link at the top) for finding new music
from what other working DJs are actually playing — useful for breaking out
of a rut. Paste in a tracklist copied from 1001tracklists, a Beatport chart,
a Mixcloud/SoundCloud mix description, or a Spotify playlist URL, tag it
with a source (e.g. "Solomun @ Tomorrowland 2026"), and it checks each
track against your library. Anything you don't already have gets added to
a persistent **Discovery Log** — a running "to check out" list stored
locally in `discovery_log.json` (gitignored) that survives across
sessions, dedupes overlapping tracklists automatically, and lets you mark
each entry as new / acquired / dismissed as you work through it. You can also
upload a file (.xlsx, .csv or .txt): every tab of an Excel workbook is read,
you tick the ones you want, and the log records which tab each song came
from. Export it
to CSV anytime, or check off entries and **"Build a Crate from Selected"**
to send them straight into the main Crate Builder page — the log isn't a
dead end, whatever you've saved up over time can become a real crate
whenever you're ready.

This is paste-based rather than a live crawler — sites like
1001tracklists and Beatport don't offer public APIs, and scraping them
would be a ToS/legal gray area, so you bring the tracklist and this tool
does the cross-referencing.

**Sources** on the same page let you bookmark where you go looking for
music — a Spotify playlist, a DJ pool, a tracklist site — organized by the
kind of gig it's for (Wedding / Brunch / Happy Hour / Club Open / General).
Pick a category tab, quick-add one of the suggested starters or save your
own, then pick it from the dropdown next to "Source" to pre-fill that field
before pasting — saved sources are just reusable labels, not something that
fetches on your behalf. Categories only organize this bookmark list; the
Discovery Log itself stays one flat list either way.

The plain-text parser also now handles a couple more formats: "Title by
Artist" (in addition to "Artist - Title"), and strips trailing mix
timestamps like `[03:14]` before matching.

## Library Tools tab

Housekeeping for your local library, separate from matching/building a
crate:

- **Duplicate finder** — reads Serato's own database file directly (the
  `database V2` file inside your `_Serato_` folder), not a rescan of your
  music folder, so it's exactly what Serato itself sees and needs no
  separate library folder for this part. Groups tracks that look like the
  same song: exact matches after normalizing case/punctuation/noise words,
  plus close variants (like a missing featured-artist credit) that share
  the same title, and shows each file's path, year/key/energy/pool-source,
  size and how many crates it's in.
- **Duplicate cleanup** — tick the groups to fix and pick the copy to keep
  in each (a best guess is preselected). Crate Builder then removes the
  other copies from Serato's `database V2`, points every crate that had a
  removed copy at the kept copy instead (so no crate loses a song), and
  either moves the removed files to `~/Crate Builder Removed Duplicates/`
  or leaves them on disk. Nothing is ever deleted outright. Before each
  run it backs up `database V2` and every `.crate` to
  `~/.crate_builder/serato_backups/`, and **Past cleanups** undoes any run
  (library, crates and moved files). Quit Serato DJ first: it saves its
  library on quit and would overwrite the cleanup. It refuses to run while
  it can see Serato open. Undo runs newest first. Clean, explicit and radio
  edit versions of a song are listed as likely matches and start unticked.
  Only the `_Serato_` folder you point it at is
  edited, so tracks on an external drive that has its own `_Serato_`
  folder aren't touched.
- **Year check** — cross-checks each track's tagged year against
  MusicBrainz, since Serato's own year tags aren't always reliable. This is
  a review tool, not an auto-corrector — nothing gets written back on its
  own; a flagged mismatch gets a button that jumps straight into the
  Metadata Editor (below) to fix it by hand, backup included. Results are
  cached locally (`~/.crate_builder/year_check_results.json`), so
  already-checked tracks are skipped on the next run — stop partway
  through a big library and pick back up later, even across an app
  restart, instead of starting over. Runs at MusicBrainz's real rate limit
  (1 request/second), so a full library can take a while; the "Check up to
  N tracks" field lets you do it in batches.
- **Metadata editor** — search your library, pick a track, and edit its
  title/artist/album/genre/year/track number. This is the one part of
  crate-builder that changes your actual music files rather than only
  reading them (or, like crate-building, writing new files elsewhere) —
  so every save backs up the original file first
  (`~/.crate_builder/tag_backups/`, keyed by file path, one backup per
  edit — not just the first one, so you can step back through a history of
  changes). The **Recent backups** list on the same page can restore any
  of them with one click.

Not currently pulled from Spotify: release year and other metadata could
in principle come from a matched Spotify track, but that's not wired up
yet. Spotify's "audio features" data (danceability, energy, etc.) isn't an
option at all — Spotify deprecated that whole API for new apps in late
2024, which includes crate-builder's shared app.

## Rekordbox tab

Turns Serato crates into Rekordbox playlists, with hot cues, memory cues,
saved loops and beatgrids, so a crate you built (or any crate in your
library) can also go to a gig on Rekordbox. It's **read-only on your Serato
library and music files**: the only thing written is the XML file you save.

1. Open **Rekordbox** in the top bar. Your crates load from the Serato
   folder (change it if yours lives elsewhere). Tick the crates to convert;
   ticking a crate ticks the crates nested inside it.
2. **Preview** lists every track with its hot cues, memory cues, loops and
   BPM, plus anything that won't carry over (a missing file, a track with no
   beatgrid). Nothing is saved. **Copy report** copies the full text
   version.
3. **Export to Rekordbox** saves the XML file.
4. In Rekordbox: Settings → View → Layout, turn on **rekordbox xml**. Then
   Settings → Advanced → Database → rekordbox xml, and choose the file. The
   playlists appear under **rekordbox xml** in the sidebar: right-click one
   and choose **Import Playlist**. The **?** on the tab shows these steps too.

Building a crate on the main page? Set **Build for** to *Rekordbox
playlist* or *Serato crate + Rekordbox playlist* to save the XML in the same
step; Rekordbox-only DJs can leave the Serato folder empty.

Options:
- **Cues:** *Hot cues + matching memory cues* (default) puts each Serato hot
  cue in the same Rekordbox slot (cue 1 → A) and adds a memory cue at the
  same spot. Or *Hot cues only* / *Memory cues only*. Saved loops become
  memory loops (or, in hot-cues-only mode, hot loops in free slots).
- **MP3 cue shift:** Serato and Rekordbox can disagree by a few milliseconds
  on where some MP3s start. *Automatic* detects each MP3's encoder header
  and shows it in the report but doesn't shift anything yet (being
  calibrated against real tracks); *Custom* applies a fixed shift.

Known limitations: a Serato beatgrid with several tempo markers is flattened
to its first marker (with a note in the report); cue colors are passed
through as stored and Rekordbox snaps them to its own palette; Smart Crates
and the legacy `Serato Markers_` tag aren't read; tracks already in your
Rekordbox collection may keep their existing cues.

Under the hood this is `crate_builder/seratobox/`, originally the standalone
SeratoBox app. It has no dependency on the rest of Crate Builder and only
needs `mutagen`; it also runs from the command line:

```bash
python -m crate_builder.seratobox "My Crate" --dry-run
python -m crate_builder.seratobox "My Crate" -o ~/Desktop/rekordbox.xml
```

## Spotify tab (Send to Spotify)

Turns each **DJ Tag** in your Master Crate sheet into a private Spotify
playlist named `DJ - <tag>`, to stream in Serato. Paste the Master Crate CSV,
choose the exported file, or paste a public Google Sheet link (only the
Artist, Track and DJ Tags columns are used), then click **Generate link** on
one tag or **Generate all**.

Each click posts the tag's tracklist to Soundiiz's free public import
endpoint (`POST https://soundiiz.com/go/import-playlist`, no key, no login)
from the local Flask server, never the browser, and shows the import link it
returns. Open it, review the matches, and save to Spotify. Links last 24
hours.

- **Cleaning for better matches** (`crate_builder/master_crate.py`): the
  title is the Track column only, with a leading BPM prefix like `(070-117)`
  removed. Remix-Version (DJ edit labels) is left out. The artist is the
  lead artist only (split on ft/feat/featuring/&/vs/x/and and commas, but
  never before "the", and a short list of acts like "Earth, Wind & Fire"
  are kept whole). Rows that collapse to the same lead artist + title within
  a tag are sent once. Rows missing an artist, track or tag are skipped.
- **Limits** (`crate_builder/playlist_senders.py`): 1 to 200 tracks per
  playlist, so bigger tags go out as `(part N)`. Soundiiz allows 10 requests
  a minute per IP; a process-wide sliding-window limiter enforces that on
  the server, and **Generate all** waits for a free slot (showing a
  countdown) and retries once after a 429. One tag's failure doesn't stop
  the batch.
- **History** (`~/.crate_builder/spotify_sends.json`): each tag's links,
  timestamps and sent tracks. Links past 24 hours are flagged, and **Send N
  new** sends only tracks added to the tag since its last send, as the next
  part. Every raw Soundiiz response is appended to
  `~/.crate_builder/soundiiz_responses.log`, and the newest one is shown on
  the page, since Soundiiz doesn't document the response shape.
- **Skip tracks I already own** (optional): matches the tags against your
  scanned music library and leaves out what you have.
- **Later: Spotify Web API.** The page and routes only use the
  `PlaylistSender` interface, so a sender that calls `POST /me/playlists`,
  searches each track, and calls `POST /playlists/{id}/items` can replace
  Soundiiz without touching the rest. Spotify's development mode needs the
  app owner on Premium and caps search at 10 results per request.

## Desktop app (recommended for most users)

Most people don't need to touch Python or a terminal at all: download the
prebuilt app for your OS from the
[latest release](https://github.com/jpgion18/crate-builder/releases) —
`CrateBuilder.app` (macOS) or `CrateBuilder.exe` (Windows) — and double-click
it. It opens as a normal desktop window; there's no browser tab, no
`localhost` URL, nothing to run separately.

These builds are unsigned (no Apple Developer / Windows code-signing
certificate), so the OS will warn you the first time you open one:
- **macOS**: right-click the app → **Open** → **Open** (instead of
  double-clicking) to bypass Gatekeeper.
- **Windows**: click **More info** → **Run anyway** on the SmartScreen prompt.

Settings checks once a day whether a newer release is out (a plain,
unauthenticated call to GitHub's releases API — nothing is sent about you
or your usage) and shows a **"Download update"** button if so — clicking it
downloads the right zip for your OS directly (no release page to click
through). There's no auto-updater — these builds being unsigned makes
safely replacing a running app a much bigger undertaking than a version
check, so for now it gets the download started for you but still leaves
you to unzip and replace the app yourself, the same as installing it fresh.

The sections below (Setup, Running it) are for running from source instead —
useful for development, or if you'd rather build/run it yourself.

### Building the desktop app yourself

A GitHub Actions workflow (`.github/workflows/build-desktop.yml`) builds
macOS and Windows binaries via PyInstaller, using the app icon in
`assets/` (`icon.icns` / `icon.ico`, both generated from `icon_master.png`
— the source to regenerate from if the icon ever changes).

- **Push a `v*` tag** (e.g. `v0.1.0`) to publish a proper
  [Release](https://github.com/jpgion18/crate-builder/releases) with
  `CrateBuilder-macos.zip` / `CrateBuilder-windows.zip` attached — this is
  what the download link above points to.
- **Trigger it manually** from the Actions tab to just build and sanity-check
  without publishing a release; grab the zips from that run's artifacts
  instead (these expire after 90 days).

To build locally instead:

```bash
pip install -r requirements-desktop.txt
pyinstaller desktop_app.spec
```

The build lands in `dist/CrateBuilder.app` (macOS) or `dist/CrateBuilder/`
(Windows/Linux).

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### Spotify playlist support

Pasting plain text or CSV works with no setup. To paste a Spotify playlist
URL directly, just click **Connect Spotify** — it opens your browser to log
into Spotify once, then brings you back. No developer account, no API keys,
nothing to configure; every crate-builder download shares one built-in
Spotify app for this ("Log in with Spotify" works the same way as "Log in
with Showfile" elsewhere in the app). Your login is cached locally in
`~/.crate_builder/spotify_token_cache` so you won't need to log in every run.

This uses a real (one-time) Spotify login rather than app-only auth,
because Spotify's API no longer allows app-only tokens to read playlists
they don't own — even public ones. Logging in lets it read any playlist you
can see in the Spotify app, and doesn't give crate-builder (or its shared
app) any access beyond what your own account already has.

Prefer to use your own Spotify app instead of the shared one? Create a free
one at https://developer.spotify.com/dashboard, add
`http://127.0.0.1:5001/callback` as a Redirect URI, then:
```bash
cp .env.example .env
# edit .env and fill in SPOTIFY_CLIENT_ID
```
No client secret needed either way — this uses PKCE (Authorization Code
with Proof Key for Code Exchange), the flow Spotify recommends for apps
that can't keep a secret confidential, which a distributed desktop binary
can't.

### Optional: connect Showfile (Playlist Sync + Community)

If you use [Showfile](https://github.com/jpgion18/showfile) to manage DJ
gigs, open crate-builder's own **Settings** page and click **"Log in with
Showfile"** — it opens your browser to log into your existing Showfile
account and sends both credentials back automatically, no copy-pasting.
(Manual entry — pasting the site URL, API key, and Community access code
from Showfile's own Settings page — still works too, as a fallback; both
save to the same place on your machine, not a file you have to hand-edit.)
Connecting Showfile unlocks two independent features:

- **Playlist Sync** — after previewing and selecting matches, enter an
  event's code (e.g. `KATIE-DREW-1004`) in the **Sync to Showfile** field
  and click the button — it sends the selected, matched tracks'
  artist/title to that event's timeline, so the couple sees song
  suggestions there. Replaces that event's synced playlist each time.
- **Crate Builder Community** — a free perk for DJs with an active
  Showfile subscription: publish and browse crate track lists on the
  **Community** tab, for sharing and education, not audio. Only
  artist/title metadata ever leaves your machine. To publish your own:
  check **"Also publish this crate to the Community feed"** before
  clicking Build Crate.

Both are additive to building a local Serato crate, not a replacement for
it, and crate-builder's core matching/crate-building stays fully free
either way — Settings only gates these two Showfile-connected extras.
`.env` still works as a fallback (`SHOWFILE_API_URL` / `SHOWFILE_API_KEY` /
`COMMUNITY_API_URL`) if you'd rather not use the Settings page, but
whatever's saved in Settings takes priority.

### MyEvents tab (automated Playlist Sync, once connected)

Once Showfile's connected, crate-builder polls it every few minutes for
songs your couples have entered on their timelines — no manual
paste/export needed. **MyEvents** shows one tile per event with songs
waiting, each with a count of what's new since the last check and a
**"Match this event's songs"** button.

There's really only one "Crate Builder" in this app — the match/review
table, Build Crate, Sync to Showfile, and Publish to Community on the main
page. MyEvents, Discover, and Community are all just *sources* that feed
it: MyEvents' "Match this event's songs," Discover's "Build a Crate from
this," and Community's "Send to Crate Builder" all land you on the main
page with that source's tracklist already pasted in and matched, ready to
review — nothing about matching or building is duplicated per-tab.

### Sets from SetDNA

SetDNA (the set planner) is another source. Press **Send to Crate Builder**
there and the set shows up at the top of the main page, under **From SetDNA**.
**Open set** loads it into the match/review table in playing order: tracks
SetDNA already matched to a file use exactly that file, and the rest are
matched against your library as usual. Then build a Serato crate or Rekordbox
playlist as normal.

It works by reading the files SetDNA leaves in `~/.setdna/outbox`
(`crate_builder/setdna_inbox.py`; the format is `docs/OUTBOX.md` in the setdna
repo). Neither app needs the other running, and without SetDNA the panel never
appears.

## Running it

If you'd rather not use the packaged desktop app above, run from source:

**Easiest: double-click `start.command`** in Finder (after the one-time
setup above). It activates the virtual environment, starts the server, and
opens your browser automatically — no Terminal typing needed. If macOS
warns about an unidentified developer the first time, right-click
`start.command` → **Open** instead of double-clicking, and confirm once.

Or as a local web app (browser), manually:

```bash
python app.py
```

Open http://127.0.0.1:5001 in your browser.

(Port 5001, not 5000 — macOS reserves 5000 for AirPlay Receiver and will
return a confusing 403 if you try to use it. If you'd rather free up 5000
instead, turn off AirPlay Receiver in System Settings → General → AirDrop &
Handoff.)

Or as a native window, without building the packaged app:

```bash
pip install -r requirements-desktop.txt
python desktop_app.py
```

Either way, the workflow is the same:

1. Set your **music library folder** (defaults to `~/Music`) and click
   **Scan Library**.
2. Set your **Serato folder** — the one containing `_Serato_`
   (defaults to `~/Music/_Serato_`; change it if yours lives elsewhere,
   e.g. a different drive). Building only Rekordbox playlists? Leave it
   empty.
3. Enter a **crate name**. Use `Parent > Child` to build it as a subcrate
   nested under an existing crate (or a playlist inside a folder, in
   Rekordbox).
4. Paste your CSV / Spotify playlist URL / track list into the text box and
   click **Preview Matches**.
5. Review the match table — uncheck anything wrong, or click **Find match**
   on unmatched rows to manually search and pick the right file.
6. Pick what to **Build for** (Serato crate, Rekordbox playlist, or both)
   and click **Build**.
7. Serato: restart it (or use its "rescan" option) to see the new crate.
   Rekordbox: save the XML, then import it (Rekordbox tab → **?**).

## Notes on the `.crate` format

Serato doesn't publish the `.crate` file format; this tool writes it based
on community reverse-engineering (a simple tag/length/value binary format).
It's worked reliably in testing, but as with any tool that writes into a
DJ database:

- **Back up your `_Serato_` folder** before your first run.
- This tool only ever *creates new* `.crate` files — it never modifies your
  existing crates or the main Serato database — but it will refuse to
  silently overwrite a crate with the same name (it'll ask first).
- Verify a freshly built crate opens correctly in Serato before relying on
  it during a set.

## Running tests

```bash
pip install pytest
pytest
```
