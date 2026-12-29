from __future__ import annotations

import json

from onionvault import tags


def test_source_sites_become_one_language_tag():
    """A viewer wants "Japanese", not the site that happened to host it."""
    assert tags.canonical("jav") == ["Japanese"]
    assert tags.canonical("japanese,jav") == ["Japanese"]
    assert tags.canonical("91porna") == ["Chinese"]
    assert tags.canonical("麻豆传媒") == ["Chinese"]
    assert tags.canonical("pornhub,xnxx,xvideos") == ["Vanilla"]


def test_spellings_of_one_genre_fold_together():
    for raw in ("big-tits", "big-boobs", "huge-tits", "busty", "巨乳"):
        assert "Big Tits" in tags.canonical(raw), raw
    for raw in ("deepthroat", "deep-throat", "深喉"):
        assert "Deepthroat" in tags.canonical(raw), raw
    for raw in ("doggystyle", "doggy-style", "后入"):
        assert "Doggy Style" in tags.canonical(raw), raw


def test_noise_is_dropped():
    assert tags.canonical("all tags,sexy,amxf") == []
    assert tags.canonical("hot,babe,beauty,hd videos") == []


def test_the_title_adds_tags_the_source_missed():
    assert "JAV" in tags.canonical("", "STARS-923 新人 女優")
    assert "Japanese" in tags.canonical("", "SSIS-123")
    assert "4K" in tags.canonical("", "Amateur clip 4K")
    assert "Creampie" in tags.canonical("jav", "SSIS-123 中出")
    assert "Lesbian" in tags.canonical("", "two girls lesbian scene")
    # A title in hanzi with no Japanese marker is a Chinese video.
    assert tags.canonical("", "【国产】小姨子乱伦") == ["Chinese", "Taboo"]


def test_language_tags_come_first_on_a_card():
    assert tags.canonical("big-tits,blowjob,jav")[:2] == ["Japanese", "Blowjob"]


def test_store_and_load_round_trip():
    stored = tags.store("jav,big-tits", "SSIS-123")
    assert json.loads(stored) == ["Japanese", "JAV", "Big Tits"]
    assert tags.load(stored) == ["Japanese", "JAV", "Big Tits"]
    assert tags.load("") == []
    assert tags.load("not json") == []


def test_raw_for_gives_every_spelling_of_a_canonical_tag():
    assert "jav" in tags.raw_for("Japanese")
    assert tags.raw_for("Vanilla") == [
        "pornhub",
        "xnxx",
        "xvideos",
        "xhamster",
        "txxx",
        "spankbang",
        "eporner",
        "brazzers",
        "tube",
        "mainstream",
    ]
