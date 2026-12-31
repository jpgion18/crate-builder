"""Read an uploaded tracklist file (Excel workbook, CSV or text) for the
Discover tab. An Excel workbook gives one SheetTab per tab, so a file with a
tab per gig or genre comes in whole instead of only its first tab.

Tabs in one file often aren't laid out alike, so each tab finds its own
columns: a header row if it has one (even under a banner row), otherwise the
first two text columns as artist and title, otherwise one "Artist - Title"
column.
"""

from __future__ import annotations

import csv
import io
import os
from dataclasses import dataclass, field

import openpyxl

from crate_builder.input_parser import (
    ARTIST_HEADER_ALIASES,
    TITLE_HEADER_ALIASES,
    InputTrack,
    parse_input_text,
    parse_plain_lines,
)

EXCEL_EXTENSIONS = {".xlsx", ".xlsm"}
TEXT_EXTENSIONS = {".csv", ".tsv", ".txt"}

# A header can sit below a banner, a date and a blank row or two.
_HEADER_SEARCH_ROWS = 15
_LAYOUT_SAMPLE_ROWS = 50


class SpreadsheetError(ValueError):
    pass


@dataclass
class SheetTab:
    name: str
    tracks: list[InputTrack] = field(default_factory=list)
    hidden: bool = False


def read_tracklist_file(filename: str, data: bytes) -> list[SheetTab]:
    """Every tab in the file, in order, including tabs with no songs in them."""
    stem, ext = os.path.splitext(os.path.basename(filename or ""))
    ext = ext.lower()
    if ext in EXCEL_EXTENSIONS:
        return _read_workbook(data)
    if ext in TEXT_EXTENSIONS:
        return [SheetTab(name=stem, tracks=_read_text(data, ext))]
    raise SpreadsheetError(
        "That file type isn't supported. Use an Excel file (.xlsx), .csv or .txt. "
        "From Numbers, Google Sheets or an older Excel file (.xls), export or save it as .xlsx first."
    )


def _read_workbook(data: bytes) -> list[SheetTab]:
    try:
        workbook = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        tabs = []
        for sheet in workbook.worksheets:
            # Some exporters write a wrong sheet size, which would cut rows off.
            sheet.reset_dimensions()
            rows = [[_cell_text(v) for v in row] for row in sheet.iter_rows(values_only=True)]
            tabs.append(SheetTab(sheet.title, _tracks_from_rows(rows), sheet.sheet_state != "visible"))
        return tabs
    except Exception as exc:  # openpyxl raises many types for a damaged file
        raise SpreadsheetError(
            "Couldn't open that Excel file. If it has a password, remove it, then save it as .xlsx and try again."
        ) from exc


def _read_text(data: bytes, ext: str) -> list[InputTrack]:
    text = _decode(data)
    first_line = next((line for line in text.splitlines() if line.strip()), "")
    if ext == ".txt" and "\t" not in first_line:
        return parse_input_text(text)
    delimiter = max("\t,;", key=first_line.count) if ext != ".tsv" else "\t"
    rows = [[cell.strip() for cell in row] for row in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)]
    return _tracks_from_rows(rows)


def _decode(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _cell_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)  # a song called 1999 is stored as 1999.0
    return " ".join(str(value).split())


def _tracks_from_rows(rows: list[list[str]]) -> list[InputTrack]:
    rows = [row for row in rows if any(row)]
    header = _find_header(rows)
    if header:
        header_idx, artist_idx, title_idx = header
        rows = rows[header_idx + 1 :]
    else:
        artist_idx, title_idx = _guess_columns(rows)

    if title_idx is None:
        return []
    if artist_idx is None:
        return parse_plain_lines([_at(row, title_idx) for row in rows if _at(row, title_idx)])

    tracks = []
    for row in rows:
        artist, title = _at(row, artist_idx), _at(row, title_idx)
        if title:  # no title means a section heading, not a song
            tracks.append(InputTrack(artist=artist, title=title, raw=f"{artist} - {title}" if artist else title))
    return tracks


def _find_header(rows: list[list[str]]) -> tuple[int, int | None, int] | None:
    title_only = None
    for i, row in enumerate(rows[:_HEADER_SEARCH_ROWS]):
        cells = [cell.lower() for cell in row]
        title_idx = next((c for c, h in enumerate(cells) if h in TITLE_HEADER_ALIASES), None)
        artist_idx = next((c for c, h in enumerate(cells) if h in ARTIST_HEADER_ALIASES), None)
        if title_idx is None:
            continue
        if artist_idx is not None:
            return i, artist_idx, title_idx
        if title_only is None:
            title_only = (i, None, title_idx)
    return title_only


def _guess_columns(rows: list[list[str]]) -> tuple[int | None, int | None]:
    """(artist column, title column) for a tab with no header row."""
    sample = rows[:_LAYOUT_SAMPLE_ROWS]
    width = max((len(row) for row in sample), default=0)
    # Skips row-number, BPM and mostly empty columns.
    text_columns = [
        c for c in range(width) if sum(any(ch.isalpha() for ch in _at(row, c)) for row in sample) * 2 >= len(sample)
    ]
    if not text_columns:
        return None, None
    first = text_columns[0]
    already_combined = sum(" - " in _at(row, first) or " – " in _at(row, first) for row in sample) * 2 > len(sample)
    if len(text_columns) == 1 or already_combined:
        return None, first
    return first, text_columns[1]


def _at(row: list[str], index: int) -> str:
    return row[index] if index < len(row) else ""
