import io

import openpyxl
import pytest

import app as app_module
from crate_builder import discovery_store
from crate_builder.spreadsheet_reader import SpreadsheetError, read_tracklist_file


def workbook(tabs, hidden=()):
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in tabs.items():
        ws = wb.create_sheet(name)
        for row in rows:
            ws.append(row)
        if name in hidden:
            ws.sheet_state = "hidden"
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def pairs(tab):
    return [(t.artist, t.title) for t in tab.tracks]


def test_reads_every_tab_with_its_own_layout():
    data = workbook(
        {
            "Header": [["BPM", "Song", "Artist"], [124, "One More Time", "Daft Punk"]],
            "Banner": [["Wedding 2026"], [], ["#", "Artist", "Track"], [1, "Prince", 1999.0], ["DINNER"]],
            "No header": [[1, "Moby", "Porcelain", 97], [2, "Air", "La Femme", 80]],
            "One column": [["Daft Punk - Aerodynamic"], ["Moby - Go"]],
            "Title only": [["Song"], ["Moby - Honey"], ["Hey Ya"]],
            "Combined plus notes": [["Moby - Go", "great opener"], ["Air - Sexy Boy", "late night"]],
            "Empty": [],
        },
        hidden=["One column"],
    )
    tabs = {t.name: t for t in read_tracklist_file("My Songs.xlsx", data)}
    assert list(tabs) == ["Header", "Banner", "No header", "One column", "Title only", "Combined plus notes", "Empty"]
    assert pairs(tabs["Header"]) == [("Daft Punk", "One More Time")]
    assert pairs(tabs["Banner"]) == [("Prince", "1999")]
    assert pairs(tabs["No header"]) == [("Moby", "Porcelain"), ("Air", "La Femme")]
    assert pairs(tabs["One column"]) == [("Daft Punk", "Aerodynamic"), ("Moby", "Go")]
    assert pairs(tabs["Title only"]) == [("Moby", "Honey"), ("", "Hey Ya")]
    assert pairs(tabs["Combined plus notes"]) == [("Moby", "Go"), ("Air", "Sexy Boy")]
    assert tabs["Empty"].tracks == []
    assert [t.name for t in tabs.values() if t.hidden] == ["One column"]


@pytest.mark.parametrize(
    "name,data",
    [
        ("a.csv", "Artist,Title\nBeyoncé,Halo\n".encode("utf-8-sig")),
        ("a.csv", "Artist;Title\nBeyoncé;Halo\n".encode("cp1252")),
        ("a.txt", "Artist\tTitle\nBeyoncé\tHalo\n".encode("utf-16")),
        ("a.txt", "Beyoncé - Halo\n".encode()),
    ],
)
def test_reads_text_files_as_one_tab(name, data):
    (tab,) = read_tracklist_file(name, data)
    assert tab.name == "a"
    assert pairs(tab) == [("Beyoncé", "Halo")]


@pytest.mark.parametrize("name", ["old.xls", "songs.numbers", "damaged.xlsx"])
def test_unreadable_files_say_what_to_do(name):
    with pytest.raises(SpreadsheetError, match=".xlsx"):
        read_tracklist_file(name, b"not a workbook")


def test_upload_then_preview_then_log(tmp_path, monkeypatch):
    # The store's functions bind their path as a default argument.
    log = str(tmp_path / "log.json")
    add, entries = discovery_store.add_entries, discovery_store.list_entries
    monkeypatch.setattr(discovery_store, "list_entries", lambda: entries(log))
    monkeypatch.setattr(discovery_store, "add_entries", lambda c, s: add(c, s, log))
    client = app_module.app.test_client()

    data = workbook({"Club": [["Artist", "Title"], ["Moby", "Go"]], "Brunch": [["Artist", "Title"], ["Air", "Sexy Boy"]]})
    res = client.post("/api/discover/upload", data={"file": (io.BytesIO(data), "Gigs.xlsx")})
    tabs = res.get_json()["tabs"]
    assert [t["name"] for t in tabs] == ["Club", "Brunch"]

    tracks = [t for tab in tabs for t in tab["tracks"]]
    res = client.post("/api/discover/preview", json={"library_dir": str(tmp_path), "tracks": tracks})
    assert [c["title"] for c in res.get_json()["candidates"]] == ["Go", "Sexy Boy"]

    client.post("/api/discover/add", json={"source": "", "entries": [{**tracks[0], "source": "Gigs: Club"}, tracks[1]]})
    assert {e["title"]: e["source"] for e in entries(log)} == {"Go": "Gigs: Club", "Sexy Boy": "Unspecified"}


def test_upload_with_no_songs_is_an_error():
    res = app_module.app.test_client().post(
        "/api/discover/upload", data={"file": (io.BytesIO(workbook({"Blank": []})), "x.xlsx")}
    )
    assert res.status_code == 400
