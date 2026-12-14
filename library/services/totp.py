from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
import struct
import time
from urllib.parse import quote

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.db import transaction
from django.utils import timezone
from django.utils.safestring import mark_safe

from .crypto import decrypt_secret, dedupe_secret_keys, is_encrypted_secret

logger = logging.getLogger(__name__)

TOTP_DEFAULT_ISSUER = "TeamInfo"
TOTP_STEP_SECONDS = 30
TOTP_DIGITS = 6
TOTP_WINDOW_STEPS = 1
RECOVERY_CODE_COUNT = 8
_RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_TOTP_CODE_RE = re.compile(r"^\d{6}$")

_DERIVED_KEY_CACHE: dict[str, tuple[bytes, bytes]] = {}


def get_primary_totp_encryption_key() -> str:
    primary = str(getattr(settings, "TOTP_ENCRYPTION_KEY", "") or "")
    if primary:
        return primary
    secret_key = str(getattr(settings, "SECRET_KEY", "") or "")
    if secret_key:
        return secret_key
    raise ValueError("TOTP_ENCRYPTION_KEY or SECRET_KEY must be configured for TOTP encryption.")


def get_totp_decryption_keys() -> list[str]:
    primary = str(getattr(settings, "TOTP_ENCRYPTION_KEY", "") or "")
    fallback_keys = getattr(settings, "TOTP_ENCRYPTION_FALLBACK_KEYS", ()) or ()
    allow_secret_fallback = bool(getattr(settings, "TOTP_ALLOW_SECRET_KEY_FALLBACK", True))
    secret_key = str(getattr(settings, "SECRET_KEY", "") or "")
    candidates: list[str] = []
    if primary:
        candidates.append(primary)
        candidates.extend(fallback_keys)
        if allow_secret_fallback and secret_key:
            candidates.append(secret_key)
    else:
        if secret_key:
            candidates.append(secret_key)
        candidates.extend(fallback_keys)
    return dedupe_secret_keys(candidates)


def _get_encryption_keys(key_str: str | None = None) -> tuple[bytes, bytes]:
    secret_key = key_str if key_str is not None else get_primary_totp_encryption_key()
    if not secret_key:
        raise ValueError("TOTP encryption key must be non-empty.")
    cached = _DERIVED_KEY_CACHE.get(secret_key)
    if cached is not None:
        return cached
    derived = hashlib.pbkdf2_hmac(
        "sha256",
        secret_key.encode("utf-8"),
        b"teaminfo-totp-secret-v1",
        100_000,
        dklen=64,
    )
    keys = (derived[:32], derived[32:])
    if len(_DERIVED_KEY_CACHE) >= 32:
        _DERIVED_KEY_CACHE.clear()
    _DERIVED_KEY_CACHE[secret_key] = keys
    return keys


def _keystream(enc_key: bytes, iv: bytes, length: int) -> bytes:
    blocks = []
    counter = 0
    total = 0
    while total < length:
        block = hashlib.sha256(enc_key + iv + struct.pack(">I", counter)).digest()
        blocks.append(block)
        total += len(block)
        counter += 1
    return b"".join(blocks)[:length]


def encrypt_totp_secret(secret: str) -> str:
    cleaned = normalize_base32_secret(secret)
    if not cleaned:
        raise ValueError("TOTP secret cannot be empty.")
    enc_key, mac_key = _get_encryption_keys(get_primary_totp_encryption_key())
    plaintext = cleaned.encode("ascii")
    iv = secrets.token_bytes(16)
    stream = _keystream(enc_key, iv, len(plaintext))
    ciphertext = bytes(a ^ b for a, b in zip(plaintext, stream, strict=True))
    tag = hmac.new(mac_key, b"v1|" + iv + ciphertext, hashlib.sha256).digest()
    payload = base64.urlsafe_b64encode(iv + tag + ciphertext).decode("ascii")
    return f"v1:{payload}"


def decrypt_totp_secret(token: str, *, keys: list[str] | tuple[str, ...] | None = None) -> str:
    if not isinstance(token, str):
        raise ValueError("Invalid encrypted TOTP secret format.")
    candidate_keys = dedupe_secret_keys(keys) if keys is not None else get_totp_decryption_keys()
    if not candidate_keys:
        raise ValueError("No TOTP decryption keys configured.")

    if is_encrypted_secret(token):
        return decrypt_secret(token, keys=candidate_keys, purpose="totp")

    if not token.startswith("v1:"):
        raise ValueError("Invalid encrypted TOTP secret format.")
    try:
        raw = base64.urlsafe_b64decode(token[3:].encode("ascii"))
    except Exception as exc:
        raise ValueError("Corrupted encrypted TOTP secret.") from exc
    if len(raw) <= 48:
        raise ValueError("Encrypted TOTP secret is too short.")
    iv = raw[:16]
    tag = raw[16:48]
    ciphertext = raw[48:]
    for key_str in candidate_keys:
        enc_key, mac_key = _get_encryption_keys(key_str)
        expected_tag = hmac.new(mac_key, b"v1|" + iv + ciphertext, hashlib.sha256).digest()
        if hmac.compare_digest(tag, expected_tag):
            stream = _keystream(enc_key, iv, len(ciphertext))
            plaintext = bytes(a ^ b for a, b in zip(ciphertext, stream, strict=True))
            try:
                return plaintext.decode("ascii")
            except UnicodeDecodeError as exc:
                raise ValueError("Corrupted decrypted TOTP secret payload.") from exc
    raise ValueError("TOTP secret MAC verification failed.")


def is_totp_secret_encrypted_with_primary(token: str) -> bool:
    if not isinstance(token, str) or not token.startswith("v1:"):
        return False
    try:
        decrypt_totp_secret(token, keys=[get_primary_totp_encryption_key()])
    except ValueError:
        return False
    return True


def normalize_base32_secret(secret: str) -> str:
    return re.sub(r"[\s-]+", "", str(secret or "")).upper().rstrip("=")


def generate_totp_secret(num_bytes: int = 20) -> str:
    raw = secrets.token_bytes(max(10, int(num_bytes)))
    return base64.b32encode(raw).decode("ascii").rstrip("=")


def _decode_base32_secret(secret: str) -> bytes:
    cleaned = normalize_base32_secret(secret)
    if not cleaned:
        raise ValueError("Empty TOTP secret.")
    pad_len = (-len(cleaned)) % 8
    padded = cleaned + ("=" * pad_len)
    return base64.b32decode(padded, casefold=True)


def hotp_code(secret: str, counter: int, *, digits: int = TOTP_DIGITS) -> str:
    if counter < 0:
        raise ValueError("HOTP counter must be non-negative.")
    key = _decode_base32_secret(secret)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{binary % (10**digits):0{digits}d}"


def totp_code(
    secret: str,
    *,
    for_time: int | float | None = None,
    step: int = TOTP_STEP_SECONDS,
    digits: int = TOTP_DIGITS,
) -> str:
    ts = int(time.time() if for_time is None else for_time)
    return hotp_code(secret, ts // max(1, step), digits=digits)


def verify_totp_code(
    secret: str,
    raw_code: str,
    *,
    for_time: int | float | None = None,
    step: int = TOTP_STEP_SECONDS,
    window: int = TOTP_WINDOW_STEPS,
    digits: int = TOTP_DIGITS,
    last_verified_step: int | None = None,
) -> tuple[bool, int | None]:
    cleaned = re.sub(r"[\s-]+", "", str(raw_code or ""))
    if not _TOTP_CODE_RE.fullmatch(cleaned) and len(cleaned) != digits:
        return False, None
    if not cleaned.isascii() or not cleaned.isdigit():
        return False, None
    ts = int(time.time() if for_time is None else for_time)
    current_step = ts // max(1, step)
    matched_step: int | None = None
    for offset in range(-window, window + 1):
        candidate_step = current_step + offset
        if candidate_step < 0:
            continue
        expected = hotp_code(secret, candidate_step, digits=digits)
        if hmac.compare_digest(expected, cleaned):
            if last_verified_step is not None and candidate_step <= last_verified_step:
                continue
            if matched_step is None or candidate_step > matched_step:
                matched_step = candidate_step
    if matched_step is None:
        return False, None
    return True, matched_step


def verify_device_totp(device, raw_code: str, *, for_time: int | float | None = None) -> bool:
    if device is None or not device.secret_encrypted:
        return False
    try:
        with transaction.atomic():
            locked = type(device).objects.select_for_update().get(pk=device.pk)
            if not locked.secret_encrypted:
                return False
            secret = decrypt_totp_secret(locked.secret_encrypted)
            ok, matched_step = verify_totp_code(
                secret,
                raw_code,
                for_time=for_time,
                last_verified_step=locked.last_verified_step,
            )
            if not ok or matched_step is None:
                return False
            locked.last_verified_step = matched_step
            locked.last_used_at = timezone.now()
            locked.save(update_fields=["last_verified_step", "last_used_at"])
            device.last_verified_step = locked.last_verified_step
            device.last_used_at = locked.last_used_at
            return True
    except ValueError:
        logger.warning(
            "TOTP secret verification failed due to invalid or tampered device secret (user_id=%s, device_id=%s)",
            getattr(device, "user_id", None),
            getattr(device, "pk", None),
        )
        return False


def normalize_recovery_code(raw_code: str) -> str:
    return re.sub(r"[\s-]+", "", str(raw_code or "")).upper()


def generate_recovery_codes(count: int = RECOVERY_CODE_COUNT) -> tuple[list[str], list[str]]:
    plain_codes: list[str] = []
    hashed_codes: list[str] = []
    seen: set[str] = set()
    while len(plain_codes) < count:
        raw = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(8))
        if raw in seen:
            continue
        seen.add(raw)
        formatted = f"{raw[:4]}-{raw[4:]}"
        plain_codes.append(formatted)
        hashed_codes.append(make_password(raw))
    return plain_codes, hashed_codes


def consume_recovery_code(device, raw_code: str) -> bool:
    normalized = normalize_recovery_code(raw_code)
    if len(normalized) < 6 or not device or not getattr(device, "pk", None):
        return False
    with transaction.atomic():
        locked = type(device).objects.select_for_update().get(pk=device.pk)
        hashes = list(locked.recovery_codes_hashes or [])
        matched_idx: int | None = None
        for idx, stored_hash in enumerate(hashes):
            if isinstance(stored_hash, str) and check_password(normalized, stored_hash):
                matched_idx = idx
                break
        if matched_idx is None:
            return False
        del hashes[matched_idx]
        locked.recovery_codes_hashes = hashes
        locked.last_used_at = timezone.now()
        locked.save(update_fields=["recovery_codes_hashes", "last_used_at"])
        device.recovery_codes_hashes = hashes
        device.last_used_at = locked.last_used_at
        return True


def build_totp_uri(username: str, secret: str, *, issuer: str = TOTP_DEFAULT_ISSUER) -> str:
    clean_secret = normalize_base32_secret(secret)
    clean_user = str(username or "").strip() or "user"
    label = quote(f"{issuer}:{clean_user}", safe=":")
    return (
        f"otpauth://totp/{label}"
        f"?secret={clean_secret}&issuer={quote(issuer)}&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_STEP_SECONDS}"
    )


# ---------------------------------------------------------------------------
# Pure-Python ISO/IEC 18004 QR Code (Model 2, Byte Mode, EC Level M, V1-V14)
# ---------------------------------------------------------------------------

_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_val = 1
for _i in range(255):
    _GF_EXP[_i] = _val
    _GF_LOG[_val] = _i
    _val <<= 1
    if _val & 0x100:
        _val ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator_poly(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        root = _GF_EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, root)
        poly = nxt
    return poly


def _rs_encode(data: list[int], ec_count: int) -> list[int]:
    gen = _rs_generator_poly(ec_count)
    buf = list(data) + [0] * ec_count
    for i in range(len(data)):
        coef = buf[i]
        if coef != 0:
            for j in range(1, len(gen)):
                buf[i + j] ^= _gf_mul(gen[j], coef)
    return buf[len(data) :]


# Version -> (total_codewords, ec_per_block, [(block_count, data_per_block), ...]) for EC Level M
_QR_VERSION_EC_M: dict[int, tuple[int, int, tuple[tuple[int, int], ...]]] = {
    1: (26, 10, ((1, 16),)),
    2: (44, 16, ((1, 28),)),
    3: (70, 26, ((1, 44),)),
    4: (100, 18, ((2, 32),)),
    5: (134, 24, ((2, 43),)),
    6: (172, 16, ((4, 27),)),
    7: (196, 18, ((4, 31),)),
    8: (242, 22, ((2, 38), (2, 39))),
    9: (292, 22, ((3, 36), (2, 37))),
    10: (346, 26, ((4, 43), (1, 44))),
    11: (404, 30, ((1, 50), (4, 51))),
    12: (466, 22, ((6, 36), (2, 37))),
    13: (532, 22, ((8, 37), (1, 38))),
    14: (581, 24, ((4, 40), (5, 41))),
}

_QR_ALIGNMENT_CENTERS: dict[int, tuple[int, ...]] = {
    1: (),
    2: (6, 18),
    3: (6, 22),
    4: (6, 26),
    5: (6, 30),
    6: (6, 34),
    7: (6, 22, 38),
    8: (6, 24, 42),
    9: (6, 26, 46),
    10: (6, 28, 50),
    11: (6, 30, 54),
    12: (6, 32, 58),
    13: (6, 34, 62),
    14: (6, 26, 46, 66),
}


def _choose_qr_version(byte_len: int) -> int:
    for ver in sorted(_QR_VERSION_EC_M):
        _, _, block_spec = _QR_VERSION_EC_M[ver]
        total_data_cw = sum(cnt * cw for cnt, cw in block_spec)
        count_bits = 8 if ver <= 9 else 16
        needed_bits = 4 + count_bits + (byte_len * 8)
        if needed_bits <= total_data_cw * 8:
            return ver
    raise ValueError("Payload too long for QR code.")


def _encode_qr_codewords(payload: bytes, version: int) -> list[int]:
    _, ec_per_block, block_spec = _QR_VERSION_EC_M[version]
    total_data_cw = sum(cnt * cw for cnt, cw in block_spec)
    bits: list[int] = []

    def _push(val: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    _push(0b0100, 4)  # Byte mode
    _push(len(payload), 8 if version <= 9 else 16)
    for b in payload:
        _push(b, 8)

    max_bits = total_data_cw * 8
    terminator = min(4, max_bits - len(bits))
    bits.extend([0] * terminator)
    while len(bits) % 8 != 0:
        bits.append(0)

    data_cw: list[int] = []
    for i in range(0, len(bits), 8):
        byte_val = 0
        for bit in bits[i : i + 8]:
            byte_val = (byte_val << 1) | bit
        data_cw.append(byte_val)

    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(data_cw) < total_data_cw:
        data_cw.append(pad_bytes[pad_idx & 1])
        pad_idx += 1

    data_blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    offset = 0
    for count, cw_len in block_spec:
        for _ in range(count):
            blk = data_cw[offset : offset + cw_len]
            offset += cw_len
            data_blocks.append(blk)
            ec_blocks.append(_rs_encode(blk, ec_per_block))

    interleaved: list[int] = []
    max_data_len = max(len(b) for b in data_blocks)
    for i in range(max_data_len):
        for blk in data_blocks:
            if i < len(blk):
                interleaved.append(blk[i])
    for i in range(ec_per_block):
        for blk in ec_blocks:
            interleaved.append(blk[i])
    return interleaved


def _format_bits_m(mask_id: int) -> int:
    # EC level M = 0b00
    data = (0b00 << 3) | (mask_id & 0x07)
    rem = data << 10
    gen = 0b10100110111
    for shift in range(14, 9, -1):
        if rem & (1 << shift):
            rem ^= gen << (shift - 10)
    return ((data << 10) | rem) ^ 0b101010000010010


def _version_bits(version: int) -> int:
    rem = version << 12
    gen = 0b1111100100101
    for shift in range(17, 11, -1):
        if rem & (1 << shift):
            rem ^= gen << (shift - 12)
    return (version << 12) | rem


def _mask_condition(mask_id: int, r: int, c: int) -> bool:
    if mask_id == 0:
        return (r + c) % 2 == 0
    if mask_id == 1:
        return r % 2 == 0
    if mask_id == 2:
        return c % 3 == 0
    if mask_id == 3:
        return (r + c) % 3 == 0
    if mask_id == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask_id == 5:
        return ((r * c) % 2) + ((r * c) % 3) == 0
    if mask_id == 6:
        return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0


def _penalty_score(grid: list[list[int]]) -> int:
    size = len(grid)
    score = 0

    # Rule 1: 5+ same-color modules in a row/col
    for r in range(size):
        run_val = grid[r][0]
        run_len = 1
        for c in range(1, size):
            if grid[r][c] == run_val:
                run_len += 1
            else:
                if run_len >= 5:
                    score += 3 + (run_len - 5)
                run_val = grid[r][c]
                run_len = 1
        if run_len >= 5:
            score += 3 + (run_len - 5)

    for c in range(size):
        run_val = grid[0][c]
        run_len = 1
        for r in range(1, size):
            if grid[r][c] == run_val:
                run_len += 1
            else:
                if run_len >= 5:
                    score += 3 + (run_len - 5)
                run_val = grid[r][c]
                run_len = 1
        if run_len >= 5:
            score += 3 + (run_len - 5)

    # Rule 2: 2x2 blocks
    for r in range(size - 1):
        for c in range(size - 1):
            v = grid[r][c]
            if v == grid[r][c + 1] == grid[r + 1][c] == grid[r + 1][c + 1]:
                score += 3

    # Rule 3: Finder-like 1:1:3:1:1 patterns
    p1 = (1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0)
    p2 = (0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1)
    for r in range(size):
        row = grid[r]
        for c in range(size - 10):
            seg = tuple(row[c : c + 11])
            if seg == p1 or seg == p2:
                score += 40
    for c in range(size):
        for r in range(size - 10):
            seg = tuple(grid[r + k][c] for k in range(11))
            if seg == p1 or seg == p2:
                score += 40

    # Rule 4: Dark ratio
    dark = sum(sum(row) for row in grid)
    percent = (dark * 100) // (size * size)
    prev_mult = (percent // 5) * 5
    next_mult = prev_mult + 5
    score += min(abs(prev_mult - 50) // 5, abs(next_mult - 50) // 5) * 10
    return score


def encode_qr_matrix(text: str) -> list[list[bool]]:
    payload = str(text or "").encode("utf-8")
    version = _choose_qr_version(len(payload))
    size = 17 + 4 * version
    codewords = _encode_qr_codewords(payload, version)

    base: list[list[int | None]] = [[None] * size for _ in range(size)]
    reserved: list[list[bool]] = [[False] * size for _ in range(size)]

    def _set_func(r: int, c: int, dark: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            base[r][c] = 1 if dark else 0
            reserved[r][c] = True

    def _place_finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                if dr in (-1, 7) or dc in (-1, 7):
                    _set_func(r, c, False)
                elif dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4):
                    _set_func(r, c, True)
                else:
                    _set_func(r, c, False)

    _place_finder(0, 0)
    _place_finder(0, size - 7)
    _place_finder(size - 7, 0)

    centers = _QR_ALIGNMENT_CENTERS[version]
    for cr in centers:
        for cc in centers:
            if (cr <= 8 and cc <= 8) or (cr <= 8 and cc >= size - 9) or (cr >= size - 9 and cc <= 8):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dark = max(abs(dr), abs(dc)) != 1
                    _set_func(cr + dr, cc + dc, dark)

    for i in range(8, size - 8):
        _set_func(6, i, i % 2 == 0)
        _set_func(i, 6, i % 2 == 0)

    _set_func(4 * version + 9, 8, True)

    # Reserve format info cells
    for i in range(9):
        if i != 6:
            reserved[8][i] = True
            reserved[i][8] = True
    for i in range(8):
        reserved[8][size - 1 - i] = True
        reserved[size - 1 - i][8] = True

    if version >= 7:
        vbits = _version_bits(version)
        for i in range(18):
            bit = bool((vbits >> i) & 1)
            a, b = i // 3, size - 11 + (i % 3)
            _set_func(a, b, bit)
            _set_func(b, a, bit)

    # Place data bits in zig-zag order
    bit_stream: list[int] = []
    for cw in codewords:
        for shift in range(7, -1, -1):
            bit_stream.append((cw >> shift) & 1)

    bit_idx = 0
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not reserved[r][c]:
                    bit = bit_stream[bit_idx] if bit_idx < len(bit_stream) else 0
                    bit_idx += 1
                    base[r][c] = bit
        col -= 2
        upward = not upward

    best_score: int | None = None
    best_grid: list[list[int]] | None = None
    for mask_id in range(8):
        grid = [[0] * size for _ in range(size)]
        for r in range(size):
            for c in range(size):
                val = base[r][c] or 0
                if not reserved[r][c] and _mask_condition(mask_id, r, c):
                    val ^= 1
                grid[r][c] = val
        fbits = _format_bits_m(mask_id)
        for i in range(15):
            bit = (fbits >> i) & 1
            # Top-left copy (LSB at (0, 8) -> MSB at (8, 0))
            if i < 6:
                grid[i][8] = bit
            elif i == 6:
                grid[7][8] = bit
            elif i == 7:
                grid[8][8] = bit
            elif i == 8:
                grid[8][7] = bit
            else:
                grid[8][14 - i] = bit

            # Bottom-left & top-right copy (LSB at (8, size-1) -> MSB at (size-1, 8))
            if i < 8:
                grid[8][size - 1 - i] = bit
            else:
                grid[size - 15 + i][8] = bit

        score = _penalty_score(grid)
        if best_score is None or score < best_score:
            best_score = score
            best_grid = grid

    assert best_grid is not None
    return [[bool(cell) for cell in row] for row in best_grid]


def render_totp_qr_svg(data: str, *, quiet_zone: int = 4) -> str:
    matrix = encode_qr_matrix(data)
    dim = len(matrix)
    total = dim + quiet_zone * 2
    path_cmds: list[str] = []
    for r, row in enumerate(matrix):
        c = 0
        while c < dim:
            if not row[c]:
                c += 1
                continue
            start = c
            while c < dim and row[c]:
                c += 1
            run = c - start
            path_cmds.append(f"M{start + quiet_zone},{r + quiet_zone}h{run}v1h-{run}z")
    path_d = "".join(path_cmds)
    svg = (
        f'<svg class="totp-qr-svg" viewBox="0 0 {total} {total}" width="192" height="192" '
        f'role="img" aria-label="双因素认证二维码" xmlns="http://www.w3.org/2000/svg">'
        f'<rect width="{total}" height="{total}" fill="#ffffff"/>'
        f'<path d="{path_d}" fill="#000000"/>'
        f"</svg>"
    )
    return mark_safe(svg)
