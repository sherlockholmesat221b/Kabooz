# tests/test_stream_v2_dispatch.py
"""
Regression tests for the download_track v2/legacy dispatch.

These pin the handoff §4 invariant: use_stream_v2=True must not
silently fall back to the legacy URL-based downloader, and
use_stream_v2=False must not accidentally invoke the v2 pipeline.

Both tests are hermetic. They exercise only the dispatch logic in
DownloadsMixin.download_track; the v2 pipeline itself is covered by
the session/streaming tests and the crypto KATs.
"""
import pytest
from pathlib import Path

from kabooz import QobuzClient, QobuzSession
from kabooz.config import QobuzConfig
from kabooz.download.downloader import DownloadResult


class _FakeTrack:
    """Minimal Track stand-in. Only .id is read before _post_download's
    skipped short-circuit returns without touching the track fields."""
    def __init__(self, track_id: int):
        self.id = track_id


def _make_session(tmp_path: Path, *, use_stream_v2: bool) -> QobuzSession:
    """
    Build an authenticated QobuzSession whose config carries the flag.

    resolve_id is stubbed to pass through the bare numeric ID — its URL
    parsing is not under test here, and stubbing keeps the test
    independent of catalog lookups.
    """
    cfg = QobuzConfig()
    cfg.download.output_dir = str(tmp_path)
    cfg.download.use_stream_v2 = use_stream_v2

    client = QobuzClient.from_credentials(
        app_id="123", app_secret="0123456789abcdef0123456789abcdef",
    )
    client.login(token="FAKE_TOKEN", user_id="99999")

    sess = QobuzSession.from_client(client, cfg)
    sess.resolve_id = lambda url_or_id, kind: (None, str(url_or_id))
    return sess


def _skipped_result(path: Path) -> DownloadResult:
    """
    A DownloadResult with skipped=True is what download_track receives on
    an already-complete file. _post_download short-circuits on this flag
    before touching track/album attributes, which is why _FakeTrack needs
    only an .id.
    """
    return DownloadResult(
        path=path, bytes_written=0, total_bytes=0, skipped=True,
    )


def test_download_track_v2_does_not_call_legacy_url_resolver(monkeypatch, tmp_path):
    """
    use_stream_v2=True must call _download_track_v2_bytes and must NOT
    call client.get_track_url.

    A get_track_url call in v2 mode is the silent-fallback bug the
    handoff §4 forbids. Failing here means the flag no longer gates the
    download path.
    """
    sess = _make_session(tmp_path, use_stream_v2=True)
    monkeypatch.setattr(sess.client, "get_track", lambda tid: _FakeTrack(int(tid)))

    v2_calls = []
    def fake_v2(track_obj, quality, dest, album, template, *, on_progress=None):
        v2_calls.append({
            "track_obj": track_obj,
            "quality": quality,
            "dest": dest,
            "album": album,
            "template": template,
        })
        return _skipped_result(tmp_path / "track.part")
    monkeypatch.setattr(sess, "_download_track_v2_bytes", fake_v2)

    legacy_calls = []
    def fail_get_track_url(*args, **kwargs):
        legacy_calls.append((args, kwargs))
        raise AssertionError(
            "download_track called get_track_url in v2 mode — "
            "this is silent fallback to legacy"
        )
    monkeypatch.setattr(sess.client, "get_track_url", fail_get_track_url)

    sess.download_track("424049381")

    assert legacy_calls == [], "v2 mode must not touch legacy URL resolver"
    assert len(v2_calls) == 1, "v2 mode must call _download_track_v2_bytes exactly once"
    assert v2_calls[0]["album"] is None, "download_track passes album=None to v2 helper"
    assert v2_calls[0]["dest"] == tmp_path


def test_download_track_legacy_does_not_call_v2_pipeline(monkeypatch, tmp_path):
    """
    use_stream_v2=False must call get_track_url and must NOT call
    _download_track_v2_bytes.

    Pins that the flag is not stuck on. Without this, a refactor that
    makes use_stream_v2 default to True would pass the v2 test and break
    every existing user silently.
    """
    sess = _make_session(tmp_path, use_stream_v2=False)
    monkeypatch.setattr(sess.client, "get_track", lambda tid: _FakeTrack(int(tid)))

    legacy_calls = []
    def fake_get_track_url(track_id, quality=None):
        legacy_calls.append((track_id, quality))
        return {
            "url": "https://cdn.example.com/x.flac",
            "format_id": 7,
            "bit_depth": 24,
            "sampling_rate": 96000,
            "mime_type": "audio/flac",
        }
    monkeypatch.setattr(sess.client, "get_track_url", fake_get_track_url)

    v2_calls = []
    def fail_v2(*args, **kwargs):
        v2_calls.append((args, kwargs))
        raise AssertionError(
            "download_track called _download_track_v2_bytes in legacy mode"
        )
    monkeypatch.setattr(sess, "_download_track_v2_bytes", fail_v2)

    fake_result = _skipped_result(tmp_path / "track.flac")
    class _FakeDownloader:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def download_track(self, **kwargs): return fake_result
    monkeypatch.setattr("kabooz.session.downloads.Downloader", _FakeDownloader)

    sess.download_track("424049381")

    assert len(legacy_calls) == 1, "legacy mode must call get_track_url exactly once"
    assert v2_calls == [], "legacy mode must not call _download_track_v2_bytes"
