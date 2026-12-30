"""Read a Master Crate sheet and turn each DJ Tag into a clean, deduped
tracklist ready to send to a streaming service (see playlist_senders.py).

The Master Crate is a CSV (exported, pasted, or a public Google Sheet link)
with these columns: Crate #, Artist, Track, Remix-Version, Primary Crate,
Era, Energy, DJ Tags, Source, BPM, Key. Only Artist, Track and DJ Tags are
needed here; the rest is ignored. One DJ Tag per row, and each distinct tag
becomes one playlist.

Cleaning is aimed at matching on Spotify, not at describing your file:
  - Title is the Track column only. Remix-Version holds DJ edit labels
    ("Intro Clean", "LNRP Mixshow Edit", "Acap Out") that no streaming
    service has, so it's left out. A leading BPM prefix like "(070-117)" is
    stripped.
  - Artist is the lead artist only: split on ft/feat/featuring/&/vs/x/and
    and commas, keep the first part.
  - Within a tag, rows that collapse to the same lead artist + title (your
    different edits of one song) are sent once.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field

from crate_builder.matcher import normalize

# Soundiiz accepts 1-200 tracks per import; bigger tags go out in parts.
MAX_TRACKS_PER_PLAYLIST = 200
PLAYLIST_PREFIX = "DJ - "

_ARTIST_HEADERS = {"artist", "artists", "artist name"}
_TRACK_HEADERS = {"track", "title", "track name", "song", "track title"}
_TAG_HEADERS = {"dj tags", "dj tag", "dj-tags", "djtags", "tag", "tags"}

# "(070-117) Song", "[128] Song", "(95 - 100) Song"
_BPM_PREFIX = re.compile(r"^\s*[\(\[]\s*\d{2,3}(?:\s*[-–/]\s*\d{2,3})?\s*[\)\]]\s*")
# Separators that start a featured/secondary artist: ft/feat/featuring/vs
# and commas first. Word-bounded so "Xzibit" and "Andy Grammer" aren't split
# mid-name, and never before "the", so "Kool & The Gang", "Florence and the
# Machine" and "Tyler, The Creator" stay whole.
_FEATURE_SPLIT = re.compile(
    r"(?:\s+(?:ft\.?|feat\.?|featuring|vs\.?)\s+|\s*,\s*)(?!\s*the\b)",
    re.IGNORECASE,
)
# Then the joiners, on what's left. Done second so "Lil Nas X feat. Billy
# Ray Cyrus" loses the feature first and "Lil Nas X" has no "x " to split on.
_JOINER_SPLIT = re.compile(r"\s+(?:&|x|and)\s+(?!the\b)", re.IGNORECASE)
# Acts whose real name contains a separator. Kept whole, since cutting
# "Earth, Wind & Fire" to "Earth" would never match on Spotify.
_WHOLE_ACTS = {
    name.lower()
    for name in (
        "Earth, Wind & Fire",
        "Simon & Garfunkel",
        "Hall & Oates",
        "Daryl Hall & John Oates",
        "Mumford & Sons",
        "Brooks & Dunn",
        "Big & Rich",
        "Sam & Dave",
        "Peaches & Herb",
        "Ashford & Simpson",
        "Nico & Vinz",
        "Chase & Status",
        "Above & Beyond",
        "Crosby, Stills, Nash & Young",
        "Crosby, Stills & Nash",
        "Blood, Sweat & Tears",
        "Love and Theft",
        "Maddie & Tae",
        "Dan + Shay",
        "Sly & The Family Stone",
        "Eric B. & Rakim",
        "DJ Jazzy Jeff & The Fresh Prince",
        "Echo & the Bunnymen",
    )
}
_WHITESPACE = re.compile(r"\s+")


@dataclass
class CrateTrack:
    title: str
    artist: str
    key: str  # normalized lead artist + title, for dedupe and "already sent"


@dataclass
class TagGroup:
    tag: str
    tracks: list[CrateTrack] = field(default_factory=list)
    raw_count: int = 0  # rows with this tag before dedupe

    @property
    def playlist_title(self) -> str:
        return playlist_title(self.tag)


@dataclass
class MasterCrate:
    tags: dict[str, TagGroup]
    total_rows: int
    skipped_rows: int


class MasterCrateError(ValueError):
    pass


def playlist_title(tag: str, part: int | None = None) -> str:
    title = f"{PLAYLIST_PREFIX}{tag}"
    return f"{title} (part {part})" if part else title


def clean_title(track: str) -> str:
    return _WHITESPACE.sub(" ", _BPM_PREFIX.sub("", track or "")).strip()


def lead_artist(artist: str) -> str:
    artist = _WHITESPACE.sub(" ", (artist or "").strip())
    for act in _WHOLE_ACTS:
        # "Earth, Wind & Fire ft. X" keeps the act, drops the feature.
        if artist.lower() == act or artist.lower().startswith(act + " "):
            return artist[: len(act)]
    artist = _FEATURE_SPLIT.split(artist, maxsplit=1)[0].strip()
    return _JOINER_SPLIT.split(artist, maxsplit=1)[0].strip()


def track_key(artist: str, title: str) -> str:
    return f"{normalize(artist)}|{normalize(title)}"


def _clean_tag(tag: str) -> str:
    return _WHITESPACE.sub(" ", (tag or "").strip())


def _find_header(rows: list[list[str]]) -> tuple[int, int, int, int]:
    """(header row index, artist col, track col, tag col). Looks a few rows
    down, since a Google Sheet export can have a title row above the header."""
    for row_idx, row in enumerate(rows[:10]):
        header = [cell.strip().lower() for cell in row]
        artist = next((i for i, h in enumerate(header) if h in _ARTIST_HEADERS), None)
        track = next((i for i, h in enumerate(header) if h in _TRACK_HEADERS), None)
        tag = next((i for i, h in enumerate(header) if h in _TAG_HEADERS), None)
        if artist is not None and track is not None and tag is not None:
            return row_idx, artist, track, tag
    raise MasterCrateError(
        "Couldn't find the Master Crate columns. The first rows need headers "
        "named Artist, Track and DJ Tags."
    )


def parse_master_crate(text: str) -> MasterCrate:
    text = (text or "").lstrip("﻿")
    if not text.strip():
        raise MasterCrateError("The Master Crate is empty.")
    rows = list(csv.reader(io.StringIO(text)))
    header_idx, artist_col, track_col, tag_col = _find_header(rows)

    tags: dict[str, TagGroup] = {}
    seen: dict[str, set[str]] = {}
    total = skipped = 0
    for row in rows[header_idx + 1 :]:
        if not any(cell.strip() for cell in row):
            continue  # blank spacer row, not counted
        total += 1

        def cell(col: int) -> str:
            return row[col] if col < len(row) else ""

        tag = _clean_tag(cell(tag_col))
        title = clean_title(cell(track_col))
        artist = lead_artist(cell(artist_col))
        if not tag or not title or not artist:
            skipped += 1
            continue

        group = tags.setdefault(tag, TagGroup(tag=tag))
        group.raw_count += 1
        key = track_key(artist, title)
        if key in seen.setdefault(tag, set()):
            continue
        seen[tag].add(key)
        group.tracks.append(CrateTrack(title=title, artist=artist, key=key))

    if not tags:
        raise MasterCrateError("No rows had an Artist, a Track and a DJ Tag.")
    return MasterCrate(tags=tags, total_rows=total, skipped_rows=skipped)


def split_parts(
    tracks: list[CrateTrack], size: int = MAX_TRACKS_PER_PLAYLIST
) -> list[list[CrateTrack]]:
    return [tracks[i : i + size] for i in range(0, len(tracks), size)]
