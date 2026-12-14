from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import socket
import ssl
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.utils import timezone
import jwt

from ..models import ExternalIdentity, UserAccountState
from ..permissions import is_restricted_security_role
from .validation import strip_nul

logger = logging.getLogger(__name__)

_ASYMMETRIC_OIDC_ALGS = frozenset(
    {
        "RS256",
        "RS384",
        "RS512",
        "ES256",
        "ES384",
        "ES512",
        "PS256",
        "PS384",
        "PS512",
        "EdDSA",
    }
)
_ALG_TO_KTY = {
    "RS256": "RSA",
    "RS384": "RSA",
    "RS512": "RSA",
    "PS256": "RSA",
    "PS384": "RSA",
    "PS512": "RSA",
    "ES256": "EC",
    "ES384": "EC",
    "ES512": "EC",
    "EdDSA": "OKP",
}
_STARTTLS_OID = b"1.3.6.1.4.1.1466.20037"
_MAX_LDAP_MESSAGE_BYTES = 1024 * 1024


class OIDCAuthError(Exception):
    pass


class LDAPAuthError(Exception):
    pass


def is_oidc_enabled() -> bool:
    if not bool(getattr(settings, "AUTH_OIDC_ENABLED", False)):
        return False
    client_id = (getattr(settings, "OIDC_CLIENT_ID", "") or "").strip()
    auth_url = (getattr(settings, "OIDC_AUTHORIZE_URL", "") or "").strip()
    issuer = (getattr(settings, "OIDC_ISSUER", "") or "").strip()
    return bool(client_id and (auth_url or issuer))


def is_ldap_enabled() -> bool:
    return bool(getattr(settings, "AUTH_LDAP_ENABLED", False)) and bool(
        (getattr(settings, "LDAP_SERVER_URL", "") or "").strip()
    )


def _http_json(url: str, *, method: str = "GET", data: bytes | None = None, headers: dict | None = None) -> dict:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise OIDCAuthError("Invalid OIDC endpoint URL.")
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    req = Request(url, data=data, headers=req_headers, method=method)
    timeout = max(1, int(getattr(settings, "OIDC_TIMEOUT_SECONDS", 10)))
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read(1024 * 1024)
    except HTTPError as exc:
        raise OIDCAuthError(f"OIDC HTTP error: {exc.code}") from exc
    except (URLError, OSError, TimeoutError) as exc:
        raise OIDCAuthError("OIDC network error.") from exc
    try:
        parsed_json = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise OIDCAuthError("OIDC endpoint returned invalid JSON.") from exc
    if not isinstance(parsed_json, dict):
        raise OIDCAuthError("OIDC response must be a JSON object.")
    return parsed_json


def get_oidc_endpoints() -> dict[str, str]:
    auth_url = (getattr(settings, "OIDC_AUTHORIZE_URL", "") or "").strip()
    token_url = (getattr(settings, "OIDC_TOKEN_URL", "") or "").strip()
    userinfo_url = (getattr(settings, "OIDC_USERINFO_URL", "") or "").strip()
    jwks_uri = (getattr(settings, "OIDC_JWKS_URI", "") or "").strip()
    configured_issuer = (getattr(settings, "OIDC_ISSUER", "") or "").strip()
    discovery_issuer = configured_issuer.rstrip("/")
    doc_issuer = ""

    if (not auth_url or not token_url or not jwks_uri) and discovery_issuer:
        cache_key = f"oidc_discovery:{hashlib.sha256(discovery_issuer.encode('utf-8')).hexdigest()[:16]}"
        doc = None
        try:
            doc = cache.get(cache_key)
        except Exception:
            doc = None
        if not isinstance(doc, dict):
            doc = _http_json(f"{discovery_issuer}/.well-known/openid-configuration")
            try:
                cache.set(cache_key, doc, timeout=300)
            except Exception:
                pass
        auth_url = auth_url or str(doc.get("authorization_endpoint") or "").strip()
        token_url = token_url or str(doc.get("token_endpoint") or "").strip()
        userinfo_url = userinfo_url or str(doc.get("userinfo_endpoint") or "").strip()
        jwks_uri = jwks_uri or str(doc.get("jwks_uri") or "").strip()
        doc_issuer = str(doc.get("issuer") or "").strip()

    if not auth_url or not token_url:
        raise OIDCAuthError("OIDC authorization_endpoint and token_endpoint must be configured.")
    return {
        "authorization_endpoint": auth_url,
        "token_endpoint": token_url,
        "userinfo_endpoint": userinfo_url,
        "jwks_uri": jwks_uri,
        "issuer": configured_issuer or doc_issuer,
    }


def resolve_oidc_redirect_uri(request, *, callback_path: str = "/login/oidc/callback/") -> str:
    configured = (getattr(settings, "OIDC_REDIRECT_URI", "") or "").strip()
    if configured:
        return configured
    return request.build_absolute_uri(callback_path)


def generate_pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_oidc_authorize_url(
    request,
    *,
    state: str,
    nonce: str,
    code_challenge: str = "",
    code_challenge_method: str = "S256",
    callback_path: str = "/login/oidc/callback/",
) -> str:
    endpoints = get_oidc_endpoints()
    redirect_uri = resolve_oidc_redirect_uri(request, callback_path=callback_path)
    query_params: dict[str, str] = {
        "response_type": "code",
        "client_id": (getattr(settings, "OIDC_CLIENT_ID", "") or "").strip(),
        "redirect_uri": redirect_uri,
        "scope": (getattr(settings, "OIDC_SCOPE", "") or "openid profile email").strip(),
        "state": state,
        "nonce": nonce,
    }
    if code_challenge:
        query_params["code_challenge"] = code_challenge
        query_params["code_challenge_method"] = code_challenge_method or "S256"
    params = urlencode(query_params)
    sep = "&" if "?" in endpoints["authorization_endpoint"] else "?"
    return f"{endpoints['authorization_endpoint']}{sep}{params}"


def exchange_oidc_code(code: str, *, redirect_uri: str, code_verifier: str = "") -> dict:
    endpoints = get_oidc_endpoints()
    payload: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": (getattr(settings, "OIDC_CLIENT_ID", "") or "").strip(),
        "client_secret": (getattr(settings, "OIDC_CLIENT_SECRET", "") or "").strip(),
    }
    if code_verifier:
        payload["code_verifier"] = code_verifier
    body = urlencode(payload).encode("utf-8")
    return _http_json(
        endpoints["token_endpoint"],
        method="POST",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )


def _allowed_oidc_algorithms() -> list[str]:
    configured = getattr(settings, "OIDC_ALLOWED_ALGS", ("RS256", "ES256", "PS256", "EdDSA"))
    if isinstance(configured, str):
        raw_algs = [item.strip() for item in configured.split(",") if item.strip()]
    else:
        raw_algs = [str(item).strip() for item in (configured or ()) if str(item).strip()]
    allowed = [alg for alg in raw_algs if alg in _ASYMMETRIC_OIDC_ALGS]
    if not allowed:
        raise OIDCAuthError("No allowed asymmetric OIDC signing algorithms configured.")
    return allowed


def _fetch_oidc_jwks(jwks_uri: str, *, force_refresh: bool = False) -> dict:
    if not jwks_uri:
        raise OIDCAuthError("OIDC jwks_uri must be configured.")
    ttl = max(0, int(getattr(settings, "OIDC_JWKS_CACHE_TTL", 300)))
    cache_key = f"oidc_jwks:{hashlib.sha256(jwks_uri.encode('utf-8')).hexdigest()[:16]}"
    if ttl > 0 and not force_refresh:
        try:
            cached = cache.get(cache_key)
        except Exception:
            cached = None
        if isinstance(cached, dict) and isinstance(cached.get("keys"), list):
            return cached
    jwks = _http_json(jwks_uri)
    if not isinstance(jwks.get("keys"), list):
        raise OIDCAuthError("OIDC JWKS endpoint returned invalid key set.")
    if ttl > 0:
        try:
            cache.set(cache_key, jwks, timeout=ttl)
        except Exception:
            pass
    return jwks


def _select_matching_jwks(keys: list, *, kid: str | None, alg: str) -> list[dict]:
    expected_kty = _ALG_TO_KTY.get(alg)
    matched: list[dict] = []
    for item in keys:
        if not isinstance(item, dict):
            continue
        kty = str(item.get("kty") or "").strip()
        if not kty or kty == "oct" or (expected_kty and kty != expected_kty):
            continue
        use = str(item.get("use") or "").strip()
        if use and use != "sig":
            continue
        key_alg = str(item.get("alg") or "").strip()
        if key_alg and key_alg != alg:
            continue
        if kid is not None and str(item.get("kid") or "") != str(kid):
            continue
        matched.append(item)
    return matched


def _verify_oidc_id_token(id_token: str, *, endpoints: dict[str, str] | None = None) -> dict:
    if not isinstance(id_token, str) or id_token.count(".") != 2:
        raise OIDCAuthError("Invalid OIDC id_token format.")

    eps = endpoints if endpoints is not None else get_oidc_endpoints()
    expected_issuer = (eps.get("issuer") or getattr(settings, "OIDC_ISSUER", "") or "").strip()
    if not expected_issuer:
        raise OIDCAuthError("OIDC issuer must be configured.")
    client_id = (getattr(settings, "OIDC_CLIENT_ID", "") or "").strip()
    if not client_id:
        raise OIDCAuthError("OIDC client_id must be configured.")
    jwks_uri = (eps.get("jwks_uri") or getattr(settings, "OIDC_JWKS_URI", "") or "").strip()
    if not jwks_uri:
        raise OIDCAuthError("OIDC jwks_uri must be configured.")

    allowed_algs = _allowed_oidc_algorithms()
    try:
        header = jwt.get_unverified_header(id_token)
    except jwt.InvalidTokenError as exc:
        raise OIDCAuthError("Malformed OIDC id_token header.") from exc

    alg = str(header.get("alg") or "").strip()
    if not alg or alg.lower() == "none" or alg not in allowed_algs:
        raise OIDCAuthError("Disallowed OIDC id_token signing algorithm.")
    kid = header.get("kid")

    jwks = _fetch_oidc_jwks(jwks_uri, force_refresh=False)
    candidates = _select_matching_jwks(jwks["keys"], kid=kid, alg=alg)
    if not candidates and kid is not None:
        jwks = _fetch_oidc_jwks(jwks_uri, force_refresh=True)
        candidates = _select_matching_jwks(jwks["keys"], kid=kid, alg=alg)
    if not candidates:
        raise OIDCAuthError("No matching JWK found for OIDC id_token.")

    last_sig_error: Exception | None = None
    for jwk_dict in candidates:
        try:
            signing_key = jwt.PyJWK.from_dict(jwk_dict).key
        except Exception as exc:
            last_sig_error = exc
            continue
        try:
            claims = jwt.decode(
                id_token,
                key=signing_key,
                algorithms=[alg],
                audience=client_id,
                issuer=expected_issuer,
                options={
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_nbf": True,
                    "verify_aud": True,
                    "verify_iss": True,
                    "require": ["exp", "iss", "aud", "sub"],
                },
            )
        except jwt.InvalidSignatureError as exc:
            last_sig_error = exc
            continue
        except jwt.InvalidTokenError as exc:
            raise OIDCAuthError(f"OIDC id_token verification failed: {exc}") from exc

        if not isinstance(claims, dict) or not str(claims.get("sub") or "").strip():
            raise OIDCAuthError("OIDC id_token missing subject claim.")
        return claims

    raise OIDCAuthError("OIDC id_token signature verification failed.") from last_sig_error


def fetch_oidc_claims(token_response: dict, *, expected_nonce: str = "") -> dict:
    if not isinstance(token_response, dict):
        raise OIDCAuthError("Invalid OIDC token response.")
    id_token = str(token_response.get("id_token") or "").strip()
    if not id_token:
        raise OIDCAuthError("OIDC token response did not include id_token.")
    access_token = str(token_response.get("access_token") or "").strip()

    endpoints = get_oidc_endpoints()
    id_claims = _verify_oidc_id_token(id_token, endpoints=endpoints)
    if expected_nonce:
        token_nonce = str(id_claims.get("nonce") or "")
        if not token_nonce or not hmac.compare_digest(token_nonce, expected_nonce):
            raise OIDCAuthError("OIDC nonce mismatch.")

    claims: dict = dict(id_claims)

    userinfo_url = endpoints.get("userinfo_endpoint") or ""
    if userinfo_url and access_token:
        userinfo = _http_json(
            userinfo_url,
            method="GET",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if userinfo.get("sub") and str(userinfo["sub"]) != str(claims["sub"]):
            raise OIDCAuthError("OIDC userinfo subject mismatch.")
        for attr in ("name", "given_name", "family_name"):
            val = userinfo.get(attr)
            if val not in (None, ""):
                claims[attr] = val
        if not claims.get("email") and userinfo.get("email") not in (None, ""):
            claims["email"] = userinfo["email"]
        if not claims.get("preferred_username") and userinfo.get("preferred_username") not in (None, ""):
            claims["preferred_username"] = userinfo["preferred_username"]

    return claims


def _sanitize_username_candidate(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9@.+_-]", "_", strip_nul(raw).strip())
    return cleaned[:150].strip("_")


def resolve_oidc_user(claims: dict):
    user_model = get_user_model()
    preferred_username = strip_nul(str(claims.get("preferred_username") or "")).strip()
    email = strip_nul(str(claims.get("email") or "")).strip()
    sub = strip_nul(str(claims.get("sub") or "")).strip()
    issuer = strip_nul(str(claims.get("iss") or getattr(settings, "OIDC_ISSUER", "") or "")).strip()

    if not sub or not issuer:
        return None

    identity = (
        ExternalIdentity.objects.select_related("user").filter(provider="oidc", issuer=issuer, subject=sub).first()
    )
    if identity is not None:
        user = identity.user
        if user is None or not user.is_active:
            return None
        ExternalIdentity.objects.filter(pk=identity.pk).update(last_login_at=timezone.now())
        return user

    # Optional first-time verified-email linking (strictly non-staff, non-superuser, non-restricted, unique email)
    if (
        bool(getattr(settings, "OIDC_AUTO_LINK_VERIFIED_EMAIL", False))
        and claims.get("email_verified") is True
        and email
    ):
        email_matches = list(user_model.objects.filter(email__iexact=email)[:2])
        if len(email_matches) == 1:
            candidate = email_matches[0]
            if (
                candidate.is_active
                and not candidate.is_staff
                and not candidate.is_superuser
                and not is_restricted_security_role(candidate)
            ):
                try:
                    with transaction.atomic():
                        ExternalIdentity.objects.create(
                            provider="oidc",
                            issuer=issuer,
                            subject=sub,
                            user=candidate,
                            email_at_link=email[:254],
                            last_login_at=timezone.now(),
                        )
                    return candidate
                except IntegrityError:
                    existing = (
                        ExternalIdentity.objects.select_related("user")
                        .filter(provider="oidc", issuer=issuer, subject=sub)
                        .first()
                    )
                    if existing is not None and existing.user.is_active:
                        ExternalIdentity.objects.filter(pk=existing.pk).update(last_login_at=timezone.now())
                        return existing.user
                    return None

    if bool(getattr(settings, "OIDC_AUTO_CREATE_USER", False)):
        base_username = (
            _sanitize_username_candidate(preferred_username)
            or _sanitize_username_candidate(email.split("@")[0] if "@" in email else "")
            or _sanitize_username_candidate(f"oidc_{sub}" if sub else "")
        )
        if base_username:
            for attempt in range(5):
                try:
                    with transaction.atomic():
                        existing = (
                            ExternalIdentity.objects.select_related("user")
                            .filter(provider="oidc", issuer=issuer, subject=sub)
                            .first()
                        )
                        if existing is not None:
                            if not existing.user.is_active:
                                return None
                            ExternalIdentity.objects.filter(pk=existing.pk).update(last_login_at=timezone.now())
                            return existing.user

                        candidate = base_username
                        suffix = 2 + attempt
                        if attempt > 0 or user_model.objects.filter(username__iexact=candidate).exists():
                            while user_model.objects.filter(username__iexact=candidate).exists():
                                tag = f"_{suffix}"
                                candidate = f"{base_username[: 150 - len(tag)]}{tag}"
                                suffix += 1

                        user = user_model.objects.create(
                            username=candidate,
                            email=email[:254],
                            first_name=strip_nul(str(claims.get("given_name") or ""))[:150],
                            last_name=strip_nul(str(claims.get("family_name") or ""))[:150],
                            is_active=True,
                        )
                        user.set_unusable_password()
                        user.save(update_fields=["password"])
                        UserAccountState.objects.get_or_create(
                            user=user,
                            defaults={"must_change_password": False, "onboarding_dismissed": False},
                        )
                        ExternalIdentity.objects.create(
                            provider="oidc",
                            issuer=issuer,
                            subject=sub,
                            user=user,
                            email_at_link=email[:254],
                            last_login_at=timezone.now(),
                        )
                        return user
                except IntegrityError:
                    existing = (
                        ExternalIdentity.objects.select_related("user")
                        .filter(provider="oidc", issuer=issuer, subject=sub)
                        .first()
                    )
                    if existing is not None:
                        if not existing.user.is_active:
                            return None
                        ExternalIdentity.objects.filter(pk=existing.pk).update(last_login_at=timezone.now())
                        return existing.user
                    continue

    return None


# ---------------------------------------------------------------------------
# Pluggable LDAP Simple-Bind & Search-Then-Bind Adapter (ldap3 / stdlib BER)
# ---------------------------------------------------------------------------


def _escape_ldap_dn_value(value: str) -> str:
    cleaned = strip_nul(value)
    escaped: list[str] = []
    for idx, ch in enumerate(cleaned):
        if ch in {",", "+", '"', "\\", "<", ">", ";", "="}:
            escaped.append(f"\\{ch}")
        elif ch == "#" and idx == 0:
            escaped.append("\\#")
        elif ch == " " and (idx == 0 or idx == len(cleaned) - 1):
            escaped.append("\\ ")
        else:
            escaped.append(ch)
    return "".join(escaped)


def _escape_ldap_filter_value(value: str) -> str:
    cleaned = strip_nul(value)
    escaped: list[str] = []
    for ch in cleaned:
        if ch == "\\":
            escaped.append("\\5c")
        elif ch == "*":
            escaped.append("\\2a")
        elif ch == "(":
            escaped.append("\\28")
        elif ch == ")":
            escaped.append("\\29")
        elif ch == "\x00":
            escaped.append("\\00")
        else:
            escaped.append(ch)
    return "".join(escaped)


def _ber_len(length: int) -> bytes:
    if length < 0x80:
        return bytes([length])
    encoded = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(encoded)]) + encoded


def _ber_tlv(tag: int, payload: bytes) -> bytes:
    return bytes([tag]) + _ber_len(len(payload)) + payload


def _ber_read_len(buf: bytes, offset: int) -> tuple[int, int]:
    first = buf[offset]
    offset += 1
    if first < 0x80:
        return first, offset
    nbytes = first & 0x7F
    if nbytes == 0 or offset + nbytes > len(buf):
        raise LDAPAuthError("Malformed BER length.")
    val = int.from_bytes(buf[offset : offset + nbytes], "big")
    return val, offset + nbytes


def _recv_ldap_message(
    sock,
    recv_buf: bytearray | None = None,
    *,
    max_bytes: int = _MAX_LDAP_MESSAGE_BYTES,
) -> bytes:
    buf = recv_buf if recv_buf is not None else bytearray()

    def _compute_expected_total() -> int | None:
        if len(buf) < 2:
            return None
        pos = 1
        if (buf[0] & 0x1F) == 0x1F:
            while pos < len(buf) and (buf[pos] & 0x80):
                pos += 1
                if pos > 10:
                    raise LDAPAuthError("Malformed BER tag.")
            pos += 1
        if pos >= len(buf):
            return None
        first_len = buf[pos]
        pos += 1
        if first_len < 0x80:
            total = pos + first_len
        elif first_len == 0x80:
            raise LDAPAuthError("Indefinite BER length is not supported.")
        else:
            nbytes = first_len & 0x7F
            if nbytes > 4:
                raise LDAPAuthError("BER length too large.")
            if pos + nbytes > len(buf):
                return None
            content_len = int.from_bytes(buf[pos : pos + nbytes], "big")
            pos += nbytes
            total = pos + content_len
        if total > max_bytes:
            raise LDAPAuthError("LDAP response exceeds maximum message size.")
        return total

    while True:
        expected_total = _compute_expected_total()
        if expected_total is not None and len(buf) >= expected_total:
            msg = bytes(buf[:expected_total])
            del buf[:expected_total]
            return msg
        chunk = sock.recv(4096)
        if not chunk:
            raise LDAPAuthError("Unexpected EOF from LDAP server.")
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise LDAPAuthError("LDAP response exceeds maximum message size.")


def _build_ldap_bind_request(bind_dn: str, password: str, *, message_id: int = 1) -> bytes:
    msg_id_tlv = _ber_tlv(0x02, message_id.to_bytes(max(1, (message_id.bit_length() + 7) // 8), "big"))
    version_tlv = _ber_tlv(0x02, b"\x03")
    name_tlv = _ber_tlv(0x04, bind_dn.encode("utf-8"))
    auth_tlv = _ber_tlv(0x80, password.encode("utf-8"))  # Simple auth [0] OCTET STRING
    bind_req = _ber_tlv(0x60, version_tlv + name_tlv + auth_tlv)
    return _ber_tlv(0x30, msg_id_tlv + bind_req)


def _build_ldap_starttls_request(*, message_id: int = 1) -> bytes:
    msg_id_tlv = _ber_tlv(0x02, message_id.to_bytes(max(1, (message_id.bit_length() + 7) // 8), "big"))
    oid_tlv = _ber_tlv(0x80, _STARTTLS_OID)
    ext_req = _ber_tlv(0x77, oid_tlv)
    return _ber_tlv(0x30, msg_id_tlv + ext_req)


def _unescape_rfc4515_assertion(raw_val: str) -> bytes:
    out = bytearray()
    i = 0
    while i < len(raw_val):
        if raw_val[i] == "\\" and i + 2 < len(raw_val):
            hex_part = raw_val[i + 1 : i + 3]
            if all(c in "0123456789abcdefABCDEF" for c in hex_part):
                out.append(int(hex_part, 16))
                i += 3
                continue
        out.extend(raw_val[i].encode("utf-8"))
        i += 1
    return bytes(out)


def _split_top_level_filters(body: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    start = -1
    for idx, ch in enumerate(body):
        if ch == "(":
            if depth == 0:
                start = idx
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                raise LDAPAuthError("Invalid LDAP search filter parentheses.")
            if depth == 0 and start >= 0:
                parts.append(body[start : idx + 1])
                start = -1
    if depth != 0 or not parts:
        raise LDAPAuthError("Invalid LDAP search filter syntax.")
    return parts


def _encode_ldap_filter(filter_str: str) -> bytes:
    text = filter_str.strip()
    if text.startswith("(") and text.endswith(")"):
        inner = text[1:-1].strip()
    else:
        inner = text
    if not inner:
        raise LDAPAuthError("Empty LDAP search filter.")
    if inner.startswith("&"):
        children = b"".join(_encode_ldap_filter(sub) for sub in _split_top_level_filters(inner[1:].strip()))
        return _ber_tlv(0xA0, children)
    if inner.startswith("|"):
        children = b"".join(_encode_ldap_filter(sub) for sub in _split_top_level_filters(inner[1:].strip()))
        return _ber_tlv(0xA1, children)
    if inner.startswith("!"):
        subs = _split_top_level_filters(inner[1:].strip())
        if len(subs) != 1:
            raise LDAPAuthError("LDAP NOT filter must have exactly one child.")
        return _ber_tlv(0xA2, _encode_ldap_filter(subs[0]))

    if "=" not in inner:
        raise LDAPAuthError("Unsupported LDAP search filter expression.")
    attr, raw_val = inner.split("=", 1)
    attr = attr.strip()
    if not attr:
        raise LDAPAuthError("LDAP filter missing attribute name.")
    if raw_val == "*":
        return _ber_tlv(0x87, attr.encode("utf-8"))
    if "*" in raw_val:
        segments = raw_val.split("*")
        sub_tlvs: list[bytes] = []
        if segments[0]:
            sub_tlvs.append(_ber_tlv(0x80, _unescape_rfc4515_assertion(segments[0])))
        for mid in segments[1:-1]:
            if mid:
                sub_tlvs.append(_ber_tlv(0x81, _unescape_rfc4515_assertion(mid)))
        if segments[-1]:
            sub_tlvs.append(_ber_tlv(0x82, _unescape_rfc4515_assertion(segments[-1])))
        return _ber_tlv(0xA4, _ber_tlv(0x04, attr.encode("utf-8")) + _ber_tlv(0x30, b"".join(sub_tlvs)))
    assertion_bytes = _unescape_rfc4515_assertion(raw_val)
    return _ber_tlv(0xA3, _ber_tlv(0x04, attr.encode("utf-8")) + _ber_tlv(0x04, assertion_bytes))


def _build_ldap_search_request(
    base_dn: str,
    filter_str: str,
    *,
    message_id: int = 2,
    size_limit: int = 2,
    time_limit: int = 5,
) -> bytes:
    msg_id_tlv = _ber_tlv(0x02, message_id.to_bytes(max(1, (message_id.bit_length() + 7) // 8), "big"))
    base_tlv = _ber_tlv(0x04, base_dn.encode("utf-8"))
    scope_tlv = _ber_tlv(0x0A, b"\x02")  # wholeSubtree(2)
    deref_tlv = _ber_tlv(0x0A, b"\x00")  # neverDerefAliases(0)
    size_tlv = _ber_tlv(0x02, size_limit.to_bytes(max(1, (size_limit.bit_length() + 7) // 8), "big"))
    time_tlv = _ber_tlv(0x02, time_limit.to_bytes(max(1, (time_limit.bit_length() + 7) // 8), "big"))
    types_only_tlv = _ber_tlv(0x01, b"\x00")
    filter_tlv = _encode_ldap_filter(filter_str)
    attrs_tlv = _ber_tlv(0x30, b"")
    search_req = _ber_tlv(
        0x63,
        base_tlv + scope_tlv + deref_tlv + size_tlv + time_tlv + types_only_tlv + filter_tlv + attrs_tlv,
    )
    return _ber_tlv(0x30, msg_id_tlv + search_req)


def _parse_ldap_result_code(packet: bytes, expected_tag: int) -> int:
    if len(packet) < 7 or packet[0] != 0x30:
        raise LDAPAuthError("Invalid LDAP response.")
    _, pos = _ber_read_len(packet, 1)
    if pos >= len(packet) or packet[pos] != 0x02:
        raise LDAPAuthError("Missing messageID in LDAP response.")
    id_len, pos = _ber_read_len(packet, pos + 1)
    pos += id_len
    if pos >= len(packet) or packet[pos] != expected_tag:
        raise LDAPAuthError("Unexpected LDAP response application tag.")
    _, pos = _ber_read_len(packet, pos + 1)
    if pos >= len(packet) or packet[pos] != 0x0A:
        raise LDAPAuthError("Missing resultCode in LDAP response.")
    rc_len, pos = _ber_read_len(packet, pos + 1)
    if rc_len < 1 or pos + rc_len > len(packet):
        raise LDAPAuthError("Malformed resultCode in LDAP response.")
    return int.from_bytes(packet[pos : pos + rc_len], "big")


def _parse_ldap_bind_result(packet: bytes) -> int:
    try:
        return _parse_ldap_result_code(packet, 0x61)
    except LDAPAuthError as exc:
        raise LDAPAuthError("Invalid LDAP BindResponse.") from exc


def _parse_ldap_search_response(packet: bytes) -> tuple[str, str | int]:
    if len(packet) < 5 or packet[0] != 0x30:
        raise LDAPAuthError("Invalid LDAP SearchResponse.")
    _, pos = _ber_read_len(packet, 1)
    if pos >= len(packet) or packet[pos] != 0x02:
        raise LDAPAuthError("Missing messageID in LDAP SearchResponse.")
    id_len, pos = _ber_read_len(packet, pos + 1)
    pos += id_len
    if pos >= len(packet):
        raise LDAPAuthError("Truncated LDAP SearchResponse.")
    tag = packet[pos]
    _, body_pos = _ber_read_len(packet, pos + 1)
    if tag == 0x64:  # SearchResultEntry
        if body_pos >= len(packet) or packet[body_pos] != 0x04:
            raise LDAPAuthError("Missing objectName in SearchResultEntry.")
        dn_len, dn_start = _ber_read_len(packet, body_pos + 1)
        if dn_start + dn_len > len(packet):
            raise LDAPAuthError("Malformed objectName in SearchResultEntry.")
        return "entry", packet[dn_start : dn_start + dn_len].decode("utf-8", errors="strict")
    if tag == 0x65:  # SearchResultDone
        return "done", _parse_ldap_result_code(packet, 0x65)
    if tag == 0x73:  # SearchResultReference
        return "ref", ""
    raise LDAPAuthError("Unexpected LDAP SearchResponse tag.")


def _build_ldap_ssl_context() -> ssl.SSLContext:
    ca_file = (getattr(settings, "LDAP_CA_CERT_FILE", "") or "").strip()
    ctx = ssl.create_default_context(cafile=ca_file if ca_file else None)
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = True
    return ctx


def _open_stdlib_ldap_socket(server_url: str, *, timeout: float = 5.0) -> tuple[socket.socket, bytearray]:
    parsed = urlsplit(server_url)
    scheme = (parsed.scheme or "ldap").lower()
    if scheme not in {"ldap", "ldaps"} or not parsed.hostname:
        raise LDAPAuthError("Unsupported LDAP_SERVER_URL.")
    port = parsed.port or (636 if scheme == "ldaps" else 389)
    use_starttls = bool(getattr(settings, "LDAP_STARTTLS", False))
    raw_sock = socket.create_connection((parsed.hostname, port), timeout=timeout)
    sock: socket.socket = raw_sock
    recv_buf = bytearray()
    try:
        sock.settimeout(timeout)
        if scheme == "ldaps":
            ctx = _build_ldap_ssl_context()
            sock = ctx.wrap_socket(raw_sock, server_hostname=parsed.hostname)
            sock.settimeout(timeout)
        elif use_starttls:
            sock.sendall(_build_ldap_starttls_request(message_id=1))
            ext_resp = _recv_ldap_message(sock, recv_buf)
            if _parse_ldap_result_code(ext_resp, 0x78) != 0:
                raise LDAPAuthError("LDAP StartTLS failed.")
            ctx = _build_ldap_ssl_context()
            sock = ctx.wrap_socket(sock, server_hostname=parsed.hostname)
            sock.settimeout(timeout)
        return sock, recv_buf
    except Exception:
        try:
            sock.close()
        except Exception:
            pass
        raise


def _ldap3_build_server(ldap3_mod, server_url: str, *, timeout: float):
    parsed = urlsplit(server_url)
    scheme = (parsed.scheme or "ldap").lower()
    if scheme not in {"ldap", "ldaps"} or not parsed.hostname:
        raise LDAPAuthError("Unsupported LDAP_SERVER_URL.")
    ca_file = (getattr(settings, "LDAP_CA_CERT_FILE", "") or "").strip()
    use_starttls = bool(getattr(settings, "LDAP_STARTTLS", False))
    use_ssl = scheme == "ldaps"
    if hasattr(ldap3_mod, "Tls") and (use_ssl or use_starttls or ca_file):
        tls_kwargs = {"validate": ssl.CERT_REQUIRED}
        if ca_file:
            tls_kwargs["ca_certs_file"] = ca_file
        tls_obj = ldap3_mod.Tls(**tls_kwargs)
        return ldap3_mod.Server(server_url, connect_timeout=timeout, use_ssl=use_ssl, tls=tls_obj)
    return ldap3_mod.Server(server_url, connect_timeout=timeout)


def _ldap_simple_bind(server_url: str, bind_dn: str, password: str, *, timeout: float = 5.0) -> bool:
    if not bind_dn or not password or "\x00" in password:
        return False
    use_starttls = bool(getattr(settings, "LDAP_STARTTLS", False))
    scheme = (urlsplit(server_url).scheme or "ldap").lower()

    try:
        import ldap3  # type: ignore[import-not-found]

        server = _ldap3_build_server(ldap3, server_url, timeout=timeout)
        conn = ldap3.Connection(
            server,
            user=bind_dn,
            password=password,
            authentication=ldap3.SIMPLE,
            receive_timeout=timeout,
            auto_bind=False,
        )
        try:
            if use_starttls and scheme == "ldap":
                conn.open()
                if not conn.start_tls():
                    raise LDAPAuthError("LDAP StartTLS failed.")
            return bool(conn.bind())
        finally:
            try:
                conn.unbind()
            except Exception:
                pass
    except ImportError:
        pass

    sock, recv_buf = _open_stdlib_ldap_socket(server_url, timeout=timeout)
    try:
        sock.sendall(
            _build_ldap_bind_request(bind_dn, password, message_id=2 if (use_starttls and scheme == "ldap") else 1)
        )
        resp = _recv_ldap_message(sock, recv_buf)
        return _parse_ldap_bind_result(resp) == 0
    finally:
        try:
            sock.close()
        except Exception:
            pass


def _ldap_search_and_bind(
    server_url: str,
    username: str,
    password: str,
    *,
    service_dn: str,
    service_password: str,
    search_base: str,
    search_filter: str,
    timeout: float = 5.0,
) -> bool:
    if not username or not password or "\x00" in password or not service_dn or not search_base:
        return False
    use_starttls = bool(getattr(settings, "LDAP_STARTTLS", False))
    scheme = (urlsplit(server_url).scheme or "ldap").lower()

    try:
        import ldap3  # type: ignore[import-not-found]

        server = _ldap3_build_server(ldap3, server_url, timeout=timeout)
        svc_conn = ldap3.Connection(
            server,
            user=service_dn,
            password=service_password,
            authentication=ldap3.SIMPLE,
            receive_timeout=timeout,
            auto_bind=False,
        )
        matched_dns: list[str] = []
        try:
            if use_starttls and scheme == "ldap":
                svc_conn.open()
                if not svc_conn.start_tls():
                    raise LDAPAuthError("LDAP StartTLS failed.")
            if not svc_conn.bind():
                return False
            scope = getattr(ldap3, "SUBTREE", "SUBTREE")
            svc_conn.search(
                search_base=search_base,
                search_filter=search_filter,
                search_scope=scope,
                attributes=[],
                size_limit=2,
            )
            entries = list(getattr(svc_conn, "entries", []) or [])
            if entries:
                for entry in entries:
                    dn_val = str(getattr(entry, "entry_dn", "") or "").strip()
                    if dn_val:
                        matched_dns.append(dn_val)
            else:
                for item in getattr(svc_conn, "response", []) or []:
                    if isinstance(item, dict) and item.get("type") == "searchResEntry" and item.get("dn"):
                        matched_dns.append(str(item["dn"]).strip())
        finally:
            try:
                svc_conn.unbind()
            except Exception:
                pass

        if len(matched_dns) != 1:
            return False
        return _ldap_simple_bind(server_url, matched_dns[0], password, timeout=timeout)
    except ImportError:
        pass

    sock, recv_buf = _open_stdlib_ldap_socket(server_url, timeout=timeout)
    matched_dns = []
    try:
        msg_id = 2 if (use_starttls and scheme == "ldap") else 1
        sock.sendall(_build_ldap_bind_request(service_dn, service_password, message_id=msg_id))
        bind_resp = _recv_ldap_message(sock, recv_buf)
        if _parse_ldap_bind_result(bind_resp) != 0:
            return False

        msg_id += 1
        sock.sendall(_build_ldap_search_request(search_base, search_filter, message_id=msg_id, size_limit=2))
        while True:
            search_msg = _recv_ldap_message(sock, recv_buf)
            kind, payload = _parse_ldap_search_response(search_msg)
            if kind == "entry" and isinstance(payload, str) and payload:
                matched_dns.append(payload)
            elif kind == "done":
                break
    finally:
        try:
            sock.close()
        except Exception:
            pass

    if len(matched_dns) != 1:
        return False
    return _ldap_simple_bind(server_url, matched_dns[0], password, timeout=timeout)


def authenticate_ldap(username: str, password: str):
    if not is_ldap_enabled():
        return None
    if not isinstance(password, str) or not password or "\x00" in password:
        return None
    cleaned_user = strip_nul(username or "").strip()
    if not cleaned_user or len(cleaned_user) > 150:
        return None

    server_url = (getattr(settings, "LDAP_SERVER_URL", "") or "").strip()
    user_attr = (getattr(settings, "LDAP_USER_ATTR", "uid") or "uid").strip()
    service_dn = (getattr(settings, "LDAP_BIND_DN", "") or "").strip()
    service_password = str(getattr(settings, "LDAP_BIND_PASSWORD", "") or "")
    search_base = (getattr(settings, "LDAP_USER_SEARCH_BASE", "") or "").strip()
    search_filter_tmpl = (
        getattr(settings, "LDAP_USER_SEARCH_FILTER", "(uid={username})") or "(uid={username})"
    ).strip()

    try:
        if service_dn and search_base:
            escaped_filter_user = _escape_ldap_filter_value(cleaned_user)
            search_filter = search_filter_tmpl.replace("{attr}", user_attr).replace("{username}", escaped_filter_user)
            bound = _ldap_search_and_bind(
                server_url,
                cleaned_user,
                password,
                service_dn=service_dn,
                service_password=service_password,
                search_base=search_base,
                search_filter=search_filter,
            )
        else:
            template = (getattr(settings, "LDAP_BIND_DN_TEMPLATE", "") or "").strip()
            escaped_user = _escape_ldap_dn_value(cleaned_user)
            if "{username}" in template:
                bind_dn = template.replace("{attr}", user_attr).replace("{username}", escaped_user)
            elif template:
                bind_dn = f"{user_attr}={escaped_user},{template.lstrip(',')}"
            else:
                bind_dn = f"{user_attr}={escaped_user}"
            bound = _ldap_simple_bind(server_url, bind_dn, password)
    except Exception:
        logger.warning("LDAP authentication error for username=%s", cleaned_user, exc_info=True)
        return None

    if not bound:
        return None

    user_model = get_user_model()
    user = user_model.objects.filter(username__iexact=cleaned_user).first()
    if user is None and bool(getattr(settings, "LDAP_AUTO_CREATE_USER", False)):
        safe_name = _sanitize_username_candidate(cleaned_user)
        if safe_name:
            try:
                with transaction.atomic():
                    user = user_model.objects.filter(username__iexact=safe_name).first()
                    if user is None:
                        user = user_model.objects.create(username=safe_name, is_active=True)
                        user.set_unusable_password()
                        user.save(update_fields=["password"])
                        UserAccountState.objects.get_or_create(
                            user=user,
                            defaults={"must_change_password": False, "onboarding_dismissed": False},
                        )
            except IntegrityError:
                user = user_model.objects.filter(username__iexact=safe_name).first()
    if user is None or not user.is_active:
        return None
    return user
