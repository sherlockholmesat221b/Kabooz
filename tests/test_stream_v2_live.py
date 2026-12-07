# tests/test_stream_v2_live.py
"""
Live stream-v2 test. Hits Qobuz's real endpoints and downloads a full
track, then compares the decoded PCM MD5 against a value supplied via
EXPECTED_PCM_HASH (set by the CI workflow from the most recent cached
baseline).

Marked @pytest.mark.live, excluded from the default run. CI runs it
on a weekly schedule; local users can run it with `pytest -m live`
after exporting the four required environment variables.

Environment:
  QOBUZ_APP_ID          App ID (stored as repo secret in CI)
  QOBUZ_APP_SECRET      App Secret (same)
  QOBUZ_USER_TOKEN      user_auth_token from `kabooz login` (same)
  QOBUZ_USER_ID         Numeric user id (same)
  QOBUZ_TEST_TRACK_ID   Optional, defaults to 424049381
  QOBUZ_TEST_FORMAT_ID  Optional, defaults to 27 (24/96 FLAC)
  EXPECTED_PCM_HASH     Optional; when absent, prints the observed
                        hash and passes — establishes the baseline.
                        When present, asserts equality.

Why a separate file rather than extending test_crypto.py: the live
test needs real network, real credentials, and ~10-30s of CDN time.
Keeping it isolated means `pytest -q` stays under 30s locally, and CI
can attach dedicated retention/permissions for the live workflow
without affecting the hermetic suite.
"""
import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from kabooz import QobuzClient, QobuzSession
from kabooz.config import QobuzConfig
from kabooz.quality import Quality


pytestmark = pytest.mark.live


def _require_env(*names: str) -> None:
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        pytest.skip(f"missing env vars: {', '.join(missing)}")


def _pcm_md5(flac_path: Path) -> str:
    """Decode FLAC to raw PCM and return its MD5 (matches the
    STREAMINFO MD5 definition, not the file-bytes MD5)."""
    if not shutil.which("flac"):
        pytest.skip("flac binary not installed; cannot compute PCM hash")
    proc = subprocess.Popen(
        ["flac", "-ds", "--stdout", "--force-raw-format",
         "--endian=little", "--sign=signed", str(flac_path)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    h = hashlib.md5()
    while True:
        chunk = proc.stdout.read(512 * 1024)
        if not chunk:
            break
        h.update(chunk)
    proc.wait(timeout=120)
    if proc.returncode != 0:
        pytest.fail(f"flac decode failed with exit {proc.returncode}")
    return h.hexdigest()


@pytest.fixture
def live_session(tmp_path: Path) -> QobuzSession:
    _require_env(
        "QOBUZ_APP_ID", "QOBUZ_APP_SECRET",
        "QOBUZ_USER_TOKEN", "QOBUZ_USER_ID",
    )
    cfg = QobuzConfig()
    cfg.download.output_dir = str(tmp_path)
    cfg.download.use_stream_v2 = True
    cfg.credentials.session_cache_path = str(tmp_path / "session.json")

    client = QobuzClient.from_credentials(
        app_id=os.environ["QOBUZ_APP_ID"],
        app_secret=os.environ["QOBUZ_APP_SECRET"],
    )
    client.login(
        token=os.environ["QOBUZ_USER_TOKEN"],
        user_id=os.environ["QOBUZ_USER_ID"],
    )
    return QobuzSession.from_client(client, cfg)


def test_stream_v2_full_track_pcm(live_session: QobuzSession, tmp_path: Path):
    """
    End to end: /session/start → /file/url → segments → decrypt →
    assemble → FLAC → PCM. Asserts PCM MD5 against EXPECTED_PCM_HASH
    when provided; otherwise prints and passes (baseline establishment).

    A failure here means one of:
      - Qobuz rotated the app secret (SignatureError from _handle_response).
        Remediation: run `kabooz login --refresh-credentials` locally,
        update QOBUZ_APP_SECRET, and manually clear the CI cache so a
        fresh baseline is established.
      - Upstream audio changed (Qobuz re-mastered the track).
        Remediation: confirm with a manual download; if benign, clear
        the CI cache.
      - A commit regressed decryption / assembly. Real bug — investigate
        before touching the cache.
    """
    track_id = os.environ.get("QOBUZ_TEST_TRACK_ID", "424049381")
    format_id = os.environ.get("QOBUZ_TEST_FORMAT_ID", "27")
    try:
        quality = Quality(int(format_id))
    except (ValueError, TypeError):
        quality = Quality.HI_RES

    result = live_session.download_track(
        track_id, quality=quality, dest_dir=tmp_path,
    )
    dl = result.download
    assert dl.path.exists(), "download produced no file on disk"
    assert dl.bytes_written > 0, "download wrote 0 bytes"

    pcm = _pcm_md5(dl.path)
    # Structured output — the CI workflow greps for these lines.
    print(f"\nPCM MD5: {pcm}")
    print(f"Track:   {track_id}")
    print(f"Format:  {format_id}")
    print(f"Bytes:   {dl.bytes_written}")

    expected = os.environ.get("EXPECTED_PCM_HASH", "").strip()
    if not expected:
        print("No EXPECTED_PCM_HASH set — baseline established. "
              "CI will cache this value and compare on subsequent runs.")
        return

    assert pcm == expected, (
        f"PCM hash mismatch for track {track_id} at format {format_id}.\n"
        f"  expected: {expected}\n"
        f"  got:      {pcm}\n"
        f"Either upstream drift (Qobuz re-master or credential rotation) "
        f"or a regression in this commit. Investigate before updating "
        f"the baseline."
    )
