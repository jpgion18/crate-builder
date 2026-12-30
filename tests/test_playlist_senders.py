from __future__ import annotations

import json

import pytest
import requests

from crate_builder import playlist_senders
from crate_builder.master_crate import CrateTrack
from crate_builder.playlist_senders import (
    RateLimited,
    RateLimiter,
    SendError,
    SoundiizSender,
    parse_soundiiz_response,
    soundiiz_payload,
)

LINK = "https://soundiiz.com/go/import-playlist/abc123"


@pytest.fixture(autouse=True)
def isolated_log(tmp_path, monkeypatch):
    monkeypatch.setattr(playlist_senders, "RESPONSE_LOG_PATH", str(tmp_path / "soundiiz.log"))
    return tmp_path / "soundiiz.log"


def _tracks(n=2):
    return [CrateTrack(title=f"Song {i}", artist=f"Artist {i}", key=str(i)) for i in range(n)]


def test_payload_matches_the_documented_shape():
    assert soundiiz_payload("DJ - Party", _tracks(1)) == {
        "title": "DJ - Party",
        "tracklist": [{"title": "Song 0", "artists": ["Artist 0"]}],
    }


@pytest.mark.parametrize(
    "body",
    [
        {"shareUrl": LINK},
        {"url": LINK},
        {"link": LINK},
        {"data": {"shareUrl": LINK}},
        {"result": [{"importUrl": LINK}]},
    ],
)
def test_finds_the_link_under_likely_keys(body):
    assert parse_soundiiz_response(200, {}, json.dumps(body))[0] == LINK


def test_reads_expiry_when_given():
    link, expires = parse_soundiiz_response(200, {}, json.dumps({"shareUrl": LINK, "expiresAt": 1767225600}))
    assert expires.startswith("2026-01-01")
    _, expires_ms = parse_soundiiz_response(200, {}, json.dumps({"shareUrl": LINK, "expiresAt": 1767225600000}))
    assert expires_ms == expires


def test_falls_back_to_location_header_and_plain_text():
    assert parse_soundiiz_response(302, {"Location": LINK}, "")[0] == LINK
    assert parse_soundiiz_response(200, {}, f"Your link: {LINK}")[0] == LINK


def test_ignores_non_soundiiz_links_and_html_site_links():
    with pytest.raises(SendError):
        parse_soundiiz_response(200, {}, json.dumps({"url": "https://evil.example/x"}))
    with pytest.raises(SendError):
        parse_soundiiz_response(200, {}, '<a href="https://soundiiz.com/pricing">Pricing</a>')


def test_error_message_is_surfaced():
    with pytest.raises(SendError, match="tracklist is empty"):
        parse_soundiiz_response(200, {}, json.dumps({"error": "tracklist is empty"}))


class FakeResponse:
    def __init__(self, status, body="", headers=None):
        self.status_code = status
        self.text = body if isinstance(body, str) else json.dumps(body)
        self.headers = headers or {"Content-Type": "application/json"}


class FakeSession:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def _sender(session, limiter=None):
    return SoundiizSender(session=session, limiter=limiter or RateLimiter(10, 61, sleep=lambda s: None))


def test_send_posts_json_and_logs_the_raw_response(isolated_log):
    session = FakeSession(FakeResponse(200, {"shareUrl": LINK}))
    result = _sender(session).send("DJ - Party", _tracks(2))
    url, kwargs = session.calls[0]
    assert url == "https://soundiiz.com/go/import-playlist"
    assert kwargs["json"]["title"] == "DJ - Party"
    assert kwargs["headers"]["Content-Type"] == "application/json"
    assert kwargs["allow_redirects"] is False
    assert result.url == LINK
    assert result.expires_at  # defaulted to 24 hours from now
    logged = json.loads(isolated_log.read_text().strip())
    assert logged["status"] == 200 and LINK in logged["body"]


def test_send_rejects_bad_track_counts():
    with pytest.raises(SendError):
        _sender(FakeSession()).send("x", [])
    with pytest.raises(SendError):
        _sender(FakeSession()).send("x", _tracks(201))


def test_send_429_raises_rate_limited_and_fills_the_window():
    limiter = RateLimiter(10, 61, sleep=lambda s: None)
    session = FakeSession(FakeResponse(429, "slow down", {"Retry-After": "30"}))
    with pytest.raises(RateLimited) as info:
        _sender(session, limiter).send("x", _tracks(1))
    assert info.value.retry_after == 30
    assert limiter.wait_seconds() > 0


def test_send_http_error_and_network_error():
    with pytest.raises(SendError, match="500"):
        _sender(FakeSession(FakeResponse(500, {"message": "boom"}))).send("x", _tracks(1))
    sender = _sender(FakeSession(requests.ConnectionError("no route")))
    with pytest.raises(SendError, match="Couldn't reach Soundiiz"):
        sender.send("x", _tracks(1))
    assert "no route" in sender.last_raw["error"]


def test_rate_limiter_waits_once_the_window_is_full():
    now = [0.0]
    slept = []

    def sleep(s):
        slept.append(s)
        now[0] += s

    limiter = RateLimiter(10, 61, clock=lambda: now[0], sleep=sleep)
    for _ in range(10):
        limiter.acquire()
        now[0] += 1  # one request a second
    assert slept == []
    assert limiter.wait_seconds() == pytest.approx(51)
    limiter.acquire()  # 11th call must wait for the first to age out
    assert sum(slept) == pytest.approx(51)
    # 22 tags never put more than 10 calls inside any 61-second window.
