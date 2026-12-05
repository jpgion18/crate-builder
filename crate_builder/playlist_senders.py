"""Send a cleaned tracklist to a streaming service as a new playlist.

Today there's one sender, SoundiizSender: it posts the tracklist to
Soundiiz's free public import endpoint (no key, no login) and gets back an
import link. You open the link, review Soundiiz's matches, and save the
playlist to Spotify yourself.

Everything else (the /spotify page, the routes, the sent-links store) only
talks to the PlaylistSender interface below, so swapping in the Spotify Web
API later is one new class: create the playlist with POST /me/playlists,
search each track (development mode returns at most 10 results per search
and needs the app owner on Premium), then POST /playlists/{id}/items. Its
SendResult would carry the playlist's own URL and no expiry.

Calls are made from the local Flask server, never the browser, because
Soundiiz's CORS policy is unknown.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

import requests

from crate_builder.master_crate import CrateTrack

log = logging.getLogger(__name__)

SOUNDIIZ_IMPORT_URL = "https://soundiiz.com/go/import-playlist"
SOUNDIIZ_LINK_TTL = timedelta(hours=24)
# Soundiiz allows 10 requests per minute per IP. A 61-second window keeps a
# second of slack against clock edges on their side.
SOUNDIIZ_MAX_REQUESTS = 10
SOUNDIIZ_WINDOW_SECONDS = 61.0
_REQUEST_TIMEOUT = 30

# Every raw Soundiiz response is appended here, since the response shape
# isn't documented. One JSON object per line.
RESPONSE_LOG_PATH = os.path.join(os.path.expanduser("~"), ".crate_builder", "soundiiz_responses.log")

# Keys an import link might come back under, most likely first. One public
# integration reads `shareUrl`; the rest are guesses kept for safety.
_LINK_KEYS = ("shareUrl", "share_url", "url", "link", "importUrl", "import_url", "redirectUrl", "href")
_EXPIRY_KEYS = ("expiresAt", "expires_at", "expiration", "expireAt", "expires")
_SOUNDIIZ_URL = re.compile(r"https://(?:[\w-]+\.)?soundiiz\.com/[^\s\"'<>\\]+")


class SendError(RuntimeError):
    pass


class RateLimited(SendError):
    """The service answered 429. `retry_after` is in seconds."""

    def __init__(self, message: str, retry_after: float = 60.0):
        super().__init__(message)
        self.retry_after = retry_after


@dataclass
class SendResult:
    url: str
    expires_at: str | None  # ISO 8601, or None for a link that doesn't expire
    raw: dict  # what the service answered, for the log and the "last response" panel


class PlaylistSender(Protocol):
    name: str

    def send(self, title: str, tracks: list[CrateTrack]) -> SendResult: ...

    def wait_seconds(self) -> float:
        """How long until the next send can go out without waiting."""
        ...


class RateLimiter:
    """Sliding-window limiter shared by every request in this process."""

    def __init__(self, max_calls: int, window_seconds: float, clock=time.monotonic, sleep=time.sleep):
        self.max_calls = max_calls
        self.window = window_seconds
        self._clock = clock
        self._sleep = sleep
        self._calls: deque[float] = deque()
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        while self._calls and now - self._calls[0] >= self.window:
            self._calls.popleft()

    def wait_seconds(self) -> float:
        with self._lock:
            now = self._clock()
            self._prune(now)
            if len(self._calls) < self.max_calls:
                return 0.0
            return max(0.0, self.window - (now - self._calls[0]))

    def acquire(self) -> None:
        """Blocks until a slot is free, then takes it."""
        while True:
            with self._lock:
                now = self._clock()
                self._prune(now)
                if len(self._calls) < self.max_calls:
                    self._calls.append(now)
                    return
                delay = self.window - (now - self._calls[0])
            self._sleep(max(delay, 0.05))

    def penalize(self) -> None:
        """After a 429: treat the window as full, so the next call waits it out."""
        with self._lock:
            now = self._clock()
            self._calls.clear()
            self._calls.extend([now] * self.max_calls)


def soundiiz_payload(title: str, tracks: list[CrateTrack]) -> dict:
    return {
        "title": title,
        "tracklist": [{"title": t.title, "artists": [t.artist]} for t in tracks],
    }


def _find_key(data: Any, keys: tuple[str, ...]) -> Any:
    """First value under any of `keys`, searching nested dicts/lists breadth-first."""
    queue = [data]
    while queue:
        node = queue.pop(0)
        if isinstance(node, dict):
            lowered = {str(k).lower(): v for k, v in node.items()}
            for key in keys:
                value = lowered.get(key.lower())
                if value not in (None, ""):
                    return value
            queue.extend(node.values())
        elif isinstance(node, list):
            queue.extend(node)
    return None


def _error_detail(body_text: str) -> str:
    try:
        data = json.loads(body_text) if body_text else None
    except ValueError:
        data = None
    message = _find_key(data, ("message", "error", "detail", "errors")) if data is not None else None
    if isinstance(message, str):
        return message
    if message is not None:
        return json.dumps(message)[:300]
    return (body_text or "").strip()[:300] or "empty response"


def parse_soundiiz_response(status: int, headers: dict, body_text: str) -> tuple[str, str | None]:
    """(import link, expiry or None). Raises SendError if no link is found."""
    data: Any = None
    try:
        data = json.loads(body_text) if body_text else None
    except ValueError:
        pass

    link = _find_key(data, _LINK_KEYS) if data is not None else None
    if not isinstance(link, str) or not _SOUNDIIZ_URL.match(link):
        link = None
    if not link:
        location = headers.get("Location") or headers.get("location") or ""
        if _SOUNDIIZ_URL.match(location):
            link = location
    if not link:
        # Last resort: a soundiiz.com/go/... link anywhere in the body (other
        # than the endpoint we posted to). Limited to /go/ so an HTML error
        # page's ordinary site links aren't mistaken for an import link.
        for found in _SOUNDIIZ_URL.findall(body_text or ""):
            if "/go/" in found and found.rstrip("/") != SOUNDIIZ_IMPORT_URL:
                link = found
                break
    if not link:
        raise SendError(f"Soundiiz answered {status} without an import link: {_error_detail(body_text)}")

    expiry = _find_key(data, _EXPIRY_KEYS) if data is not None else None
    expires_at = None
    if isinstance(expiry, (int, float)):
        # Epoch seconds or milliseconds.
        seconds = expiry / 1000 if expiry > 1e11 else expiry
        expires_at = datetime.fromtimestamp(seconds, timezone.utc).isoformat()
    elif isinstance(expiry, str) and expiry.strip():
        expires_at = expiry.strip()
    return link, expires_at


def _log_response(entry: dict) -> None:
    log.info("Soundiiz response: %s", json.dumps(entry)[:2000])
    try:
        os.makedirs(os.path.dirname(RESPONSE_LOG_PATH), exist_ok=True)
        with open(RESPONSE_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass  # the log is a debugging aid, never a reason to fail a send


class SoundiizSender:
    name = "Soundiiz"

    def __init__(self, session: requests.Session | None = None, limiter: RateLimiter | None = None):
        self._session = session or requests.Session()
        self._limiter = limiter or RateLimiter(SOUNDIIZ_MAX_REQUESTS, SOUNDIIZ_WINDOW_SECONDS)
        self.last_raw: dict | None = None  # newest response, for the page's debug panel

    def wait_seconds(self) -> float:
        return self._limiter.wait_seconds()

    def send(self, title: str, tracks: list[CrateTrack]) -> SendResult:
        if not 1 <= len(tracks) <= 200:
            raise SendError(f"Soundiiz takes 1 to 200 tracks per playlist, not {len(tracks)}.")
        self._limiter.acquire()
        sent_at = datetime.now(timezone.utc)
        try:
            response = self._session.post(
                SOUNDIIZ_IMPORT_URL,
                json=soundiiz_payload(title, tracks),
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                timeout=_REQUEST_TIMEOUT,
                # A redirect would itself be the import link; don't follow it.
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            self.last_raw = {"at": sent_at.isoformat(), "title": title, "error": str(exc)}
            raise SendError(f"Couldn't reach Soundiiz: {exc}") from exc

        body = response.text or ""
        raw = {
            "at": sent_at.isoformat(),
            "title": title,
            "track_count": len(tracks),
            "status": response.status_code,
            "content_type": response.headers.get("Content-Type", ""),
            "location": response.headers.get("Location", ""),
            "body": body[:5000],
        }
        _log_response(raw)
        self.last_raw = raw

        if response.status_code == 429:
            self._limiter.penalize()
            try:
                retry_after = float(response.headers.get("Retry-After", "60"))
            except ValueError:
                retry_after = 60.0
            raise RateLimited("Soundiiz rate limit hit (429). Wait a minute and try again.", retry_after)
        if response.status_code >= 400:
            raise SendError(f"Soundiiz answered {response.status_code}: {_error_detail(body)}")

        link, expires_at = parse_soundiiz_response(response.status_code, dict(response.headers), body)
        if not expires_at:
            expires_at = (sent_at + SOUNDIIZ_LINK_TTL).isoformat()
        return SendResult(url=link, expires_at=expires_at, raw=raw)
