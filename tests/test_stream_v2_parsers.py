# tests/test_stream_v2_parsers.py
"""
Round-trip tests for the fMP4 parser in kabooz/download/crypto.py.

Synthetic box bytes are constructed by hand and passed through
iter_mp4_boxes, decode_init_segment, and decode_media_segment.
Assertions are byte-identical on the extracted payloads — an off-by-
one in box offsets, field widths, or frame-table arithmetic fails
here immediately, without needing a live Qobuz endpoint.

A final pair of tests exercises make_decrypt_fn end-to-end against a
synthetic manifest, wrapped key, and encrypted frame. That path
stitches HKDF, AES-CBC unwrap, and AES-128-CTR-64 in the same order
a real download takes; the individual KATs in test_crypto.py cannot
catch ordering bugs between them.
"""
import base64
import struct

import pytest

from cryptography.hazmat.primitives import hashes, padding
from cryptography.hazmat.primitives.ciphers import (
    Cipher, algorithms, modes,
)
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from kabooz.download.crypto import (
    INIT_UUID,
    SEGMENT_UUID,
    aes_ctr_64,
    decode_init_segment,
    decode_media_segment,
    iter_mp4_boxes,
    make_decrypt_fn,
)
from kabooz.models.stream_v2 import StreamV2Manifest


# ── Box and segment builders ─────────────────────────────────────────

def _box(box_type: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + box_type + payload


def _uuid_box(uuid: bytes, payload: bytes) -> bytes:
    return _box(b"uuid", uuid + payload)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _make_init_segment(
    *,
    track_id: int = 42,
    file_id: int = 7,
    sample_rate: int = 44100,
    bits_per_sample: int = 16,
    channels: int = 2,
    samples_count: int = 1000,
    initial_data_raw: bytes = b"fLaC" + b"\x00" * 40,
    key_id: bytes = b"\xab\xcd" * 16,
    segments: list[tuple[int, int]] | None = None,
) -> bytes:
    if segments is None:
        segments = [(1024, 512)]
    payload = bytearray()
    payload += struct.pack(">I", track_id)
    payload += struct.pack(">I", file_id)
    payload += struct.pack(">I", sample_rate)
    payload += bytes([bits_per_sample])
    payload += bytes([channels]) + b"\x00\x00"
    payload += samples_count.to_bytes(6, "big")
    payload += struct.pack(">H", len(initial_data_raw))
    payload += initial_data_raw
    payload += bytes([len(key_id)])
    payload += key_id
    payload += struct.pack(">H", len(segments))
    for length, samples in segments:
        payload += struct.pack(">I", length)
        payload += struct.pack(">I", samples)
    # UUID box: [8 size+type][16 uuid][4 version][track_id..]
    return _uuid_box(INIT_UUID, b"\x00\x00\x00\x00" + bytes(payload))


def _make_media_segment(
    *,
    frames: list[bytes],
    encrypted: list[bool],
    counters: list[bytes],
    counter_len: int,
    media_key: bytes | None = None,
) -> bytes:
    """
    Build a media segment: [uuid box (frame table)][mdat box (frame data)].

    For each frame i, if encrypted[i] is True, the mdat bytes are
    AES-CTR-64(media_key, counter_i, plaintext_i). If False, mdat holds
    plaintext_i directly. counter_len controls both the counter column
    width in the frame table and how many leading bytes of counters[i]
    are used.
    """
    n = len(frames)
    assert len(encrypted) == n
    assert len(counters) == n
    if any(encrypted) and media_key is None:
        raise ValueError("encrypted frames require media_key")

    mdat_bodies: list[bytes] = []
    for plain, flag, ctr_bytes in zip(frames, encrypted, counters):
        if flag:
            ctr = bytearray(16)
            ctr[:counter_len] = ctr_bytes
            mdat_bodies.append(aes_ctr_64(media_key, bytes(ctr), plain))
        else:
            mdat_bodies.append(plain)

    table_bytes = bytearray()
    for plain, flag, ctr_bytes in zip(frames, encrypted, counters):
        table_bytes += struct.pack(">I", len(plain))
        table_bytes += b"\x00\x00"
        table_bytes += struct.pack(">H", 1 if flag else 0)
        table_bytes += ctr_bytes.ljust(counter_len, b"\x00")

    # uuid box = 8 size+type + 16 uuid + 4 version + 4 delta
    #          + 1 counter_len + 3 frame_count + table
    uuid_box_size = 36 + len(table_bytes)
    data_start_delta = uuid_box_size + 8

    payload = bytearray()
    payload += b"\x00\x00\x00\x00"
    payload += struct.pack(">I", data_start_delta)
    payload += bytes([counter_len])
    payload += n.to_bytes(3, "big")
    payload += bytes(table_bytes)
    uuid_box = _uuid_box(SEGMENT_UUID, bytes(payload))

    mdat_box = _box(b"mdat", b"".join(mdat_bodies))
    return uuid_box + mdat_box


# ── iter_mp4_boxes ───────────────────────────────────────────────────

def test_iter_mp4_boxes_single_box():
    data = _box(b"ftyp", b"isom" + b"\x00" * 4)
    boxes = list(iter_mp4_boxes(data))
    assert len(boxes) == 1
    start, size, box_type = boxes[0]
    assert start == 0
    assert size == len(data)
    assert box_type == b"ftyp"


def test_iter_mp4_boxes_multiple_boxes():
    a = _box(b"ftyp", b"isom")
    b = _box(b"moov", b"\x00" * 8)
    c = _box(b"mdat", b"\xff" * 16)
    boxes = list(iter_mp4_boxes(a + b + c))
    assert [t for _, _, t in boxes] == [b"ftyp", b"moov", b"mdat"]
    assert [s for s, _, _ in boxes] == [0, len(a), len(a) + len(b)]


def test_iter_mp4_boxes_empty_input():
    assert list(iter_mp4_boxes(b"")) == []


def test_iter_mp4_boxes_rejects_trailing_garbage():
    data = _box(b"ftyp", b"isom") + b"\x00\x00\x00\x00"
    with pytest.raises(ValueError, match="Trailing"):
        list(iter_mp4_boxes(data))


def test_iter_mp4_boxes_rejects_size_below_8():
    bad = struct.pack(">I", 4) + b"junk"
    with pytest.raises(ValueError, match="Invalid MP4 box size"):
        list(iter_mp4_boxes(bad))


def test_iter_mp4_boxes_rejects_size_overrunning_buffer():
    bad = struct.pack(">I", 100) + b"ftyp" + b"isom"
    with pytest.raises(ValueError, match="declares 100 bytes"):
        list(iter_mp4_boxes(bad))


# ── decode_init_segment ──────────────────────────────────────────────

def test_decode_init_segment_non_wrapper_returns_initial_data():
    init_data = b"fLaC" + b"\x00" * 40
    raw = _make_init_segment(initial_data_raw=init_data)
    out, info = decode_init_segment(
        bytearray(raw), use_mp4_wrapper=False, format_id=27,
    )
    assert out == init_data
    assert info["track_id"] == 42
    assert info["file_id"] == 7
    assert info["sample_rate"] == 44100
    assert info["bits_per_sample"] == 16
    assert info["channels_count"] == 2
    assert info["samples_count"] == 1000
    assert len(info["segments"]) == 1
    assert info["segments"][0]["length"] == 1024
    assert info["segments"][0]["samples_count"] == 512


def test_decode_init_segment_wrapper_returns_full_block():
    raw = _make_init_segment()
    out, info = decode_init_segment(
        bytearray(raw), use_mp4_wrapper=True, format_id=27,
    )
    assert out == raw
    assert info["track_id"] == 42


def test_decode_init_segment_raises_without_init_uuid():
    other = _uuid_box(b"\x00" * 16, b"\x00" * 32)
    with pytest.raises(ValueError, match="initialization UUID box"):
        decode_init_segment(
            bytearray(other), use_mp4_wrapper=False, format_id=27,
        )


def test_decode_init_segment_mp3_format_subtracts_1152_samples():
    """
    format_id == 5 (MP3) subtracts LAME encoder delay in non-wrapper
    mode only. Wrapper mode preserves the as-declared value because
    the container's framing already accounts for the delay.
    """
    raw = _make_init_segment(
        samples_count=2000, segments=[(1024, 1152 + 500)],
    )
    _, info_wrapped = decode_init_segment(
        bytearray(raw), use_mp4_wrapper=True, format_id=5,
    )
    assert info_wrapped["samples_count"] == 2000
    assert info_wrapped["segments"][0]["samples_count"] == 1152 + 500

    _, info_unwrapped = decode_init_segment(
        bytearray(raw), use_mp4_wrapper=False, format_id=5,
    )
    assert info_unwrapped["samples_count"] == 2000 - 1152
    assert info_unwrapped["segments"][0]["samples_count"] == 500


# ── decode_media_segment ─────────────────────────────────────────────

def test_decode_media_segment_non_wrapper_returns_mdat_body():
    frame = b"FLAC-frame-payload"
    raw = _make_media_segment(
        frames=[frame], encrypted=[False], counters=[b"\x00" * 8],
        counter_len=8,
    )
    out, info = decode_media_segment(
        bytearray(raw), key_id="abcd", media_key=b"\x00" * 16,
        use_mp4_wrapper=False,
    )
    assert out == frame
    assert len(info["frames"]) == 1
    assert info["frames"][0]["length"] == len(frame)
    assert info["frames"][0]["encrypted"] is False


def test_decode_media_segment_wrapper_returns_full_block():
    raw = _make_media_segment(
        frames=[b"abcd"], encrypted=[False], counters=[b"\x00" * 8],
        counter_len=8,
    )
    out, _ = decode_media_segment(
        bytearray(raw), key_id="abcd", media_key=b"\x00" * 16,
        use_mp4_wrapper=True,
    )
    assert out == raw


def test_decode_media_segment_decrypts_flagged_frames():
    plaintext = b"Qobuz-frame-plaintext! " * 4
    media_key = bytes.fromhex("00112233445566778899aabbccddeeff")
    counter = bytes.fromhex("0102030405060708")
    raw = _make_media_segment(
        frames=[plaintext], encrypted=[True], counters=[counter],
        counter_len=8, media_key=media_key,
    )
    out, info = decode_media_segment(
        bytearray(raw), key_id="abcd", media_key=media_key,
        use_mp4_wrapper=False,
    )
    assert out == plaintext
    assert info["frames"][0]["encrypted"] is True


def test_decode_media_segment_mixed_encrypted_and_plain():
    plain_a = b"plaintext-frame-A"
    plain_b = b"plaintext-frame-B"
    plain_c = b"plaintext-frame-C"
    media_key = bytes.fromhex("00112233445566778899aabbccddeeff")
    counter = bytes.fromhex("0102030405060708")
    raw = _make_media_segment(
        frames=[plain_a, plain_b, plain_c],
        encrypted=[False, True, False],
        counters=[b"\x00" * 8, counter, b"\x00" * 8],
        counter_len=8, media_key=media_key,
    )
    out, info = decode_media_segment(
        bytearray(raw), key_id="abcd", media_key=media_key,
        use_mp4_wrapper=False,
    )
    assert out == plain_a + plain_b + plain_c
    assert [f["encrypted"] for f in info["frames"]] == [False, True, False]


def test_decode_media_segment_raises_without_uuid():
    only_mdat = _box(b"mdat", b"some frame data here")
    with pytest.raises(ValueError, match="segment UUID box"):
        decode_media_segment(
            bytearray(only_mdat), key_id="", media_key=b"\x00" * 16,
            use_mp4_wrapper=False,
        )


def test_decode_media_segment_raises_non_wrapper_without_mdat():
    # A zero-frame UUID box, no mdat attached. Frame-range check does
    # not fire (no frames); parser reaches the mdat-required check.
    payload = bytearray()
    payload += b"\x00\x00\x00\x00"
    payload += struct.pack(">I", 36)
    payload += bytes([0])
    payload += (0).to_bytes(3, "big")
    raw = _uuid_box(SEGMENT_UUID, bytes(payload))
    with pytest.raises(ValueError, match="mdat box"):
        decode_media_segment(
            bytearray(raw), key_id="", media_key=b"\x00" * 16,
            use_mp4_wrapper=False,
        )


# ── make_decrypt_fn end to end ───────────────────────────────────────

def _build_manifest_with_key(media_key: bytes, key_id_hex: str):
    """
    Derive session_key via HKDF from a fixed IKM and infos, wrap the
    media key with AES-CBC, and return (manifest, infos, ikm_hex).
    This is the reference-side path that make_decrypt_fn must undo.
    """
    ikm = bytes(16)
    salt = b"saltbytes-for-test"
    info = b"info-bytes-for-test"
    infos = _b64url(salt) + "." + _b64url(info)
    session_key = HKDF(
        algorithm=hashes.SHA256(), length=16, salt=salt, info=info,
    ).derive(ikm)

    iv = bytes(16)
    padder = padding.PKCS7(128).padder()
    padded = padder.update(media_key) + padder.finalize()
    enc = Cipher(algorithms.AES(session_key), modes.CBC(iv)).encryptor()
    ciphertext = enc.update(padded) + enc.finalize()
    key_field = "qbz-1." + _b64url(ciphertext) + "." + _b64url(iv)

    manifest = StreamV2Manifest(
        track_id=42,
        format_id=27,
        mime_type="audio/mp4",
        url_template="https://example/$SEGMENT$",
        n_segments=1,
        key_field=key_field,
        key_id=key_id_hex,
    )
    return manifest, infos, ikm.hex()


def test_make_decrypt_fn_end_to_end():
    media_key = bytes.fromhex("0123456789abcdef0123456789abcdef")
    key_id_bytes = bytes.fromhex("aabbccdd" * 4)
    manifest, infos, ikm_hex = _build_manifest_with_key(
        media_key, key_id_bytes.hex(),
    )

    init_raw = _make_init_segment(key_id=key_id_bytes)
    plaintext = b"expected plaintext bytes for the media frame!" * 2
    counter = bytes.fromhex("0102030405060708")
    media_raw = _make_media_segment(
        frames=[plaintext], encrypted=[True], counters=[counter],
        counter_len=8, media_key=media_key,
    )

    decrypt = make_decrypt_fn(
        manifest,
        session_infos=infos,
        app_secret_hex=ikm_hex,
        use_mp4_wrapper=False,
    )

    init_out = decrypt(0, init_raw)
    assert init_out == b"fLaC" + b"\x00" * 40

    media_out = decrypt(1, media_raw)
    assert media_out == plaintext


def test_make_decrypt_fn_rejects_key_id_mismatch():
    media_key = bytes(16)
    manifest_key_id = bytes.fromhex("aabb" * 8)
    init_key_id = bytes.fromhex("ccdd" * 8)
    manifest, infos, ikm_hex = _build_manifest_with_key(
        media_key, manifest_key_id.hex(),
    )
    init_raw = _make_init_segment(key_id=init_key_id)

    decrypt = make_decrypt_fn(
        manifest,
        session_infos=infos,
        app_secret_hex=ikm_hex,
        use_mp4_wrapper=False,
    )
    with pytest.raises(ValueError, match="key_id"):
        decrypt(0, init_raw)
