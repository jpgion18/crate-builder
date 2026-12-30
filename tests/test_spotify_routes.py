from __future__ import annotations

import pytest

import app as app_module
from app import app
from crate_builder import spotify_send_store
from crate_builder.playlist_senders import RateLimited, SendError, SendResult

HEADER = "Crate #,Artist,Track,Remix-Version,Primary Crate,Era,Energy (1-5),DJ Tags,Source,BPM,Key"


class FakeSender:
    name = "Fake"

    def __init__(self):
        self.sent = []
        self.fail_titles = {}
        self.last_raw = None

    def wait_seconds(self):
        return 0.0

    def send(self, title, tracks):
        self.sent.append((title, [(t.artist, t.title) for t in tracks]))
        self.last_raw = {"status": 200, "title": title}
        if title in self.fail_titles:
            raise self.fail_titles[title]
        n = len(self.sent)
        return SendResult(url=f"https://soundiiz.com/go/import-playlist/{n}", expires_at=None, raw=self.last_raw)


@pytest.fixture
def sender(monkeypatch, tmp_path):
    fake = FakeSender()
    monkeypatch.setattr(app_module, "_PLAYLIST_SENDER", fake)
    monkeypatch.setattr(spotify_send_store, "STORE_PATH", str(tmp_path / "sends.json"))
    app_module._MASTER_CRATES.clear()
    return fake


@pytest.fixture
def client():
    app.config["TESTING"] = True
    return app.test_client()


def _crate(extra_rows=()):
    rows = [
        "1,Travis Scott,(150-155) Sicko Mode,Intro Clean,,,,Party Bar/Club - Peak Trap,,,",
        "2,Travis Scott ft. Drake,Sicko Mode,LNRP Mixshow Edit,,,,Party Bar/Club - Peak Trap,,,",
        "3,Future,Mask Off,,,,,Party Bar/Club - Peak Trap,,,",
        "4,Outkast,Hey Ya!,,,,,Throwback + Open Format,,,",
        *extra_rows,
    ]
    return "\n".join([HEADER, *rows])


def _load(client, text=None):
    res = client.post("/api/spotify/load", json={"input_text": text or _crate()})
    assert res.status_code == 200, res.get_json()
    return res.get_json()


def test_load_lists_tags_with_deduped_counts(client, sender):
    data = _load(client)
    tags = {t["tag"]: t for t in data["tags"]}
    trap = tags["Party Bar/Club - Peak Trap"]
    assert trap["count"] == 2 and trap["raw_count"] == 3 and trap["parts"] == 1
    assert trap["playlist_title"] == "DJ - Party Bar/Club - Peak Trap"
    assert trap["sends"] == [] and trap["new_count"] is None


def test_one_click_sends_the_right_tracks(client, sender):
    data = _load(client)
    res = client.post("/api/spotify/send", json={"token": data["token"], "tag": "Party Bar/Club - Peak Trap"})
    assert res.status_code == 200, res.get_json()
    assert sender.sent == [
        ("DJ - Party Bar/Club - Peak Trap", [("Travis Scott", "Sicko Mode"), ("Future", "Mask Off")])
    ]
    body = res.get_json()
    part = body["send"]["parts"][0]
    assert part["url"].startswith("https://soundiiz.com/go/import-playlist/")
    assert part["expires_at"] is None  # the fake sender gave none; the real one defaults to 24h
    assert body["tag"]["sends"][0]["track_count"] == 2
    assert "track_keys" not in body["send"]
    assert spotify_send_store.get_all()["last_response"]["title"] == "DJ - Party Bar/Club - Peak Trap"


def test_diff_since_last_send_sends_only_new_tracks_as_next_part(client, sender):
    data = _load(client)
    client.post("/api/spotify/send", json={"token": data["token"], "tag": "Party Bar/Club - Peak Trap"})

    data = _load(client, _crate(["5,Metro Boomin,Superhero,,,,,Party Bar/Club - Peak Trap,,,"]))
    trap = next(t for t in data["tags"] if t["tag"] == "Party Bar/Club - Peak Trap")
    assert trap["new_count"] == 1

    res = client.post(
        "/api/spotify/send", json={"token": data["token"], "tag": "Party Bar/Club - Peak Trap", "mode": "new"}
    )
    assert res.status_code == 200
    assert sender.sent[-1] == ("DJ - Party Bar/Club - Peak Trap (part 2)", [("Metro Boomin", "Superhero")])
    assert res.get_json()["tag"]["new_count"] == 0

    res = client.post(
        "/api/spotify/send", json={"token": data["token"], "tag": "Party Bar/Club - Peak Trap", "mode": "new"}
    )
    assert res.status_code == 400


def test_big_tag_goes_out_in_parts(client, sender):
    rows = [f"{i},Artist {i},Song {i},,,,,Huge,,," for i in range(250)]
    data = _load(client, "\n".join([HEADER, *rows]))
    res = client.post("/api/spotify/send", json={"token": data["token"], "tag": "Huge"})
    assert res.status_code == 200
    assert [(title, len(tracks)) for title, tracks in sender.sent] == [
        ("DJ - Huge (part 1)", 200),
        ("DJ - Huge (part 2)", 50),
    ]


def test_failed_part_keeps_the_parts_that_went_out(client, sender):
    rows = [f"{i},Artist {i},Song {i},,,,,Huge,,," for i in range(250)]
    data = _load(client, "\n".join([HEADER, *rows]))
    sender.fail_titles["DJ - Huge (part 2)"] = RateLimited("slow down", 42)
    res = client.post("/api/spotify/send", json={"token": data["token"], "tag": "Huge"})
    assert res.status_code == 429
    body = res.get_json()
    assert body["retry_after"] == 42 and "slow down" in body["error"]
    assert [p["title"] for p in body["send"]["parts"]] == ["DJ - Huge (part 1)"]
    assert body["tag"]["new_count"] == 50


def test_send_error_is_reported_per_tag(client, sender):
    data = _load(client)
    sender.fail_titles["DJ - Throwback + Open Format"] = SendError("Soundiiz answered 500: boom")
    res = client.post("/api/spotify/send", json={"token": data["token"], "tag": "Throwback + Open Format"})
    assert res.status_code == 502
    assert "boom" in res.get_json()["error"]
    # The other tag still works.
    res = client.post("/api/spotify/send", json={"token": data["token"], "tag": "Party Bar/Club - Peak Trap"})
    assert res.status_code == 200


def test_unknown_token_and_tag(client, sender):
    assert client.post("/api/spotify/send", json={"token": "nope", "tag": "x"}).status_code == 400
    data = _load(client)
    assert client.post("/api/spotify/send", json={"token": data["token"], "tag": "x"}).status_code == 400


def test_bad_master_crate_is_a_400(client, sender):
    res = client.post("/api/spotify/load", json={"input_text": "Artist,Track\nDrake,Hotline Bling"})
    assert res.status_code == 400
    assert "DJ Tags" in res.get_json()["error"]


def test_history_survives_and_hides_track_keys(client, sender):
    data = _load(client)
    client.post("/api/spotify/send", json={"token": data["token"], "tag": "Throwback + Open Format"})
    hist = client.get("/api/spotify/history").get_json()
    send = hist["tags"]["Throwback + Open Format"][0]
    assert "track_keys" not in send and send["parts"][0]["track_count"] == 1


def test_page_renders(client, sender):
    res = client.get("/spotify")
    assert res.status_code == 200
    assert b"Send to Spotify" in res.data and b"3.3.5" in res.data


def test_new_part_numbering_follows_the_latest_full_send(client, sender):
    tag = "Party Bar/Club - Peak Trap"
    data = _load(client)
    client.post("/api/spotify/send", json={"token": data["token"], "tag": tag})
    client.post("/api/spotify/send", json={"token": data["token"], "tag": tag})  # sent in full again
    data = _load(client, _crate(["5,Metro Boomin,Superhero,,,,,Party Bar/Club - Peak Trap,,,"]))
    client.post("/api/spotify/send", json={"token": data["token"], "tag": tag, "mode": "new"})
    data = _load(
        client,
        _crate(
            [
                "5,Metro Boomin,Superhero,,,,,Party Bar/Club - Peak Trap,,,",
                "6,Gunna,Fukumean,,,,,Party Bar/Club - Peak Trap,,,",
            ]
        ),
    )
    client.post("/api/spotify/send", json={"token": data["token"], "tag": tag, "mode": "new"})
    assert [title for title, _ in sender.sent[-2:]] == [f"DJ - {tag} (part 2)", f"DJ - {tag} (part 3)"]
    assert sender.sent[-1][1] == [("Gunna", "Fukumean")]
