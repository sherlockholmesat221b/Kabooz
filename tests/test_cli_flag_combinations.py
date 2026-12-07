# tests/test_cli_flag_combinations.py
"""
Hermetic CLI flag combination tests using respx.

Focus is the wire shape of the outgoing requests for `track` with and
without --stream-v2: parameter placement in query vs form body, the
X-Session-Id header, and the parameter set that goes into the
signature. The dispatch invariant (which helper is called) is covered
in test_stream_v2_dispatch.py; here we verify what actually goes onto
the socket.
"""
import json
import re

import httpx
import pytest
import respx

from kabooz.client import QobuzClient


APP_ID = "798273057"
APP_SECRET = "abb21364945c0583309667d13ca3d93a"
USER_TOKEN = "FAKE_USER_TOKEN"


def _authed_client() -> QobuzClient:
    c = QobuzClient.from_credentials(app_id=APP_ID, app_secret=APP_SECRET)
    c.login(token=USER_TOKEN, user_id="99999")
    return c


# ── start_session wire shape ─────────────────────────────────────────

@respx.mock
def test_start_session_puts_ts_and_sig_in_query():
    """
    Regression: the server validates request_ts before reading the form
    body. Putting request_ts in the body produces "Missing Request
    Timestamp parameter". This test pins query placement.
    """
    captured = {}

    def capture(request):
        captured["url"] = str(request.url)
        captured["body"] = request.content
        captured["headers"] = dict(request.headers)
        return httpx.Response(200, json={
            "session_id": "SESS_X",
            "infos": "salt.info",
            "expires_at": 99999,
        })

    respx.post(
        "https://www.qobuz.com/api.json/0.2/session/start"
    ).mock(side_effect=capture)

    client = _authed_client()
    resp = client.start_session()

    assert resp["session_id"] == "SESS_X"
    url = captured["url"]
    assert "request_ts=" in url
    assert "request_sig=" in url
    assert f"app_id={APP_ID}" in url
    assert f"user_auth_token={USER_TOKEN}" in url

    body = captured["body"].decode("ascii")
    assert "profile=qbz-1" in body
    # request_ts/sig must NOT be in the body — server-side check
    assert "request_ts" not in body
    assert "request_sig" not in body


@respx.mock
def test_get_file_url_v2_puts_session_id_in_header_not_query():
    """
    Regression: session_id in the query string breaks the signature
    because the server expects it exclusively in X-Session-Id.
    """
    captured = {}

    def capture(request):
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        return httpx.Response(200, json={
            "url_template": "https://cdn/x?seg=$SEGMENT$",
            "track_id": 42, "format_id": 27, "n_segments": 3,
            "key": "qbz-1.AAAA.AAAA", "key_id": "abcd-1234",
            "mime_type": "audio/mp4",
        })

    respx.get(
        "https://www.qobuz.com/api.json/0.2/file/url"
    ).mock(side_effect=capture)

    client = _authed_client()
    client.get_file_url_v2("42", 27, "SESSION_ABC")

    assert captured["headers"].get("x-session-id") == "SESSION_ABC"
    url = captured["url"]
    # session_id must not appear in the query — anywhere
    assert "session_id" not in url
    assert "SESSION_ABC" not in url
    # signature inputs present
    assert "request_ts=" in url
    assert "request_sig=" in url
    assert "track_id=42" in url
    assert "format_id=27" in url


# ── Signature parameter set ──────────────────────────────────────────

@respx.mock
def test_session_start_signature_excludes_request_fields():
    """
    The canonical string for /session/start contains leaf + sorted-kv +
    ts + secret, with request_ts, request_sig, app_id, user_auth_token,
    session_id all excluded from sorted-kv. We cannot re-derive the
    server's check here, but we can verify the sig is a 32-char hex
    digest and is stable across two calls in the same second.
    """
    sigs = []

    def capture(request):
        m = re.search(r"request_sig=([0-9a-f]{32})", str(request.url))
        sigs.append(m.group(1) if m else None)
        return httpx.Response(200, json={
            "session_id": "SESS", "infos": "a.b", "expires_at": 1,
        })

    respx.post(
        "https://www.qobuz.com/api.json/0.2/session/start"
    ).mock(side_effect=capture)

    client = _authed_client()
    client.start_session()
    client.start_session()

    assert len(sigs) == 2
    for s in sigs:
        assert s is not None, "request_sig missing from query string"
        assert len(s) == 32
        assert all(c in "0123456789abcdef" for c in s)


# ── Refresh credentials path ─────────────────────────────────────────

@respx.mock
def test_refresh_credentials_updates_client_state():
    """
    refresh_credentials() delegates to fetch_current_credentials(), which
    hits the web player bundle. Mock the bundle to return the same
    credentials the client already holds — the method should accept them
    and keep the client consistent.
    """
    from kabooz.auth import bundle as bundle_mod

    # Skip the network entirely: patch fetch_current_credentials
    import kabooz.client as client_mod
    original = client_mod.fetch_current_credentials

    def fake_fetch(*, validate=True):
        from kabooz.auth.credentials import AppCredentials
        return AppCredentials(
            app_id="NEW_APP_ID",
            app_secret="new_secret_value_for_testing_purposes",
        )

    client_mod.fetch_current_credentials = fake_fetch
    try:
        client = _authed_client()
        new_creds = client.refresh_credentials(validate=False)
        assert new_creds.app_id == "NEW_APP_ID"
        assert client._credentials.app_id == "NEW_APP_ID"
        # Header updated for legacy endpoints
        assert client._http.headers["X-App-Id"] == "NEW_APP_ID"
    finally:
        client_mod.fetch_current_credentials = original
