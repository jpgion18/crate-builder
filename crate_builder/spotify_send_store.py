"""Local record of which DJ Tags have been sent to Spotify, when, and which
tracks went out, so the Spotify page can show "sent", warn when a link is
past its 24 hours, and offer to send only the tracks added since.

One small JSON file in ~/.crate_builder/, alongside config.json.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone

STORE_PATH = os.path.join(os.path.expanduser("~"), ".crate_builder", "spotify_sends.json")
# Sends kept per tag. The track keys of all of them count as "already sent".
HISTORY_PER_TAG = 10

_LOCK = threading.Lock()


def _load(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("tags", {})
    return data


def _save(data: dict, path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def get_all(path: str | None = None) -> dict:
    """{"tags": {tag: [send, ...newest first]}, "source": str, "last_response": dict}"""
    with _LOCK:
        return _load(path or STORE_PATH)


def sent_keys(tag: str, path: str | None = None) -> set[str]:
    sends = get_all(path)["tags"].get(tag, [])
    return {key for send in sends for key in send.get("track_keys", [])}


def parts_sent(tag: str, path: str | None = None) -> int:
    """Parts in the newest full send plus the "new tracks" sends after it,
    so the next "new tracks" part is numbered after those."""
    total = 0
    for send in get_all(path)["tags"].get(tag, []):  # newest first
        total += len(send.get("parts", []))
        if send.get("mode") == "all":
            break
    return total


def record_send(
    tag: str,
    mode: str,
    parts: list[dict],
    track_keys: list[str],
    sender: str,
    path: str | None = None,
) -> dict:
    """parts: [{"title", "url", "track_count", "expires_at"}]. Returns the stored send."""
    path = path or STORE_PATH
    send = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "mode": mode,  # "all" or "new"
        "sender": sender,
        "parts": parts,
        "track_count": sum(p.get("track_count", 0) for p in parts),
        "track_keys": track_keys,
    }
    with _LOCK:
        data = _load(path)
        history = data["tags"].setdefault(tag, [])
        history.insert(0, send)
        del history[HISTORY_PER_TAG:]
        _save(data, path)
    return send


def forget_tag(tag: str, path: str | None = None) -> None:
    path = path or STORE_PATH
    with _LOCK:
        data = _load(path)
        data["tags"].pop(tag, None)
        _save(data, path)


def set_value(key: str, value, path: str | None = None) -> None:
    """For "source" (the last Google Sheet link) and "last_response"."""
    if key not in ("source", "last_response"):
        raise ValueError(f"Unknown key: {key}")
    path = path or STORE_PATH
    with _LOCK:
        data = _load(path)
        data[key] = value
        _save(data, path)
