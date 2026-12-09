# tests/test_lyrics_dispatch.py
"""
Hermetic tests for fetch_lyrics source selection.

Verifies the source -> provider mapping without touching the real
Qobuz or LRCLIB endpoints. Qobuz is mocked with respx (client uses
httpx); LRCLIB uses urllib, so it's monkeypatched at the method level.

Note on the miss path: when source='auto' and Qobuz returns a
document with no usable content, the provider returns found=False
and fetch_lyrics proceeds to LRCLIB. This is intentional — 'auto'
means "try both, use whichever works", not "try Qobuz, and if the
document is present but empty, fail".

The flags --lyrics-source and --lyrics-fail-on-none map 1:1 to
TaggingConfig.lyrics_source and TaggingConfig.lyrics_fail_on_none;
their CLI propagation is exercised by test_session_downloads.py.
"""
import httpx
import pytest
import respx

from kabooz import QobuzClient
from kabooz.download import lyrics as lyrics_mod


APP_ID = "123"
APP_SECRET = "0123456789abcdef0123456789abcdef"


def _authed_client() -> QobuzClient:
    c = QobuzClient.from_credentials(app_id=APP_ID, app_secret=APP_SECRET)
    c.login(token="FAKE_TOKEN", user_id="1")
    return c


LSYNC_DOC = {
    "original": {
        "type": "lsync",
        "lines": [{"line": "test line", "start": 1000, "end": 2000}],
    },
}


# ── source="qobuz" — no LRCLIB fallback ──────────────────────────────────

@respx.mock
def test_source_qobuz_success_does_not_call_lrclib(monkeypatch):
    respx.get(
        "https://www.qobuz.com/api.json/0.2/track/lyricsUrl"
    ).mock(return_value=httpx.Response(200, json={
        "lyrics_url": "https://cdn.example.com/lyrics.json",
    }))
    respx.get("https://cdn.example.com/lyrics.json").mock(
        return_value=httpx.Response(200, json=LSYNC_DOC)
    )

    lrclib_calls = []
    def fake_lrclib(self, *a, **k):
        lrclib_calls.append(True)
        return lyrics_mod.LyricsResult(found=False)
    monkeypatch.setattr(lyrics_mod.LRCLibProvider, "fetch", fake_lrclib)

    result = lyrics_mod.fetch_lyrics(
        title="x", artist="y",
        client=_authed_client(), track_id="123",
        source="qobuz",
    )
    assert result.found
    assert result.source == "qobuz"
    assert lrclib_calls == [], (
        "source='qobuz' must not fall back to LRCLIB"
    )


@respx.mock
def test_source_qobuz_miss_does_not_call_lrclib(monkeypatch):
    """source='qobuz' on a 404 means 'no lyrics', not 'try LRCLIB'."""
    respx.get(
        "https://www.qobuz.com/api.json/0.2/track/lyricsUrl"
    ).mock(return_value=httpx.Response(404, json={
        "message": "Lyrics are not available for this track.",
    }))

    lrclib_calls = []
    def fake_lrclib(self, *a, **k):
        lrclib_calls.append(True)
        return lyrics_mod.LyricsResult(
            synced="[00:00.00] fake", source="lrclib", found=True,
        )
    monkeypatch.setattr(lyrics_mod.LRCLibProvider, "fetch", fake_lrclib)

    result = lyrics_mod.fetch_lyrics(
        title="x", artist="y",
        client=_authed_client(), track_id="123",
        source="qobuz",
    )
    assert not result.found
    assert lrclib_calls == [], (
        "source='qobuz' must not fall back to LRCLIB on a miss"
    )


# ── source="lrclib" — no Qobuz call ──────────────────────────────────────

@respx.mock
def test_source_lrclib_does_not_call_qobuz(monkeypatch):
    qobuz_route = respx.get(
        "https://www.qobuz.com/api.json/0.2/track/lyricsUrl"
    ).mock(return_value=httpx.Response(500))

    def fake_lrclib(self, title, artist, album, duration):
        return lyrics_mod.LyricsResult(
            synced="[00:00.00] fake", source="lrclib", found=True,
        )
    monkeypatch.setattr(lyrics_mod.LRCLibProvider, "fetch", fake_lrclib)

    result = lyrics_mod.fetch_lyrics(
        title="x", artist="y",
        client=_authed_client(), track_id="123",
        source="lrclib",
    )
    assert result.found
    assert result.source == "lrclib"
    assert not qobuz_route.called, (
        "source='lrclib' must not call Qobuz"
    )


# ── source="none" — no network at all ────────────────────────────────────

def test_source_none_short_circuits(monkeypatch):
    qobuz_calls = []
    lrclib_calls = []
    def fake_qobuz(self):
        qobuz_calls.append(True)
        return lyrics_mod.LyricsResult(found=False)
    def fake_lrclib(self, *a, **k):
        lrclib_calls.append(True)
        return lyrics_mod.LyricsResult(found=False)
    monkeypatch.setattr(lyrics_mod.QobuzLyricsProvider, "fetch", fake_qobuz)
    monkeypatch.setattr(lyrics_mod.LRCLibProvider, "fetch", fake_lrclib)

    result = lyrics_mod.fetch_lyrics(
        title="x", artist="y",
        client=object(), track_id="123",
        source="none",
    )
    assert not result.found
    assert qobuz_calls == [], "source='none' must not call Qobuz"
    assert lrclib_calls == [], "source='none' must not call LRCLIB"


# ── source="auto" — Qobuz first, LRCLIB on miss ──────────────────────────

@respx.mock
def test_source_auto_falls_back_to_lrclib_on_qobuz_miss(monkeypatch):
    respx.get(
        "https://www.qobuz.com/api.json/0.2/track/lyricsUrl"
    ).mock(return_value=httpx.Response(404))

    lrclib_calls = []
    def fake_lrclib(self, *a, **k):
        lrclib_calls.append(True)
        return lyrics_mod.LyricsResult(
            synced="[00:00.00] fake", source="lrclib", found=True,
        )
    monkeypatch.setattr(lyrics_mod.LRCLibProvider, "fetch", fake_lrclib)

    result = lyrics_mod.fetch_lyrics(
        title="x", artist="y",
        client=_authed_client(), track_id="123",
        source="auto",
    )
    assert result.found
    assert result.source == "lrclib"
    assert len(lrclib_calls) == 1


@respx.mock
def test_source_auto_stops_at_qobuz_on_hit(monkeypatch):
    respx.get(
        "https://www.qobuz.com/api.json/0.2/track/lyricsUrl"
    ).mock(return_value=httpx.Response(200, json={
        "lyrics_url": "https://cdn.example.com/lyrics.json",
    }))
    respx.get("https://cdn.example.com/lyrics.json").mock(
        return_value=httpx.Response(200, json=LSYNC_DOC)
    )

    lrclib_calls = []
    def fake_lrclib(self, *a, **k):
        lrclib_calls.append(True)
        return lyrics_mod.LyricsResult(found=False)
    monkeypatch.setattr(lyrics_mod.LRCLibProvider, "fetch", fake_lrclib)

    result = lyrics_mod.fetch_lyrics(
        title="x", artist="y",
        client=_authed_client(), track_id="123",
        source="auto",
    )
    assert result.found
    assert result.source == "qobuz"
    assert lrclib_calls == [], (
        "source='auto' must not call LRCLIB when Qobuz succeeds"
    )
