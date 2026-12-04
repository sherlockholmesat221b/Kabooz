# tests/test_session_downloads.py
"""Tests for _slice_range — pure helper for ranged downloads (#7)."""
import pytest

from kabooz.session.downloads import _slice_range


class _Item:
    def __init__(self, id: int, media_number: int = 1):
        self.id = id
        self.media_number = media_number


def _tracks(n: int, media_count: int = 1) -> list[_Item]:
    per_disc = n // media_count
    out = []
    i = 0
    for d in range(1, media_count + 1):
        for _ in range(per_disc):
            out.append(_Item(i, media_number=d))
            i += 1
    return out


def test_full_range():
    items = _tracks(5)
    result = _slice_range(items)
    assert [r[1].id for r in result] == [0, 1, 2, 3, 4]
    assert [r[0] for r in result] == [1, 2, 3, 4, 5]


def test_start_only():
    items = _tracks(5)
    result = _slice_range(items, start=3)
    assert [r[1].id for r in result] == [2, 3, 4]


def test_end_only():
    items = _tracks(5)
    result = _slice_range(items, end=2)
    assert [r[1].id for r in result] == [0, 1]


def test_start_and_end():
    items = _tracks(10)
    result = _slice_range(items, start=3, end=5)
    assert [r[1].id for r in result] == [2, 3, 4]


def test_end_clamped_to_available():
    items = _tracks(5)
    result = _slice_range(items, start=2, end=100)
    assert [r[1].id for r in result] == [1, 2, 3, 4]


def test_start_exceeds_count_raises():
    items = _tracks(3)
    with pytest.raises(ValueError, match="start=5 exceeds available count \\(3\\)"):
        _slice_range(items, start=5)


def test_end_less_than_start_raises():
    items = _tracks(10)
    with pytest.raises(ValueError, match="end=2 is less than start=5"):
        _slice_range(items, start=5, end=2)


def test_disc_filter_selects_correct_tracks():
    items = _tracks(6, media_count=2)
    result = _slice_range(items, disc=2)
    assert [r[1].id for r in result] == [3, 4, 5]
    assert [r[0] for r in result] == [4, 5, 6]


def test_disc_within_disc_range():
    items = _tracks(6, media_count=2)
    result = _slice_range(items, disc=2, start=1, end=2)
    assert [r[1].id for r in result] == [3, 4]


def test_disc_1_on_monodisc_passes():
    items = _tracks(5, media_count=1)
    result = _slice_range(items, disc=1)
    assert [r[1].id for r in result] == [0, 1, 2, 3, 4]


def test_disc_not_found_raises():
    items = _tracks(6, media_count=2)
    with pytest.raises(ValueError, match="disc 3 not found in collection"):
        _slice_range(items, disc=3)


def test_disc_start_within_disc_exceeds_raises():
    items = _tracks(6, media_count=2)
    with pytest.raises(ValueError, match="start=5 exceeds available count \\(3\\)"):
        _slice_range(items, disc=2, start=5)


def test_empty_input():
    with pytest.raises(ValueError):
        _slice_range([], start=1)


def test_single_item():
    items = _tracks(1)
    result = _slice_range(items, start=1, end=1)
    assert len(result) == 1
    assert result[0][1].id == 0


def test_end_exceeds_count_warns():
    items = _tracks(5)
    warnings: list[str] = []
    result = _slice_range(items, end=100, warnings_out=warnings)
    assert len(result) == 5
    assert "end=100 exceeded available count (5)" in warnings[0]


def test_end_equals_count_no_warning():
    items = _tracks(5)
    warnings: list[str] = []
    _slice_range(items, end=5, warnings_out=warnings)
    assert warnings == []


def test_disc_1_on_monodisc_warns():
    items = _tracks(5, media_count=1)
    warnings: list[str] = []
    _slice_range(items, disc=1, warnings_out=warnings)
    assert len(warnings) == 1
    assert "--disc 1 had no effect" in warnings[0]


def test_disc_1_on_multidisc_no_warning():
    items = _tracks(6, media_count=2)
    warnings: list[str] = []
    _slice_range(items, disc=1, warnings_out=warnings)
    assert warnings == []


def test_no_warnings_out_silent():
    items = _tracks(5)
    result = _slice_range(items, end=100, warnings_out=None)
    assert len(result) == 5


# ── v2 branch in download_album ────────────────────────────────────────

from types import SimpleNamespace
from kabooz import QobuzClient, QobuzSession
from kabooz.config import QobuzConfig
from kabooz.download.downloader import DownloadResult
from kabooz.exceptions import StreamV2Error


class _V2FakeTrack:
    def __init__(self, track_id):
        self.id = track_id


def _make_dl_session(tmp_path, *, use_stream_v2):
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


def _fake_album(track_ids):
    summaries = [
        SimpleNamespace(
            id=tid, title=f"Track {tid}", display_title=f"Track {tid}",
            media_number=1,
        )
        for tid in track_ids
    ]
    return SimpleNamespace(
        id=42, release_type="album", media_count=1,
        display_title="Test Album", title="Test Album",
        artist=SimpleNamespace(name="Test Artist"),
        tracks=SimpleNamespace(items=summaries, total=len(summaries)),
        goodies=None,
    )


def test_download_album_v2_isolates_per_track_failures(monkeypatch, tmp_path):
    """
    v2 mode: one failing track must leave the others succeeded, and
    the failure must appear in agg.failed exactly once.
    """
    sess = _make_dl_session(tmp_path, use_stream_v2=True)
    album = _fake_album([101, 102, 103])
    monkeypatch.setattr(sess.client, "get_album", lambda aid: album)
    monkeypatch.setattr(
        sess.client, "get_track",
        lambda tid: _V2FakeTrack(int(tid)),
    )

    def fake_v2(track_obj, quality, dest, album_obj, template, *, on_progress=None):
        if track_obj.id == 102:
            raise StreamV2Error("simulated segment failure")
        return DownloadResult(
            path=tmp_path / f"{track_obj.id}.part",
            bytes_written=0, total_bytes=0, skipped=True,
        )
    monkeypatch.setattr(sess, "_download_track_v2_bytes", fake_v2)

    result = sess.download_album("42")

    assert len(result.tracks) == 2, (
        f"expected 2 successful tracks, got {len(result.tracks)}"
    )
    assert len(result.failed) == 1, (
        f"expected 1 failure, got {len(result.failed)}: {result.failed}"
    )


def test_download_album_calls_on_track_done_per_track(monkeypatch, tmp_path):
    """
    on_track_done fires once per successful track, inside the loop.
    Pins the commit-3 fix — the previous placement fired once at album
    end (with an UnboundLocalError when all tracks failed).
    """
    sess = _make_dl_session(tmp_path, use_stream_v2=True)
    album = _fake_album([101, 102, 103])
    monkeypatch.setattr(sess.client, "get_album", lambda aid: album)
    monkeypatch.setattr(
        sess.client, "get_track",
        lambda tid: _V2FakeTrack(int(tid)),
    )
    monkeypatch.setattr(
        sess, "_download_track_v2_bytes",
        lambda track_obj, *a, **k: DownloadResult(
            path=tmp_path / f"{track_obj.id}.part",
            bytes_written=0, total_bytes=0, skipped=True,
        ),
    )

    seen = []
    sess.download_album("42", on_track_done=lambda tdr: seen.append(tdr))

    assert len(seen) == 3, (
        f"on_track_done fired {len(seen)} times, expected 3"
    )
