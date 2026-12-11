"""Local cache of Energy analysis results, in Crate Builder's own data folder.

Keyed by file path plus size, modified time and analyzer version, so a
re-run skips anything already analyzed and redoes a file only if it or the
analyzer changed. SQLite rather than one JSON file because a full library
is thousands of rows written one at a time from the background thread.
Nothing here touches the audio files or Serato.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

from crate_builder.energy_analysis import ANALYZER_VERSION

STORE_PATH = os.path.join(os.path.expanduser("~"), ".crate_builder", "energy_analysis.sqlite")

_lock = threading.Lock()


def _connect() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(STORE_PATH), exist_ok=True)
    conn = sqlite3.connect(STORE_PATH)
    conn.execute(
        """create table if not exists energy (
            path text primary key,
            size integer,
            mtime real,
            status text not null,
            features text,
            error text,
            analyzed_at real,
            version integer
        )"""
    )
    return conn


def file_signature(path: str) -> tuple[int, float] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_size, round(st.st_mtime, 3)


def is_current(path: str) -> bool:
    """True if this exact version of the file already has a result."""
    sig = file_signature(path)
    if sig is None:
        return False
    with _lock, _connect() as conn:
        row = conn.execute("select size, mtime, version from energy where path = ?", (path,)).fetchone()
    return row is not None and (row[0], row[1]) == sig and row[2] == ANALYZER_VERSION


def save(path: str, status: str, features: dict | None = None, error: str = "") -> None:
    sig = file_signature(path) or (None, None)
    with _lock, _connect() as conn:
        conn.execute(
            "insert or replace into energy (path, size, mtime, status, features, error, analyzed_at, version)"
            " values (?, ?, ?, ?, ?, ?, ?, ?)",
            (path, sig[0], sig[1], status, json.dumps(features) if features else None, error, time.time(), ANALYZER_VERSION),
        )


def get_many(paths: list[str]) -> dict[str, dict]:
    if not paths:
        return {}
    out: dict[str, dict] = {}
    with _lock, _connect() as conn:
        for i in range(0, len(paths), 500):
            chunk = paths[i : i + 500]
            marks = ",".join("?" * len(chunk))
            for path, status, features, error in conn.execute(
                f"select path, status, features, error from energy where path in ({marks})", chunk
            ):
                out[path] = {
                    "status": status,
                    "features": json.loads(features) if features else None,
                    "error": error or "",
                }
    return out


def clear() -> None:
    with _lock, _connect() as conn:
        conn.execute("delete from energy")
