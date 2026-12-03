# kabooz/download/crypto.py
"""
AES, HKDF, and Qobuz fMP4 UUID box parsing for the v2 streaming path.

Crypto and format parsing are deliberately co-located: the init
segment carries ``key_id`` that must be validated against the
manifest, and decryption depends on the format_id from the manifest.
Splitting them would force every caller to thread the same three
arguments through two layers.

This module requires the optional ``cryptography`` dependency. It is
imported lazily via ``_require_crypto()`` so that users who never
touch the v2 streaming path pay nothing.
"""
from __future__ import annotations

import base64
import struct

from ..models.stream_v2 import StreamV2Manifest


# UUIDs that identify Qobuz's custom fMP4 boxes. Extracted from the
# web-player bundle and confirmed against observed segment bytes.
# Not standard CENC identifiers — see docs/qobuz-api.md §6.6.
INIT_UUID = bytes.fromhex("c7c75df0fdd951e98fc22971e4acf8d2")
SEGMENT_UUID = bytes.fromhex("3b42129256f35f75923663b69a1f52b2")


def _require_crypto():
    """Import cryptography primitives with an actionable error message."""
    try:
        from cryptography.hazmat.primitives import hashes, padding
        from cryptography.hazmat.primitives.ciphers import (
            Cipher, algorithms, modes,
        )
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    except ImportError as exc:
        raise RuntimeError(
            "The 'cryptography' package is required for the v2 streaming "
            "path. Install with: pip install 'kabooz[stream]'. "
            "On Termux: pkg install python-cryptography"
        ) from exc
    return hashes, padding, Cipher, algorithms, modes, HKDF


# ── Base64 / key derivation ────────────────────────────────────────────────

def b64url_decode(value: str) -> bytes:
    """Decode base64url (with or without padding) to bytes."""
    v = value.replace("-", "+").replace("_", "/")
    v += "=" * (-len(v) % 4)
    try:
        return base64.b64decode(v, validate=True)
    except Exception as exc:
        raise ValueError("Invalid base64url value in Qobuz key/session data") from exc


def derive_session_key(infos: str, ikm: bytes) -> bytes:
    """
    Derive the AES-CBC session unwrap key from ``/session/start``'s
    ``infos`` string and the app_secret IKM.

    Mirrors the web player's HKDF-SHA256 derivation (bundle @244341):
        salt  = base64url(infos.split(".")[0])
        info  = base64url(infos.split(".")[1])
        IKM   = bytes.fromhex(app_secret)   # 16 bytes
        length = 16 (AES-CBC unwrap key)

    Raises ValueError if the IKM is not 16 bytes or infos is malformed.
    """
    if len(ikm) != 16:
        raise ValueError(f"Expected 16-byte IKM; received {len(ikm)} bytes")
    parts = infos.split(".")
    if len(parts) < 2:
        raise ValueError(
            "Session infos must contain at least two dot-separated fields"
        )
    salt, info = b64url_decode(parts[0]), b64url_decode(parts[1])
    hashes, _, _, _, _, HKDF = _require_crypto()
    return HKDF(
        algorithm=hashes.SHA256(), length=16, salt=salt, info=info,
    ).derive(ikm)


def unwrap_media_key(key_field: str, session_key: bytes) -> bytes:
    """
    Unwrap the manifest's ``qbz-1.<wrapped>.<iv>`` field into the
    AES-CTR media key.

    Mirrors WebCrypto's ``unwrapKey("raw", wrapped, session_key,
    {AES-CBC, iv}, {AES-CTR})``. The wrapped bytes are AES-CBC
    ciphertext with PKCS#7 padding; the resulting plaintext is the
    AES-128-CTR key that actually decrypts frames.

    Raises ValueError if the field format is unrecognised or the
    PKCS#7 unpad fails (indicates wrong session key).
    """
    parts = key_field.split(".")
    if len(parts) != 3 or parts[0] != "qbz-1":
        raise ValueError(
            f"Unsupported manifest key format; expected qbz-1.<wrapped>.<iv>; "
            f"got prefix {parts[0] if parts else '<empty>'!r}"
        )
    wrapped = b64url_decode(parts[1])
    iv = b64url_decode(parts[2])

    if len(session_key) != 16:
        raise ValueError(
            f"Expected 16-byte session key; got {len(session_key)}"
        )
    if len(iv) != 16:
        raise ValueError(f"Expected 16-byte IV; got {len(iv)}")
    if not wrapped or len(wrapped) % 16:
        raise ValueError(
            f"Wrapped key length must be a nonzero multiple of 16; "
            f"got {len(wrapped)}"
        )

    _, padding, Cipher, algorithms, modes, _ = _require_crypto()
    decryptor = Cipher(algorithms.AES(session_key), modes.CBC(iv)).decryptor()
    padded = decryptor.update(wrapped) + decryptor.finalize()
    try:
        unpadder = padding.PKCS7(128).unpadder()
        raw_key = unpadder.update(padded) + unpadder.finalize()
    except ValueError as exc:
        raise ValueError(
            "Manifest media-key unwrap failed PKCS#7 validation — "
            "wrong session key or wrong manifest key field"
        ) from exc
    if len(raw_key) not in (16, 24, 32):
        raise ValueError(f"Unwrapped AES key has invalid length: {len(raw_key)}")
    return raw_key


def aes_ctr_64(key: bytes, counter: bytes, data: bytes) -> bytes:
    """
    AES-CTR with WebCrypto's ``length:64`` semantics — only the low
    64 bits of the counter increment. This is NOT NIST SP 800-38A CTR
    (which increments the full block). Standard NIST test vectors will
    not match; the working implementation was verified against real
    Qobuz segments whose FLAC CRC-16 confirms correct decryption.

    ``counter`` is exactly 16 bytes: upper 8 = nonce, lower 8 = counter.
    """
    if len(counter) != 16:
        raise ValueError("AES-CTR counter must be exactly 16 bytes")
    if len(key) not in (16, 24, 32):
        raise ValueError("AES key must be 16, 24, or 32 bytes")
    if not data:
        return b""

    _, _, Cipher, algorithms, modes, _ = _require_crypto()
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    ctr = bytearray(counter)
    out = bytearray(len(data))
    for offset in range(0, len(data), 16):
        stream = encryptor.update(bytes(ctr))
        chunk = data[offset:offset + 16]
        out[offset:offset + len(chunk)] = bytes(
            a ^ b for a, b in zip(chunk, stream)
        )
        value = (int.from_bytes(ctr[8:], "big") + 1) & 0xFFFFFFFFFFFFFFFF
        ctr[8:] = value.to_bytes(8, "big")
    encryptor.finalize()
    return bytes(out)


# ── Box parsing utilities ──────────────────────────────────────────────────

def _u16(data: bytes | bytearray, offset: int) -> int:
    if offset < 0 or offset + 2 > len(data):
        raise ValueError(f"Truncated uint16 at offset {offset}")
    return struct.unpack_from(">H", data, offset)[0]


def _u32(data: bytes | bytearray, offset: int) -> int:
    if offset < 0 or offset + 4 > len(data):
        raise ValueError(f"Truncated uint32 at offset {offset}")
    return struct.unpack_from(">I", data, offset)[0]


def _uint_be(data: bytes | bytearray, offset: int, width: int) -> int:
    if width < 1 or offset < 0 or offset + width > len(data):
        raise ValueError(f"Truncated {width}-byte integer at offset {offset}")
    return int.from_bytes(data[offset:offset + width], "big")


def iter_mp4_boxes(data: bytes | bytearray):
    """Yield (start, size, type) for the top-level 32-bit MP4 boxes."""
    offset = 0
    while offset < len(data):
        if len(data) - offset < 8:
            raise ValueError(
                f"Trailing {len(data) - offset} bytes after final MP4 box"
            )
        size = _u32(data, offset)
        box_type = bytes(data[offset + 4:offset + 8])
        if size < 8:
            raise ValueError(f"Invalid MP4 box size {size} at offset {offset}")
        if size > len(data) - offset:
            raise ValueError(
                f"MP4 box {box_type!r} at {offset} declares {size} bytes, "
                f"only {len(data) - offset} remain"
            )
        yield offset, size, box_type
        offset += size


# ── Init segment parsing ───────────────────────────────────────────────────

def _parse_init_uuid_box(
    data: bytes | bytearray,
    box_start: int,
    *,
    use_mp4_wrapper: bool,
    format_id: int,
) -> dict:
    """
    Parse the init UUID box payload (bundle module 95893 handler).

    Returns a dict with track_id, file_id, sample_rate, bits_per_sample,
    channels_count, samples_count, initial_data_raw (bytes), key_id (hex
    string, no hyphens), and segments (list of per-segment lengths and
    sample counts).

    The ``format_id == 5`` (MP3) case subtracts 1152 samples — that's
    LAME's encoder delay, present in the manifest but not in the
    actual audio. Only applies in non-wrapper mode because the wrapper
    preserves the container's framing.
    """
    pos = box_start + 28
    track_id = _u32(data, pos); pos += 4
    file_id = _u32(data, pos); pos += 4
    sample_rate = _u32(data, pos); pos += 4
    bits_per_sample = data[pos]; pos += 1
    # The bundle reads one byte for channels and advances by 3 — the
    # two intervening bytes are padding. Verified against real init
    # segment: byte is 2 (stereo), next two are 0x00.
    channels_count = data[pos]; pos += 3
    samples_count = _uint_be(data, pos, 6); pos += 6
    if format_id == 5 and not use_mp4_wrapper:
        samples_count -= 1152

    initial_len = _u16(data, pos); pos += 2
    if pos + initial_len > len(data):
        raise ValueError("Truncated init-box initial_data_raw")
    initial_data_raw = bytes(data[pos:pos + initial_len]); pos += initial_len

    key_id_len = data[pos]; pos += 1
    if pos + key_id_len > len(data):
        raise ValueError("Truncated init-box key_id")
    key_id = bytes(data[pos:pos + key_id_len]).hex(); pos += key_id_len

    segment_count = _u16(data, pos); pos += 2
    segments = []
    start_time = 0.0
    if sample_rate == 0:
        raise ValueError("Init box declares sample_rate=0")
    for index in range(segment_count):
        length = _u32(data, pos); pos += 4
        segment_samples = _u32(data, pos); pos += 4
        if index == 0 and format_id == 5 and not use_mp4_wrapper:
            segment_samples -= 1152
        duration = segment_samples / sample_rate
        segments.append({
            "length": length,
            "samples_count": segment_samples,
            "start_time": start_time,
            "duration": duration,
        })
        start_time += duration

    return {
        "track_id": track_id,
        "file_id": file_id,
        "sample_rate": sample_rate,
        "bits_per_sample": bits_per_sample,
        "channels_count": channels_count,
        "samples_count": samples_count,
        "initial_data_raw": initial_data_raw,
        "key_id": key_id,
        "segments": segments,
    }


# ── Media segment frame decryption ─────────────────────────────────────────

def _decrypt_segment_uuid_box(
    data: bytearray,
    box_start: int,
    *,
    key_id: str,
    media_key: bytes,
) -> dict:
    """
    Decrypt non-zero-flag frames in a media segment's UUID box.

    Mutates ``data`` in place: the ``mdat`` frame bytes that carry an
    encryption flag are replaced with their plaintext. Returns metadata
    about frames (lengths, flags, positions, whether encrypted).

    The bundle (module 78873) is the authoritative source for the
    frame table layout; the offset arithmetic here was verified
    against a real segment by confirming FLAC sync codes appear after
    decryption.
    """
    data_start_delta = _u32(data, box_start + 28)
    counter_len = data[box_start + 32]
    frame_count = _uint_be(data, box_start + 33, 3)
    if counter_len > 16:
        raise ValueError(
            f"Segment counter length {counter_len} exceeds 16 bytes"
        )

    frame_data_pos = box_start + data_start_delta
    table_pos = box_start + 36
    frames = []
    for frame_index in range(frame_count):
        frame_len = _u32(data, table_pos)
        table_pos += 6  # bundle skips two flag-width bytes
        flags = _u16(data, table_pos)
        table_pos += 2
        frame_start = frame_data_pos
        frame_end = frame_start + frame_len
        if frame_end > len(data):
            raise ValueError(
                f"Frame {frame_index} range {frame_start}:{frame_end} "
                f"exceeds block length {len(data)}"
            )
        if table_pos + counter_len > len(data):
            raise ValueError(f"Truncated counter for frame {frame_index}")
        if flags != 0:
            counter = bytearray(16)
            counter[:counter_len] = data[table_pos:table_pos + counter_len]
            data[frame_start:frame_end] = aes_ctr_64(
                media_key, bytes(counter), bytes(data[frame_start:frame_end])
            )
        frames.append({
            "length": frame_len,
            "flags": flags,
            "startOfFrame": frame_start,
            "encrypted": flags != 0,
        })
        table_pos += counter_len
        frame_data_pos = frame_end
    return {"frames": frames, "key_id": key_id}


# ── Public dispatchers ─────────────────────────────────────────────────────

def decode_init_segment(
    data: bytearray,
    *,
    use_mp4_wrapper: bool,
    format_id: int,
) -> tuple[bytes, dict]:
    """
    Decode the init segment (segment 0).

    In wrapper mode returns the entire block unchanged (the fMP4
    container's headers must precede the media). In non-wrapper mode
    returns just the FLAC initial_data_raw from the UUID box.

    Also returns the parsed init metadata dict for callers that want
    key_id validation or sample_rate/bits_per_depth inspection.
    """
    init_info = None
    for start, size, box_type in iter_mp4_boxes(data):
        if (box_type == b"uuid" and size >= 28
                and bytes(data[start + 8:start + 24]) == INIT_UUID):
            init_info = _parse_init_uuid_box(
                data, start,
                use_mp4_wrapper=use_mp4_wrapper, format_id=format_id,
            )
            break
    if init_info is None:
        raise ValueError("Cannot find Qobuz initialization UUID box")
    if use_mp4_wrapper:
        return bytes(data), init_info
    return init_info["initial_data_raw"], init_info


def decode_media_segment(
    data: bytearray,
    *,
    key_id: str,
    media_key: bytes,
    use_mp4_wrapper: bool,
) -> tuple[bytes, dict]:
    """
    Decode a media segment (segment 1..n_segments).

    In wrapper mode returns the entire block with the mdat frames
    decrypted in place. In non-wrapper mode returns only the decrypted
    mdat payload — the container overhead (styp, uuid, moof) is not
    written to the output.
    """
    segment_info = None
    mdat = None
    for start, size, box_type in iter_mp4_boxes(data):
        if (segment_info is None and box_type == b"uuid" and size >= 28
                and bytes(data[start + 8:start + 24]) == SEGMENT_UUID):
            segment_info = _decrypt_segment_uuid_box(
                data, start, key_id=key_id, media_key=media_key,
            )
        elif box_type == b"mdat" and mdat is None:
            mdat = (start, size)

    if segment_info is None:
        raise ValueError("Cannot find Qobuz segment UUID box")
    if use_mp4_wrapper:
        return bytes(data), segment_info
    if mdat is None:
        raise ValueError("Cannot find mdat box in non-wrapper segment block")
    start, size = mdat
    return bytes(data[start + 8:start + size]), segment_info


def make_decrypt_fn(
    manifest: StreamV2Manifest,
    *,
    session_infos: str,
    app_secret_hex: str,
    use_mp4_wrapper: bool = False,
):
    """
    Build a closure that decrypts a segment given its index and raw bytes.

    The closure holds the derived session key and media key. Key
    derivation happens once here, not per segment — HKDF and CBC
    unwrap are cheap but pointless to repeat 70 times.

    Validates the manifest's key_id against the init segment's
    embedded key_id on first use (segment 0). Mismatch raises; this is
    the strongest early check that the session key is correct.
    """
    session_key = derive_session_key(
        session_infos, bytes.fromhex(app_secret_hex)
    )
    media_key = unwrap_media_key(manifest.key_field, session_key)
    expected_key_id = manifest.key_id.replace("-", "").lower()

    def decrypt(segment_index: int, raw: bytes) -> bytes:
        block = bytearray(raw)
        if segment_index == 0:
            out, init_info = decode_init_segment(
                block,
                use_mp4_wrapper=use_mp4_wrapper,
                format_id=manifest.format_id,
            )
            actual = init_info["key_id"].lower()
            if actual != expected_key_id:
                raise ValueError(
                    f"Init-segment key_id {actual!r} does not match "
                    f"manifest key_id {expected_key_id!r} — "
                    "session key is wrong or manifest is stale"
                )
            return out
        out, _ = decode_media_segment(
            block,
            key_id=expected_key_id,
            media_key=media_key,
            use_mp4_wrapper=use_mp4_wrapper,
        )
        return out

    return decrypt
