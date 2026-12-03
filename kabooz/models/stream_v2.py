# kabooz/models/stream_v2.py
"""
Models for Qobuz's new segmented streaming API (2026-).

The `/file/url` endpoint returns a manifest describing a track as a
number of encrypted fMP4 segments rather than a single CDN URL.
`StreamV2Manifest` is the parsed form of that response.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

# The segment URL contains this placeholder (literal, not a printf
# specifier). Expanding it with an integer index 0..n_segments yields
# the URL for that segment. Segment 0 is the init segment; segments
# 1..n_segments are the media segments.
SEGMENT_PLACEHOLDER = "$SEGMENT$"


@dataclass(frozen=True)
class StreamV2Manifest:
    """
    Parsed response from ``/file/url``.

    Immutable. Constructed only via :meth:`from_response`, which
    validates the fields that the caller will need downstream. Do
    not construct directly; the dataclass exists as a data carrier,
    not a public API.

    Fields:
        track_id:      Qobuz track ID (int).
        format_id:     The format_id the response was delivered at.
                       May differ from the requested value if Qobuz
                       downgraded (see ``restrictions``).
        mime_type:     Declared MIME type. For CD/hi-res audio this is
                       ``audio/mp4; codecs="flac"``.
        url_template:  CDN URL with ``$SEGMENT$`` placeholder.
        n_segments:    Number of MEDIA segments. The total number of
                       files to fetch is ``n_segments + 1`` (init is
                       segment 0).
        key_field:     The ``qbz-1.<wrapped>.<iv>`` string from the
                       manifest. Not decoded here; the crypto layer
                       handles that.
        key_id:        UUID identifying the key slot. Hyphenated form,
                       as returned by the server.
        restrictions:  Tuple of restriction codes. Non-empty implies
                       the requested format was downgraded. Currently
                       only ``FormatRestrictedByFormatAvailability`` is
                       known.
    """
    track_id: int
    format_id: int
    mime_type: str
    url_template: str
    n_segments: int
    key_field: str
    key_id: str
    restrictions: tuple[str, ...] = ()
    sampling_rate: Optional[int] = None
    bits_depth: Optional[int] = None
    duration: Optional[float] = None

    @classmethod
    def from_response(cls, resp: dict) -> "StreamV2Manifest":
        """
        Parse and validate a ``/file/url`` response.

        Raises ``ValueError`` if the response is not a v2 manifest.
        The check is deliberately strict: the legacy single-URL
        response has none of these fields, and silently accepting a
        malformed response here would push the failure into the
        parser where the cause is harder to diagnose.
        """
        if not resp.get("url_template"):
            raise ValueError(
                "Response has no url_template; not a v2 manifest. "
                f"Keys present: {sorted(resp)}"
            )
        if "$SEGMENT$" not in resp["url_template"]:
            raise ValueError(
                "url_template has no $SEGMENT$ placeholder; "
                "either the response format changed or the placeholder "
                "was renamed. See docs/qobuz-api.md §6.3."
            )
        for required in ("track_id", "format_id", "n_segments", "key", "key_id"):
            if resp.get(required) in (None, ""):
                raise ValueError(
                    f"v2 manifest missing required field: {required!r}"
                )

        return cls(
            track_id=int(resp["track_id"]),
            format_id=int(resp["format_id"]),
            mime_type=resp.get("mime_type", "application/octet-stream"),
            url_template=resp["url_template"],
            n_segments=int(resp["n_segments"]),
            key_field=resp["key"],
            key_id=resp["key_id"],
            restrictions=tuple(
                r.get("code", "") for r in resp.get("restrictions", [])
            ),
            sampling_rate=resp.get("sampling_rate"),
            bits_depth=resp.get("bits_depth"),
            duration=resp.get("duration"),
        )

    @property
    def total_files(self) -> int:
        """Total files to fetch — init segment plus all media segments."""
        return self.n_segments + 1

    def segment_url(self, index: int) -> str:
        """
        Expand ``url_template`` for the given segment index.

        Segment 0 is the init segment; segments 1..n_segments are the
        media segments. The index is validated so callers that iterate
        off-by-one get a clear error rather than a 404.
        """
        if not 0 <= index <= self.n_segments:
            raise ValueError(
                f"Segment index {index} out of range 0..{self.n_segments}"
            )
        return self.url_template.replace(SEGMENT_PLACEHOLDER, str(index))
