# tests/test_chunked_live.py
"""
Live tests for legacy chunked download.

Verifies the layout-consistency fix (-x N no longer changes chunk
layout) and the SIGINT responsiveness fix (one Ctrl+C ends the
process, not N).

Subprocess-based because SIGINT can only be delivered to a real
process, not an in-process thread. Uses the CLI (`kabooz track`)
end-to-end rather than Downloader directly, so the flags, config,
and signal handling are all exercised.

Each test spawns a download and either completes it or interrupts it.
Skipped if credentials are missing (like other @live tests).
"""
import hashlib
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest


pytestmark = pytest.mark.live


def _require_env():
    for name in ("QOBUZ_APP_ID", "QOBUZ_APP_SECRET", "QOBUZ_USER_TOKEN", "QOBUZ_USER_ID"):
        if not os.environ.get(name):
            pytest.skip(f"missing env var: {name}")


def _run_kabooz(args, **kwargs):
    """Spawn kabooz with env propagated. Returns Popen."""
    return subprocess.Popen(
        ["kabooz", *args],
        env=os.environ.copy(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        **kwargs,
    )


def _wait_for_file(paths_glob, timeout=60):
    """Poll until any file matches the glob. Returns the first match."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        matches = list(Path("/").glob(str(paths_glob).lstrip("/")))
        if matches:
            return matches[0]
        time.sleep(0.5)
    raise TimeoutError(f"no file matched {paths_glob} within {timeout}s")


def _pcm_md5(flac_path: Path) -> str:
    """Decode FLAC to raw PCM and hash. Identical PCM → identical hash."""
    if not shutil.which("flac"):
        pytest.skip("flac binary not installed")
    proc = subprocess.Popen(
        ["flac", "-ds", "--stdout", "--force-raw-format",
         "--endian=little", "--sign=signed", str(flac_path)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    h = hashlib.md5()
    while chunk := proc.stdout.read(512 * 1024):
        h.update(chunk)
    proc.wait(timeout=120)
    assert proc.returncode == 0, "flac decode failed"
    return h.hexdigest()


def test_chunked_download_pcm_matches_clean(tmp_path):
    """
    -x 3 chunked download produces PCM-identical output to a normal
    (non-chunked) download. Layout and assembly are correct.
    """
    _require_env()
    track = os.environ.get("QOBUZ_TEST_TRACK_ID", "424049381")

    chunked_dir = tmp_path / "chunked"
    clean_dir = tmp_path / "clean"

    r1 = subprocess.run(
        ["kabooz", "track", track, "-x", "3", "-o", str(chunked_dir)],
        env=os.environ.copy(),
        capture_output=True, timeout=300,
    )
    assert r1.returncode == 0, r1.stderr.decode(errors="replace")

    r2 = subprocess.run(
        ["kabooz", "track", track, "-o", str(clean_dir)],
        env=os.environ.copy(),
        capture_output=True, timeout=300,
    )
    assert r2.returncode == 0, r2.stderr.decode(errors="replace")

    chunked_flac = next(chunked_dir.rglob("*.flac"))
    clean_flac = next(clean_dir.rglob("*.flac"))
    assert _pcm_md5(chunked_flac) == _pcm_md5(clean_flac), \
        "chunked download PCM differs from clean download PCM"


def test_chunked_download_sigint_responsive(tmp_path):
    """
    One SIGINT terminates a -x 3 download within a few seconds.
    Without the shutdown-event fix, ThreadPoolExecutor.__exit__
    blocks in shutdown(wait=True) while workers finish their
    current HTTP read — up to read_timeout (300s) per worker.
    """
    _require_env()
    track = os.environ.get("QOBUZ_TEST_TRACK_ID", "424049381")
    out = tmp_path / "sigint"

    proc = _run_kabooz(["track", track, "-x", "3", "-o", str(out)])
    try:
        # Wait for download to actually start (meta written when chunks begin)
        _wait_for_file(out / "**" / "*.part.meta", timeout=120)
        time.sleep(2)   # let some bytes flow

        t0 = time.monotonic()
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            pytest.fail(
                "download did not exit within 15s of SIGINT — "
                "shutdown event not reaching workers"
            )
        elapsed = time.monotonic() - t0
        print(f"\nSIGINT → exit took {elapsed:.2f}s")
        assert elapsed < 5, (
            f"SIGINT took {elapsed:.2f}s to terminate — "
            f"expected <5s with the shutdown fix"
        )

        # Partial state should be preserved
        meta_files = list(out.rglob("*.part.meta"))
        assert meta_files, "meta file missing after SIGINT"
        chunk_files = list(out.rglob("*.part.[0-9]*"))
        assert chunk_files, "no partial chunk files after SIGINT"
    finally:
        if proc.poll() is None:
            proc.kill()


def test_chunked_download_resumes_across_concurrency_change(tmp_path):
    """
    Partial from a -x 3 download resumes correctly under -x 2.
    Exercises the layout-consistency fix: chunk layout is derived
    from chunk_size_mb, not from -x, so changing -x between runs
    does not corrupt or require redownload.
    """
    _require_env()
    track = os.environ.get("QOBUZ_TEST_TRACK_ID", "424049381")
    out = tmp_path / "resume"

    # Start with -x 3, SIGINT mid-download
    proc = _run_kabooz(["track", track, "-x", "3", "-o", str(out)])
    try:
        _wait_for_file(out / "**" / "*.part.meta", timeout=120)
        time.sleep(2)
        proc.send_signal(signal.SIGINT)
        proc.wait(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()

    # Verify partial state
    assert list(out.rglob("*.part.meta")), "meta missing"
    chunks_before = list(out.rglob("*.part.[0-9]*"))
    assert chunks_before, "no partial chunk files"

    # Resume with different -x
    r = subprocess.run(
        ["kabooz", "track", track, "-x", "2", "-o", str(out)],
        env=os.environ.copy(),
        capture_output=True, timeout=300,
    )
    assert r.returncode == 0, r.stderr.decode(errors="replace")

    # Final file exists, PCM matches a clean download
    final_flac = next(out.rglob("*.flac"))
    clean_dir = tmp_path / "clean"
    subprocess.run(
        ["kabooz", "track", track, "-o", str(clean_dir)],
        env=os.environ.copy(),
        check=True, timeout=300,
    )
    clean_flac = next(clean_dir.rglob("*.flac"))
    assert _pcm_md5(final_flac) == _pcm_md5(clean_flac), \
        "resumed download PCM differs from clean download"
