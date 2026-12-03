#!/usr/bin/env python3
"""
qobuz_stream_test.py — standalone reference for Qobuz's new segmented
streaming API (2026-12).

Purpose
───────
Understand and validate the wire model observed in captures from
tools/qobuz-api-recon.user.js:

    user/login  →  user_auth_token
    qws/createToken  →  jwt_qws{ jwt, endpoint, exp }
    session/start (signed)  →  session_id
    file/url (signed)  →  { url_template, n_segments, key, key_id, blob }
    [CDN] block 0..n_segments  →  UUID parsing  →  frame decryption  →  output

The pieces are written to be liftable into Kabooz:

    path_to_signing_leaf()   →  kabooz/client.py (_canonical_signature_string)
    sign_canonical()         →  kabooz/client.py (same)
    QobuzStreamClient        →  kabooz/client.py (methods to add)
    Manifest                 →  kabooz/models/stream.py (new)
    SegmentedStreamFetcher   →  kabooz/download/segments.py (new)

Usage
─────
Set credentials once via env vars:

    export QOBUZ_APP_ID=...
    export QOBUZ_APP_SECRET=...
    export QOBUZ_TOKEN=...          # user_auth_token
    export QOBUZ_USER_ID=...        # optional

Then use subcommands to test one step at a time:

    python tools/qobuz_stream_test.py login
    python tools/qobuz_stream_test.py token
    python tools/qobuz_stream_test.py token --json
    python tools/qobuz_stream_test.py session --profile default
    python tools/qobuz_stream_test.py url 424049381 --json
    python tools/qobuz_stream_test.py fetch 424049381 --out /tmp/q
    python tools/qobuz_stream_test.py test-signing        # known-good check

If a signature rejects with 400 "Invalid Request Signature", try:

    python tools/qobuz_stream_test.py url 424049381 \
        --sig-leaf trackgetFileUrl                      # legacy name
    python tools/qobuz_stream_test.py url 424049381 \
        --sig-leaf fileurl                              # own name

If a signature form works, pin it in kabooz/client.py.

What is observed vs. inferred
─────────────────────────────
OBSERVED (from tools/qobuz-api-recon.user.js):
  Endpoints, methods, param names, response field names,
  which endpoints are signed, session-bootstrap order.

INFERRED (this script guesses; flags let you override):
  Exact canonical-string form for new endpoints.
  Whether the CDN requires the jwt_qws bearer token.
  Whether this manifest's mime_type implies MP4-wrapper output; use
  --mp4-wrapper / --no-mp4-wrapper to override the inference.

CONFIRMED FROM THE 8.3.0-b029 PLAYER BUNDLE:
  Session HKDF, qbz-1 AES-CBC media-key unwrap, UUID box layouts,
  frame-level AES-CTR (counter length 64), and block numbering.

Not tested in this script (out of scope):
  WebSocket / gRPC traffic from jwt_qws.endpoint.
  Report-streaming event schema (best-effort payload only).
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import base64
import datetime
import hashlib
import json
import os
import sys
import time
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import httpx


# ═══════════════════════════════════════════════════════════════════
# Signing
# ═══════════════════════════════════════════════════════════════════

BASE_PATH_MARKER = "/api.json/0.2/"


def path_to_signing_leaf(path: str) -> str:
    """
    'https://www.qobuz.com/api.json/0.2/track/getFileUrl' → 'trackgetFileUrl'

    Case is preserved — qobuz-dl does not lowercase. Kabooz's existing
    _canonical_signature_string produces the same string for the legacy
    /track/getFileUrl endpoint (verified against live API in DEVLOG
    2026-11-04).

    For new endpoints:
      /api.json/0.2/file/url        → 'fileurl'
      /api.json/0.2/session/start   → 'sessionstart'
      /api.json/0.2/user/tracking   → 'usertracking'
    """
    p = path
    if BASE_PATH_MARKER in p:
        p = p.split(BASE_PATH_MARKER, 1)[1]
    return p.replace("/", "")


def sign_canonical(
    path: str,
    params: dict[str, str],
    secret: str,
    *,
    override_leaf: Optional[str] = None,
    include_token: bool = False,
    token: str = "",
) -> tuple[str, str]:
    """
    Return (canonical_string, md5_hex).

    Canonical = <leaf> + <sorted_kv> + <request_ts>
    Signature = md5(canonical + secret)

    <sorted_kv> is 'k1v1k2v2...' for params sorted alphabetically,
    EXCLUDING request_ts / request_sig / app_id / user_auth_token.
    request_ts is appended last, not sorted.

    override_leaf: force a specific leaf, e.g. 'trackgetFileUrl' when
    testing whether /file/url still signs under the old endpoint name.

    include_token: some clients include user_auth_token in sorted_kv.
    """
    ts = params.get("request_ts", "")
    exclude = {"request_ts", "request_sig", "app_id", "user_auth_token"}
    items = sorted(
        (k.lower(), str(v))
        for k, v in params.items()
        if k not in exclude
    )
    if include_token and token:
        items = sorted(items + [("user_auth_token", token)])
    kv = "".join(f"{k}{v}" for k, v in items)
    leaf = override_leaf or path_to_signing_leaf(path)
    canonical = f"{leaf}{kv}{ts}"
    sig = hashlib.md5((canonical + secret).encode()).hexdigest()
    return canonical, sig


# ═══════════════════════════════════════════════════════════════════
# Credentials
# ═══════════════════════════════════════════════════════════════════

@dataclass
class Credentials:
    app_id: str
    app_secret: str
    user_auth_token: str
    user_id: str = ""

    @classmethod
    def from_env(cls) -> "Credentials":
        try:
            return cls(
                app_id=os.environ["QOBUZ_APP_ID"],
                app_secret=os.environ["QOBUZ_APP_SECRET"],
                user_auth_token=os.environ["QOBUZ_TOKEN"],
                user_id=os.environ.get("QOBUZ_USER_ID", ""),
            )
        except KeyError as e:
            raise SystemExit(
                f"Missing env var: {e}. Required: QOBUZ_APP_ID, "
                f"QOBUZ_APP_SECRET, QOBUZ_TOKEN. Optional: QOBUZ_USER_ID."
            )


# ═══════════════════════════════════════════════════════════════════
# API client
# ═══════════════════════════════════════════════════════════════════

class QobuzStreamClient:
    """
    Reference client for the new streaming path. Would grow methods on
    kabooz/client.py equivalents.
    """

    BASE = "https://www.qobuz.com/api.json/0.2"

    def __init__(self, creds: Credentials, sig_leaf_override: Optional[str] = None,
                 debug: bool = False):
        self.creds = creds
        self.sig_leaf_override = sig_leaf_override
        self.debug = debug
        self.http = httpx.Client(
            timeout=httpx.Timeout(30.0, connect=10.0),
            headers={"User-Agent": "kabooz-stream-test/0.1"},
        )
        # State populated by bootstrap methods
        self.jwt_qws: Optional[dict] = None
        self.session: Optional[dict] = None

    def _log(self, *a) -> None:
        if self.debug:
            print("[debug]", *a, file=sys.stderr)

    def _signed(self, path: str, params: dict[str, str],
                override_sig: Optional[str] = None) -> dict[str, str]:
        p = dict(params)
        p["request_ts"] = str(int(time.time()))
        if override_sig:
            p["request_sig"] = override_sig
        else:
            canonical, sig = sign_canonical(
                path, p, self.creds.app_secret,
                override_leaf=self.sig_leaf_override,
            )
            self._log(f"signed {path} canonical={canonical!r} sig={sig}")
            p["request_sig"] = sig
        return p

    def _raise_with_body(self, r: httpx.Response) -> None:
        if r.is_error:
            body = r.text[:500]
            print(f"HTTP {r.status_code}: {body}", file=sys.stderr)
            r.raise_for_status()

    # ─── auth ──────────────────────────────────────────────────────

    def get_user(self) -> dict:
        r = self.http.get(
            f"{self.BASE}/user/get",
            params={
                "app_id": self.creds.app_id,
                "user_auth_token": self.creds.user_auth_token,
                **({"user_id": self.creds.user_id}
                   if self.creds.user_id else {}),
            },
        )
        self._raise_with_body(r)
        return r.json()

    # ─── session bootstrap ─────────────────────────────────────────

    def create_token(self, jwt: Optional[str] = None) -> dict:
        """
        POST /qws/createToken

        Inferred: `jwt` is the user_auth_token (renamed for the new
        service). Override via --jwt if a fresh JWT is needed.
        """
        body_jwt = jwt or self.creds.user_auth_token
        r = self.http.post(
            f"{self.BASE}/qws/createToken",
            params={"app_id": self.creds.app_id},
            data={"jwt": body_jwt},
        )
        self._raise_with_body(r)
        resp = r.json()
        self.jwt_qws = resp.get("jwt_qws")
        return resp

    def start_session(self, profile: str = "default",
                      override_sig: Optional[str] = None) -> dict:
        """
        POST /session/start — SIGNED (body).

        The inspected player calls postSession("start", {profile: "qbz-1"}).
        """
        signed = self._signed("/session/start",
                              {"profile": profile}, override_sig)
        r = self.http.post(
            f"{self.BASE}/session/start",
            params={
                "app_id": self.creds.app_id,
                "user_auth_token": self.creds.user_auth_token,
            },
            data=signed,
        )
        self._raise_with_body(r)
        resp = r.json()
        self.session = resp
        return resp

    # ─── stream resolution ─────────────────────────────────────────

    def get_file_url(self, track_id: str, format_id: int = 7,
                     intent: str = "stream",
                     session_id: Optional[str] = None,
                     override_sig: Optional[str] = None) -> dict:
        """
        GET /file/url — SIGNED (query).

        Response carries url_template / n_segments / key / key_id /
        blob. See Manifest.from_response for parsed form.
        """
        signed = self._signed(
            "/file/url",
            {
                "track_id": str(track_id),
                "format_id": str(format_id),
                "intent": intent,
            },
            override_sig,
        )
        query = {
            "app_id": self.creds.app_id,
            "user_auth_token": self.creds.user_auth_token,
            **signed,
        }
        headers = {}
        if session_id:
            headers["X-Session-Id"] = session_id
        r = self.http.get(f"{self.BASE}/file/url", params=query, headers=headers)
        self._raise_with_body(r)
        return r.json()

    # ─── reporting ─────────────────────────────────────────────────

    def report_streaming_start(self, track_id: str,
                               trans_uid: str = "") -> dict:
        """
        POST /track/reportStreamingStart — best-effort payload.

        The exact event schema is not in the recon (only the outer
        `events` string). Fires and forgets; failure is not fatal.
        """
        event = {
            "track_id": int(track_id),
            "trans_uid": trans_uid,
            "timestamp": _iso_now(),
        }
        r = self.http.post(
            f"{self.BASE}/track/reportStreamingStart",
            params={
                "app_id": self.creds.app_id,
                "user_auth_token": self.creds.user_auth_token,
            },
            data={"events": json.dumps([event])},
        )
        self._raise_with_body(r)
        return r.json()


# ═══════════════════════════════════════════════════════════════════
# Manifest + segmented fetch
# ═══════════════════════════════════════════════════════════════════

@dataclass
class Manifest:
    track_id: int
    format_id: int
    mime_type: str
    url_template: str
    n_segments: int
    key_b64: Optional[str] = None
    key_id: Optional[str] = None
    blob_b64: Optional[str] = None
    restrictions: list[str] = field(default_factory=list)
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_response(cls, resp: dict) -> "Manifest":
        return cls(
            track_id=int(resp["track_id"]),
            format_id=int(resp["format_id"]),
            mime_type=resp.get("mime_type", "application/octet-stream"),
            url_template=resp["url_template"],
            n_segments=int(resp["n_segments"]),
            key_b64=resp.get("key"),
            key_id=resp.get("key_id"),
            blob_b64=resp.get("blob"),
            restrictions=[r.get("code", "") for r in resp.get("restrictions", [])],
            raw=resp,
        )


# ═══════════════════════════════════════════════════════════════════
# Session key, wrapped media key, and Qobuz UUID-box decoding
# ═══════════════════════════════════════════════════════════════════

INIT_UUID = bytes.fromhex("c7c75df0fdd951e98fc22971e4acf8d2")
SEGMENT_UUID = bytes.fromhex("3b42129256f35f75923663b69a1f52b2")


def _crypto_primitives():
    try:
        from cryptography.hazmat.primitives import hashes, padding
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    except ImportError as exc:
        raise RuntimeError(
            "The 'cryptography' package is required for session derivation "
            "and frame decryption. On Termux, install python-cryptography."
        ) from exc
    return hashes, padding, Cipher, algorithms, modes, HKDF


def b64url_decode(value: str) -> bytes:
    value = value.replace("-", "+").replace("_", "/")
    value += "=" * (-len(value) % 4)
    try:
        return base64.b64decode(value, validate=True)
    except Exception as exc:
        raise ValueError("Invalid base64url value in Qobuz key/session data") from exc


def derive_session_key(infos: str, ikm: bytes) -> bytes:
    """Mirror extractSession(): HKDF-SHA256, salt=infos[0], info=infos[1]."""
    if len(ikm) != 16:
        raise ValueError(f"Expected 16-byte IKM; received {len(ikm)} bytes")
    parts = infos.split(".")
    if len(parts) < 2:
        raise ValueError("Session infos must contain at least two dot-separated fields")
    salt, info = b64url_decode(parts[0]), b64url_decode(parts[1])
    hashes, _, _, _, _, HKDF = _crypto_primitives()
    return HKDF(algorithm=hashes.SHA256(), length=16, salt=salt, info=info).derive(ikm)


def unwrap_media_key(key_field: str, session_key: bytes) -> bytes:
    """Unwrap qbz-1.<wrapped-key>.<iv> as WebCrypto AES-CBC unwrapKey does."""
    parts = key_field.split(".")
    if len(parts) != 3 or parts[0] != "qbz-1":
        raise ValueError("Unsupported manifest key format; expected qbz-1.<wrapped>.<iv>")
    wrapped, iv = b64url_decode(parts[1]), b64url_decode(parts[2])
    if len(session_key) != 16 or len(iv) != 16 or not wrapped or len(wrapped) % 16:
        raise ValueError("Invalid AES-CBC wrapped-key, IV, or session-key length")
    _, padding, Cipher, algorithms, modes, _ = _crypto_primitives()
    decryptor = Cipher(algorithms.AES(session_key), modes.CBC(iv)).decryptor()
    padded = decryptor.update(wrapped) + decryptor.finalize()
    try:
        unpadder = padding.PKCS7(128).unpadder()
        raw_key = unpadder.update(padded) + unpadder.finalize()
    except ValueError as exc:
        raise ValueError("Manifest media-key unwrap failed PKCS#7 validation") from exc
    if len(raw_key) not in (16, 24, 32):
        raise ValueError(f"Unwrapped AES key has invalid length: {len(raw_key)}")
    return raw_key


def aes_ctr_64(key: bytes, counter: bytes, data: bytes) -> bytes:
    """AES-CTR with WebCrypto's length=64 (increment only low 64 bits)."""
    if len(counter) != 16:
        raise ValueError("AES-CTR counter must be exactly 16 bytes")
    if len(key) not in (16, 24, 32):
        raise ValueError("AES key must be 16, 24, or 32 bytes")
    if not data:
        return b""
    _, _, Cipher, algorithms, modes, _ = _crypto_primitives()
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    ctr = bytearray(counter)
    out = bytearray(len(data))
    for offset in range(0, len(data), 16):
        stream = encryptor.update(bytes(ctr))
        chunk = data[offset:offset + 16]
        out[offset:offset + len(chunk)] = bytes(a ^ b for a, b in zip(chunk, stream))
        value = (int.from_bytes(ctr[8:], "big") + 1) & 0xFFFFFFFFFFFFFFFF
        ctr[8:] = value.to_bytes(8, "big")
    encryptor.finalize()
    return bytes(out)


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
    """Yield (start, size, type) for the 32-bit boxes used by the web parser."""
    offset = 0
    while offset < len(data):
        if len(data) - offset < 8:
            raise ValueError(f"Trailing {len(data) - offset} bytes after final MP4 box")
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


def parse_init_uuid_box(
    data: bytes | bytearray,
    box_start: int,
    *,
    use_mp4_wrapper: bool,
    format_id: int,
) -> dict:
    """Parse the field layout in module 95893's init UUID handler."""
    pos = box_start + 28
    track_id = _u32(data, pos); pos += 4
    file_id = _u32(data, pos); pos += 4
    sample_rate = _u32(data, pos); pos += 4
    bits_per_sample = data[pos]; pos += 1
    channels_count = data[pos]; pos += 3  # JS readUInt8(), then advances by 3 total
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
    # The browser's Buffer.toString("hex", start, end) converts these raw
    # key-id bytes into a lowercase hexadecimal identifier.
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


def decrypt_segment_uuid_box(
    data: bytearray,
    box_start: int,
    *,
    key_id: str,
    media_key: bytes,
) -> dict:
    """Decrypt non-zero-flag frames using module 95893 + 78873 semantics."""
    data_start_delta = _u32(data, box_start + 28)
    counter_len = data[box_start + 32]
    frame_count = _uint_be(data, box_start + 33, 3)
    if counter_len > 16:
        raise ValueError(f"Segment counter length {counter_len} exceeds 16 bytes")
    frame_data_pos = box_start + data_start_delta
    table_pos = box_start + 36
    frames = []
    for frame_index in range(frame_count):
        frame_len = _u32(data, table_pos)
        table_pos += 6  # bundle skips two bytes between length and flags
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


def decode_init_block(
    data: bytearray,
    *,
    use_mp4_wrapper: bool,
    format_id: int,
) -> tuple[bytes, dict]:
    boxes = list(iter_mp4_boxes(data))
    init_info = None
    for start, size, box_type in boxes:
        if box_type == b"uuid" and size >= 28 and bytes(data[start + 8:start + 24]) == INIT_UUID:
            init_info = parse_init_uuid_box(
                data, start, use_mp4_wrapper=use_mp4_wrapper, format_id=format_id
            )
            break
    if init_info is None:
        raise ValueError("Cannot find Qobuz initialization UUID box")
    return (bytes(data) if use_mp4_wrapper else init_info["initial_data_raw"]), init_info


def decode_media_block(
    data: bytearray,
    *,
    key_id: str,
    media_key: bytes,
    use_mp4_wrapper: bool,
) -> tuple[bytes, dict]:
    boxes = list(iter_mp4_boxes(data))
    segment_info = None
    mdat = None
    for start, size, box_type in boxes:
        if (segment_info is None and box_type == b"uuid" and size >= 28
                and bytes(data[start + 8:start + 24]) == SEGMENT_UUID):
            segment_info = decrypt_segment_uuid_box(
                data, start, key_id=key_id, media_key=media_key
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


class SegmentedStreamFetcher:
    """
    Expand url_template and fetch initialization + media blocks.

    The placeholder syntax in url_template is inferred. Detection tries
    common forms against the template; if none produce an http(s) URL,
    the template is printed and --template-hint must be given.
    """

    PLACEHOLDER_CANDIDATES = [
        "$SEGMENT$",           # observed Qobuz qbz-1 manifest (2026-12)
        "{n}", "{segment}", "{i}", "{index}", "{seg}", "{part}",
        "{0}", "{}", "{{n}}", "$n", "__N__", "%d",
    ]

    def __init__(self, manifest: Manifest,
                 http: Optional[httpx.Client] = None,
                 cdn_headers: Optional[dict] = None,
                 debug: bool = False):
        self.m = manifest
        self.http = http or httpx.Client(timeout=60.0)
        self.cdn_headers = cdn_headers or {}
        self.debug = debug

    def _log(self, *a) -> None:
        if self.debug:
            print("[debug]", *a, file=sys.stderr)

    def detect_placeholder(self, override: Optional[str] = None) -> str:
        if override:
            return override
        for ph in self.PLACEHOLDER_CANDIDATES:
            if ph not in self.m.url_template:
                continue
            probe = self.segment_url_with(0, ph)
            if probe.startswith(("http://", "https://")):
                self._log(f"detected placeholder {ph!r}")
                return ph
        raise RuntimeError(
            "No known placeholder matched url_template.\n"
            f"  Actual value: {self.m.url_template!r}\n"
            "  Try --template-hint with the correct form "
            "(e.g. --template-hint '{n}')."
        )

    def segment_url_with(self, i: int, placeholder: str) -> str:
        if placeholder == "%d":
            try:
                return self.m.url_template % i
            except TypeError:
                return self.m.url_template
        return self.m.url_template.replace(placeholder, str(i))

    def segment_url(self, i: int, placeholder: Optional[str] = None) -> str:
        return self.segment_url_with(i, placeholder or self.detect_placeholder())

    def fetch_segments(
        self,
        out_dir: Path,
        placeholder: Optional[str] = None,
        *,
        workers: int = 4,
    ) -> list[Path]:
        """Fetch blocks concurrently, returning paths in block-index order.

        Existing non-empty block files are treated as cache hits. Downloads
        are written to per-worker temporary files and atomically renamed only
        after the response completes, so an interrupted transfer cannot leave
        a partial file that looks like a completed cache entry.
        """
        if workers < 1:
            raise ValueError("workers must be at least 1")

        out_dir.mkdir(parents=True, exist_ok=True)
        count = self.m.n_segments + 1
        results: list[Optional[Path]] = [None] * count

        def fetch_one(i: int) -> tuple[int, Path, bool]:
            dest = out_dir / f"seg_{i:03d}"

            if dest.exists() and dest.stat().st_size > 0:
                return i, dest, True

            url = self.segment_url(i, placeholder)
            # Do not print the signed CDN URL: it may contain access-bearing
            # query parameters.
            self._log(f"requesting CDN block {i}")

            tmp = dest.with_name(
                f"{dest.name}.part-{os.getpid()}-{__import__('threading').get_ident()}"
            )
            try:
                with self.http.stream(
                    "GET", url, headers=self.cdn_headers
                ) as r:
                    r.raise_for_status()
                    with tmp.open("wb") as f:
                        for chunk in r.iter_bytes(chunk_size=65536):
                            f.write(chunk)

                size = tmp.stat().st_size
                if size == 0:
                    raise RuntimeError(f"CDN returned an empty block {i}")

                os.replace(tmp, dest)
                return i, dest, False
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise

        print(
            f"  fetching {count} blocks with {workers} worker(s)",
            file=sys.stderr,
        )

        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(fetch_one, i): i
                for i in range(count)
            }
            for future in as_completed(futures):
                i, path, cached = future.result()
                results[i] = path
                if cached:
                    status = f"cached ({path.stat().st_size} bytes)"
                else:
                    status = f"{path.stat().st_size:>12} bytes"
                print(
                    f"  segment {i:03d}: {status}",
                    file=sys.stderr,
                )

        # Preserve the exact order expected by assemble(), independent of
        # network completion order.
        if any(path is None for path in results):
            raise RuntimeError("Internal error: one or more blocks were not fetched")
        return [path for path in results if path is not None]

    def assemble(
        self,
        segment_paths: list[Path],
        out_path: Path,
        *,
        session_infos: Optional[str] = None,
        ikm: Optional[bytes] = None,
        use_mp4_wrapper: bool = False,
        format_id: Optional[int] = None,
        try_decrypt: bool = True,
    ) -> dict:
        """Decode block 0 (init) and blocks 1..N using the bundle's format.

        With ``use_mp4_wrapper`` true, the complete MP4 blocks are retained.
        Otherwise, the init UUID's initial_data_raw and each mdat payload are
        concatenated, matching module 5713's non-wrapper path.
        """
        if not segment_paths:
            raise ValueError("No segment files supplied")
        ordered = sorted(segment_paths, key=lambda p: int(p.stem.split("_")[-1]))
        indices = [int(p.stem.split("_")[-1]) for p in ordered]
        if indices != list(range(len(ordered))):
            raise ValueError(f"Expected contiguous blocks starting at 0; got {indices}")

        if not try_decrypt:
            total = 0
            with out_path.open("wb") as dst:
                for path in ordered:
                    data = path.read_bytes()
                    dst.write(data)
                    total += len(data)
            return {
                "raw_size": total,
                "decrypted": False,
                "method": "raw block concatenation (decryption disabled)",
                "out_path": str(out_path),
            }

        if not session_infos:
            raise ValueError(
                "Session 'infos' is required for decryption. Run fetch with "
                "bootstrap enabled or provide --session-file."
            )
        if not ikm:
            raise ValueError("A 16-byte IKM is required (QOBUZ_APP_SECRET)")
        if not self.m.key_b64:
            raise ValueError("Manifest has no wrapped media key")
        if not self.m.key_id:
            raise ValueError("Manifest has no key_id")

        session_key = derive_session_key(session_infos, ikm)
        media_key = unwrap_media_key(self.m.key_b64, session_key)
        normalized_key_id = self.m.key_id.replace("-", "").lower()

        total_in = 0
        total_out = 0
        init_info = None
        with out_path.open("wb") as dst:
            for block_id, path in enumerate(ordered):
                block = bytearray(path.read_bytes())
                total_in += len(block)
                if block_id == 0:
                    decoded, init_info = decode_init_block(
                        block,
                        use_mp4_wrapper=use_mp4_wrapper,
                        format_id=(self.m.format_id if format_id is None else format_id),
                    )
                    if init_info["key_id"].lower() != normalized_key_id:
                        raise ValueError(
                            "Init-box key_id does not match manifest key_id "
                            f"({init_info['key_id']} != {normalized_key_id})"
                        )
                else:
                    decoded, _ = decode_media_block(
                        block,
                        key_id=normalized_key_id,
                        media_key=media_key,
                        use_mp4_wrapper=use_mp4_wrapper,
                    )
                dst.write(decoded)
                total_out += len(decoded)

        with out_path.open("rb") as f:
            head = f.read(16)
        detected_flac = head[:4] == b"fLaC"
        detected_mp4 = len(head) >= 8 and head[4:8] == b"ftyp"
        return {
            "raw_size": total_in,
            "output_size": total_out,
            "decrypted": True,
            "method": "AES-CBC key unwrap + AES-CTR-64 frame decryption",
            "use_mp4_wrapper": use_mp4_wrapper,
            "detected_flac": detected_flac,
            "detected_mp4": detected_mp4,
            "init": init_info,
            "out_path": str(out_path),
        }


# ═══════════════════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════════════════

def _iso_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc)\
        .replace(microsecond=0).isoformat()


def _entropy_hint(data: bytes) -> str:
    if len(data) < 16:
        return "too short to judge"
    magic = data[:4]
    if magic == b"fLaC":
        return "FLAC (plain)"
    if magic == b"OggS":
        return "Ogg (plain)"
    if magic[:3] == b"ID3":
        return "MP3/ID3 (plain)"
    if magic[:2] in (b"\xff\xfb", b"\xff\xf3"):
        return "MP3 (plain)"
    sample = data[:256]
    unique = len(set(sample))
    if unique > 200:
        return f"high-entropy ({unique}/256 unique bytes) — likely encrypted"
    return f"low-entropy ({unique}/256 unique bytes) — unknown format"


# ═══════════════════════════════════════════════════════════════════
# Subcommand handlers
# ═══════════════════════════════════════════════════════════════════

def cmd_login(c: QobuzStreamClient, args) -> int:
    user = c.get_user()
    print(f"✓ token valid — user {user.get('id')} ({user.get('login')})")
    print(f"  display_name: {user.get('display_name')}")
    print(f"  country:      {user.get('country_code')}")
    return 0


def cmd_token(c: QobuzStreamClient, args) -> int:
    resp = c.create_token(jwt=args.jwt)
    jq = resp.get("jwt_qws") or {}
    print("✓ jwt_qws:")
    print(f"  exp:      {jq.get('exp')}")
    print(f"  endpoint: {jq.get('endpoint')}")
    jwt = jq.get("jwt", "")
    print(f"  jwt:      {jwt[:40]}… ({len(jwt)} chars)")
    if args.json:
        print(json.dumps(resp, indent=2))
    return 0


def cmd_session(c: QobuzStreamClient, args) -> int:
    resp = c.start_session(profile=args.profile,
                           override_sig=args.sig)
    print("✓ session:")
    print(f"  session_id: {resp.get('session_id')}")
    print(f"  profile:    {resp.get('profile')}")
    print(f"  expires_at: {resp.get('expires_at')}")
    if args.json:
        print(json.dumps(resp, indent=2))
    return 0


def cmd_url(c: QobuzStreamClient, args) -> int:
    resp = c.get_file_url(
        args.track_id, format_id=args.format_id, intent=args.intent,
        session_id=args.session_id, override_sig=args.sig,
    )
    if args.json:
        print(json.dumps(resp, indent=2))
    else:
        m = Manifest.from_response(resp)
        print(f"track_id:     {m.track_id}")
        print(f"format_id:    {m.format_id}")
        print(f"mime_type:    {m.mime_type}")
        print(f"n_segments:   {m.n_segments}")
        print(f"url_template: {m.url_template}")
        print(f"key present:  {'yes' if m.key_b64 else 'no'}")
        print(f"key_id:       {m.key_id}")
        print(f"blob present: {'yes' if m.blob_b64 else 'no'}")
        print(f"restrictions: {m.restrictions}")
    if args.out:
        Path(args.out).write_text(json.dumps(resp, indent=2))
        print(f"wrote {args.out}", file=sys.stderr)
    return 0


def cmd_fetch(c: QobuzStreamClient, args) -> int:
    out_dir = Path(args.out or f"./qobuz-stream-{args.track_id}")
    out_dir.mkdir(parents=True, exist_ok=True)

    jwt_for_cdn = args.jwt
    session_id = args.session_id
    session_infos = None
    session_record = None

    if args.bootstrap:
        print("[boot] createToken…", file=sys.stderr)
        try:
            tok = c.create_token()
            jwt_for_cdn = (tok.get("jwt_qws") or {}).get("jwt") or jwt_for_cdn
            print(f"       jwt_qws.endpoint: "
                  f"{(tok.get('jwt_qws') or {}).get('endpoint')}",
                  file=sys.stderr)
        except httpx.HTTPStatusError as e:
            print(f"       ⚠ createToken failed ({e.response.status_code}); "
                  f"continuing without JWT", file=sys.stderr)

        print("[boot] session/start…", file=sys.stderr)
        try:
            session_record = c.start_session(profile=args.profile)
            session_id = session_record.get("session_id")
            session_infos = session_record.get("infos")
            print(f"       session_id: {session_id}", file=sys.stderr)
            if session_infos:
                (out_dir / "session.json").write_text(json.dumps({
                    "session_id": session_id,
                    "infos": session_infos,
                    "expires_at": session_record.get("expires_at"),
                }, indent=2))
        except httpx.HTTPStatusError as e:
            print(f"       ⚠ session/start failed "
                  f"({e.response.status_code}); continuing without session",
                  file=sys.stderr)
    elif args.session_file:
        session_record = json.loads(Path(args.session_file).read_text())
        session_id = session_id or session_record.get("session_id")
        session_infos = session_record.get("infos")

    if not args.no_decrypt and not session_infos:
        raise RuntimeError(
            "No session infos available for decryption. Use normal bootstrap "
            "or pass --session-file pointing to a saved session.json."
        )

    print(f"[1/4] file/url for track {args.track_id}…", file=sys.stderr)
    resp = c.get_file_url(
        args.track_id, format_id=args.format_id, intent=args.intent,
        session_id=session_id, override_sig=args.sig,
    )
    m = Manifest.from_response(resp)
    print(f"       segments={m.n_segments} blocks={m.n_segments + 1} "
          f"mime={m.mime_type} restrictions={m.restrictions}", file=sys.stderr)
    (out_dir / "manifest.json").write_text(json.dumps(resp, indent=2))

    cdn_headers = {"Authorization": f"Bearer {jwt_for_cdn}"} if jwt_for_cdn else {}
    fetcher = SegmentedStreamFetcher(m, http=c.http,
                                     cdn_headers=cdn_headers,
                                     debug=args.debug)
    print("[2/4] fetching initialization + media blocks…", file=sys.stderr)
    try:
        seg_paths = fetcher.fetch_segments(
            out_dir / "segments",
            placeholder=args.template_hint,
            workers=args.workers,
        )
    except RuntimeError as e:
        print(f"       ✗ {e}", file=sys.stderr)
        print(f"       manifest saved to {out_dir / 'manifest.json'}",
              file=sys.stderr)
        return 1

    print("[3/4] decoding and assembling…", file=sys.stderr)
    mt = m.mime_type.lower()
    use_mp4_wrapper = args.mp4_wrapper
    if use_mp4_wrapper is None:
        use_mp4_wrapper = "mp4" in mt
    if use_mp4_wrapper:
        ext = ".m4a"
    elif "flac" in mt:
        ext = ".flac"
    elif "mpeg" in mt or "mp3" in mt:
        ext = ".mp3"
    elif "ogg" in mt:
        ext = ".ogg"
    else:
        ext = ".bin"
    out_file = out_dir / f"track_{args.track_id}{ext}"
    status = fetcher.assemble(
        seg_paths,
        out_file,
        session_infos=session_infos,
        ikm=bytes.fromhex(c.creds.app_secret),
        use_mp4_wrapper=use_mp4_wrapper,
        format_id=m.format_id,
        try_decrypt=not args.no_decrypt,
    )
    for k in ("raw_size", "output_size", "decrypted", "method",
              "use_mp4_wrapper", "detected_flac", "detected_mp4"):
        if k in status:
            print(f"       {k}: {status[k]}", file=sys.stderr)

    print("[4/4] input block count and output:", file=sys.stderr)
    print(f"       blocks: {len(seg_paths)}", file=sys.stderr)
    if status.get("decrypted"):
        print(f"✓ {out_file} ({status['output_size']} bytes)")
    else:
        print(f"⚠ raw block concatenation saved to {out_file}")
    return 0


def cmd_report(c: QobuzStreamClient, args) -> int:
    resp = c.report_streaming_start(args.track_id,
                                    trans_uid=args.trans_uid or "")
    print(json.dumps(resp, indent=2))
    return 0


def cmd_test_signing(c: QobuzStreamClient, args) -> int:
    """
    Print the canonical string and sig for a known-good /track/getFileUrl
    case, for comparison against Kabooz's own output (which is locked
    against qobuz-dl per DEVLOG 2026-11-04).

    There is no live call here; this is a deterministic identity check
    that the signing helper is correct before trusting it on new
    endpoints.
    """
    sample_params = {
        "format_id": "7",
        "intent": "stream",
        "track_id": "424049381",
        "request_ts": "1700000000",
    }
    canonical, sig = sign_canonical(
        "/api.json/0.2/track/getFileUrl",
        sample_params,
        "test-secret-do-not-use-in-prod",
    )
    print(f"path:       /api.json/0.2/track/getFileUrl")
    print(f"params:     {sample_params}")
    print(f"canonical:  {canonical!r}")
    print(f"md5:        {sig}")
    print()
    print("Expected canonical shape (from qobuz-dl):")
    print("  'trackgetFileUrlformat_id7intentstreamtrack_id4240493811700000000'")
    print()
    print("If canonical matches the expected shape, sign_canonical() "
          "is identical in behaviour to Kabooz's _canonical_signature_string.")
    return 0


# ═══════════════════════════════════════════════════════════════════
# CLI
# ═══════════════════════════════════════════════════════════════════

def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(
        prog="qobuz_stream_test",
        description="Dev-test harness for Qobuz's new segmented streaming "
                    "API. See docs/api-notes.md.",
    )
    p.add_argument("--sig-leaf", default=None,
                   help="override the leaf used in canonical string "
                        "(e.g. 'trackgetFileUrl' if /file/url still uses "
                        "the legacy name)")
    p.add_argument("--debug", action="store_true")

    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("login", help="verify token via /user/get")

    sp = sub.add_parser("token", help="POST /qws/createToken")
    sp.add_argument("--jwt", default=None,
                    help="override jwt (default: user_auth_token)")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("session", help="POST /session/start (signed)")
    sp.add_argument("--profile", default="qbz-1",
                    help="profile value (Qobuz currently accepts only 'qbz-1')")
    sp.add_argument("--sig", default=None,
                    help="override request_sig hex (for testing)")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("url", help="GET /file/url (signed)")
    sp.add_argument("track_id")
    sp.add_argument("--format-id", type=int, default=7)
    sp.add_argument("--intent", default="stream")
    sp.add_argument("--session-id", default=None)
    sp.add_argument("--sig", default=None,
                    help="override request_sig hex")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--out", default=None)

    sp = sub.add_parser("fetch",
                        help="resolve + fetch + assemble + decrypt attempt")
    sp.add_argument("track_id")
    sp.add_argument("--format-id", type=int, default=7)
    sp.add_argument("--intent", default="stream")
    sp.add_argument("--profile", default="qbz-1")
    sp.add_argument("--session-id", default=None)
    sp.add_argument("--jwt", default=None,
                    help="JWT for CDN Authorization header")
    sp.add_argument("--sig", default=None)
    sp.add_argument("--out", default=None)
    sp.add_argument("--template-hint", default=None)
    sp.add_argument(
        "--workers",
        type=int,
        default=4,
        help="maximum concurrent CDN block downloads (default: 4)",
    )
    sp.add_argument("--no-decrypt", action="store_true",
                    help="save raw downloaded blocks without decoding")
    wrapper_group = sp.add_mutually_exclusive_group()
    wrapper_group.add_argument("--mp4-wrapper", dest="mp4_wrapper",
                               action="store_true", default=None,
                               help="force MP4-wrapper output")
    wrapper_group.add_argument("--no-mp4-wrapper", dest="mp4_wrapper",
                               action="store_false",
                               help="force extracted init-data + mdat payload output")
    sp.add_argument("--session-file", default=None,
                    help="saved session.json for --no-bootstrap decryption")
    sp.add_argument("--no-bootstrap", dest="bootstrap",
                    action="store_false",
                    help="skip /qws/createToken and /session/start")
    sp.set_defaults(bootstrap=True)

    sp = sub.add_parser("report",
                        help="POST /track/reportStreamingStart")
    sp.add_argument("track_id")
    sp.add_argument("--trans-uid", default=None)

    sub.add_parser("test-signing",
                   help="deterministic signing identity check (no network)")

    args = p.parse_args(argv)

    if args.cmd == "test-signing":
        return cmd_test_signing(None, args)  # type: ignore[arg-type]

    creds = Credentials.from_env()
    client = QobuzStreamClient(creds,
                               sig_leaf_override=args.sig_leaf,
                               debug=args.debug)

    handlers = {
        "login": cmd_login,
        "token": cmd_token,
        "session": cmd_session,
        "url": cmd_url,
        "fetch": cmd_fetch,
        "report": cmd_report,
    }
    try:
        return handlers[args.cmd](client, args) or 0
    except httpx.HTTPStatusError as e:
        print(f"HTTP {e.response.status_code}: {e.response.text[:400]}",
              file=sys.stderr)
        if e.response.status_code == 400 and "Signature" in e.response.text:
            print("\nHint: if 'Invalid Request Signature', try "
                  "--sig-leaf trackgetFileUrl (the legacy endpoint name) "
                  "or --sig-leaf fileurl. If neither works, capture a "
                  "valid request_sig via the recon userscript's raw mode "
                  "and pass it with --sig <hex> to isolate the formula.",
                  file=sys.stderr)
        return 1
    except (RuntimeError, ValueError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
