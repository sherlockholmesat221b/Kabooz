# kabooz/download/segments.py
"""
Pipelined download → decrypt → assemble for Qobuz's v2 streaming path.

The v2 API delivers a track as N+1 independently-encrypted fMP4
segments. Each segment can be decrypted the moment its download
completes — there is no cross-segment cipher state (each frame's
counter is carried inside its segment's UUID box). This module
exploits that with two concurrent stages:

    [downloader threads]  ──→  bounded queue  ──→  [decrypter threads]
         │                                              │
         ▼                                              ▼
    seg_NNN.raw                                    seg_NNN.dec
    (encrypted, on disk)                           (plaintext, on disk)

Disk usage is bounded by the queue depth: at most
``queue_depth + download_workers`` segments exist as encrypted-but-not-yet
-decrypted at any time.

Resumability is file-existence based:

    seg_NNN.dec exists           → segment is done, skip entirely
    seg_NNN.raw exists           → decrypt only
    seg_NNN.raw.partial exists   → delete, re-download
    no file                      → download from scratch

Assembly reads all ``seg_NNN.dec`` files in order and concatenates them.
Assembly itself is not resumable: on a crash during assembly, the next
run re-runs assembly from the already-decrypted segments. Assembly is a
pure sequential file copy — for 70 × 1 MB segments that's ~1 second on
typical storage, dwarfed by the cost of re-downloading.

The ``decrypt_fn`` parameter is a ``Callable[[index, ciphertext_bytes],
plaintext_bytes]``. The crypto layer (``kabooz/download/crypto.py``)
provides one via ``make_decrypt_fn``. This decoupling means the
pipeline has no dependency on the crypto module — it can be tested
with a synthetic no-op decryptor.
"""
from __future__ import annotations

import os
import queue
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import httpx

from ..models.stream_v2 import StreamV2Manifest


_DOWNLOAD_CHUNK = 65536
_ASSEMBLE_CHUNK = 1024 * 1024


@dataclass
class SegmentFetchResult:
    """Returned by ``fetch_decrypt_assemble``."""
    output_path: Path
    total_files: int
    downloaded_this_run: int
    decrypted_this_run: int
    resumed_from_disk: int


class _PipelineState:
    """
    Shared state across worker threads.

    ``downloaded_count`` and ``decrypted_count`` are monotonic counters
    updated under a lock. ``stop`` is set whenever a worker fails; all
    other workers poll it and exit at the next opportunity.
    """
    def __init__(self, total: int,
                 on_progress: Optional[Callable[[int, int, int], None]]):
        self.total = total
        self.on_progress = on_progress
        self.downloaded_count = 0
        self.decrypted_count = 0
        self.errors: list[BaseException] = []
        self.stop = threading.Event()
        self._lock = threading.Lock()

    def record_error(self, exc: BaseException) -> None:
        with self._lock:
            self.errors.append(exc)
        self.stop.set()

    def bump_downloaded(self) -> None:
        with self._lock:
            self.downloaded_count += 1
            d, dec = self.downloaded_count, self.decrypted_count
        if self.on_progress:
            self.on_progress(d, dec, self.total)

    def bump_decrypted(self) -> None:
        with self._lock:
            self.decrypted_count += 1
            d, dec = self.downloaded_count, self.decrypted_count
        if self.on_progress:
            self.on_progress(d, dec, self.total)


# ── Per-segment operations ────────────────────────────────────────────────

def _download_one(
    manifest: StreamV2Manifest,
    cache_dir: Path,
    index: int,
    http: httpx.Client,
    cdn_headers: dict[str, str],
) -> None:
    """
    Download one segment to ``seg_NNN.raw`` atomically.

    Writes to ``.partial`` first, ``os.replace`` to final on success so
    an interrupted download leaves only a ``.partial`` file, which the
    next run detects and deletes. The raw file, once present, is
    guaranteed complete.
    """
    raw_path = cache_dir / f"seg_{index:03d}.raw"
    if raw_path.exists():
        if raw_path.stat().st_size > 0:
            return
        # A 0-byte raw is impossible under normal operation (os.replace
        # is atomic and only fires after a complete download). Defensive
        # cleanup in case of disk-level corruption.
        raw_path.unlink()

    partial = raw_path.with_name(raw_path.name + ".partial")
    partial.unlink(missing_ok=True)

    url = manifest.segment_url(index)
    with http.stream("GET", url, headers=cdn_headers) as response:
        response.raise_for_status()
        with open(partial, "wb") as f:
            for chunk in response.iter_bytes(chunk_size=_DOWNLOAD_CHUNK):
                f.write(chunk)
    os.replace(partial, raw_path)


def _decrypt_one(
    cache_dir: Path,
    index: int,
    decrypt_fn: Callable[[int, bytes], bytes],
) -> None:
    """
    Decrypt one segment from ``seg_NNN.raw`` to ``seg_NNN.dec``.

    The decrypted file is written atomically (``.partial`` → ``os.replace``)
    so an interrupted decryption leaves only a ``.partial``, never a
    half-written ``.dec``. The raw file is deleted only after the dec
    file is on disk.
    """
    dec_path = cache_dir / f"seg_{index:03d}.dec"
    if dec_path.exists() and dec_path.stat().st_size > 0:
        return
    raw_path = cache_dir / f"seg_{index:03d}.raw"
    if not raw_path.exists() or raw_path.stat().st_size == 0:
        raise FileNotFoundError(
            f"seg_{index:03d}.raw is missing or empty during decrypt"
        )
    ciphertext = raw_path.read_bytes()
    plaintext = decrypt_fn(index, ciphertext)
    partial = dec_path.with_name(dec_path.name + ".partial")
    partial.write_bytes(plaintext)
    os.replace(partial, dec_path)
    raw_path.unlink(missing_ok=True)


def _assemble(cache_dir: Path, output_partial: Path, total: int) -> None:
    """Concatenate all ``.dec`` files into ``output_partial``."""
    output_partial.parent.mkdir(parents=True, exist_ok=True)
    with output_partial.open("wb") as out:
        for i in range(total):
            dec = cache_dir / f"seg_{i:03d}.dec"
            if not dec.exists():
                raise RuntimeError(
                    f"Assembly: seg_{i:03d}.dec missing — internal "
                    f"pipeline bug (all segments should be decrypted "
                    f"before assembly begins)"
                )
            with dec.open("rb") as src:
                while True:
                    chunk = src.read(_ASSEMBLE_CHUNK)
                    if not chunk:
                        break
                    out.write(chunk)


def _cleanup_cache(cache_dir: Path) -> None:
    """Best-effort removal of the cache directory after successful assembly."""
    try:
        for entry in cache_dir.iterdir():
            try:
                entry.unlink()
            except OSError:
                pass
        cache_dir.rmdir()
    except OSError:
        pass


# ── Pipeline runner ────────────────────────────────────────────────────────

def _run_pipeline(
    *,
    state: _PipelineState,
    cache_dir: Path,
    manifest: StreamV2Manifest,
    decrypt_fn: Callable[[int, bytes], bytes],
    http: httpx.Client,
    cdn_headers: dict[str, str],
    download_workers: int,
    decrypt_workers: int,
    queue_depth: int,
    need_download: list[int],
    need_decrypt_only: list[int],
) -> None:
    """
    Run download and decryption stages concurrently.

    Segment 0 is sorted first in each list so it reaches the decrypt
    stage earliest — the init segment's ``key_id`` is validated
    against the manifest on first decrypt (inside ``decrypt_fn``),
    so an early failure here means an early abort rather than
    discovering the wrong key after 60 segments.
    """
    need_download = sorted(need_download)
    need_decrypt_only = sorted(need_decrypt_only)

    if not need_download and not need_decrypt_only:
        return

    work_q: queue.Queue[object] = queue.Queue(maxsize=queue_depth)
    SENTINEL = object()

    download_input: queue.Queue[Optional[int]] = queue.Queue()
    for idx in need_download:
        download_input.put(idx)
    for _ in range(download_workers):
        download_input.put(None)

    def download_worker() -> None:
        while not state.stop.is_set():
            try:
                item = download_input.get(timeout=0.5)
            except queue.Empty:
                return
            if item is None:
                return
            try:
                _download_one(manifest, cache_dir, item, http, cdn_headers)
                state.bump_downloaded()
                while not state.stop.is_set():
                    try:
                        work_q.put(item, timeout=0.5)
                        break
                    except queue.Full:
                        continue
            except BaseException as exc:
                state.record_error(exc)
                return

    def decrypt_worker() -> None:
        while True:
            try:
                item = work_q.get(timeout=0.5)
            except queue.Empty:
                if state.stop.is_set():
                    return
                continue
            if item is SENTINEL:
                return
            try:
                _decrypt_one(cache_dir, item, decrypt_fn)  # type: ignore[arg-type]
                state.bump_decrypted()
            except BaseException as exc:
                state.record_error(exc)
                return

    decrypt_threads = [
        threading.Thread(target=decrypt_worker, name=f"seg-dec-{i}", daemon=True)
        for i in range(decrypt_workers)
    ]
    download_threads = [
        threading.Thread(target=download_worker, name=f"seg-dl-{i}", daemon=True)
        for i in range(download_workers)
    ]

    # Start decrypt workers first so the bounded work_q can drain while
    # pre-downloaded segments are being pushed below.
    for t in decrypt_threads:
        t.start()

    # Pre-downloaded segments skip the download stage — push them straight
    # to work_q. This may block if the queue is full; decrypt workers
    # pull items so it eventually drains.
    for idx in need_decrypt_only:
        if state.stop.is_set():
            break
        while not state.stop.is_set():
            try:
                work_q.put(idx, timeout=0.5)
                break
            except queue.Full:
                continue

    for t in download_threads:
        t.start()

    for t in download_threads:
        t.join()

    # Signal decrypt workers that no more items are coming. If stop was
    # set, the workers exit on their own via the poll check.
    for _ in range(decrypt_workers):
        while not state.stop.is_set():
            try:
                work_q.put(SENTINEL, timeout=0.1)
                break
            except queue.Full:
                continue

    for t in decrypt_threads:
        t.join()


# ── Public entry point ─────────────────────────────────────────────────────

def fetch_decrypt_assemble(
    manifest: StreamV2Manifest,
    output_path: Path,
    *,
    decrypt_fn: Callable[[int, bytes], bytes],
    cache_dir: Optional[Path] = None,
    download_workers: int = 2,
    decrypt_workers: int = 1,
    queue_depth: int = 3,
    http_client: Optional[httpx.Client] = None,
    cdn_headers: Optional[dict[str, str]] = None,
    on_progress: Optional[Callable[[int, int, int], None]] = None,
    connect_timeout: float = 10.0,
    read_timeout: float = 60.0,
) -> SegmentFetchResult:
    """
    Download, decrypt, and assemble all segments of a v2 track.

    Returns a ``SegmentFetchResult`` whose ``output_path`` is the final
    path. The ``.part`` convention is preserved: the assembled bytes
    are written to ``<output_path>.part`` and renamed only after
    assembly completes. Tagging is *not* part of this module — the
    caller is expected to hand the assembled file to
    ``session._post_download`` (or a fresh ``DownloadResult``
    pointing at it) so the existing tagging pipeline runs.

    ``decrypt_fn`` takes ``(segment_index, ciphertext_bytes)`` and
    returns ``plaintext_bytes``. ``kabooz.download.crypto.make_decrypt_fn``
    builds one from a manifest, session ``infos`` string, and app
    secret hex.

    Parameters:
        manifest:       Parsed ``/file/url`` response.
        output_path:    Final path for the assembled file.
        decrypt_fn:     See above.
        cache_dir:      Where raw/decrypted segments live during the
                        run. Defaults to
                        ``<output_path.parent>/.kabooz-segments-<track_id>``.
                        Created if missing, removed on success.
        download_workers: Concurrent downloads (default 2).
        decrypt_workers:  Concurrent decryptors (default 1).
        queue_depth:    Max in-flight encrypted-but-not-yet-decrypted
                        segments (default 3). Together with
                        ``download_workers``, bounds peak disk usage.
        http_client:    Optional pre-configured httpx.Client. If
                        omitted, one is created and closed here.
        cdn_headers:    Extra headers for CDN requests (e.g. Authorization).
        on_progress:    Called as ``(downloaded, decrypted, total)``
                        after each successful download or decrypt.
    """
    if manifest.total_files < 1:
        raise ValueError(
            f"Manifest has invalid total_files={manifest.total_files}"
        )
    if download_workers < 1 or decrypt_workers < 1:
        raise ValueError("download_workers and decrypt_workers must be >= 1")
    if queue_depth < 1:
        raise ValueError("queue_depth must be >= 1")

    output_path = Path(output_path)
    if output_path.exists():
        return SegmentFetchResult(
            output_path=output_path,
            total_files=manifest.total_files,
            downloaded_this_run=0,
            decrypted_this_run=0,
            resumed_from_disk=manifest.total_files,
        )

    if cache_dir is None:
        cache_dir = output_path.parent / f".kabooz-segments-{manifest.track_id}"
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)

    part_output = output_path.with_name(output_path.name + ".part")
    part_output.unlink(missing_ok=True)

    total = manifest.total_files

    # Clean stale partials from a previous crashed run.
    for i in range(total):
        (cache_dir / f"seg_{i:03d}.raw.partial").unlink(missing_ok=True)
        (cache_dir / f"seg_{i:03d}.dec.partial").unlink(missing_ok=True)

    need_download: list[int] = []
    need_decrypt_only: list[int] = []
    already_done = 0
    for i in range(total):
        dec = cache_dir / f"seg_{i:03d}.dec"
        raw = cache_dir / f"seg_{i:03d}.raw"
        if dec.exists() and dec.stat().st_size > 0:
            already_done += 1
        elif raw.exists() and raw.stat().st_size > 0:
            need_decrypt_only.append(i)
        else:
            need_download.append(i)

    state = _PipelineState(total=total, on_progress=on_progress)
    # Count pre-existing state as already-completed so the returned
    # counters reflect only this run's work.
    state.downloaded_count = already_done + len(need_decrypt_only)
    state.decrypted_count = already_done

    owns_http = http_client is None
    if http_client is None:
        http_client = httpx.Client(
            timeout=httpx.Timeout(read_timeout, connect=connect_timeout),
            follow_redirects=True,
        )
    cdn_headers = cdn_headers or {}

    try:
        _run_pipeline(
            state=state,
            cache_dir=cache_dir,
            manifest=manifest,
            decrypt_fn=decrypt_fn,
            http=http_client,
            cdn_headers=cdn_headers,
            download_workers=download_workers,
            decrypt_workers=decrypt_workers,
            queue_depth=queue_depth,
            need_download=need_download,
            need_decrypt_only=need_decrypt_only,
        )

        if state.errors:
            raise state.errors[0]

        for i in range(total):
            dec = cache_dir / f"seg_{i:03d}.dec"
            if not dec.exists() or dec.stat().st_size == 0:
                raise RuntimeError(
                    f"Segment {i} missing or empty after pipeline — "
                    "internal concurrency bug"
                )

        _assemble(cache_dir, part_output, total)
        os.replace(part_output, output_path)
        _cleanup_cache(cache_dir)

        return SegmentFetchResult(
            output_path=output_path,
            total_files=total,
            downloaded_this_run=(
                state.downloaded_count - already_done - len(need_decrypt_only)
            ),
            decrypted_this_run=state.decrypted_count - already_done,
            resumed_from_disk=already_done + len(need_decrypt_only),
        )
    except BaseException:
        # Ensure workers exit; leave cache_dir intact so the next run
        # can resume from what got through.
        state.stop.set()
        raise
    finally:
        if owns_http:
            http_client.close()
