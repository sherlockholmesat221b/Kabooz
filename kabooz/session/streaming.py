# kabooz/session/streaming.py
"""
Streaming methods for QobuzSession.

Prepares CDN stream URLs and reports stream start/end/cancel events
back to Qobuz. Extracted from session/__init__.py to keep
QobuzSession navigable.

The internal _StreamReporter instance is created once in
QobuzSession.__init__ (as self._reporter) and lives in _types.py;
these methods delegate to it. Move is mechanical — no logic changes.

Public import path unchanged.
"""
from __future__ import annotations

from typing import Optional

from ..quality import Quality

from ._types import StreamInfo


class StreamingMixin:
    """Mixin providing streaming URL resolution and event reporting.
    Composed into QobuzSession via class inheritance. Methods assume
    self.client and self._reporter are available on the instance."""

    def prepare_stream(
        self,
        track_id: str | int,
        quality: Quality = Quality.HI_RES,
    ) -> StreamInfo:
        """
        Resolve a CDN stream URL and report stream start to Qobuz.

        This is the ONLY way the TUI (or any player) should get a stream
        URL. It bundles URL resolution and stream reporting so reporting
        can never be accidentally skipped.

        Call report_stream_end() when playback stops normally.
        Call report_stream_cancel() when the track is skipped.
        """
        url_info = self.client.get_track_url(str(track_id), quality=quality)
        fmt_id   = url_info.get("format_id", int(quality))
        self._reporter.start(str(track_id), format_id=int(fmt_id))
        return StreamInfo(
            track_id      = str(track_id),
            url           = url_info["url"],
            format_id     = int(fmt_id),
            bit_depth     = url_info.get("bit_depth"),
            sampling_rate = url_info.get("sampling_rate"),
            mime_type     = url_info.get("mime_type", "audio/flac"),
        )

    def resolve_stream(
        self,
        track_id: str | int,
        quality: Quality = Quality.HI_RES,
        report: bool = False,
    ) -> StreamInfo:
        """
        Resolve a track to its CDN stream URL, without automatic reporting.

        Silent by default — suited to scripts that only need the URL.
        Pass report=True to opt in to reporting stream start to Qobuz
        (useful when the caller will actually play the URL).
        """
        url_info = self.client.get_track_url(str(track_id), quality=quality)
        fmt_id = url_info.get("format_id", int(quality))
        if report:
            self._reporter.start(str(track_id), format_id=int(fmt_id))
        return StreamInfo(
            track_id=str(track_id),
            url=url_info["url"],
            format_id=int(fmt_id),
            bit_depth=url_info.get("bit_depth"),
            sampling_rate=url_info.get("sampling_rate"),
            mime_type=url_info.get("mime_type", "audio/flac"),
        )

    def report_stream_end(
        self,
        track_id: str | int,
        duration_seconds: Optional[int] = None,
    ) -> None:
        """Report that playback of track_id ended normally."""
        self._reporter.end(str(track_id), duration_seconds)

    def report_stream_cancel(self, track_id: str | int) -> None:
        """Report that track_id was cancelled/skipped before finishing."""
        self._reporter.cancel(str(track_id))

    def resolve_stream_v2(
        self,
        track_id: str | int,
        quality: Quality = Quality.HI_RES,
    ):
        """
        Resolve a track to a StreamV2Manifest for the stream-v2 pipeline.

        Caches ``session_id`` and ``infos`` from /session/start under
        ``credentials.session_cache_path`` (default
        ``~/.config/qobuz/stream_v2_session.json``) so repeated
        resolutions in the same album/playlist download reuse one
        session. The cache is invalidated when the app_secret changes
        (fingerprinted).

        Sets ``self._v2_session_infos`` so the v2 branch in
        ``download_track`` can pass it to ``make_decrypt_fn`` without a
        second round-trip.

        Never auto-refreshes credentials on 401/403 — the caller decides
        whether to re-run ``login --refresh-credentials``.
        """
        import hashlib
        import json
        from pathlib import Path
        from ..config import _SESSION_PATH
        from ..exceptions import StreamV2Error, InvalidCredentialsError
        from ..models.stream_v2 import StreamV2Manifest

        cfg = self.config
        cache_path = (
            Path(cfg.credentials.session_cache_path).expanduser()
            if cfg.credentials.session_cache_path
            else _SESSION_PATH.parent / "stream_v2_session.json"
        )

        secret_fp = hashlib.sha256(
            self.client._credentials.app_secret.encode("utf-8")
        ).hexdigest()[:16]

        session_id: Optional[str] = None
        infos: Optional[str] = None
        if cache_path.exists():
            try:
                data = json.loads(cache_path.read_text())
                if data.get("secret_fingerprint") == secret_fp:
                    session_id = data.get("session_id")
                    infos = data.get("infos")
            except (OSError, ValueError):
                pass

        if not session_id or not infos:
            resp = self.client.start_session()
            session_id = resp.get("session_id")
            infos = resp.get("infos")
            if not session_id or not infos:
                raise StreamV2Error(
                    "start_session() returned no session_id or infos"
                )
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps({
                "session_id": session_id,
                "infos": infos,
                "expires_at": resp.get("expires_at"),
                "secret_fingerprint": secret_fp,
            }))

        self._v2_session_infos = infos

        try:
            resp = self.client.get_file_url_v2(
                str(track_id), int(quality), session_id,
            )
        except InvalidCredentialsError:
            # Cached session_id is likely stale (Qobuz session lifetime
            # is not exposed in a stable field). Invalidate the cache,
            # start one fresh session, and retry once. This refreshes
            # the *session*, not app credentials — the app_secret is
            # untouched and no login prompt occurs.
            cache_path.unlink(missing_ok=True)
            self._v2_session_infos = None
            resp_session = self.client.start_session()
            session_id = resp_session.get("session_id")
            infos = resp_session.get("infos")
            if not session_id or not infos:
                raise StreamV2Error(
                    "start_session() returned no session_id or infos"
                )
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps({
                "session_id": session_id,
                "infos": infos,
                "expires_at": resp_session.get("expires_at"),
                "secret_fingerprint": secret_fp,
            }))
            self._v2_session_infos = infos
            resp = self.client.get_file_url_v2(
                str(track_id), int(quality), session_id,
            )

        return StreamV2Manifest.from_response(resp)
