"""Sets sent over from SetDNA (the set planner), read-only.

SetDNA leaves one JSON file per set in its own outbox folder; the format is
docs/OUTBOX.md in the setdna repo. Reading a file means neither app needs the
other to be running, and Crate Builder works the same when SetDNA was never
installed.
"""

from __future__ import annotations

import json
import os
import re

from crate_builder.input_parser import InputTrack
from crate_builder.library import AUDIO_EXTENSIONS

SCHEMA_VERSION = 1
_ID = re.compile(r"[0-9a-f]{16}")


def _outbox() -> str:
    home = os.environ.get("SETDNA_HOME") or os.path.join(os.path.expanduser("~"), ".setdna")
    return os.path.join(home, "outbox")


def get_set(set_id: str) -> dict | None:
    """One sent set, or None if it's gone, unreadable or a newer format."""
    if not isinstance(set_id, str) or not _ID.fullmatch(set_id):
        return None
    try:
        with open(os.path.join(_outbox(), f"{set_id}.json"), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        return None
    tracks = data.get("tracks")
    if not isinstance(tracks, list) or not tracks:
        return None
    text = {k: str(data.get(k) or "") for k in ("name", "date", "venue", "sent_at")}
    return {**text, "id": set_id, "tracks": [t for t in tracks if isinstance(t, dict)]}


def list_sets() -> list[dict]:
    """Every sent set, newest first, without the tracks."""
    try:
        names = os.listdir(_outbox())
    except OSError:
        return []
    sets = [s for n in names if n.endswith(".json") and (s := get_set(n[: -len(".json")]))]
    sets.sort(key=lambda s: s["sent_at"], reverse=True)
    return [{**{k: v for k, v in s.items() if k != "tracks"}, "track_count": len(s["tracks"])} for s in sets]


def input_track(track: dict) -> InputTrack:
    artist, title, version = (str(track.get(k) or "").strip() for k in ("artist", "title", "version"))
    if version:
        title = f"{title} ({version})"
    return InputTrack(title=title, artist=artist, raw=f"{artist} - {title}")


def usable_path(track: dict) -> str | None:
    """The file SetDNA already picked, while it's still there."""
    path = track.get("path")
    if not isinstance(path, str) or os.path.splitext(path)[1].lower() not in AUDIO_EXTENSIONS:
        return None
    return path if os.path.isabs(path) and os.path.isfile(path) else None
