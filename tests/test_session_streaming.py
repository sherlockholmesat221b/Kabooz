# tests/test_session_streaming.py
"""Tests for StreamingMixin.resolve_stream (#2)."""
import httpx
import respx
from kabooz.quality import Quality


BASE = "https://www.qobuz.com/api.json/0.2"
FAKE_URL = "https://cdn.qobuz.com/some/signed/url.flac"


def _make_session():
    from kabooz.client import QobuzClient
    from kabooz.config import QobuzConfig
    from kabooz.session import QobuzSession
    client = QobuzClient.from_credentials(app_id="123", app_secret="abc")
    client.login(token="TEST_TOKEN", user_id="42")
    return QobuzSession(client=client, config=QobuzConfig())


@respx.mock
def test_resolve_stream_returns_stream_info():
    respx.get(f"{BASE}/track/getFileUrl").mock(
        return_value=httpx.Response(200, json={
            "url": FAKE_URL, "format_id": 6,
            "bit_depth": 16, "sampling_rate": 44.1,
            "mime_type": "audio/flac",
        })
    )
    info = _make_session().resolve_stream("12345", quality=Quality.FLAC_16)
    assert info.url == FAKE_URL
    assert info.format_id == 6
    assert info.bit_depth == 16
    assert info.sampling_rate == 44.1


@respx.mock
def test_resolve_stream_silent_by_default():
    respx.get(f"{BASE}/track/getFileUrl").mock(
        return_value=httpx.Response(200, json={
            "url": FAKE_URL, "format_id": 27,
            "bit_depth": 24, "sampling_rate": 96.0,
            "mime_type": "audio/flac",
        })
    )
    report_route = respx.get(f"{BASE}/track/reportStreamingStart").mock(
        return_value=httpx.Response(200, json={})
    )
    _make_session().resolve_stream("12345", quality=Quality.HI_RES)
    assert not report_route.called


@respx.mock
def test_resolve_stream_reports_when_asked():
    respx.get(f"{BASE}/track/getFileUrl").mock(
        return_value=httpx.Response(200, json={
            "url": FAKE_URL, "format_id": 27,
            "bit_depth": 24, "sampling_rate": 96.0,
            "mime_type": "audio/flac",
        })
    )
    report_route = respx.get(f"{BASE}/track/reportStreamingStart").mock(
        return_value=httpx.Response(200, json={})
    )
    _make_session().resolve_stream("12345", quality=Quality.HI_RES, report=True)
    assert report_route.called

# ── resolve_stream_v2 ──────────────────────────────────────────────────

from types import SimpleNamespace
from kabooz import QobuzClient, QobuzSession
from kabooz.config import QobuzConfig
from kabooz.exceptions import InvalidCredentialsError
from kabooz.quality import Quality


def _make_streaming_session(tmp_path, cache_path):
    """Build an authenticated session with a temp cache path."""
    cfg = QobuzConfig()
    cfg.download.output_dir = str(tmp_path)
    cfg.credentials.session_cache_path = str(cache_path)
    client = QobuzClient.from_credentials(
        app_id="123", app_secret="0123456789abcdef0123456789abcdef",
    )
    client.login(token="FAKE_TOKEN", user_id="99999")
    sess = QobuzSession.from_client(client, cfg)
    sess.resolve_id = lambda url_or_id, kind: (None, str(url_or_id))
    return sess


def _manifest_dict(track_id="100", format_id=27):
    return {
        "url_template": "https://cdn/x?seg=$SEGMENT$",
        "track_id": int(track_id),
        "format_id": format_id,
        "n_segments": 3,
        "key": "qbz-1.AAAA.AAAA",
        "key_id": "abcd-1234",
        "mime_type": "audio/mp4; codecs=\"flac\"",
    }


def test_resolve_stream_v2_starts_session_on_cache_miss(monkeypatch, tmp_path):
    cache_path = tmp_path / "cache.json"
    sess = _make_streaming_session(tmp_path, cache_path)

    start_calls = []
    monkeypatch.setattr(
        sess.client, "start_session",
        lambda: (start_calls.append(1), {
            "session_id": "NEW_SESS",
            "infos": "salt.info",
            "expires_at": 12345,
        })[1],
    )

    file_url_calls = []
    def fake_file_url(track_id, format_id, session_id):
        file_url_calls.append((track_id, format_id, session_id))
        return _manifest_dict(track_id, format_id)
    monkeypatch.setattr(sess.client, "get_file_url_v2", fake_file_url)

    sess.resolve_stream_v2("100", quality=Quality.HI_RES)

    assert len(start_calls) == 1
    assert file_url_calls == [("100", int(Quality.HI_RES), "NEW_SESS")]
    assert cache_path.exists()
    assert sess._v2_session_infos == "salt.info"


def test_resolve_stream_v2_uses_cache_on_hit(monkeypatch, tmp_path):
    import hashlib, json
    cache_path = tmp_path / "cache.json"
    sess = _make_streaming_session(tmp_path, cache_path)

    secret_fp = hashlib.sha256(
        sess.client._credentials.app_secret.encode("utf-8")
    ).hexdigest()[:16]
    cache_path.write_text(json.dumps({
        "session_id": "CACHED_SESS",
        "infos": "cached.info",
        "expires_at": 99999,
        "secret_fingerprint": secret_fp,
    }))

    def fail_start():
        raise AssertionError("start_session must not fire on cache hit")
    monkeypatch.setattr(sess.client, "start_session", fail_start)

    file_url_calls = []
    def fake_file_url(track_id, format_id, session_id):
        file_url_calls.append(session_id)
        return _manifest_dict(track_id, format_id)
    monkeypatch.setattr(sess.client, "get_file_url_v2", fake_file_url)

    sess.resolve_stream_v2("100")

    assert file_url_calls == ["CACHED_SESS"]
    assert sess._v2_session_infos == "cached.info"


def test_resolve_stream_v2_retries_on_stale_session(monkeypatch, tmp_path):
    """
    Stale cached session_id → get_file_url_v2 raises InvalidCredentialsError
    → cache invalidated, one fresh session started, retried once with
    the new session_id. Cache rewritten so the next track does not
    repeat the retry.
    """
    import hashlib, json
    cache_path = tmp_path / "cache.json"
    sess = _make_streaming_session(tmp_path, cache_path)

    secret_fp = hashlib.sha256(
        sess.client._credentials.app_secret.encode("utf-8")
    ).hexdigest()[:16]
    cache_path.write_text(json.dumps({
        "session_id": "STALE_SESS",
        "infos": "stale.info",
        "expires_at": 1,
        "secret_fingerprint": secret_fp,
    }))

    start_calls = []
    def fake_start():
        start_calls.append(1)
        return {"session_id": "FRESH_SESS", "infos": "fresh.info", "expires_at": 99999}
    monkeypatch.setattr(sess.client, "start_session", fake_start)

    attempts = []
    def fake_file_url(track_id, format_id, session_id):
        attempts.append(session_id)
        if session_id == "STALE_SESS":
            raise InvalidCredentialsError("Session authentication is required")
        return _manifest_dict(track_id, format_id)
    monkeypatch.setattr(sess.client, "get_file_url_v2", fake_file_url)

    sess.resolve_stream_v2("100")

    assert attempts == ["STALE_SESS", "FRESH_SESS"]
    assert len(start_calls) == 1
    assert sess._v2_session_infos == "fresh.info"
    on_disk = json.loads(cache_path.read_text())
    assert on_disk["session_id"] == "FRESH_SESS"
    assert on_disk["infos"] == "fresh.info"
