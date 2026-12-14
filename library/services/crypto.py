from __future__ import annotations

import base64
from collections.abc import Iterable, Sequence
import hashlib
import hmac
import secrets
import struct

SECRET_ENVELOPE_PREFIX = "enc:v1:"
_DOMAIN_SALT_PREFIX = b"teaminfo-secret-v1"
_PBKDF2_ITERATIONS = 100_000
_MAX_DERIVED_KEY_CACHE_SIZE = 32

_DERIVED_KEY_CACHE: dict[tuple[str, str], tuple[bytes, bytes]] = {}


def is_encrypted_secret(value: str) -> bool:
    return isinstance(value, str) and value.startswith(SECRET_ENVELOPE_PREFIX)


def _normalize_purpose(purpose: str) -> str:
    cleaned = str(purpose or "webhook").strip()
    return cleaned or "webhook"


def _derive_keys(key: str, *, purpose: str = "webhook") -> tuple[bytes, bytes]:
    if not isinstance(key, str) or not key:
        raise ValueError("Encryption key must be a non-empty string.")
    clean_purpose = _normalize_purpose(purpose)
    cache_key = (key, clean_purpose)
    cached = _DERIVED_KEY_CACHE.get(cache_key)
    if cached is not None:
        return cached
    salt = _DOMAIN_SALT_PREFIX + b"|" + clean_purpose.encode("utf-8")
    derived = hashlib.pbkdf2_hmac(
        "sha256",
        key.encode("utf-8"),
        salt,
        _PBKDF2_ITERATIONS,
        dklen=64,
    )
    keys = (derived[:32], derived[32:])
    if len(_DERIVED_KEY_CACHE) >= _MAX_DERIVED_KEY_CACHE_SIZE:
        _DERIVED_KEY_CACHE.clear()
    _DERIVED_KEY_CACHE[cache_key] = keys
    return keys


def _keystream(enc_key: bytes, iv: bytes, length: int) -> bytes:
    blocks: list[bytes] = []
    counter = 0
    total = 0
    while total < length:
        block = hashlib.sha256(enc_key + iv + struct.pack(">I", counter)).digest()
        blocks.append(block)
        total += len(block)
        counter += 1
    return b"".join(blocks)[:length]


def encrypt_secret(plaintext: str, *, key: str, purpose: str = "webhook") -> str:
    if not isinstance(plaintext, str):
        raise ValueError("Secret plaintext must be a string.")
    clean_purpose = _normalize_purpose(purpose)
    enc_key, mac_key = _derive_keys(key, purpose=clean_purpose)
    raw_plain = plaintext.encode("utf-8")
    iv = secrets.token_bytes(16)
    stream = _keystream(enc_key, iv, len(raw_plain))
    ciphertext = bytes(a ^ b for a, b in zip(raw_plain, stream, strict=True))
    aad = b"enc:v1|" + clean_purpose.encode("utf-8") + b"|" + iv + ciphertext
    tag = hmac.new(mac_key, aad, hashlib.sha256).digest()
    payload = base64.urlsafe_b64encode(iv + tag + ciphertext).decode("ascii")
    return f"{SECRET_ENVELOPE_PREFIX}{payload}"


def dedupe_secret_keys(keys: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in keys:
        if isinstance(item, str) and item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def decrypt_secret(token: str, *, keys: Sequence[str], purpose: str = "webhook") -> str:
    if not is_encrypted_secret(token):
        raise ValueError("Invalid encrypted secret format.")
    clean_purpose = _normalize_purpose(purpose)
    encoded = token[len(SECRET_ENVELOPE_PREFIX) :]
    try:
        raw = base64.urlsafe_b64decode(encoded.encode("ascii"))
    except Exception as exc:
        raise ValueError("Corrupted encrypted secret.") from exc
    if len(raw) < 48:
        raise ValueError("Encrypted secret is too short.")
    iv = raw[:16]
    tag = raw[16:48]
    ciphertext = raw[48:]
    aad = b"enc:v1|" + clean_purpose.encode("utf-8") + b"|" + iv + ciphertext

    candidate_keys = dedupe_secret_keys(keys)
    if not candidate_keys:
        raise ValueError("No decryption keys configured.")

    for key in candidate_keys:
        enc_key, mac_key = _derive_keys(key, purpose=clean_purpose)
        expected_tag = hmac.new(mac_key, aad, hashlib.sha256).digest()
        if hmac.compare_digest(tag, expected_tag):
            stream = _keystream(enc_key, iv, len(ciphertext))
            raw_plain = bytes(a ^ b for a, b in zip(ciphertext, stream, strict=True))
            try:
                return raw_plain.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError("Corrupted decrypted secret payload.") from exc

    raise ValueError("Secret MAC verification failed.")


def resolve_webhook_secret_key(
    settings_obj=None,
    *,
    webhook_key: str = "",
    totp_key: str = "",
    secret_key: str = "",
) -> str:
    if settings_obj is not None:
        webhook_key = str(getattr(settings_obj, "NOTIFICATION_WEBHOOK_SECRET_KEY", "") or "")
        totp_key = str(getattr(settings_obj, "TOTP_ENCRYPTION_KEY", "") or "")
        secret_key = str(getattr(settings_obj, "SECRET_KEY", "") or "")
    for candidate in (webhook_key, totp_key, secret_key):
        if isinstance(candidate, str) and candidate:
            return candidate
    raise ValueError("No encryption key configured for webhook secrets.")


def resolve_webhook_decryption_keys(
    settings_obj=None,
    *,
    webhook_key: str = "",
    totp_key: str = "",
    secret_key: str = "",
    fallback_keys: Sequence[str] = (),
    totp_fallback_keys: Sequence[str] = (),
) -> list[str]:
    if settings_obj is not None:
        webhook_key = str(getattr(settings_obj, "NOTIFICATION_WEBHOOK_SECRET_KEY", "") or "")
        totp_key = str(getattr(settings_obj, "TOTP_ENCRYPTION_KEY", "") or "")
        secret_key = str(getattr(settings_obj, "SECRET_KEY", "") or "")
        fallback_keys = getattr(settings_obj, "NOTIFICATION_WEBHOOK_FALLBACK_KEYS", ()) or ()
        totp_fallback_keys = getattr(settings_obj, "TOTP_ENCRYPTION_FALLBACK_KEYS", ()) or ()
    return dedupe_secret_keys(
        [
            webhook_key,
            totp_key,
            *fallback_keys,
            *totp_fallback_keys,
            secret_key,
        ]
    )
