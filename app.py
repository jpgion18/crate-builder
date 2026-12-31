"""Local web app: paste a CSV / Spotify playlist / plain track list, fuzzy-match
it against your local music library, and build a Serato crate from the results.

Run with:
    python app.py
Then open http://127.0.0.1:5001 in your browser.
"""

from __future__ import annotations

import io
import json
import os
import secrets
import sys
import tempfile
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import urlencode

from dotenv import load_dotenv
from flask import Flask, Response, jsonify, redirect, request, render_template, send_file

from crate_builder import discover_sources, discovery_store, local_config, pending_store, serato_crate, serato_paths, setdna_inbox
from crate_builder.community_client import (
    CommunityAccessCodeMissing,
    CommunityNotConfigured,
    CommunityRequestError,
    list_crates,
    publish_crate,
)
from crate_builder.duplicates import find_duplicates
from crate_builder.serato_dedupe import (
    DedupeError,
    RemovalPlan,
    crate_counts,
    list_serato_backups,
    remove_duplicates,
    removed_duplicates_folder,
    restore_serato_backup,
    suggest_keep,
)
from crate_builder.input_parser import InputTrack, parse_input_text
from crate_builder.library import Track, apply_serato_metadata, scan_library
from crate_builder.link_fetcher import LinkFetchError, fetch_tracklist_text, is_shared_link
from crate_builder.matcher import DEFAULT_THRESHOLD, MatchResult, match_tracks, normalize
from crate_builder import spotify_send_store
from crate_builder.master_crate import MasterCrateError, parse_master_crate, playlist_title, split_parts
from crate_builder.playlist_senders import RateLimited, SendError, SoundiizSender
from crate_builder.metadata_editor import (
    MetadataError,
    list_backups,
    read_tags,
    restore_backup,
    write_tags,
)
from crate_builder.missing_log import build_missing_log_csv
from crate_builder.myevents_poller import ShowfilePendingError, poll_once, start_background_polling
from crate_builder.serato_database import SeratoDatabaseError, parse_database
from crate_builder.seratobox import ConvertError, ConvertOptions, CueMode
from crate_builder.seratobox import convert as convert_to_rekordbox
from crate_builder.seratobox import export_playlist
from crate_builder.seratobox.serato.models import DatabaseTrack
from crate_builder.seratobox.serato.crates import CrateNode, crate_tree, read_all_crates
from crate_builder.spreadsheet_reader import SpreadsheetError, read_tracklist_file
from crate_builder.showfile_auth import ShowfileAuthError, exchange_code, resolved_base_url, start_login
from crate_builder.showfile_client import ShowfileNotConfigured, ShowfileSyncError, sync_playlist
from crate_builder.update_checker import check_for_update
from crate_builder.version import get_version
from crate_builder.year_genre_log import build_year_genre_csv, summarize_year_genre
from crate_builder.yearcheck_runner import YearCheckError
from crate_builder import yearcheck_runner, yearcheck_store
from crate_builder.spotify_client import (
    SpotifyLoginExpired,
    SpotifyNotConfigured,
    SpotifyNotConnected,
    fetch_playlist_tracks,
    fetch_playlist_year_genre,
    get_login_url,
    handle_callback,
    is_connected,
    is_spotify_url,
)
from spotipy.exceptions import SpotifyException

load_dotenv()

# When packaged with PyInstaller, templates/static ship as extracted data
# files under sys._MEIPASS rather than next to this source file.
_BASE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
APP_VERSION = get_version(_BASE_DIR)

app = Flask(
    __name__,
    template_folder=os.path.join(_BASE_DIR, "templates"),
    static_folder=os.path.join(_BASE_DIR, "static"),
)

# Single-user local tool: an in-memory cache keyed by (library directory,
# Serato dir) is enough to avoid re-scanning the whole library on every
# request.
_LIBRARY_CACHE: dict[tuple[str, str], list] = {}

# Files made by a form POST (Rekordbox XML, the CSV logs), waiting to be
# fetched by GET /api/download/<token>. pywebview on macOS can't download a
# POST response: it cancels the response, shows the Save dialog, then fetches
# the same URL again with a plain GET (NSURLSession downloadTaskWithURL), which
# drops the form body, so a POST-only route answered 405 and that error page
# was saved under the .xml/.csv name. So each POST stores its file here and
# redirects (303) to a GET URL that can be fetched more than once (the
# webview's own request, then pywebview's re-fetch). Entries expire after
# _DOWNLOAD_TTL_SECONDS.
_DOWNLOADS: dict[str, tuple[bytes, str, float]] = {}
_DOWNLOADS_LOCK = threading.Lock()
_DOWNLOAD_TTL_SECONDS = 10 * 60


def _download_redirect(data: bytes, filename: str):
    """Store a file for GET /api/download/<token> and redirect the form POST there."""
    now = time.time()
    token = secrets.token_urlsafe(16)
    with _DOWNLOADS_LOCK:
        for key in [k for k, (_, _, created) in _DOWNLOADS.items() if now - created > _DOWNLOAD_TTL_SECONDS]:
            del _DOWNLOADS[key]
        _DOWNLOADS[token] = (data, filename, now)
    return redirect(f"/api/download/{token}", code=303)

# Pending "Log in with Showfile" attempts: state -> (code_verifier, redirect_uri).
# In-memory is fine — single-user, single-process, and an entry only lives
# between /showfile/login and /showfile/callback a few seconds later.
_SHOWFILE_AUTH_PENDING: dict[str, tuple[str, str]] = {}


def _get_library(library_dir: str, serato_dir: str = "", rescan: bool = False):
    library_dir = os.path.expanduser(library_dir)
    serato_dir = os.path.expanduser(serato_dir) if serato_dir else ""
    cache_key = (library_dir, serato_dir)
    if rescan or cache_key not in _LIBRARY_CACHE:
        _LIBRARY_CACHE.clear()
        tracks = scan_library(library_dir)
        if serato_dir:
            db_path = serato_paths.database_v2_path(serato_dir)
            if os.path.isfile(db_path):
                try:
                    tracks = apply_serato_metadata(tracks, parse_database(db_path))
                except SeratoDatabaseError:
                    pass  # best-effort — fall back to the plain filesystem scan
        _LIBRARY_CACHE[cache_key] = tracks
    return _LIBRARY_CACHE[cache_key]


def _resolve_input_tracks(input_text: str):
    input_text = input_text.strip()
    if is_spotify_url(input_text):
        return fetch_playlist_tracks(input_text)
    if is_shared_link(input_text):
        return parse_input_text(fetch_tracklist_text(input_text))
    return parse_input_text(input_text)


def _resolve_input_tracks_safe(input_text: str):
    """Returns (tracks, None) on success, or (None, (message, status)) on a handled error."""
    try:
        return _resolve_input_tracks(input_text), None
    except LinkFetchError as exc:
        return None, (str(exc), 400)
    except (SpotifyNotConfigured, SpotifyNotConnected) as exc:
        return None, (str(exc), 400)
    except SpotifyException as exc:
        if exc.http_status == 403:
            message = (
                "Spotify refused to fetch that playlist (403 Forbidden). Make sure "
                "you're logged in as an account that can see this playlist (click "
                "'Connect Spotify' again if unsure), or paste the track list as "
                "plain text/CSV instead."
            )
        elif exc.http_status == 404:
            message = "Spotify couldn't find that playlist — double check the URL."
        else:
            message = f"Spotify API error ({exc.http_status}): {exc.msg}"
        return None, (message, 400)


def _showfile_configured() -> bool:
    settings = local_config.get_settings()
    url = settings["showfile_url"] or os.environ.get("SHOWFILE_API_URL", "")
    key = settings["showfile_api_key"] or os.environ.get("SHOWFILE_API_KEY", "")
    return bool(url and key)


def _community_configured() -> bool:
    settings = local_config.get_settings()
    url = settings["community_url"] or os.environ.get("COMMUNITY_API_URL", "")
    return bool(url)


BUILD_TARGETS = ("serato", "rekordbox", "both")


@app.route("/")
def index():
    serato_dir = serato_paths.guess_serato_dir()
    return render_template(
        "index.html",
        default_library_dir=serato_paths.guess_music_dir(),
        # Left blank when there's no Serato folder: Rekordbox-only DJs don't need one.
        default_serato_dir=serato_dir if os.path.isdir(serato_dir) else "",
        build_target=local_config.get_preference("build_target", "serato"),
        default_threshold=DEFAULT_THRESHOLD,
        showfile_configured=_showfile_configured(),
        community_configured=_community_configured(),
    )


@app.route("/discover")
def discover_page():
    return render_template(
        "discover.html",
        default_library_dir=serato_paths.guess_music_dir(),
        default_threshold=DEFAULT_THRESHOLD,
    )


@app.route("/community")
def community_page():
    return render_template("community.html")


@app.route("/library")
def library_page():
    return render_template(
        "library.html",
        default_library_dir=serato_paths.guess_music_dir(),
        default_serato_dir=serato_paths.guess_serato_dir(),
    )


@app.route("/rekordbox")
def rekordbox_page():
    return render_template("rekordbox.html", default_serato_dir=serato_paths.guess_serato_dir())


@app.route("/myevents")
def myevents_page():
    return render_template("myevents.html")


@app.route("/spotify")
def spotify_page():
    return render_template("spotify.html", default_library_dir=serato_paths.guess_music_dir())


@app.route("/guide")
def guide_page():
    return render_template("guide.html")


@app.route("/settings")
def settings_page():
    return render_template("settings.html")


@app.route("/login")
def login():
    try:
        authorize_url = get_login_url()
    except SpotifyNotConfigured as exc:
        return str(exc), 400
    # Opened in the system browser rather than navigated in-place, same
    # reasoning as Showfile login below: reliable regardless of whether
    # this is running as `python app.py` or inside the packaged desktop
    # app's embedded window.
    webbrowser.open(authorize_url)
    return redirect("/?spotify_pending=1")


@app.route("/callback")
def callback():
    code = request.args.get("code")
    error = request.args.get("error")
    state = request.args.get("state", "")
    if error:
        return redirect(f"/?{urlencode({'spotify_error': error})}")
    if not code:
        return redirect(f"/?{urlencode({'spotify_error': 'no authorization code received'})}")
    try:
        handle_callback(code, state)
    except SpotifyLoginExpired as exc:
        return redirect(f"/?{urlencode({'spotify_error': str(exc)})}")
    return redirect("/")


@app.route("/showfile/login")
def showfile_login():
    redirect_uri = request.host_url.rstrip("/") + "/showfile/callback"
    authorize_url, state, code_verifier = start_login(redirect_uri)
    _SHOWFILE_AUTH_PENDING[state] = (code_verifier, redirect_uri)
    # Showfile login is magic-link email based: if this navigated inside
    # the packaged app's embedded window (pywebview) rather than the
    # system browser, clicking the emailed link would open a *different*
    # window than the one waiting for the callback, stranding the flow.
    # Opening the system browser explicitly avoids that regardless of
    # whether crate-builder is running as `python app.py` or packaged.
    webbrowser.open(authorize_url)
    return redirect("/settings?showfile_pending=1")


@app.route("/showfile/callback")
def showfile_callback():
    error = request.args.get("error")
    state = request.args.get("state", "")
    code = request.args.get("code")

    pending = _SHOWFILE_AUTH_PENDING.pop(state, None)
    if error:
        return redirect(f"/settings?{urlencode({'showfile_error': error})}")
    if not pending:
        return "Showfile login failed: missing or expired state.", 400
    if not code:
        return "Showfile login failed: no authorization code received.", 400

    code_verifier, redirect_uri = pending
    try:
        result = exchange_code(code, code_verifier, redirect_uri)
    except ShowfileAuthError as exc:
        return redirect(f"/settings?{urlencode({'showfile_error': str(exc)})}")

    updates = {
        "showfile_api_key": result.get("api_key", ""),
        "community_access_code": result.get("crate_builder_code", ""),
        "showfile_business_name": result.get("business_name", ""),
    }
    # Login only ever talks to Showfile, so it can't tell us a Community
    # feed URL — but the whole point of this flow is "one login enables
    # both features" (per Settings' own copy), so default it here too
    # rather than leaving community_configured false until a manual save.
    current = local_config.get_settings()
    if not current["showfile_url"]:
        updates["showfile_url"] = resolved_base_url()
    if not current["community_url"]:
        updates["community_url"] = os.environ.get("COMMUNITY_API_URL", "").strip() or "https://crate.showfile.events"
    local_config.update_settings(**updates)
    return redirect("/settings")


@app.route("/api/showfile/disconnect", methods=["POST"])
def api_showfile_disconnect():
    local_config.update_settings(showfile_api_key="", community_access_code="", showfile_business_name="")
    return jsonify(ok=True)


@app.route("/api/spotify-status")
def api_spotify_status():
    return jsonify(connected=is_connected())


@app.route("/api/scan", methods=["POST"])
def api_scan():
    data = request.get_json(force=True)
    library_dir = data.get("library_dir", "").strip()
    serato_dir = data.get("serato_dir", "").strip()
    if not library_dir:
        return jsonify(error="library_dir is required"), 400
    try:
        tracks = _get_library(library_dir, serato_dir, rescan=True)
    except NotADirectoryError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(track_count=len(tracks))


@app.route("/api/preview", methods=["POST"])
def api_preview():
    data = request.get_json(force=True)
    library_dir = data.get("library_dir", "").strip()
    serato_dir = data.get("serato_dir", "").strip()
    input_text = data.get("input_text", "")
    threshold = int(data.get("threshold", DEFAULT_THRESHOLD))

    if not library_dir:
        return jsonify(error="library_dir is required"), 400
    if not input_text.strip():
        return jsonify(error="Paste a CSV, Spotify playlist URL, or track list first"), 400

    try:
        library_tracks = _get_library(library_dir, serato_dir)
    except NotADirectoryError as exc:
        return jsonify(error=str(exc)), 400

    input_tracks, error = _resolve_input_tracks_safe(input_text)
    if error:
        return jsonify(error=error[0]), error[1]

    if not input_tracks:
        return jsonify(error="Couldn't parse any tracks from that input"), 400

    results = match_tracks(input_tracks, library_tracks, threshold=threshold)
    return jsonify(_matches_json([_match_json(r) for r in results], len(library_tracks)))


def _track_json(track):
    return {"path": track.path, "artist": track.artist, "title": track.title, "album": track.album}


def _match_json(r) -> dict:
    return {
        "raw": r.input.raw,
        "input_artist": r.input.artist,
        "input_title": r.input.title,
        "matched": r.matched,
        "score": round(r.score, 1),
        "ambiguous": r.ambiguous,
        "track": _track_json(r.track) if r.track else None,
        "candidates": [{**_track_json(t), "score": round(score, 1)} for t, score in r.candidates],
    }


def _matches_json(matches: list[dict], library_count: int) -> dict:
    return {
        "library_count": library_count,
        "input_count": len(matches),
        "matched_count": sum(1 for m in matches if m["matched"]),
        "matches": matches,
    }


@app.route("/api/setdna/sets", methods=["GET"])
def api_setdna_sets():
    return jsonify(sets=setdna_inbox.list_sets())


@app.route("/api/setdna/preview", methods=["POST"])
def api_setdna_preview():
    """Same result as /api/preview, for a set sent from SetDNA. Tracks whose
    file SetDNA already picked use exactly that file; only the rest are
    matched, so the library isn't scanned when there's nothing to look for."""
    data = request.get_json(force=True)
    sent = setdna_inbox.get_set(data.get("id"))
    if not sent:
        return jsonify(error="That set isn't there any more. Send it again from SetDNA."), 404
    library_dir = data.get("library_dir", "").strip()
    serato_dir = data.get("serato_dir", "").strip()
    threshold = int(data.get("threshold", DEFAULT_THRESHOLD))

    inputs = [setdna_inbox.input_track(t) for t in sent["tracks"]]
    paths = [setdna_inbox.usable_path(t) for t in sent["tracks"]]
    library_tracks, warning = [], ""
    if not all(paths):
        try:
            library_tracks = _get_library(library_dir, serato_dir) if library_dir else []
        except NotADirectoryError as exc:
            warning = str(exc)
        if not library_dir:
            warning = "Set your music library folder to look for the tracks without a file."
    found = iter(match_tracks([i for i, p in zip(inputs, paths) if not p], library_tracks, threshold=threshold))

    matches = []
    for inp, path in zip(inputs, paths):
        if path:
            exact = Track(path=path, title=inp.title, artist=inp.artist)
            matches.append(_match_json(MatchResult(input=inp, track=exact, score=100, matched=True)))
        else:
            matches.append(_match_json(next(found)))
    return jsonify(
        **_matches_json(matches, len(library_tracks)),
        name=sent["name"],
        from_setdna=sum(1 for p in paths if p),
        warning=warning,
    )


@app.route("/api/search", methods=["GET"])
def api_search():
    """Manual override lookup: top fuzzy candidates for a single free-text query."""
    from rapidfuzz import fuzz, process

    library_dir = request.args.get("library_dir", "").strip()
    serato_dir = request.args.get("serato_dir", "").strip()
    query = request.args.get("q", "").strip()
    if not library_dir or not query:
        return jsonify(results=[])

    try:
        library_tracks = _get_library(library_dir, serato_dir)
    except NotADirectoryError as exc:
        return jsonify(error=str(exc)), 400

    choices = {i: normalize(f"{t.artist} {t.title}") for i, t in enumerate(library_tracks)}
    top = process.extract(normalize(query), choices, scorer=fuzz.WRatio, limit=5)
    results = [
        {
            "path": library_tracks[idx].path,
            "artist": library_tracks[idx].artist,
            "title": library_tracks[idx].title,
            "score": round(score, 1),
        }
        for _, score, idx in top
    ]
    return jsonify(results=results)


# Native <audio> mimetypes for the formats scan_library() indexes. Anything
# not in here (currently just .alac, which shares .m4a's container but isn't
# universally sniffed the same way) falls back to octet-stream — the browser
# then decides whether it can play it at all.
_AUDIO_MIME_TYPES = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".flac": "audio/flac",
    ".wav": "audio/wav",
    ".aiff": "audio/aiff",
    ".aif": "audio/aiff",
    ".ogg": "audio/ogg",
}


@app.route("/api/audio")
def api_audio():
    """Streams a single track's audio for in-app preview. Only serves a path
    that's actually in the current library scan — this is a local,
    single-user tool with no auth on any route, so this is a deliberate
    guard against turning a query param into an arbitrary-file-read."""
    library_dir = request.args.get("library_dir", "").strip()
    serato_dir = request.args.get("serato_dir", "").strip()
    path = request.args.get("path", "").strip()
    if not path:
        return jsonify(error="path is required"), 400

    try:
        library_tracks = _get_library(library_dir, serato_dir)
    except NotADirectoryError as exc:
        return jsonify(error=str(exc)), 400

    valid_paths = {os.path.normcase(os.path.normpath(t.path)) for t in library_tracks}
    if os.path.normcase(os.path.normpath(path)) not in valid_paths:
        return jsonify(error="Not a track in the current library scan"), 404

    mimetype = _AUDIO_MIME_TYPES.get(os.path.splitext(path)[1].lower(), "application/octet-stream")
    # conditional=True (the default) is what makes this support HTTP Range
    # requests, which is what lets <audio>'s native seek bar actually work.
    return send_file(path, mimetype=mimetype, conditional=True)


@app.route("/api/duplicates", methods=["POST"])
def api_duplicates():
    # Sourced from Serato's own database V2 file rather than a folder scan —
    # it's exactly what Serato itself sees, needs no separate library
    # folder, and carries Serato-specific fields (MIK energy, key, grouping,
    # pool/source label) a plain tag scan can't get at all.
    data = request.get_json(force=True)
    serato_dir = data.get("serato_dir", "").strip()
    if not serato_dir:
        return jsonify(error="serato_dir is required"), 400
    try:
        tracks = parse_database(serato_paths.database_v2_path(os.path.expanduser(serato_dir)))
    except SeratoDatabaseError as exc:
        return jsonify(error=str(exc)), 400

    groups = find_duplicates(tracks)
    counts = crate_counts(os.path.expanduser(serato_dir))

    def _track_json(t):
        key = os.path.normcase(os.path.normpath(t.path)) if t.path else ""
        exists = bool(t.path) and os.path.isfile(t.path)
        return {
            "path": t.path,
            "artist": t.artist,
            "title": t.title,
            "album": t.album,
            "year": t.year,
            "key": t.key,
            "energy": t.energy,
            "source": t.source,
            "bpm": t.bpm,
            "exists": exists,
            "file_size": os.path.getsize(t.path) if exists else None,
            "crate_count": counts.get(key, 0),
        }

    result = []
    for g in groups:
        tracks_json = [_track_json(t) for t in g.tracks]
        result.append({"reason": g.reason, "tracks": tracks_json, "suggested_keep": suggest_keep(tracks_json)})
    return jsonify(groups=result, removed_folder=removed_duplicates_folder())


@app.route("/api/duplicates/remove", methods=["POST"])
def api_duplicates_remove():
    """Remove the chosen copies from Serato (database + crates), after a
    full backup. Body: {serato_dir, file_action: "move"|"keep",
    groups: [{keep: path, remove: [path, ...]}, ...]}. The server re-checks
    every choice against a fresh duplicate scan before writing anything."""
    data = request.get_json(force=True)
    serato_dir = (data.get("serato_dir") or "").strip()
    if not serato_dir:
        return jsonify(error="serato_dir is required"), 400
    try:
        plans = [
            RemovalPlan(keep=str(g["keep"]), remove=[str(p) for p in g.get("remove", [])])
            for g in data.get("groups", [])
        ]
    except (KeyError, TypeError):
        return jsonify(error="Each group needs a keep path and a remove list"), 400
    try:
        outcome = remove_duplicates(serato_dir, plans, file_action=data.get("file_action", "move"))
    except DedupeError as exc:
        return jsonify(error=str(exc)), 400
    _LIBRARY_CACHE.clear()
    return jsonify(
        ok=True,
        backup_id=outcome.backup_id,
        removed_from_database=outcome.removed_from_database,
        crates_updated=outcome.crates_updated,
        files_moved=outcome.files_moved,
        file_errors=outcome.file_errors,
        removed_folder=removed_duplicates_folder(),
    )


@app.route("/api/duplicates/backups", methods=["GET"])
def api_duplicates_backups():
    return jsonify(backups=list_serato_backups())


@app.route("/api/duplicates/undo", methods=["POST"])
def api_duplicates_undo():
    data = request.get_json(force=True)
    try:
        outcome = restore_serato_backup((data.get("backup_id") or "").strip())
    except DedupeError as exc:
        return jsonify(error=str(exc)), 400
    _LIBRARY_CACHE.clear()
    return jsonify(ok=True, **outcome)


@app.route("/api/yearcheck/start", methods=["POST"])
def api_yearcheck_start():
    data = request.get_json(force=True)
    serato_dir = data.get("serato_dir", "").strip()
    limit = data.get("limit")
    if not serato_dir:
        return jsonify(error="serato_dir is required"), 400
    db_path = serato_paths.database_v2_path(os.path.expanduser(serato_dir))
    try:
        yearcheck_runner.start(db_path, limit=int(limit) if limit else None)
    except (YearCheckError, SeratoDatabaseError) as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(ok=True)


@app.route("/api/yearcheck/status", methods=["GET"])
def api_yearcheck_status():
    return jsonify(**yearcheck_runner.get_status())


@app.route("/api/yearcheck/results", methods=["GET"])
def api_yearcheck_results():
    return jsonify(results=yearcheck_store.get_cached_results())


@app.route("/api/yearcheck/stop", methods=["POST"])
def api_yearcheck_stop():
    yearcheck_runner.stop()
    return jsonify(ok=True)


@app.route("/api/metadata", methods=["GET"])
def api_metadata_get():
    path = request.args.get("path", "")
    try:
        tags = read_tags(path)
    except MetadataError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(tags=tags)


@app.route("/api/metadata", methods=["POST"])
def api_metadata_post():
    data = request.get_json(force=True)
    path = data.get("path", "")
    fields = data.get("fields", {})
    try:
        backup_path = write_tags(path, fields)
    except MetadataError as exc:
        return jsonify(error=str(exc)), 400
    # The scanned library cache now has this track's stale tags — clear it
    # so the next scan-dependent call (preview, search, duplicates) picks
    # up what was actually just written, rather than showing an edit that
    # silently didn't seem to take effect anywhere else in the app.
    _LIBRARY_CACHE.clear()
    return jsonify(ok=True, backup_path=backup_path)


@app.route("/api/metadata/backups", methods=["GET"])
def api_metadata_backups():
    return jsonify(backups=list_backups())


@app.route("/api/metadata/restore", methods=["POST"])
def api_metadata_restore():
    data = request.get_json(force=True)
    backup_path = data.get("backup_path", "")
    try:
        restore_backup(backup_path)
    except MetadataError as exc:
        return jsonify(error=str(exc)), 400
    _LIBRARY_CACHE.clear()
    return jsonify(ok=True)


@app.route("/api/build", methods=["POST"])
def api_build():
    data = request.get_json(force=True)
    serato_dir = data.get("serato_dir", "").strip()
    crate_name = data.get("crate_name", "").strip()
    track_paths = data.get("track_paths", [])
    overwrite = bool(data.get("overwrite", False))
    if data.get("target") in BUILD_TARGETS:
        local_config.set_preference("build_target", data["target"])

    if not serato_dir:
        return jsonify(error="serato_dir is required"), 400
    if not track_paths:
        return jsonify(error="No tracks selected to add to the crate"), 400

    try:
        filename = serato_paths.sanitize_crate_name(crate_name)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400

    dest_path = os.path.join(serato_paths.subcrates_dir(os.path.expanduser(serato_dir)), filename)

    try:
        serato_crate.write_crate(dest_path, track_paths, overwrite=overwrite)
    except FileExistsError:
        return jsonify(error="exists", path=dest_path), 409

    # crate_ref: how the Rekordbox export names this exact crate ("Parent%%Child").
    return jsonify(path=dest_path, track_count=len(track_paths), crate_ref=filename[: -len(".crate")])


@app.route("/api/build/rekordbox", methods=["POST"])
def api_build_rekordbox():
    """Build Crate's Rekordbox playlist: the selected tracks as an XML download.

    A form POST into the hidden download_frame, like /api/missing-log. Needs
    no Serato folder, so it works for DJs who only use Rekordbox.
    """
    crate_name = request.form.get("crate_name", "").strip()
    target = request.form.get("target", "rekordbox")
    try:
        tracks = json.loads(request.form.get("tracks_json") or "[]")
    except ValueError:
        return jsonify(error="Invalid track list"), 400
    tracks = [t for t in tracks if isinstance(t, dict) and t.get("path")]
    if not crate_name:
        return jsonify(error="Enter a crate name first."), 400
    if not tracks:
        return jsonify(error="No tracks selected."), 400
    if target in BUILD_TARGETS:
        local_config.set_preference("build_target", target)

    # The library scan's title/artist (Serato's own when it was overlaid) beat raw file tags.
    metadata = {
        t["path"]: DatabaseTrack(
            path=t["path"], title=t.get("title") or None, artist=t.get("artist") or None,
            album=t.get("album") or None,
        )
        for t in tracks
    }
    try:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "rekordbox.xml"
            export_playlist(
                [t["path"] for t in tracks],
                crate_name,
                output,
                ConvertOptions(),
                metadata=metadata,
                serato_notes=target == "both",
            )
            xml_bytes = output.read_bytes()
    except ConvertError as exc:
        return jsonify(error=str(exc)), 400

    name = crate_name.split(">")[-1].strip()
    return _download_redirect(xml_bytes, f"{serato_paths.sanitize_crate_name(name)[: -len('.crate')]} (Rekordbox).xml")


@app.route("/api/download/<token>", methods=["GET"])
def api_download(token):
    """Serve a file stored by _download_redirect. GET, so pywebview's re-fetch works."""
    with _DOWNLOADS_LOCK:
        entry = _DOWNLOADS.get(token)
    if entry is None or time.time() - entry[2] > _DOWNLOAD_TTL_SECONDS:
        return jsonify(error="This download has expired. Export it again."), 404
    data, filename, _ = entry
    return send_file(
        io.BytesIO(data),
        # application/octet-stream, not text/csv or XML: pywebview's webview
        # decides whether to download purely by MIME type (canShowMIMEType()
        # on macOS) and ignores Content-Disposition, so a type it can render
        # would just be shown inside the hidden download_frame instead.
        mimetype="application/octet-stream",
        as_attachment=True,
        download_name=filename,
    )


@app.route("/api/missing-log", methods=["POST"])
def api_missing_log():
    # Submitted as a real HTML form (not fetch()) so the response's
    # Content-Disposition: attachment header triggers a genuine top-level
    # navigation the browser/webview handles as a native file download,
    # rather than JS building a blob: URL and clicking a synthetic <a
    # download> link — that pattern is known to just display the blob's
    # raw content in place instead of downloading it inside the packaged
    # desktop app's embedded webview (pywebview), with no way back.
    tracks_json = request.form.get("tracks_json")
    tracks = json.loads(tracks_json) if tracks_json else []
    if not tracks:
        return jsonify(error="No missing tracks to log"), 400

    return _download_redirect(build_missing_log_csv(tracks).encode("utf-8"), "missing_tracks.csv")


def _crate_node_json(node: CrateNode) -> dict:
    return {
        "name": node.name,
        # None for a parent folder with no .crate file of its own (nothing to export).
        "ref": node.ref if node.crate else None,
        "track_count": node.track_count,
        "children": [_crate_node_json(child) for child in node.children],
    }


def _rekordbox_request(data) -> tuple[str, list[str], ConvertOptions]:
    """Validate a Rekordbox export/preview request. Raises ValueError with a user-facing message."""
    serato_dir = os.path.expanduser((data.get("serato_dir") or "").strip())
    if not serato_dir:
        raise ValueError("Set your Serato folder first.")
    crates = [c for c in (data.get("crates") or []) if isinstance(c, str) and c]
    if not crates:
        raise ValueError("Tick at least one crate.")
    try:
        cue_mode = CueMode(data.get("cue_mode") or CueMode.BOTH.value)
    except ValueError:
        raise ValueError("Unknown cue mode.") from None
    options = ConvertOptions(
        cue_mode=cue_mode,
        mp3_offset=data.get("mp3_offset") or "auto",
        include_subcrates=False,  # the page ticks subcrates explicitly
    )
    options.mp3_offset_mode()  # raises ValueError for a bad offset
    return serato_dir, crates, options


@app.route("/api/rekordbox/crates", methods=["GET"])
def api_rekordbox_crates():
    serato_dir = os.path.expanduser(request.args.get("serato_dir", "").strip())
    if not serato_dir or not os.path.isdir(serato_dir):
        return jsonify(error=f"Serato folder not found: {serato_dir or '(empty)'}"), 400
    warnings: list[str] = []
    crates = read_all_crates(Path(serato_dir), warnings)
    return jsonify(
        crates=[_crate_node_json(node) for node in crate_tree(crates)],
        count=len(crates),
        warnings=warnings,
    )


@app.route("/api/rekordbox/preview", methods=["POST"])
def api_rekordbox_preview():
    try:
        serato_dir, crates, options = _rekordbox_request(request.get_json(force=True))
        options.dry_run = True
        report = convert_to_rekordbox(crates, serato_dir, None, options)
    except (ValueError, ConvertError) as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(report=report.to_dict(), text=report.render())


@app.route("/api/rekordbox/export", methods=["POST"])
def api_rekordbox_export():
    # A real form POST into the hidden download_frame, like /api/missing-log,
    # so the packaged app's webview shows a native Save dialog. The page runs
    # /api/rekordbox/preview first, so errors here are already surfaced there.
    try:
        data = {
            "serato_dir": request.form.get("serato_dir", ""),
            "crates": json.loads(request.form.get("crates_json") or "[]"),
            "cue_mode": request.form.get("cue_mode", ""),
            "mp3_offset": request.form.get("mp3_offset", ""),
        }
        serato_dir, crates, options = _rekordbox_request(data)
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "rekordbox.xml"
            convert_to_rekordbox(crates, serato_dir, output, options)
            xml_bytes = output.read_bytes()
    except (ValueError, ConvertError) as exc:
        return jsonify(error=str(exc)), 400

    # One crate, or one crate plus its subcrates: name the file after it.
    tops = {c.split("%%")[0] for c in crates}
    name = crates[0].split("%%")[-1] if len(crates) == 1 else tops.pop() if len(tops) == 1 else "Serato crates"
    return _download_redirect(xml_bytes, f"{serato_paths.sanitize_crate_name(name)[: -len('.crate')]} (Rekordbox).xml")


@app.route("/api/spotify/year-genre", methods=["POST"])
def api_spotify_year_genre():
    """Fetches year/genre for every track in a Spotify playlist — for
    eyeballing the era/genre mix of what a client sent over, not for
    matching against your library. Split from the CSV-download step below
    it (rather than one form POST like /api/missing-log) because this one
    actually calls out to Spotify — including one API call per unique
    artist in the playlist for genre — so it can take a few seconds and
    the UI needs a real response to report progress/errors on, not just a
    file to save."""
    data = request.get_json(force=True)
    input_text = data.get("input_text", "").strip()
    if not input_text:
        return jsonify(error="Paste a Spotify playlist URL first"), 400
    if not is_spotify_url(input_text):
        return jsonify(error="This only works with a Spotify playlist URL — year/genre data comes from Spotify's own API."), 400

    try:
        tracks = fetch_playlist_year_genre(input_text)
    except (SpotifyNotConfigured, SpotifyNotConnected) as exc:
        return jsonify(error=str(exc)), 400
    except SpotifyException as exc:
        if exc.http_status == 403:
            message = (
                "Spotify refused to fetch that playlist (403 Forbidden). Make sure "
                "you're logged in as an account that can see this playlist."
            )
        elif exc.http_status == 404:
            message = "Spotify couldn't find that playlist — double check the URL."
        else:
            message = f"Spotify API error ({exc.http_status}): {exc.msg}"
        return jsonify(error=message), 400

    track_dicts = [{"artist": t.artist, "title": t.title, "year": t.year, "genres": t.genres} for t in tracks]
    return jsonify(
        tracks=track_dicts,
        count=len(tracks),
        breakdown=summarize_year_genre(track_dicts),
    )


@app.route("/api/spotify/year-genre-log", methods=["POST"])
def api_spotify_year_genre_log():
    # Takes the tracks already fetched by /api/spotify/year-genre above
    # (no re-fetching from Spotify here) and turns them into a CSV
    # download — same real-<form>-POST pattern as /api/missing-log, so it
    # actually downloads instead of just rendering in the packaged app.
    tracks_json = request.form.get("tracks_json")
    tracks = json.loads(tracks_json) if tracks_json else []
    if not tracks:
        return jsonify(error="No tracks to export"), 400

    return _download_redirect(build_year_genre_csv(tracks).encode("utf-8"), "year_genre_breakdown.csv")


@app.route("/api/discover/upload", methods=["POST"])
def api_discover_upload():
    """Read a tracklist file and return the songs on each of its tabs."""
    upload = request.files.get("file")
    if not upload or not upload.filename:
        return jsonify(error="Choose a file first"), 400
    try:
        tabs = read_tracklist_file(upload.filename, upload.read())
    except SpreadsheetError as exc:
        return jsonify(error=str(exc)), 400
    if not any(tab.tracks for tab in tabs):
        return jsonify(error="Couldn't find any songs in that file"), 400
    return jsonify(
        filename=upload.filename,
        tabs=[
            {
                "name": tab.name,
                "hidden": tab.hidden,
                "tracks": [{"artist": t.artist, "title": t.title, "raw": t.raw} for t in tab.tracks],
            }
            for tab in tabs
        ],
    )


@app.route("/api/discover/preview", methods=["POST"])
def api_discover_preview():
    data = request.get_json(force=True)
    library_dir = data.get("library_dir", "").strip()
    input_text = data.get("input_text", "")
    threshold = int(data.get("threshold", DEFAULT_THRESHOLD))

    if not library_dir:
        return jsonify(error="library_dir is required"), 400
    # Songs already read from an uploaded file, instead of pasted text.
    file_tracks = data.get("tracks")
    if not file_tracks and not input_text.strip():
        return jsonify(error="Paste a tracklist, chart, or Spotify playlist URL, or upload a file first"), 400

    try:
        library_tracks = _get_library(library_dir)
    except NotADirectoryError as exc:
        return jsonify(error=str(exc)), 400

    if file_tracks:
        input_tracks = [InputTrack(artist=t["artist"], title=t["title"], raw=t["raw"]) for t in file_tracks]
    else:
        input_tracks, error = _resolve_input_tracks_safe(input_text)
        if error:
            return jsonify(error=error[0]), error[1]

    if not input_tracks:
        return jsonify(error="Couldn't parse any tracks from that input"), 400

    results = match_tracks(input_tracks, library_tracks, threshold=threshold)
    logged_keys = {
        normalize(f"{e['artist']} {e['title']}") for e in discovery_store.list_entries()
    }

    candidates = [
        {
            "raw": r.input.raw,
            "artist": r.input.artist,
            "title": r.input.title,
            "in_library": r.matched,
            "already_logged": normalize(f"{r.input.artist} {r.input.title}") in logged_keys,
        }
        for r in results
    ]

    return jsonify(candidates=candidates)


@app.route("/api/discover/add", methods=["POST"])
def api_discover_add():
    data = request.get_json(force=True)
    entries = data.get("entries", [])
    source = data.get("source", "").strip() or "Unspecified"
    if not entries:
        return jsonify(error="No tracks selected"), 400
    result = discovery_store.add_entries(entries, source)
    return jsonify(result)


@app.route("/api/discover/list")
def api_discover_list():
    return jsonify(entries=discovery_store.list_entries())


@app.route("/api/discover/status", methods=["POST"])
def api_discover_status():
    data = request.get_json(force=True)
    entry_id = data.get("id", "")
    status = data.get("status", "")
    try:
        ok = discovery_store.update_status(entry_id, status)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    if not ok:
        return jsonify(error="Entry not found"), 404
    return jsonify(ok=True)


@app.route("/api/discover/<entry_id>", methods=["DELETE"])
def api_discover_delete(entry_id):
    ok = discovery_store.delete_entry(entry_id)
    if not ok:
        return jsonify(error="Entry not found"), 404
    return jsonify(ok=True)


@app.route("/api/discover/export")
def api_discover_export():
    entries = discovery_store.list_entries()
    if not entries:
        return jsonify(error="Discovery log is empty"), 400
    csv_text = discovery_store.build_discovery_log_csv(entries)
    return Response(
        csv_text,
        # See /api/missing-log's comment — application/octet-stream forces an
        # actual download instead of the webview rendering the CSV as text.
        mimetype="application/octet-stream",
        headers={"Content-Disposition": "attachment; filename=discovery_log.csv"},
    )


@app.route("/api/discover/sources", methods=["GET"])
def api_discover_sources_list():
    return jsonify(
        sources=discover_sources.list_sources(),
        suggested=discover_sources.SUGGESTED,
        categories=discover_sources.CATEGORIES,
    )


@app.route("/api/discover/sources", methods=["POST"])
def api_discover_sources_add():
    data = request.get_json(force=True)
    try:
        entry = discover_sources.add_source(
            data.get("name", ""), data.get("url", ""), data.get("type", ""), data.get("category", "")
        )
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(source=entry)


@app.route("/api/discover/sources/<source_id>", methods=["DELETE"])
def api_discover_sources_delete(source_id):
    ok = discover_sources.remove_source(source_id)
    if not ok:
        return jsonify(error="Source not found"), 404
    return jsonify(ok=True)


@app.route("/api/sync_showfile", methods=["POST"])
def api_sync_showfile():
    data = request.get_json(force=True)
    event_code = data.get("event_code", "").strip()
    tracks = data.get("tracks", [])

    if not event_code:
        return jsonify(error="Showfile event code is required"), 400
    if not tracks:
        return jsonify(error="No matched tracks to sync"), 400

    try:
        result = sync_playlist(event_code, tracks)
    except ShowfileNotConfigured as exc:
        return jsonify(error=str(exc)), 400
    except ShowfileSyncError as exc:
        return jsonify(error=str(exc)), exc.status_code or 502

    return jsonify(count=result.get("count", len(tracks)))


@app.route("/api/publish_crate", methods=["POST"])
def api_publish_crate():
    data = request.get_json(force=True)
    crate_name = data.get("crate_name", "").strip()
    tracks = data.get("tracks", [])
    tag = data.get("tag", "").strip()
    display_name = data.get("display_name", "").strip()

    if not crate_name:
        return jsonify(error="crate_name is required"), 400
    if not tracks:
        return jsonify(error="No tracks to publish"), 400

    try:
        result = publish_crate(crate_name, tracks, tag=tag, display_name=display_name)
    except (CommunityNotConfigured, CommunityAccessCodeMissing) as exc:
        return jsonify(error=str(exc)), 400
    except CommunityRequestError as exc:
        return jsonify(error=str(exc)), exc.status_code or 502

    return jsonify(result)


@app.route("/api/community/list", methods=["GET"])
def api_community_list():
    query = request.args.get("q", "")
    limit = int(request.args.get("limit", 20))
    offset = int(request.args.get("offset", 0))

    try:
        result = list_crates(query=query, limit=limit, offset=offset)
    except (CommunityNotConfigured, CommunityAccessCodeMissing) as exc:
        return jsonify(error=str(exc)), 400
    except CommunityRequestError as exc:
        return jsonify(error=str(exc)), exc.status_code or 502

    return jsonify(result)


@app.route("/api/settings", methods=["GET"])
def api_settings_get():
    settings = local_config.get_settings()
    return jsonify(
        **settings,
        showfile_configured=_showfile_configured(),
        community_configured=_community_configured(),
        app_version=APP_VERSION,
    )


@app.route("/api/settings", methods=["POST"])
def api_settings_post():
    data = request.get_json(force=True)
    updates = {
        key: data[key]
        for key in ("showfile_url", "showfile_api_key", "community_url", "community_access_code")
        if key in data
    }
    settings = local_config.update_settings(**updates)
    return jsonify(**settings)


@app.route("/api/update-check", methods=["GET"])
def api_update_check():
    force = request.args.get("force") == "1"
    return jsonify(**check_for_update(APP_VERSION, force=force))


@app.route("/api/open-release", methods=["POST"])
def api_open_release():
    data = request.get_json(force=True)
    url = data.get("url", "")
    # Only ever open a real GitHub URL — this exists to launch the system
    # browser on a link we fetched from GitHub's own API, not as a general
    # "open any URL the frontend hands us" endpoint.
    if not url.startswith("https://github.com/"):
        return jsonify(error="Invalid URL"), 400
    webbrowser.open(url)
    return jsonify(ok=True)


@app.route("/api/myevents", methods=["GET"])
def api_myevents():
    """Serves the local cache from the last poll — never calls Showfile
    itself, so loading this page has no rate-limit cost."""
    return jsonify(events=pending_store.get_cached_events())


@app.route("/api/myevents/refresh", methods=["POST"])
def api_myevents_refresh():
    try:
        events = poll_once()
    except ShowfilePendingError as exc:
        return jsonify(error=str(exc)), 502
    return jsonify(events=events)


# --- Send to Spotify ---------------------------------------------------------
# Master Crate DJ Tags -> Spotify playlists, via an import link from the
# playlist sender (Soundiiz today; see playlist_senders.py for swapping in the
# Spotify Web API). A loaded Master Crate is kept in memory under a token so
# "Generate all" doesn't re-fetch a Google Sheet 22 times.

_PLAYLIST_SENDER = SoundiizSender()
_MASTER_CRATES: dict[str, dict] = {}
_MASTER_CRATES_KEEP = 3


def _owned_keys(crate, library_dir: str) -> set[str]:
    """Track keys (lead artist + title) that match a track in your library."""
    unique = {}
    for group in crate.tags.values():
        for t in group.tracks:
            unique.setdefault(t.key, t)
    library_tracks = _get_library(library_dir)
    inputs = [InputTrack(artist=t.artist, title=t.title, raw=key) for key, t in unique.items()]
    return {r.input.raw for r in match_tracks(inputs, library_tracks) if r.matched}


def _tag_tracks(entry: dict, tag: str, mode: str = "all"):
    group = entry["crate"].tags[tag]
    tracks = [t for t in group.tracks if t.key not in entry["owned"]]
    if mode == "new":
        already = spotify_send_store.sent_keys(tag)
        tracks = [t for t in tracks if t.key not in already]
    return tracks


def _public_send(send: dict) -> dict:
    return {k: v for k, v in send.items() if k != "track_keys"}


def _tag_json(entry: dict, tag: str, history: dict) -> dict:
    group = entry["crate"].tags[tag]
    tracks = _tag_tracks(entry, tag)
    sends = history["tags"].get(tag, [])
    already = {k for send in sends for k in send.get("track_keys", [])}
    return {
        "tag": tag,
        "playlist_title": playlist_title(tag),
        "count": len(tracks),
        "raw_count": group.raw_count,
        "owned_count": len(group.tracks) - len(tracks),
        "parts": len(split_parts(tracks)),
        "new_count": sum(1 for t in tracks if t.key not in already) if sends else None,
        "sends": [_public_send(s) for s in sends],
    }


@app.route("/api/spotify/history", methods=["GET"])
def api_spotify_history():
    data = spotify_send_store.get_all()
    return jsonify(
        source=data.get("source", ""),
        last_response=data.get("last_response"),
        tags={tag: [_public_send(s) for s in sends] for tag, sends in data["tags"].items()},
        wait_seconds=_PLAYLIST_SENDER.wait_seconds(),
        sender=_PLAYLIST_SENDER.name,
    )


@app.route("/api/spotify/load", methods=["POST"])
def api_spotify_load():
    data = request.get_json(force=True)
    input_text = (data.get("input_text") or "").strip()
    skip_owned = bool(data.get("skip_owned"))
    library_dir = (data.get("library_dir") or "").strip()
    if not input_text:
        return jsonify(error="Paste your Master Crate CSV or a public Google Sheet link first"), 400

    if is_shared_link(input_text) and "\n" not in input_text:
        try:
            csv_text = fetch_tracklist_text(input_text)
        except LinkFetchError as exc:
            return jsonify(error=str(exc)), 400
        spotify_send_store.set_value("source", input_text)
    else:
        csv_text = input_text

    try:
        crate = parse_master_crate(csv_text)
    except MasterCrateError as exc:
        return jsonify(error=str(exc)), 400

    owned: set[str] = set()
    if skip_owned:
        if not library_dir:
            return jsonify(error="Set your music library folder to skip tracks you own"), 400
        try:
            owned = _owned_keys(crate, library_dir)
        except NotADirectoryError as exc:
            return jsonify(error=str(exc)), 400

    token = secrets.token_urlsafe(8)
    _MASTER_CRATES[token] = {"crate": crate, "owned": owned}
    for old in list(_MASTER_CRATES)[:-_MASTER_CRATES_KEEP]:
        del _MASTER_CRATES[old]

    history = spotify_send_store.get_all()
    return jsonify(
        token=token,
        total_rows=crate.total_rows,
        skipped_rows=crate.skipped_rows,
        owned_skipped=skip_owned,
        tags=[_tag_json(_MASTER_CRATES[token], tag, history) for tag in sorted(crate.tags, key=str.lower)],
        wait_seconds=_PLAYLIST_SENDER.wait_seconds(),
    )


@app.route("/api/spotify/throttle", methods=["GET"])
def api_spotify_throttle():
    return jsonify(wait_seconds=_PLAYLIST_SENDER.wait_seconds())


@app.route("/api/spotify/send", methods=["POST"])
def api_spotify_send():
    data = request.get_json(force=True)
    entry = _MASTER_CRATES.get(data.get("token", ""))
    tag = data.get("tag", "")
    mode = data.get("mode", "all")
    if entry is None:
        return jsonify(error="Load your Master Crate again (Crate Builder was restarted)"), 400
    if tag not in entry["crate"].tags:
        return jsonify(error=f"No DJ Tag named {tag!r} in this Master Crate"), 400
    if mode not in ("all", "new"):
        return jsonify(error="mode must be 'all' or 'new'"), 400

    tracks = _tag_tracks(entry, tag, mode)
    if not tracks:
        message = "No tracks added since the last send" if mode == "new" else "No tracks to send for this tag"
        return jsonify(error=message), 400

    chunks = split_parts(tracks)
    if mode == "new":
        first = spotify_send_store.parts_sent(tag) + 1
        titles = [playlist_title(tag, first + i) for i in range(len(chunks))]
    elif len(chunks) == 1:
        titles = [playlist_title(tag)]
    else:
        titles = [playlist_title(tag, i + 1) for i in range(len(chunks))]

    parts, sent_keys, error, status, retry_after = [], [], None, 200, None
    for title, chunk in zip(titles, chunks):
        try:
            result = _PLAYLIST_SENDER.send(title, chunk)
        except RateLimited as exc:
            error, status, retry_after = str(exc), 429, exc.retry_after
            break
        except SendError as exc:
            error, status = str(exc), 502
            break
        parts.append(
            {"title": title, "url": result.url, "track_count": len(chunk), "expires_at": result.expires_at}
        )
        sent_keys.extend(t.key for t in chunk)

    last_raw = getattr(_PLAYLIST_SENDER, "last_raw", None)
    if last_raw:
        # The newest raw response, success or not, for the page's debug panel.
        spotify_send_store.set_value("last_response", last_raw)

    send = None
    if parts:
        # A part that went out is recorded even if a later part failed.
        send = spotify_send_store.record_send(tag, mode, parts, sent_keys, _PLAYLIST_SENDER.name)

    body = {
        "tag": _tag_json(entry, tag, spotify_send_store.get_all()),
        "send": _public_send(send) if send else None,
    }
    if error:
        body.update(error=error, retry_after=retry_after)
        return jsonify(body), status
    return jsonify(body)


@app.route("/api/spotify/forget", methods=["POST"])
def api_spotify_forget():
    tag = (request.get_json(force=True).get("tag") or "").strip()
    if not tag:
        return jsonify(error="tag is required"), 400
    spotify_send_store.forget_tag(tag)
    return jsonify(ok=True)


if __name__ == "__main__":
    # debug=True below runs under Werkzeug's reloader, which re-execs this
    # script in a child process (setting WERKZEUG_RUN_MAIN=true there) and
    # keeps the original as a file-watching monitor that never serves.
    # Since this whole __main__ block reruns in both, only start polling
    # in the child that's actually going to serve — otherwise two
    # processes would each run their own polling loop.
    if os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        start_background_polling()
    # Port 5000 is reserved by macOS AirPlay Receiver and will silently
    # 403 requests before they reach Flask, so default to 5001 instead.
    app.run(debug=True, port=5001)
