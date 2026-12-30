from __future__ import annotations

import pytest

from crate_builder.master_crate import (
    MasterCrateError,
    clean_title,
    lead_artist,
    parse_master_crate,
    playlist_title,
    split_parts,
)

HEADER = "Crate #,Artist,Track,Remix-Version,Primary Crate,Era,Energy (1-5),DJ Tags,Source,BPM,Key"


def _csv(*rows: str) -> str:
    return "\n".join([HEADER, *rows])


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("Drake ft. Rihanna", "Drake"),
        ("Drake ft Rihanna", "Drake"),
        ("Drake feat. Rihanna", "Drake"),
        ("Mark Ronson featuring Bruno Mars", "Mark Ronson"),
        ("Jay-Z & Kanye West", "Jay-Z"),
        ("Skrillex vs. Diplo", "Skrillex"),
        ("Skrillex vs Diplo", "Skrillex"),
        ("Diplo x Sonny Fodera", "Diplo"),
        ("Rick Ross and Drake", "Rick Ross"),
        ("Calvin Harris, Dua Lipa", "Calvin Harris"),
        # Names that only look like they contain a separator.
        ("Lil Nas X", "Lil Nas X"),
        ("Lil Nas X feat. Billy Ray Cyrus", "Lil Nas X"),
        ("Xzibit", "Xzibit"),
        ("Andy Grammer", "Andy Grammer"),
        ("Kool & The Gang", "Kool & The Gang"),
        ("Florence and the Machine", "Florence and the Machine"),
        ("Tyler, The Creator ft. Kali Uchis", "Tyler, The Creator"),
        ("Earth, Wind & Fire", "Earth, Wind & Fire"),
        ("  Drake  ", "Drake"),
    ],
)
def test_lead_artist(raw, expected):
    assert lead_artist(raw) == expected


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("(070-117) Hotline Bling", "Hotline Bling"),
        ("(128) One More Time", "One More Time"),
        ("[95 - 100] Gold Digger", "Gold Digger"),
        ("Hotline Bling", "Hotline Bling"),
        ("Hold On (Remix)", "Hold On (Remix)"),
        ("1999", "1999"),
    ],
)
def test_clean_title(raw, expected):
    assert clean_title(raw) == expected


def test_groups_by_tag_dedupes_and_ignores_remix_version():
    crate = parse_master_crate(
        _csv(
            '1,Drake,(070-117) Hotline Bling,Intro Clean,Hip Hop,2010s,4,Party Bar / Club,DJCity,117,8A',
            '2,Drake,Hotline Bling,LNRP Mixshow Edit,Hip Hop,2010s,4,Party Bar / Club,DJCity,117,8A',
            '3,"Drake feat. Rihanna",Hotline Bling (Clean),Acap Out,Hip Hop,2010s,4,Party Bar / Club,,,',
            '4,Travis Scott,Sicko Mode,,Trap,2010s,5,Party Bar/Club - Peak Trap,,155,',
            '5,Drake,Hotline Bling,,Hip Hop,2010s,4,Throwback + Open Format,,,',
        )
    )
    assert sorted(crate.tags) == ["Party Bar / Club", "Party Bar/Club - Peak Trap", "Throwback + Open Format"]
    club = crate.tags["Party Bar / Club"]
    assert club.raw_count == 3
    assert [(t.artist, t.title) for t in club.tracks] == [("Drake", "Hotline Bling")]
    assert club.playlist_title == "DJ - Party Bar / Club"
    # Same song under another tag still counts there.
    assert len(crate.tags["Throwback + Open Format"].tracks) == 1
    assert crate.total_rows == 5 and crate.skipped_rows == 0


def test_skips_empty_and_incomplete_rows():
    crate = parse_master_crate(
        _csv(
            ",,,,,,,,,,",
            "1,Drake,Hotline Bling,,,,,Party Bar / Club,,,",
            "2,,No Artist,,,,,Party Bar / Club,,,",
            "3,No Track,,,,,,Party Bar / Club,,,",
            "4,No Tag,Song,,,,,,,,",
        )
    )
    assert crate.total_rows == 4
    assert crate.skipped_rows == 3
    assert len(crate.tags["Party Bar / Club"].tracks) == 1


def test_finds_header_below_a_title_row_and_strips_bom():
    text = "﻿My Master Crate,,,,\n" + _csv("1,Drake,Hotline Bling,,,,,Party,,,")
    crate = parse_master_crate(text)
    assert list(crate.tags) == ["Party"]


def test_missing_columns_is_a_clear_error():
    with pytest.raises(MasterCrateError, match="DJ Tags"):
        parse_master_crate("Artist,Track\nDrake,Hotline Bling")


def test_split_parts_and_titles():
    crate = parse_master_crate(_csv(*[f"{i},Artist {i},Song {i},,,,,Big,,," for i in range(450)]))
    parts = split_parts(crate.tags["Big"].tracks)
    assert [len(p) for p in parts] == [200, 200, 50]
    assert playlist_title("Big", 2) == "DJ - Big (part 2)"
