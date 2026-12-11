"""Energy tab: pick tracks (whole library or ticked crates), analyze them in
a background thread, and build the results table.

Same shape as yearcheck_runner: one run at a time, stoppable, and resumable
across restarts because finished files live in energy_store. Read-only
towards the library: it reads Serato's database V2 and crate files and the
audio, and writes only to Crate Builder's own cache.
"""

from __future__ import annotations

import csv
import io
import json
import os
import tempfile
import time
import re
import threading
from dataclasses import dataclass
from pathlib import Path

from crate_builder import energy_analysis, energy_store, serato_database, serato_paths
from crate_builder.seratobox.serato.crates import read_all_crates, select_crates

DISAGREE_GAP = 3  # flag when Crate Builder and MIK differ by this much
DEFAULT_HIGH_WORDS = "peak"
DEFAULT_LOW_WORDS = "opening, warm up, warmup, chill"


class EnergyRunError(RuntimeError):
    pass


@dataclass
class EnergyTrack:
    path: str
    artist: str = ""
    title: str = ""
    bpm: str = ""
    key: str = ""
    mik_energy: int | None = None
    grouping: str = ""


# ---------------------------------------------------------------- selection


def select_tracks(serato_dir: str, crates: list[str] | None = None) -> list[EnergyTrack]:
    """Every track in Serato's database, or only those in the ticked crates
    (crate tracks Serato's database doesn't list still come through, by path)."""
    serato_dir = os.path.expanduser(serato_dir)
    db_path = serato_paths.database_v2_path(serato_dir)
    try:
        db_tracks = serato_database.parse_database(db_path)
    except serato_database.SeratoDatabaseError as exc:
        raise EnergyRunError(str(exc)) from exc

    by_path = {
        t.path: EnergyTrack(
            path=t.path,
            artist=t.artist,
            title=t.title,
            bpm=t.bpm,
            key=t.key,
            mik_energy=t.energy,
            grouping=t.grouping,
        )
        for t in db_tracks
        if t.path
    }
    if not crates:
        return list(by_path.values())

    all_crates = read_all_crates(Path(serato_dir), warnings=[])
    chosen, missing = select_crates(all_crates, crates, include_subcrates=False)
    if missing and not chosen:
        raise EnergyRunError(f"Crate not found: {', '.join(missing)}")
    out: dict[str, EnergyTrack] = {}
    for crate in chosen:
        for raw in crate.track_paths:
            path = serato_database.resolve_serato_path(raw)
            if path and path not in out:
                out[path] = by_path.get(path) or EnergyTrack(path=path, title=os.path.basename(path))
    return list(out.values())


# ---------------------------------------------------------------- background run

_state_lock = threading.Lock()
_state = {"status": "idle", "total": 0, "done": 0, "failed": 0, "current": ""}
_stop_requested = False


def get_status() -> dict:
    with _state_lock:
        return dict(_state)


def stop() -> None:
    global _stop_requested
    _stop_requested = True


def start(tracks: list[EnergyTrack], reanalyze: bool = False, serato_dir: str = "") -> int:
    """Start analyzing every track that isn't already cached. Returns how many were queued."""
    global _stop_requested
    with _state_lock:
        if _state["status"] == "running":
            raise EnergyRunError("An energy analysis is already running.")

    todo = [t for t in tracks if reanalyze or not energy_store.is_current(t.path)]
    _stop_requested = False
    with _state_lock:
        _state.update(status="running", total=len(todo), done=0, failed=0, current="")
    threading.Thread(target=_run, args=(todo, serato_dir), daemon=True).start()
    return len(todo)


def _run(tracks: list[EnergyTrack], serato_dir: str = "") -> None:
    try:
        for track in tracks:
            if _stop_requested:
                break
            with _state_lock:
                _state["current"] = f"{track.artist} — {track.title}".strip(" —")
            analyze_one(track.path)
            with _state_lock:
                _state["done"] += 1
    finally:
        if serato_dir:
            try:
                write_scores_export(serato_dir)
            except Exception:  # the export is a convenience; never fail the run over it
                pass
        with _state_lock:
            _state["status"] = "stopped" if _stop_requested else "idle"
            _state["current"] = ""


def analyze_one(path: str) -> bool:
    """Analyze and cache one file. Returns False (and caches why) on failure."""
    if not energy_analysis.is_supported(path):
        ext = os.path.splitext(path)[1] or "no extension"
        energy_store.save(path, "skipped", error=f"{ext} isn't supported yet")
        _count_failure()
        return False
    try:
        features = energy_analysis.analyze_file(path)
    except energy_analysis.EnergyAnalysisError as exc:
        energy_store.save(path, "error", error=str(exc))
        _count_failure()
        return False
    except Exception as exc:  # never let one odd file kill a multi-hour run
        energy_store.save(path, "error", error=f"Unexpected error: {exc}")
        _count_failure()
        return False
    energy_store.save(path, "ok", features=features.to_dict())
    return True


def _count_failure() -> None:
    with _state_lock:
        _state["failed"] += 1


# ---------------------------------------------------------------- results


def _words(text: str) -> list[str]:
    return [w.strip().lower() for w in (text or "").split(",") if w.strip()]


def _has_word(grouping: str, words: list[str]) -> str:
    """The first of words found in grouping as a whole word (ignoring a leading #)."""
    haystack = (grouping or "").lower()
    for word in words:
        if re.search(r"(?<![\w])#?" + re.escape(word) + r"(?![\w])", haystack):
            return word
    return ""


def build_results(
    tracks: list[EnergyTrack],
    high_words: str = DEFAULT_HIGH_WORDS,
    low_words: str = DEFAULT_LOW_WORDS,
) -> dict:
    cached = energy_store.get_many([t.path for t in tracks])

    # Calibrate on every analyzed track in this selection that has a MIK score.
    training = [
        (cached[t.path]["features"], energy_analysis.parse_bpm(t.bpm), t.mik_energy)
        for t in tracks
        if t.mik_energy is not None and t.path in cached and cached[t.path]["status"] == "ok"
    ]
    model = energy_analysis.fit_model(training)
    high, low = _words(high_words), _words(low_words)

    rows = []
    counts = {"analyzed": 0, "pending": 0, "skipped": 0, "error": 0, "flagged": 0}
    for t in tracks:
        entry = cached.get(t.path)
        row = {
            "path": t.path,
            "artist": t.artist,
            "title": t.title,
            "bpm": t.bpm,
            "key": t.key,
            "mik_energy": t.mik_energy,
            "grouping": t.grouping,
            "status": entry["status"] if entry else "pending",
            "error": entry["error"] if entry else "",
            "score": None,
            "features": None,
            "flags": [],
        }
        if entry and entry["status"] == "ok":
            score = model.score(entry["features"], energy_analysis.parse_bpm(t.bpm))
            row["score"] = round(score, 1)
            row["features"] = entry["features"]
            rounded = round(score)
            if t.mik_energy is not None and abs(rounded - t.mik_energy) >= DISAGREE_GAP:
                row["flags"].append(f"MIK says {t.mik_energy}, Crate Builder says {rounded}")
            word = _has_word(t.grouping, high)
            if word and rounded <= 4:
                row["flags"].append(f"Tagged {word} but scores {rounded}")
            word = _has_word(t.grouping, low)
            if word and rounded >= 8:
                row["flags"].append(f"Tagged {word} but scores {rounded}")
            counts["analyzed"] += 1
            if row["flags"]:
                counts["flagged"] += 1
        else:
            counts[row["status"] if row["status"] in counts else "error"] += 1
        rows.append(row)

    return {
        "rows": rows,
        "counts": counts,
        "total": len(tracks),
        "calibration": {
            "calibrated": model.calibrated,
            "trained_on": model.trained_on,
            "min_needed": energy_analysis.MIN_CALIBRATION,
        },
    }


CSV_COLUMNS = [
    "Artist",
    "Title",
    "BPM",
    "Key",
    "MIK Energy",
    "Crate Builder Energy",
    "Grouping",
    "Flags",
    "Loudness (dBFS)",
    "Brightness (>4kHz)",
    "Centroid (Hz)",
    "Hits/sec",
    "Status",
    "Path",
]


def results_csv(results: dict) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(CSV_COLUMNS)
    for r in results["rows"]:
        f = r["features"] or {}
        writer.writerow(
            [
                r["artist"],
                r["title"],
                r["bpm"],
                r["key"],
                "" if r["mik_energy"] is None else r["mik_energy"],
                "" if r["score"] is None else r["score"],
                r["grouping"],
                "; ".join(r["flags"]),
                f.get("loudness_db", ""),
                f.get("brightness", ""),
                f.get("centroid_hz", ""),
                f.get("onset_rate", ""),
                r["status"] if not r["error"] else f"{r['status']}: {r['error']}",
                r["path"],
            ]
        )
    return buf.getvalue()


# ---------------------------------------------------------------- export for LiteBoard

EXPORT_PATH = os.path.join(os.path.expanduser("~"), ".crate_builder", "energy_scores.json")
EXPORT_SCHEMA_VERSION = 1


def write_scores_export(serato_dir: str, path: str | None = None) -> str:
    """Write every analyzed track in the Serato library, with its 1-10 score
    calibrated over the whole library, to energy_scores.json. Atomic (temp
    file + rename) because LiteBoard may read it mid-show. See
    docs/ENERGY_CACHE.md."""
    path = path or EXPORT_PATH
    tracks = select_tracks(serato_dir)
    results = build_results(tracks)
    rows = []
    for r in results["rows"]:
        if r["score"] is None:
            continue
        sig = energy_store.file_signature(r["path"])
        rows.append(
            {
                "path": r["path"],
                "size": sig[0] if sig else None,
                "mtime": sig[1] if sig else None,
                "artist": r["artist"],
                "title": r["title"],
                "bpm": r["bpm"],
                "mik_energy": r["mik_energy"],
                "score": r["score"],
            }
        )
    doc = {
        "schema_version": EXPORT_SCHEMA_VERSION,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "analyzer_version": energy_analysis.ANALYZER_VERSION,
        "calibration": results["calibration"],
        "tracks": rows,
    }
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".energy_scores.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return path
