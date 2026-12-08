# kabooz/download/lyrics.py
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import urllib.request
import urllib.parse
import json
import httpx


# ── Result object ──────────────────────────────────────────────────────────

@dataclass
class LyricsResult:
    """
    Result from a lyrics fetch attempt.

    Attributes:
        synced:    LRC-format synced lyrics string if available, else None.
                   LRC format looks like: [mm:ss.xx] Line of lyrics
        plain:     Plain unsynced lyrics string if available, else None.
        source:    Name of the provider that returned the result.
        found:     False if no lyrics were found at all.
    """
    synced: Optional[str] = None
    plain: Optional[str] = None
    source: str = "lrclib"
    found: bool = False

# ── Qobuz-native provider ──────────────────────────────────────────────────

class QobuzLyricsProvider:
    """
    Fetch lyrics from Qobuz's own catalogue via /track/lyricsUrl.

    The endpoint returns a pre-signed URL; a second GET against that URL
    returns a document with word-synced, line-synced, or plain text
    under an `original` field. Translations are not fetched — the
    common case is the album's original language, and multi-language
    handling would require two round-trips and a merge that
    complicates the result shape without improving coverage.

    Errors are swallowed and returned as LyricsResult(found=False) so
    the caller falls through to LRCLIB. A track that has no Qobuz
    lyrics should still get the LRCLIB treatment.
    """

    def __init__(self, client, track_id, language: Optional[str] = None) -> None:
        self.client = client
        self.track_id = track_id
        self.language = language

    def fetch(self) -> LyricsResult:
        from ..dev import dev_log

        try:
            envelope = self.client.get_track_lyrics_url(
                self.track_id, language=self.language,
            )
        except Exception as exc:
            dev_log(f"lyrics: qobuz endpoint error — {exc}")
            return LyricsResult(found=False)

        url = envelope.get("lyrics_url")
        if not url:
            dev_log("lyrics: qobuz returned no lyrics_url")
            return LyricsResult(found=False)

        try:
            resp = httpx.get(url, timeout=30.0)
        except httpx.HTTPError as exc:
            dev_log(f"lyrics: qobuz CDN error — {exc}")
            return LyricsResult(found=False)

        if resp.status_code == 404:
            dev_log("lyrics: qobuz — not available for this track")
            return LyricsResult(found=False)
        if not resp.is_success:
            dev_log(f"lyrics: qobuz CDN status {resp.status_code}")
            return LyricsResult(found=False)

        try:
            doc = resp.json()
        except ValueError:
            dev_log("lyrics: qobuz response is not JSON")
            return LyricsResult(found=False)

        return self._parse(doc)

    @staticmethod
    def _parse(doc: dict) -> LyricsResult:
        from ..dev import dev_log

        original = doc.get("original") or {}
        if not isinstance(original, dict):
            dev_log("lyrics: qobuz response missing 'original'")
            return LyricsResult(found=False)

        content_type = original.get("type") or ""
        lines = original.get("lines") or []
        if not lines:
            dev_log(f"lyrics: qobuz response has no lines (type={content_type!r})")
            return LyricsResult(found=False)

        if content_type in ("lsync", "wsync"):
            synced = _format_synced_lrc(lines)
            if synced:
                dev_log(
                    f"lyrics: found via qobuz ({content_type}, "
                    f"{len(lines)} lines)"
                )
                return LyricsResult(synced=synced, source="qobuz", found=True)

        if content_type == "plain":
            plain = _format_plain(lines)
            if plain:
                dev_log(
                    f"lyrics: found via qobuz (plain, "
                    f"{len(lines)} lines)"
                )
                return LyricsResult(plain=plain, source="qobuz", found=True)

        dev_log(f"lyrics: qobuz response unusable (type={content_type!r})")
        return LyricsResult(found=False)


def _format_synced_lrc(lines: list) -> Optional[str]:
    """
    Convert line-synced or word-synced lines to standard LRC.

    Both 'lsync' and 'wsync' carry line-level start in milliseconds.
    Word-synced responses additionally carry per-word timing inside
    each line, but LRC has no native word-timing syntax, so line-level
    is what we write for both.
    """
    out = []
    for item in lines:
        if not isinstance(item, dict):
            continue
        text = item.get("line")
        start_ms = item.get("start")
        if not text or start_ms is None:
            continue
        try:
            ms = int(start_ms)
        except (TypeError, ValueError):
            continue
        minutes = ms // 60000
        seconds = (ms % 60000) / 1000
        out.append(f"[{minutes:02d}:{seconds:05.2f}] {text}")
    return "\n".join(out) if out else None


def _format_plain(lines) -> Optional[str]:
    """
    Extract plain text from a lines array. Handles both observed shapes:
    string entries and {'line': '...'} dict entries.
    """
    if isinstance(lines, str):
        return lines.strip() or None
    if not isinstance(lines, list):
        return None
    out = []
    for item in lines:
        if isinstance(item, dict):
            text = item.get("line")
            if text:
                out.append(str(text))
        elif isinstance(item, str):
            out.append(item)
    return "\n".join(out) if out else None


# ── LRCLIB provider ────────────────────────────────────────────────────────

class LRCLibProvider:
    """
    Fetches lyrics from LRCLIB (https://lrclib.net).

    LRCLIB is a free, open, no-auth lyrics database that provides both
    synced (LRC) and plain text lyrics. It's searched by track title,
    artist name, album title, and track duration — all of which we have
    from the Track object.

    The duration is important: LRCLIB uses it to disambiguate between
    multiple versions of the same song (e.g. album version vs. live).
    We pass it when available but the search still works without it.
    """

    _BASE = "https://lrclib.net/api"

    def __init__(
        self,
        timeout: int = 10,
        fallback_to_plain: bool = True,
    ) -> None:
        self.timeout = timeout
        self.fallback_to_plain = fallback_to_plain

    def fetch(
        self,
        title: str,
        artist: str,
        album: Optional[str] = None,
        duration: Optional[int] = None,
    ) -> LyricsResult:
        """
        Fetch lyrics for a track. Returns a LyricsResult regardless of
        whether lyrics were found — check result.found before using.

        Parameters:
            title:    Track title.
            artist:   Primary artist name.
            album:    Album title (improves matching accuracy).
            duration: Track duration in seconds (improves matching accuracy).
        """
        from ..dev import dev_log

        dev_log(
            f"fetching lyrics — title={title!r} artist={artist!r}"
            + (f" album={album!r}" if album else "")
            + (f" duration={duration}s" if duration else "")
        )

        params: dict[str, str] = {
            "track_name":  title,
            "artist_name": artist,
        }
        if album:
            params["album_name"] = album
        if duration:
            params["duration"] = str(duration)

        query = urllib.parse.urlencode(params)
        url = f"{self._BASE}/get?{query}"

        try:
            with urllib.request.urlopen(url, timeout=self.timeout) as response:
                if response.status == 404:
                    dev_log("lyrics: not found (404)")
                    return LyricsResult(found=False)
                if response.status != 200:
                    dev_log(f"lyrics: unexpected status {response.status}")
                    return LyricsResult(found=False)
                data = json.loads(response.read().decode("utf-8"))
        except Exception as exc:
            dev_log(f"lyrics: fetch error — {exc}")
            return LyricsResult(found=False)

        synced = data.get("syncedLyrics") or None
        plain  = data.get("plainLyrics") or None

        if not synced and not plain:
            dev_log("lyrics: response empty — no lyrics in database")
            return LyricsResult(found=False)

        if not synced and not self.fallback_to_plain:
            dev_log("lyrics: no synced lyrics and fallback disabled")
            return LyricsResult(found=False)

        dev_log(
            f"lyrics: found via lrclib — "
            f"synced={'yes' if synced else 'no'} "
            f"plain={'yes' if plain else 'no'}"
        )

        return LyricsResult(
            synced=synced,
            plain=plain,
            source="lrclib",
            found=True,
        )



# ── Convenience function ───────────────────────────────────────────────────

def fetch_lyrics(
    title: str,
    artist: str,
    album: Optional[str] = None,
    duration: Optional[int] = None,
    fallback_to_plain: bool = True,
    timeout: int = 10,
    client=None,
    track_id=None,
    source: str = "auto",
) -> LyricsResult:
    """
    Fetch lyrics for a track.

    source selects providers:
        "auto"   — Qobuz first, LRCLIB on miss (default)
        "qobuz"  — Qobuz only; miss returns found=False, no fallback
        "lrclib" — LRCLIB only
        "none"   — no fetch, returns found=False
    """
    if source == "none":
        return LyricsResult(found=False)

    if source in ("auto", "qobuz") and client is not None and track_id is not None:
        result = QobuzLyricsProvider(client, track_id).fetch()
        if result.found or source == "qobuz":
            return result

    if source in ("auto", "lrclib"):
        provider = LRCLibProvider(
            timeout=timeout,
            fallback_to_plain=fallback_to_plain,
        )
        return provider.fetch(title, artist, album, duration)

    return LyricsResult(found=False)
