# kabooz/auth/bundle.py
"""
Derive the current Qobuz ``app_id`` / ``app_secret`` from the web
player's JavaScript bundle.

This is a faithful port of the community reference tool
``QobuzDL/Qobuz-AppID-Secret-Tool`` (main.py). Two points of the
algorithm are easy to get wrong and are called out here:

1.  **The ``appSecret`` literal in the bundle's production config is
    a decoy.** It looks like a working secret and passes the regex
    for ``appSecret:"..."`` but returns 400 on every signed request.
    The real secret is *derived* from the timezone seed data
    (concatenate ``seed + info + extras`` for the seed's timezone,
    base64-decode, strip the last 44 bytes). A regex that grabs the
    literal will quietly return the wrong value — a failure mode the
    reference tool was written to avoid.

2.  **The derivation is fully deterministic.** There is no trial-and-
    error: exactly one seed value and one matching (info, extras)
    pair are extracted, concatenated, decoded once. The single
    validation request at the end confirms the derived secret works
    — it does not try alternatives.

Kabooz does not call this module automatically. It is used only by
the explicit ``kabooz login --refresh-credentials`` command. No code
path in ``QobuzClient`` or the session layer triggers credential
refreshing, and none should be added: hitting Qobuz's bundle on
every signature failure would amplify load and look abusive.
"""
from __future__ import annotations

import base64
import hashlib
import re
import time
from typing import Optional

import httpx

from ..exceptions import CredentialError
from .credentials import AppCredentials


_PLAYER_LOGIN = "https://play.qobuz.com/login"
_PLAYER_ORIGIN = "https://play.qobuz.com"
_API_BASE = "https://www.qobuz.com/api.json/0.2"

# Matches `<script src="/resources/2.11.3-a12/bundle.js"></script>`.
# Anchored on the resources path so we do not accidentally grab a
# vendor chunk or a sourcemap comment.
_BUNDLE_URL_RE = re.compile(
    r'<script\s+src="(/resources/\d+\.\d+\.\d+-[a-z]\d+/bundle\.js)"'
)

# The production block looks like
# `production:{api:{appId:"798273057",appSecret:"...",...}}`. We only
# take appId from here; the appSecret literal is a decoy (see module
# docstring).
_APP_ID_RE = re.compile(
    r'production:\{api:\{appId:"(\d{9})",appSecret:"\w{32}"'
)

# The seed is emitted as e.g. `n.initialSeed("...",window.utimezone.Paris)`.
# We capture the seed string and the trailing identifier from the
# utimezone reference — that identifier is the last path segment of a
# matching timezone entry.
_SEED_RE = re.compile(
    r'[a-z]\.initialSeed\("(\w+)",window\.utimezone\.([a-zA-Z_]+)\)'
)

# Timezone entries look like
# `name:"Europe/Paris",info:"...",extras:"..."`. The full path is
# captured to handle multi-segment zones like
# `America/Argentina/Buenos_Aires`; we compare on the trailing
# segment against the seed identifier above.
_TZ_ENTRY_RE = re.compile(
    r'name:"([^"]+)",info:"(\w+)",extras:"(\w+)"'
)


def _fetch_bundle_text(http: httpx.Client, *, timeout: float) -> str:
    """Download the current web player's JavaScript bundle."""
    try:
        login = http.get(_PLAYER_LOGIN, timeout=timeout)
    except httpx.HTTPError as exc:
        raise CredentialError(
            f"Could not reach {_PLAYER_LOGIN}: {exc}"
        ) from exc
    if login.status_code != 200:
        raise CredentialError(
            f"{_PLAYER_LOGIN} returned HTTP {login.status_code}"
        )

    match = _BUNDLE_URL_RE.search(login.text)
    if not match:
        raise CredentialError(
            "Could not locate the web player bundle URL on the login "
            "page. The page structure may have changed; check "
            "QobuzDL/Qobuz-AppID-Secret-Tool for a current algorithm."
        )
    bundle_url = _PLAYER_ORIGIN + match.group(1)

    try:
        response = http.get(bundle_url, timeout=timeout)
    except httpx.HTTPError as exc:
        raise CredentialError(
            f"Could not fetch bundle from {bundle_url}: {exc}"
        ) from exc
    if response.status_code != 200:
        raise CredentialError(
            f"{bundle_url} returned HTTP {response.status_code}"
        )
    return response.text


def _extract_app_id(bundle_text: str) -> str:
    match = _APP_ID_RE.search(bundle_text)
    if not match:
        raise CredentialError(
            "Could not find production appId in the bundle. The bundle "
            "format may have changed; check "
            "QobuzDL/Qobuz-AppID-Secret-Tool for a current algorithm."
        )
    return match.group(1)


def _derive_app_secret(bundle_text: str) -> str:
    """
    Deterministic derivation from seed + info + extras.

    There is exactly one matching timezone entry for the seed's
    identifier. If zero matches, the bundle format changed. If more
    than one matches (should not happen — timezone names are unique),
    the first is used; a duplicate implies a corrupt or tampered
    bundle, which validation will catch.
    """
    seed_match = _SEED_RE.search(bundle_text)
    if not seed_match:
        raise CredentialError(
            "Could not find initialSeed in the bundle. The bundle "
            "format may have changed; check "
            "QobuzDL/Qobuz-AppID-Secret-Tool for a current algorithm."
        )
    seed_str, seed_tz_last = seed_match.group(1), seed_match.group(2)

    combined: Optional[str] = None
    for full_name, info, extras in _TZ_ENTRY_RE.findall(bundle_text):
        last = full_name.rsplit("/", 1)[-1]
        if last == seed_tz_last:
            combined = seed_str + info + extras
            break

    if combined is None:
        raise CredentialError(
            f"Could not find info/extras for seed timezone "
            f"{seed_tz_last!r} in the bundle."
        )

    try:
        decoded = base64.b64decode(combined).decode("utf-8")
    except Exception as exc:
        raise CredentialError(
            f"Failed to base64-decode the combined secret: {exc}"
        ) from exc

    # Strip the trailing 44 bytes per the reference tool. The result
    # is the current production app_secret string.
    app_secret = decoded[:-44]
    if not app_secret:
        raise CredentialError(
            "Derived app_secret is empty — combined secret was too "
            "short after stripping the last 44 bytes."
        )
    return app_secret


def _validate(
    app_id: str,
    app_secret: str,
    *,
    http: httpx.Client,
    timeout: float,
) -> None:
    """
    Confirm the derived credentials produce a signed request that
    Qobuz accepts. Uses the legacy ``getFileUrl`` endpoint with
    ``track_id=1`` — a well-known test ID (from the reference tool)
    that avoids touching real catalogue content.

    A response of HTTP 400 with "signature" in the body means the
    secret is wrong; anything else (200, 404 for a missing track,
    403 for region restrictions) means the signature was accepted.
    """
    ts = str(int(time.time()))
    canonical = (
        "trackgetFileUrl"
        f"format_id27"
        f"intentstream"
        f"track_id1"
        f"{ts}"
    )
    sig = hashlib.md5(
        (canonical + app_secret).encode("utf-8"),
        usedforsecurity=False,
    ).hexdigest()

    try:
        response = http.get(
            f"{_API_BASE}/track/getFileUrl",
            params={
                "app_id": app_id,
                "track_id": "1",
                "format_id": "27",
                "intent": "stream",
                "request_ts": ts,
                "request_sig": sig,
            },
            timeout=timeout,
        )
    except httpx.HTTPError as exc:
        raise CredentialError(
            f"Validation request failed: {exc}"
        ) from exc

    if response.status_code == 400 and "signature" in response.text.lower():
        raise CredentialError(
            "Derived app_secret was rejected by Qobuz. The derivation "
            "algorithm may be stale — check "
            "QobuzDL/Qobuz-AppID-Secret-Tool for updates. "
            f"Response body: {response.text[:200]!r}"
        )


def fetch_current_credentials(
    *,
    validate: bool = True,
    timeout: float = 30.0,
    http: Optional[httpx.Client] = None,
) -> AppCredentials:
    """
    Fetch the current production credentials from the web player bundle.

    Deterministic: one seed, one matching timezone entry, one
    derivation. Validation, when enabled, makes exactly one API
    request to confirm the derived secret works — it does not try
    alternatives, because alternatives don't exist.

    Raises ``CredentialError`` if the bundle structure has changed,
    if the derived secret is empty, or if ``validate=True`` and the
    validation request is rejected.

    The returned ``AppCredentials`` is not written anywhere by this
    function. The caller (CLI) is responsible for persisting it via
    ``kabooz.config.save_config``.
    """
    owns_http = http is None
    if http is None:
        http = httpx.Client(
            timeout=httpx.Timeout(timeout, connect=10.0),
            follow_redirects=True,
        )

    try:
        bundle_text = _fetch_bundle_text(http, timeout=timeout)
        app_id = _extract_app_id(bundle_text)
        app_secret = _derive_app_secret(bundle_text)

        if validate:
            _validate(app_id, app_secret, http=http, timeout=timeout)

        return AppCredentials(app_id=app_id, app_secret=app_secret)
    finally:
        if owns_http:
            http.close()


if __name__ == "__main__":
    # Allow direct invocation for ad-hoc verification:
    #     python -m kabooz.auth.bundle
    import sys

    try:
        creds = fetch_current_credentials()
    except CredentialError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    masked = creds.app_secret[:8] + "..." if creds.app_secret else "None"
    print(f"app_id     = {creds.app_id}")
    print(f"app_secret = {masked}")
    print()
    print("(Not saved. Use `kabooz login --refresh-credentials` to persist.)")
