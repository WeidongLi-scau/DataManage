from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import socket
import ssl
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction

from ..models import UserAccountState
from .validation import strip_nul

logger = logging.getLogger(__name__)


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
    issuer = (getattr(settings, "OIDC_ISSUER", "") or "").strip().rstrip("/")

    if (not auth_url or not token_url) and issuer:
        cache_key = f"oidc_discovery:{hashlib.sha256(issuer.encode('utf-8')).hexdigest()[:16]}"
        doc = None
        try:
            doc = cache.get(cache_key)
        except Exception:
            doc = None
        if not isinstance(doc, dict):
            doc = _http_json(f"{issuer}/.well-known/openid-configuration")
            try:
                cache.set(cache_key, doc, timeout=300)
            except Exception:
                pass
        auth_url = auth_url or str(doc.get("authorization_endpoint") or "").strip()
        token_url = token_url or str(doc.get("token_endpoint") or "").strip()
        userinfo_url = userinfo_url or str(doc.get("userinfo_endpoint") or "").strip()

    if not auth_url or not token_url:
        raise OIDCAuthError("OIDC authorization_endpoint and token_endpoint must be configured.")
    return {
        "authorization_endpoint": auth_url,
        "token_endpoint": token_url,
        "userinfo_endpoint": userinfo_url,
    }


def resolve_oidc_redirect_uri(request, *, callback_path: str = "/login/oidc/callback/") -> str:
    configured = (getattr(settings, "OIDC_REDIRECT_URI", "") or "").strip()
    if configured:
        return configured
    return request.build_absolute_uri(callback_path)


def build_oidc_authorize_url(
    request,
    *,
    state: str,
    nonce: str,
    callback_path: str = "/login/oidc/callback/",
) -> str:
    endpoints = get_oidc_endpoints()
    redirect_uri = resolve_oidc_redirect_uri(request, callback_path=callback_path)
    params = urlencode(
        {
            "response_type": "code",
            "client_id": (getattr(settings, "OIDC_CLIENT_ID", "") or "").strip(),
            "redirect_uri": redirect_uri,
            "scope": (getattr(settings, "OIDC_SCOPE", "") or "openid profile email").strip(),
            "state": state,
            "nonce": nonce,
        }
    )
    sep = "&" if "?" in endpoints["authorization_endpoint"] else "?"
    return f"{endpoints['authorization_endpoint']}{sep}{params}"


def exchange_oidc_code(code: str, *, redirect_uri: str) -> dict:
    endpoints = get_oidc_endpoints()
    body = urlencode(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": (getattr(settings, "OIDC_CLIENT_ID", "") or "").strip(),
            "client_secret": (getattr(settings, "OIDC_CLIENT_SECRET", "") or "").strip(),
        }
    ).encode("utf-8")
    return _http_json(
        endpoints["token_endpoint"],
        method="POST",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )


def _decode_jwt_payload(jwt_token: str) -> dict:
    if not isinstance(jwt_token, str) or jwt_token.count(".") != 2:
        return {}
    segment = jwt_token.split(".")[1]
    padded = segment + ("=" * ((-len(segment)) % 4))
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        payload = json.loads(decoded.decode("utf-8"))
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def fetch_oidc_claims(token_response: dict, *, expected_nonce: str = "") -> dict:
    if not isinstance(token_response, dict):
        raise OIDCAuthError("Invalid OIDC token response.")
    id_token = str(token_response.get("id_token") or "").strip()
    access_token = str(token_response.get("access_token") or "").strip()
    claims: dict = {}
    if id_token:
        id_claims = _decode_jwt_payload(id_token)
        if not id_claims:
            raise OIDCAuthError("Invalid OIDC id_token payload.")
        if expected_nonce:
            token_nonce = str(id_claims.get("nonce") or "")
            if not token_nonce or not hmac.compare_digest(token_nonce, expected_nonce):
                raise OIDCAuthError("OIDC nonce mismatch.")
        claims.update(id_claims)

    endpoints = get_oidc_endpoints()
    userinfo_url = endpoints.get("userinfo_endpoint") or ""
    if userinfo_url and access_token:
        userinfo = _http_json(
            userinfo_url,
            method="GET",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if claims.get("sub") and userinfo.get("sub") and str(claims["sub"]) != str(userinfo["sub"]):
            raise OIDCAuthError("OIDC userinfo subject mismatch.")
        claims.update(userinfo)

    if not claims:
        raise OIDCAuthError("OIDC response did not include user claims.")
    return claims


def _sanitize_username_candidate(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9@.+-_]", "_", strip_nul(raw).strip())
    return cleaned[:150].strip("_")


def resolve_oidc_user(claims: dict):
    user_model = get_user_model()
    preferred_username = strip_nul(str(claims.get("preferred_username") or "")).strip()
    email = strip_nul(str(claims.get("email") or "")).strip()
    sub = strip_nul(str(claims.get("sub") or "")).strip()

    user = None
    if preferred_username:
        user = user_model.objects.filter(username__iexact=preferred_username).first()
    if user is None and email:
        email_matches = list(user_model.objects.filter(email__iexact=email)[:2])
        if len(email_matches) == 1:
            user = email_matches[0]
    if user is None and sub:
        user = user_model.objects.filter(username__iexact=sub).first()

    if user is None and bool(getattr(settings, "OIDC_AUTO_CREATE_USER", False)):
        base_username = (
            _sanitize_username_candidate(preferred_username)
            or _sanitize_username_candidate(email.split("@")[0] if "@" in email else "")
            or _sanitize_username_candidate(f"oidc_{sub}" if sub else "")
        )
        if base_username:
            candidate = base_username
            suffix = 2
            while user_model.objects.filter(username__iexact=candidate).exists():
                tag = f"_{suffix}"
                candidate = f"{base_username[: 150 - len(tag)]}{tag}"
                suffix += 1
            with transaction.atomic():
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

    if user is None or not user.is_active:
        return None
    return user


# ---------------------------------------------------------------------------
# Pluggable LDAP Simple-Bind Adapter (ldap3 if installed, else stdlib BER)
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


def _build_ldap_bind_request(bind_dn: str, password: str, *, message_id: int = 1) -> bytes:
    msg_id_tlv = _ber_tlv(0x02, message_id.to_bytes(1, "big"))
    version_tlv = _ber_tlv(0x02, b"\x03")
    name_tlv = _ber_tlv(0x04, bind_dn.encode("utf-8"))
    auth_tlv = _ber_tlv(0x80, password.encode("utf-8"))  # Simple auth [0] OCTET STRING
    bind_req = _ber_tlv(0x60, version_tlv + name_tlv + auth_tlv)
    return _ber_tlv(0x30, msg_id_tlv + bind_req)


def _parse_ldap_bind_result(packet: bytes) -> int:
    if len(packet) < 7 or packet[0] != 0x30:
        raise LDAPAuthError("Invalid LDAP BindResponse.")
    _, pos = _ber_read_len(packet, 1)
    if pos >= len(packet) or packet[pos] != 0x02:
        raise LDAPAuthError("Missing messageID in LDAP BindResponse.")
    id_len, pos = _ber_read_len(packet, pos + 1)
    pos += id_len
    if pos >= len(packet) or packet[pos] != 0x61:
        raise LDAPAuthError("Expected BindResponse application tag.")
    _, pos = _ber_read_len(packet, pos + 1)
    if pos >= len(packet) or packet[pos] != 0x0A:
        raise LDAPAuthError("Missing resultCode in LDAP BindResponse.")
    rc_len, pos = _ber_read_len(packet, pos + 1)
    if rc_len < 1 or pos + rc_len > len(packet):
        raise LDAPAuthError("Malformed resultCode in LDAP BindResponse.")
    return int.from_bytes(packet[pos : pos + rc_len], "big")


def _ldap_simple_bind(server_url: str, bind_dn: str, password: str, *, timeout: float = 5.0) -> bool:
    try:
        import ldap3  # type: ignore[import-not-found]

        server = ldap3.Server(server_url, connect_timeout=timeout)
        conn = ldap3.Connection(
            server,
            user=bind_dn,
            password=password,
            authentication=ldap3.SIMPLE,
            receive_timeout=timeout,
            auto_bind=False,
        )
        try:
            return bool(conn.bind())
        finally:
            try:
                conn.unbind()
            except Exception:
                pass
    except ImportError:
        pass

    parsed = urlsplit(server_url)
    scheme = (parsed.scheme or "ldap").lower()
    if scheme not in {"ldap", "ldaps"} or not parsed.hostname:
        raise LDAPAuthError("Unsupported LDAP_SERVER_URL.")
    port = parsed.port or (636 if scheme == "ldaps" else 389)
    raw_sock = socket.create_connection((parsed.hostname, port), timeout=timeout)
    sock = raw_sock
    try:
        if scheme == "ldaps":
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(raw_sock, server_hostname=parsed.hostname)
        sock.settimeout(timeout)
        sock.sendall(_build_ldap_bind_request(bind_dn, password))
        resp = sock.recv(4096)
        return _parse_ldap_bind_result(resp) == 0
    finally:
        try:
            sock.close()
        except Exception:
            pass


def authenticate_ldap(username: str, password: str):
    if not is_ldap_enabled():
        return None
    cleaned_user = strip_nul(username or "").strip()
    if not cleaned_user or not password:
        return None
    if len(cleaned_user) > 150:
        return None

    server_url = (getattr(settings, "LDAP_SERVER_URL", "") or "").strip()
    template = (getattr(settings, "LDAP_BIND_DN_TEMPLATE", "") or "").strip()
    user_attr = (getattr(settings, "LDAP_USER_ATTR", "uid") or "uid").strip()
    escaped_user = _escape_ldap_dn_value(cleaned_user)
    if "{username}" in template:
        bind_dn = template.replace("{attr}", user_attr).replace("{username}", escaped_user)
    elif template:
        bind_dn = f"{user_attr}={escaped_user},{template.lstrip(',')}"
    else:
        bind_dn = f"{user_attr}={escaped_user}"

    try:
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
        if safe_name and not user_model.objects.filter(username__iexact=safe_name).exists():
            with transaction.atomic():
                user = user_model.objects.create(username=safe_name, is_active=True)
                user.set_unusable_password()
                user.save(update_fields=["password"])
                UserAccountState.objects.get_or_create(
                    user=user,
                    defaults={"must_change_password": False, "onboarding_dismissed": False},
                )
    if user is None or not user.is_active:
        return None
    return user
