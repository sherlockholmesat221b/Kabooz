# tests/test_crypto.py
"""
Known-answer and behavioural tests for the v2 streaming crypto layer.

Primitives that have external standards (HKDF, AES-CBC, AES-ECB) are
validated against the `cryptography` library's own primitives on the
same inputs — if the library is correct and our wrapper matches, our
wrapper is correct. The custom AES-CTR-64 mode has no external
standard: its non-NIST counter semantics are pinned directly against
the ECB primitive, including the specific overflow case that
distinguishes WebCrypto length:64 from NIST SP 800-38A.
"""
import base64

import pytest

from cryptography.hazmat.primitives import hashes, padding
from cryptography.hazmat.primitives.ciphers import (
    Cipher, algorithms, modes,
)
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from kabooz.download.crypto import (
    aes_ctr_64,
    b64url_decode,
    derive_session_key,
    unwrap_media_key,
)


def _b64url(data: bytes) -> str:
    """base64url, no padding — matches how the web player emits infos."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


# ── base64url ───────────────────────────────────────────────────────────

def test_b64url_decode_accepts_unpadded():
    assert b64url_decode("aGVsbG8") == b"hello"


def test_b64url_decode_accepts_url_safe_alphabet():
    # Standard base64 encodes bytes fb ff as "+/8=", base64url as "-_8"
    assert b64url_decode("-_8") == bytes.fromhex("fbff")


def test_b64url_decode_rejects_garbage():
    with pytest.raises(ValueError):
        b64url_decode("***not-base64***")


# ── HKDF session key derivation ────────────────────────────────────────

def test_derive_session_key_matches_cryptography_hkdf():
    """
    derive_session_key wraps HKDF-SHA256 with an infos-string parse.
    Comparing against the underlying HKDF proves the parse is correct:
    same salt, same info, same IKM, same length.
    """
    ikm = bytes.fromhex("00112233445566778899aabbccddeeff")
    salt = b"0123456789abcdef"
    info = b"stream-v2-test-info"
    infos = _b64url(salt) + "." + _b64url(info)

    got = derive_session_key(infos, ikm)
    expected = HKDF(
        algorithm=hashes.SHA256(), length=16, salt=salt, info=info,
    ).derive(ikm)
    assert got == expected


def test_derive_session_key_is_deterministic():
    ikm = bytes.fromhex("00112233445566778899aabbccddeeff")
    infos = _b64url(b"saltsaltsaltsalt") + "." + _b64url(b"info")
    assert derive_session_key(infos, ikm) == derive_session_key(infos, ikm)


def test_derive_session_key_sensitive_to_ikm():
    infos = _b64url(b"saltsaltsaltsalt") + "." + _b64url(b"info")
    a = derive_session_key(infos, bytes.fromhex("00" * 16))
    b = derive_session_key(infos, bytes.fromhex("01" * 16))
    assert a != b


def test_derive_session_key_rejects_wrong_ikm_length():
    infos = _b64url(b"saltsaltsaltsalt") + "." + _b64url(b"info")
    with pytest.raises(ValueError, match="16-byte IKM"):
        derive_session_key(infos, bytes.fromhex("00" * 8))


def test_derive_session_key_rejects_malformed_infos():
    with pytest.raises(ValueError, match="dot-separated"):
        derive_session_key("only-one-part", bytes.fromhex("00" * 16))


# ── AES-CBC media-key unwrap ───────────────────────────────────────────

def _wrap_media_key(raw_key: bytes, session_key: bytes, iv: bytes) -> str:
    """Reference-side wrap: PKCS#7 pad, AES-CBC encrypt, format as
    qbz-1.<b64url(ciphertext)>.<b64url(iv)>."""
    padder = padding.PKCS7(128).padder()
    padded = padder.update(raw_key) + padder.finalize()
    enc = Cipher(algorithms.AES(session_key), modes.CBC(iv)).encryptor()
    ciphertext = enc.update(padded) + enc.finalize()
    return "qbz-1." + _b64url(ciphertext) + "." + _b64url(iv)


def test_unwrap_media_key_roundtrip():
    raw_key = bytes.fromhex("0123456789abcdef0123456789abcdef")
    session_key = bytes.fromhex("fedcba9876543210fedcba9876543210")
    iv = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    key_field = _wrap_media_key(raw_key, session_key, iv)
    assert unwrap_media_key(key_field, session_key) == raw_key


def test_unwrap_media_key_rejects_bad_prefix():
    with pytest.raises(ValueError, match="qbz-1"):
        unwrap_media_key("qbz-2.AAAA.AAAA", bytes(16))


def test_unwrap_media_key_rejects_wrong_iv_length():
    key_field = _wrap_media_key(bytes(16), bytes(16), bytes(16))
    prefix, wrapped, _iv = key_field.split(".")
    with pytest.raises(ValueError, match="16-byte IV"):
        unwrap_media_key(
            prefix + "." + wrapped + "." + _b64url(b"12345678"),
            bytes(16),
        )


def test_unwrap_media_key_rejects_invalid_pkcs7_padding():
    """
    Craft a ciphertext that decrypts to a plaintext ending in 0x02 but
    whose second-to-last byte is not 0x02 — invalid PKCS#7. Deterministic
    failure without relying on the wrong-key producing garbage.
    """
    session_key = bytes.fromhex("fedcba9876543210fedcba9876543210")
    iv = bytes(16)
    bad_plaintext = b"A" * 15 + b"\x02"
    enc = Cipher(algorithms.AES(session_key), modes.CBC(iv)).encryptor()
    ciphertext = enc.update(bad_plaintext) + enc.finalize()
    key_field = "qbz-1." + _b64url(ciphertext) + "." + _b64url(iv)
    with pytest.raises(ValueError, match="PKCS#7"):
        unwrap_media_key(key_field, session_key)


# ── AES-CTR-64 ─────────────────────────────────────────────────────────

def test_aes_ctr_64_known_answer_zero_key_zero_counter():
    """
    AES-128-ECB with a zero key on a zero block is the well-known
    value 66e94bd4ef8a2c3b884cfa59ca342b2e. With zero counter, zero
    key, and zero plaintext, the CTR output equals that keystream.
    """
    expected = bytes.fromhex("66e94bd4ef8a2c3b884cfa59ca342b2e")
    assert aes_ctr_64(bytes(16), bytes(16), bytes(16)) == expected


def test_aes_ctr_64_does_not_carry_into_high_half():
    """
    WebCrypto length:64 semantics: only the low 8 bytes of the
    16-byte counter increment. When the low 64 bits overflow from
    0xFFFFFFFFFFFFFFFF to 0, the high 64 bits do NOT receive a carry.

    Pick a counter whose low 8 bytes are 0xFFFFFFFFFFFFFFFF. Encrypt
    two blocks (zero plaintext). Block 0's keystream uses the counter
    as-is. Block 1's keystream must use high||0 (low half wrapped,
    high half unchanged). If the implementation carried NIST-style,
    block 1's keystream would be based on high+1 and would differ.
    """
    key = bytes.fromhex("00112233445566778899aabbccddeeff")
    high = bytes.fromhex("deadbeefdeadbeef")
    low = bytes.fromhex("ffffffffffffffff")
    counter = high + low

    got = aes_ctr_64(key, counter, bytes(32))

    ecb = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    k0 = ecb.update(counter)              # block 0: counter as-is
    k1 = ecb.update(high + bytes(8))      # block 1: low wrapped to 0
    assert got == k0 + k1

    # Explicitly rule out NIST behaviour: high+1 with low=0 must differ.
    carried_high = (int.from_bytes(high, "big") + 1).to_bytes(8, "big")
    nist_k1 = Cipher(algorithms.AES(key), modes.ECB()).encryptor().update(
        carried_high + bytes(8)
    )
    assert got[16:32] != nist_k1


def test_aes_ctr_64_increments_across_blocks():
    """
    Block N uses counter = initial + N (low 8 bytes). Verified against
    the ECB primitive with the expected per-block counter values.
    """
    key = bytes.fromhex("00112233445566778899aabbccddeeff")
    counter = bytes(16)
    got = aes_ctr_64(key, counter, bytes(48))  # 3 blocks
    ecb = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    expected = b"".join(ecb.update(i.to_bytes(16, "big")) for i in range(3))
    assert got == expected


def test_aes_ctr_64_roundtrip():
    key = bytes.fromhex("00112233445566778899aabbccddeeff")
    counter = bytes.fromhex("0102030405060708090a0b0c0d0e0f10")
    plaintext = b"the quick brown fox jumps over the lazy dog"
    assert aes_ctr_64(key, counter, aes_ctr_64(key, counter, plaintext)) == plaintext


def test_aes_ctr_64_rejects_wrong_counter_length():
    with pytest.raises(ValueError, match="16 bytes"):
        aes_ctr_64(bytes(16), bytes(8), b"data")


def test_aes_ctr_64_rejects_wrong_key_length():
    with pytest.raises(ValueError, match="16, 24, or 32"):
        aes_ctr_64(bytes(15), bytes(16), b"data")


def test_aes_ctr_64_empty_data():
    assert aes_ctr_64(bytes(16), bytes(16), b"") == b""
