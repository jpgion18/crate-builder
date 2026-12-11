"""Energy tab: feature extraction, scoring, the cache and the routes."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from seratobox_fixtures import database_bytes, write_crate

from app import app
from crate_builder import energy_analysis, energy_runner, energy_store

SR = 22050


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setattr(energy_store, "STORE_PATH", str(tmp_path / "energy.sqlite"))
    monkeypatch.setattr(energy_runner, "EXPORT_PATH", str(tmp_path / "energy_scores.json"))


@pytest.fixture
def client():
    app.config["TESTING"] = True
    return app.test_client()


def soft_pad(seconds: float = 20.0) -> np.ndarray:
    t = np.arange(int(seconds * SR)) / SR
    return (0.05 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


def busy_bright(seconds: float = 20.0) -> np.ndarray:
    rng = np.random.default_rng(0)
    n = int(seconds * SR)
    noise = rng.uniform(-1, 1, n).astype(np.float32)
    t = np.arange(n) / SR
    gate = np.where((t % 0.125) < 0.03, 0.9, 0.08).astype(np.float32)  # 8 hits/sec
    return noise * gate


def write_wav(path: Path, samples: np.ndarray) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), samples, SR)
    return path


# ---------------------------------------------------------------- features


def test_bright_busy_track_measures_higher_than_soft_pad() -> None:
    soft = energy_analysis.compute_features(soft_pad(), SR)
    busy = energy_analysis.compute_features(busy_bright(), SR)
    assert busy.loudness_db > soft.loudness_db + 10
    assert busy.brightness > 0.3 > soft.brightness
    assert busy.onset_rate > 5 > soft.onset_rate
    assert energy_analysis.default_score(busy.to_dict(), 128) > energy_analysis.default_score(soft.to_dict(), 128) + 3


def test_windowed_features_cover_the_excerpt_in_order() -> None:
    samples = np.concatenate([soft_pad(8), busy_bright(8)])
    windows = energy_analysis.windowed_features(samples, SR, window_seconds=4.0)
    assert [w["start"] for w in windows] == sorted(w["start"] for w in windows)
    assert len(windows) == 4
    assert windows[-1]["loudness_db"] > windows[0]["loudness_db"] + 10
    assert {"loudness_db", "brightness", "bass", "centroid_hz", "onset_rate"} <= set(windows[0])


def test_too_short_raises() -> None:
    with pytest.raises(energy_analysis.EnergyAnalysisError):
        energy_analysis.compute_features(np.zeros(100, dtype=np.float32), SR)


def test_analyze_file_reads_the_middle_and_never_changes_the_file(tmp_path) -> None:
    path = write_wav(tmp_path / "song.wav", np.concatenate([soft_pad(30), busy_bright(70), soft_pad(30)]))
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    features = energy_analysis.analyze_file(str(path))
    assert features.duration == pytest.approx(130, abs=0.5)
    assert features.onset_rate > 5  # the 60 s excerpt sits inside the busy middle
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_unsupported_format_is_refused(tmp_path) -> None:
    path = tmp_path / "song.m4a"
    path.write_bytes(b"not really audio")
    with pytest.raises(energy_analysis.EnergyAnalysisError, match="Unsupported"):
        energy_analysis.analyze_file(str(path))


@pytest.mark.parametrize("raw,folded", [("128", 128), ("64", 128), ("174", 87), ("", None), ("x", None)])
def test_parse_bpm_folds_half_and_double_time(raw, folded) -> None:
    assert energy_analysis.parse_bpm(raw) == folded


# ---------------------------------------------------------------- calibration


def _fake(brightness: float, onset: float, loud: float) -> dict:
    return {"loudness_db": loud, "brightness": brightness, "centroid_hz": 1000 + brightness * 20000, "onset_rate": onset}


def test_model_uses_default_formula_below_minimum() -> None:
    model = energy_analysis.fit_model([(_fake(0.1, 4, -12), 128.0, 6)] * 5)
    assert not model.calibrated


def test_model_learns_the_libraries_own_scale() -> None:
    rng = np.random.default_rng(1)
    samples = []
    for _ in range(60):
        b = float(rng.uniform(0.01, 0.2))
        mik = int(round(1 + 9 * (b - 0.01) / 0.19))
        samples.append((_fake(b, float(rng.uniform(2, 6)), float(rng.uniform(-16, -9))), 124.0, mik))
    model = energy_analysis.fit_model(samples)
    assert model.calibrated and model.trained_on == 60
    assert model.score(_fake(0.19, 4, -12), 124.0) > 8
    assert model.score(_fake(0.02, 4, -12), 124.0) < 3


# ---------------------------------------------------------------- cache


def test_store_skips_unchanged_files_and_redoes_changed_ones(tmp_path) -> None:
    path = write_wav(tmp_path / "a.wav", soft_pad(5))
    assert not energy_store.is_current(str(path))
    energy_store.save(str(path), "ok", features={"loudness_db": -20})
    assert energy_store.is_current(str(path))
    time.sleep(0.01)
    write_wav(path, soft_pad(6))
    assert not energy_store.is_current(str(path))


def test_store_redoes_files_after_an_analyzer_version_bump(tmp_path, monkeypatch) -> None:
    path = write_wav(tmp_path / "a.wav", soft_pad(5))
    energy_store.save(str(path), "ok", features={"loudness_db": -20})
    monkeypatch.setattr(energy_store, "ANALYZER_VERSION", energy_analysis.ANALYZER_VERSION + 1)
    assert not energy_store.is_current(str(path))


# ---------------------------------------------------------------- library + routes


@pytest.fixture
def energy_library(tmp_path) -> dict:
    music = tmp_path / "Music"
    soft = write_wav(music / "Soft.wav", soft_pad(20))
    loud = write_wav(music / "Loud.wav", busy_bright(20))
    other = music / "Other.m4a"
    other.write_bytes(b"x")
    serato = tmp_path / "_Serato_"
    serato.mkdir()
    rel = lambda p: str(p).lstrip("/")  # noqa: E731  (Serato stores paths without the leading slash)
    (serato / "database V2").write_bytes(
        database_bytes(
            [
                {"pfil": rel(soft), "tsng": "Soft", "tart": "A", "tbpm": "120", "tcom": "Energy 9", "tgrp": "#peak"},
                {"pfil": rel(loud), "tsng": "Loud", "tart": "B", "tbpm": "128", "tcom": "Energy 8", "tgrp": "opening"},
                {"pfil": rel(other), "tsng": "Other", "tart": "C"},
            ]
        )
    )
    write_crate(serato, ("Set",), [rel(loud)])
    return {"serato": serato, "soft": soft, "loud": loud, "other": other}


def _wait_idle() -> dict:
    for _ in range(200):
        status = energy_runner.get_status()
        if status["status"] != "running":
            return status
        time.sleep(0.05)
    raise AssertionError("energy run never finished")


def test_select_tracks_whole_library_or_one_crate(energy_library) -> None:
    all_tracks = energy_runner.select_tracks(str(energy_library["serato"]))
    assert {t.title for t in all_tracks} == {"Soft", "Loud", "Other"}
    crate = energy_runner.select_tracks(str(energy_library["serato"]), ["Set"])
    assert [t.title for t in crate] == ["Loud"]
    assert crate[0].mik_energy == 8 and crate[0].grouping == "opening"


def test_full_run_through_the_routes(client, energy_library) -> None:
    serato_dir = str(energy_library["serato"])
    before = {p: hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in map(str, energy_library["serato"].rglob("*")) if Path(p).is_file()}

    res = client.post("/api/energy/start", json={"serato_dir": serato_dir})
    assert res.status_code == 200 and res.get_json()["queued"] == 3
    status = _wait_idle()
    assert status["done"] == 3 and status["failed"] == 1  # the .m4a

    results = client.post("/api/energy/results", json={"serato_dir": serato_dir}).get_json()
    rows = {r["title"]: r for r in results["rows"]}
    assert results["counts"]["analyzed"] == 2 and results["counts"]["skipped"] == 1
    assert not results["calibration"]["calibrated"]
    assert rows["Loud"]["score"] > rows["Soft"]["score"]
    # Soft is tagged #peak with MIK 9 but sounds soft; Loud is tagged opening but sounds loud.
    assert any("MIK says 9" in f for f in rows["Soft"]["flags"])
    assert any("Tagged peak" in f for f in rows["Soft"]["flags"])
    assert any("Tagged opening" in f for f in rows["Loud"]["flags"])
    assert rows["Other"]["status"] == "skipped"

    # The LiteBoard export covers the whole library's analyzed tracks.
    export = json.loads(Path(energy_runner.EXPORT_PATH).read_text())
    assert export["schema_version"] == 1 and export["generated_at"].endswith("Z")
    by_title = {t["title"]: t for t in export["tracks"]}
    assert set(by_title) == {"Soft", "Loud"}
    loud = by_title["Loud"]
    assert loud["path"] == str(energy_library["loud"])
    assert loud["size"] == energy_library["loud"].stat().st_size and loud["mik_energy"] == 8
    assert loud["score"] == rows["Loud"]["score"]
    assert not list(Path(energy_runner.EXPORT_PATH).parent.glob(".energy_scores.*"))  # temp file renamed away

    # Second run has nothing left to do; nothing in _Serato_ changed.
    assert client.post("/api/energy/start", json={"serato_dir": serato_dir}).get_json()["queued"] == 0
    _wait_idle()
    after = {p: hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in before}
    assert after == before

    csv_res = client.post(
        "/api/energy/export",
        data={"serato_dir": serato_dir, "crates_json": json.dumps(["Set"])},
        follow_redirects=True,
    )
    lines = csv_res.get_data(as_text=True).strip().splitlines()
    assert lines[0].startswith("Artist,Title,BPM") and len(lines) == 2 and "Loud" in lines[1]


def test_start_needs_a_serato_folder(client) -> None:
    res = client.post("/api/energy/start", json={"serato_dir": ""})
    assert res.status_code == 400


def test_energy_page_renders(client) -> None:
    html = client.get("/energy").get_data(as_text=True)
    assert "en_start_btn" in html and 'href="/energy" class="active"' in html


@pytest.mark.parametrize("page", ["/", "/discover", "/community", "/library", "/myevents", "/settings", "/rekordbox", "/guide"])
def test_every_page_links_to_the_energy_tab(client, page: str) -> None:
    assert 'href="/energy"' in client.get(page).get_data(as_text=True)
