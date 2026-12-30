"""Sets sent from SetDNA: read-only, optional, and in playing order."""

from __future__ import annotations

import json

import pytest

import app as app_module
from app import app
from crate_builder import serato_crate

SET_ID = "0f3a9c1d2b4e5f60"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SETDNA_HOME", str(tmp_path / "setdna"))
    app.config["TESTING"] = True
    app_module._LIBRARY_CACHE.clear()
    return app.test_client()


@pytest.fixture
def music(tmp_path):
    folder = tmp_path / "Music"
    folder.mkdir()
    for name in ("Usher - Yeah!.mp3", "Usher - Burn.mp3", "Daft Punk - One More Time.mp3"):
        (folder / name).write_bytes(b"")
    return folder


def send(tmp_path, tracks, set_id=SET_ID, **extra):
    outbox = tmp_path / "setdna" / "outbox"
    outbox.mkdir(parents=True, exist_ok=True)
    doc = {"schema_version": 1, "id": set_id, "name": "Friday", "date": "2027-01-08", "venue": "", "sent_at": "2026-12-30T14:00:00Z", "tracks": tracks, **extra}
    (outbox / f"{set_id}.json").write_text(json.dumps(doc), encoding="utf-8")


def track(artist, title, path=None, version=""):
    return {"artist": artist, "title": title, "version": version, "segment": "Peak", "path": str(path) if path else None}


def preview(client, music, set_id=SET_ID):
    return client.post("/api/setdna/preview", json={"id": set_id, "library_dir": str(music), "serato_dir": ""})


def test_nothing_to_show_without_setdna(client):
    assert client.get("/api/setdna/sets").json == {"sets": []}


def test_lists_newest_first_and_skips_what_it_cannot_read(client, tmp_path):
    send(tmp_path, [track("A", "B")])
    send(tmp_path, [track("A", "B")], "1" * 16, sent_at="2026-12-31T14:00:00Z")
    send(tmp_path, [track("A", "B")], "2" * 16, schema_version=2)
    (tmp_path / "setdna" / "outbox" / f"{'3' * 16}.json").write_text("{half")
    sets = client.get("/api/setdna/sets").json["sets"]
    assert [s["id"] for s in sets] == ["1" * 16, SET_ID]
    assert sets[1]["track_count"] == 1 and "tracks" not in sets[1]


def test_keeps_order_uses_sent_files_and_matches_the_rest(client, tmp_path, music):
    burn, gone = music / "Usher - Burn.mp3", music / "deleted.mp3"
    send(tmp_path, [track("Daft Punk", "One More Time"), track("Usher", "Burn", burn, "Clean"), track("Usher", "Yeah!", gone)])
    data = preview(client, music).json
    assert [m["track"]["path"] for m in data["matches"]] == [
        str(music / "Daft Punk - One More Time.mp3"), str(burn), str(music / "Usher - Yeah!.mp3"),
    ]
    assert data["from_setdna"] == 1 and data["matched_count"] == 3 and data["name"] == "Friday"


def test_library_is_not_scanned_when_every_file_is_known(client, tmp_path, music, monkeypatch):
    monkeypatch.setattr(app_module, "scan_library", lambda *_: pytest.fail("scanned"))
    send(tmp_path, [track("Usher", "Burn", music / "Usher - Burn.mp3")])
    assert preview(client, music).json["matched_count"] == 1


def test_missing_library_folder_still_opens_the_set(client, tmp_path, music):
    send(tmp_path, [track("Usher", "Burn", music / "Usher - Burn.mp3"), track("X", "Y")])
    data = preview(client, tmp_path / "nope").json
    assert [m["matched"] for m in data["matches"]] == [True, False] and "not found" in data["warning"]


@pytest.mark.parametrize("bad", ["../../secrets", "", None, "f" * 16])
def test_unknown_ids(client, music, bad):
    assert preview(client, music, bad).status_code == 404


def test_only_audio_files_are_accepted(client, tmp_path, music):
    other = tmp_path / "notes.txt"
    other.write_text("x")
    send(tmp_path, [track("X", "Y", other)])
    assert preview(client, music).json["from_setdna"] == 0


def test_a_sent_set_builds_a_crate_in_order(client, tmp_path, music):
    files = [music / "Usher - Yeah!.mp3", music / "Daft Punk - One More Time.mp3", music / "Usher - Burn.mp3"]
    send(tmp_path, [track("a", str(i), f) for i, f in enumerate(files)])
    paths = [m["track"]["path"] for m in preview(client, music).json["matches"]]
    built = client.post("/api/build", json={"serato_dir": str(tmp_path / "_Serato_"), "crate_name": "Friday", "track_paths": paths}).json
    assert serato_crate.read_crate_track_paths(built["path"]) == [serato_crate.to_serato_relative_path(str(f)) for f in files]
