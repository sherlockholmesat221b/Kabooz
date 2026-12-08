# tests/test_lyrics_qobuz.py
"""
Hermetic parser tests for QobuzLyricsProvider._parse.

All fixtures are literal copies of the shape observed from a live
response at 2026-12-07 (track 7395, Michael Jackson — Wanna Be
Startin' Somethin', type=lsync, 167 lines). No network is touched.
"""
from kabooz.download.lyrics import QobuzLyricsProvider


LSYNC_DOC = {
    "album_id": "0074643811224",
    "track_id": 7395,
    "translation_langs": ["de", "es", "fr", "it", "pt"],
    "original": {
        "type": "lsync",
        "lang": "en",
        "lines": [
            {"line": "I said you wanna be startin' somethin'",
             "start": 24750, "end": 26800},
            {"line": "You got to be startin' somethin'",
             "start": 26800, "end": 28740},
            {"line": "It's too high to get over (yeah, yeah)",
             "start": 32710, "end": 34680},
        ],
    },
}


def test_parse_lsync_document():
    result = QobuzLyricsProvider._parse(LSYNC_DOC)
    assert result.found
    assert result.source == "qobuz"
    assert result.plain is None
    assert result.synced is not None
    lines = result.synced.splitlines()
    assert len(lines) == 3
    assert lines[0] == "[00:24.75] I said you wanna be startin' somethin'"
    assert lines[1] == "[00:26.80] You got to be startin' somethin'"
    assert lines[2] == "[00:32.71] It's too high to get over (yeah, yeah)"


def test_parse_plain_document():
    doc = {
        "original": {
            "type": "plain",
            "lang": "en",
            "lines": [{"line": "Line one"}, {"line": "Line two"}],
        },
    }
    result = QobuzLyricsProvider._parse(doc)
    assert result.found
    assert result.source == "qobuz"
    assert result.synced is None
    assert result.plain == "Line one\nLine two"


def test_parse_wsync_uses_line_timing():
    """wsync lines carry the same start/end as lsync; LRC has no
    native word timing, so line-level is what we write."""
    doc = {
        "original": {
            "type": "wsync",
            "lang": "en",
            "lines": [
                {"line": "word synced line", "start": 1000, "end": 3000,
                 "words": [{"word": "word", "start": 1000, "end": 1500}]},
            ],
        },
    }
    result = QobuzLyricsProvider._parse(doc)
    assert result.found
    assert result.synced == "[00:01.00] word synced line"


def test_parse_missing_original():
    assert not QobuzLyricsProvider._parse({"track_id": 123}).found


def test_parse_empty_lines():
    doc = {"original": {"type": "lsync", "lines": []}}
    assert not QobuzLyricsProvider._parse(doc).found


def test_parse_unknown_type():
    doc = {
        "original": {
            "type": "future_format",
            "lines": [{"line": "x", "start": 0, "end": 1000}],
        },
    }
    assert not QobuzLyricsProvider._parse(doc).found


def test_parse_rejects_key_as_type_regression():
    """
    Regression guard: the pre-fix parser looked for original.get('lsync')
    and original.get('plain') as keys. If any refactor reintroduces that
    mistake, this assertion catches it — the correct parser reads
    original.type, and a document with the old wrong shape must return
    found=False even though it superficially resembles valid input.
    """
    wrong_shape = {
        "original": {
            "lsync": [{"line": "x", "start": 0, "end": 1000}],
            "plain": "fallback text",
        },
    }
    assert not QobuzLyricsProvider._parse(wrong_shape).found
