from datetime import timedelta
import hmac
import ipaddress
import logging
import re
import secrets
import time

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Prefetch, Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

import library.views as views_pkg

from ..forms import LoginForm, PersonalAccessTokenCreateForm, PersonalProfileForm, TeamInfoPasswordChangeForm
from ..models import (
    ArchiveGroup,
    AuditLog,
    GroupMembership,
    PersonalAccessToken,
    UserAccountState,
    UserSession,
    UserTOTPDevice,
)
from ..permissions import accessible_groups, is_auditor, is_ops_admin, is_restricted_security_role
from ..services.audit import build_audit_diff
from ..services.oidc_ldap import (
    OIDCAuthError,
    authenticate_ldap,
    build_oidc_authorize_url,
    exchange_oidc_code,
    fetch_oidc_claims,
    generate_pkce_pair,
    is_oidc_enabled,
    resolve_oidc_redirect_uri,
    resolve_oidc_user,
)
from ..services.skill_bundle import get_skill_bundle_artifacts, skill_bundle_available
from ..services.totp import (
    build_totp_uri,
    consume_recovery_code,
    decrypt_totp_secret,
    encrypt_totp_secret,
    generate_recovery_codes,
    generate_totp_secret,
    render_totp_qr_svg,
    verify_device_totp,
    verify_totp_code,
)
from ..services.validation import MAX_DB_INT32, parse_ascii_int, strip_nul
from ._helpers import _audit, _call_audit, _call_public_audit, _compat, audit, staff_view

logger = logging.getLogger(__name__)

_PENDING_2FA_TTL_SECONDS = 300


def _safe_reverse(viewname: str, *args) -> str:
    try:
        return reverse(viewname, args=args)
    except NoReverseMatch:
        return ""


def _trusted_proxy_networks():
    networks = []
    for cidr in getattr(settings, "TRUSTED_PROXY_CIDRS", []):
        try:
            networks.append(ipaddress.ip_network(cidr, strict=False))
        except ValueError:
            logger.warning("Ignoring invalid TRUSTED_PROXY_CIDRS entry: %s", cidr)
    return networks


def _parse_ip(raw_value):
    try:
        addr = ipaddress.ip_address((raw_value or "").strip())
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        return addr.ipv4_mapped
    return addr


def _get_client_ip(request):
    remote_raw = (request.META.get("REMOTE_ADDR") or "").strip()
    remote_ip = _parse_ip(remote_raw)
    trusted_networks = _trusted_proxy_networks()
    if not remote_ip or not trusted_networks or not any(remote_ip in net for net in trusted_networks):
        return str(remote_ip) if remote_ip else remote_raw

    forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded_for:
        for candidate_raw in reversed([part.strip() for part in forwarded_for.split(",") if part.strip()]):
            candidate_ip = _parse_ip(candidate_raw)
            if candidate_ip and not any(candidate_ip in net for net in trusted_networks):
                return str(candidate_ip)

    real_ip = _parse_ip(request.META.get("HTTP_X_REAL_IP", ""))
    if real_ip and not any(real_ip in net for net in trusted_networks):
        return str(real_ip)
    if real_ip:
        return str(real_ip)
    return str(remote_ip)


_ORIG_GET_CLIENT_IP = _get_client_ip


def parse_device_label(user_agent: str) -> str:
    ua = strip_nul(user_agent or "").strip()
    if not ua:
        return "未知设备"
    lowered = ua.lower()
    if "curl/" in lowered:
        return "命令行 (curl)"
    if "python-requests" in lowered or "python-urllib" in lowered or "httpx/" in lowered:
        return "Python 客户端"

    browser = "浏览器"
    if "edg/" in lowered or "edge/" in lowered:
        browser = "Edge"
    elif "opr/" in lowered or "opera" in lowered:
        browser = "Opera"
    elif "firefox/" in lowered:
        browser = "Firefox"
    elif "chrome/" in lowered or "crios/" in lowered:
        browser = "Chrome"
    elif "safari/" in lowered:
        browser = "Safari"

    os_name = ""
    if "iphone" in lowered or "ipad" in lowered or "cpu os" in lowered:
        os_name = "iOS"
    elif "android" in lowered:
        os_name = "Android"
    elif "windows" in lowered:
        os_name = "Windows"
    elif "mac os x" in lowered or "macintosh" in lowered:
        os_name = "macOS"
    elif "linux" in lowered:
        os_name = "Linux"

    return f"{browser} · {os_name}" if os_name else browser


def record_user_session(request, user, *, client_ip: str = "") -> UserSession | None:
    if user is None or not getattr(user, "pk", None):
        return None
    session = getattr(request, "session", None)
    if session is None:
        return None
    if not session.session_key:
        session.save()
    session_key = str(session.session_key or "")[:64]
    if not session_key:
        return None
    resolved_ip = client_ip or _compat("_get_client_ip", _get_client_ip, _ORIG_GET_CLIENT_IP, "library.views")(request)
    parsed_ip = _parse_ip(resolved_ip)
    ip_str = str(parsed_ip) if parsed_ip is not None else None
    ua = strip_nul(request.META.get("HTTP_USER_AGENT") or "").strip()[:255]
    device_label = parse_device_label(ua)[:120]
    sess_obj, _ = UserSession.objects.update_or_create(
        session_key=session_key,
        defaults={
            "user": user,
            "user_agent": ua,
            "ip_address": ip_str,
            "device_label": device_label,
            "revoked_at": None,
        },
    )
    throttle_seconds = max(0, int(getattr(settings, "USER_SESSION_LAST_SEEN_THROTTLE_SECONDS", 300)))
    if throttle_seconds > 0:
        try:
            cache.set(f"usess_seen:v1:{session_key}", 1, timeout=throttle_seconds)
        except Exception:
            pass
    return sess_obj


def revoke_session_record(user_session: UserSession, *, now=None) -> bool:
    if user_session is None or user_session.revoked_at is not None:
        return False
    current = now or timezone.now()
    with transaction.atomic():
        Session.objects.filter(session_key=user_session.session_key).delete()
        user_session.revoked_at = current
        user_session.save(update_fields=["revoked_at"])
    return True


def revoke_user_sessions(user, *, exclude_session_key: str | None = None, now=None) -> int:
    if user is None or not getattr(user, "pk", None):
        return 0
    current = now or timezone.now()
    with transaction.atomic():
        qs = UserSession.objects.select_for_update().filter(user=user, revoked_at__isnull=True)
        if exclude_session_key:
            qs = qs.exclude(session_key=exclude_session_key)
        sessions = list(qs)
        if not sessions:
            return 0
        keys = [s.session_key for s in sessions if s.session_key]
        if keys:
            Session.objects.filter(session_key__in=keys).delete()
        UserSession.objects.filter(pk__in=[s.pk for s in sessions]).update(revoked_at=current)
        return len(sessions)


def _is_login_throttled(username, client_ip):
    window_seconds = getattr(settings, "LOGIN_THROTTLE_WINDOW_SECONDS", 300)
    user_limit = getattr(settings, "LOGIN_THROTTLE_LIMIT", 5)
    ip_limit = getattr(settings, "LOGIN_THROTTLE_IP_LIMIT", 20)
    if window_seconds <= 0 or (user_limit <= 0 and ip_limit <= 0):
        return False

    cutoff = timezone.now() - timedelta(seconds=window_seconds)
    norm_ip = str(client_ip or "").strip()[:64]
    if ip_limit > 0:
        ip_failures = AuditLog.objects.filter(
            action="login.failure",
            created_at__gte=cutoff,
            remote_ip=norm_ip,
        ).count()
        if ip_failures >= ip_limit:
            return True

    raw_username = (username or "").strip()
    user_key = raw_username.casefold()
    if user_limit > 0 and user_key:
        entries = (
            AuditLog.objects.filter(
                created_at__gte=cutoff,
                remote_ip=norm_ip,
            )
            .filter(Q(action="login.failure") | Q(action="login.success", actor__username__iexact=raw_username))
            .select_related("actor")
            .order_by("-created_at", "-pk")
        )
        consecutive_user_failures = 0
        for entry in entries:
            details = entry.details or {}
            entry_ip = entry.remote_ip or details.get("remote_ip") or ""
            if entry.action == "login.success":
                if entry.actor_id and entry.actor.username.casefold() == user_key and entry_ip == norm_ip:
                    break
                continue
            if (details.get("username") or "").strip().casefold() == user_key and entry_ip == norm_ip:
                consecutive_user_failures += 1
                if consecutive_user_failures >= user_limit:
                    return True
    return False


def _clear_pending_2fa(session) -> None:
    if session is None:
        return
    for key in (
        "_pending_2fa_user_id",
        "_pending_2fa_expires",
        "_pending_2fa_next",
        "_pending_2fa_auth_method",
    ):
        session.pop(key, None)


def _complete_user_login(request, user, *, client_ip: str, next_url: str = "", auth_method: str = "password"):
    account_state, _ = UserAccountState.objects.get_or_create(
        user=user, defaults={"must_change_password": user.last_login is None}
    )
    login(request, user)
    record_user_session(request, user, client_ip=client_ip)
    AuditLog.objects.create(
        actor=user,
        action="login.success",
        details={"remote_ip": client_ip, "auth_method": auth_method},
    )
    if account_state.must_change_password:
        request.session["must_change_password"] = True
        return redirect("first_password_change")
    if next_url and url_has_allowed_host_and_scheme(next_url, {request.get_host()}, require_https=request.is_secure()):
        return redirect(next_url)
    return redirect("workbench" if account_state.start_on_workbench else "home")


def _begin_2fa_or_complete_login(request, user, *, client_ip: str, next_url: str = "", auth_method: str = "password"):
    if UserTOTPDevice.objects.filter(user=user, is_confirmed=True).exists():
        request.session["_pending_2fa_user_id"] = user.pk
        request.session["_pending_2fa_expires"] = int(time.time()) + _PENDING_2FA_TTL_SECONDS
        if next_url and url_has_allowed_host_and_scheme(
            next_url, {request.get_host()}, require_https=request.is_secure()
        ):
            request.session["_pending_2fa_next"] = next_url
        else:
            request.session.pop("_pending_2fa_next", None)
        request.session["_pending_2fa_auth_method"] = auth_method
        return redirect(_safe_reverse("login_2fa") or "/login/2fa/")
    return _complete_user_login(request, user, client_ip=client_ip, next_url=next_url, auth_method=auth_method)


@never_cache
def login_view(request):
    if request.user.is_authenticated:
        return redirect("home")
    if request.GET.get("cancel_2fa"):
        _clear_pending_2fa(request.session)
    next_url = (request.POST.get("next") or request.GET.get("next") or "").strip()
    if next_url and not url_has_allowed_host_and_scheme(
        next_url, {request.get_host()}, require_https=request.is_secure()
    ):
        next_url = ""
    oidc_enabled = is_oidc_enabled()
    oidc_login_url = _safe_reverse("login_oidc") or "/login/oidc/"
    if next_url and oidc_enabled:
        from urllib.parse import urlencode

        oidc_login_url = f"{oidc_login_url}?{urlencode({'next': next_url})}"

    form = LoginForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        client_ip = _compat("_get_client_ip", _get_client_ip, _ORIG_GET_CLIENT_IP, "library.views")(request)
        username = form.cleaned_data["username"].strip()
        if _is_login_throttled(username, client_ip):
            form.add_error(None, "登录尝试过于频繁，请 5 分钟后再试。")
            return render(
                request,
                "library/login.html",
                {
                    "form": form,
                    "oidc_enabled": oidc_enabled,
                    "oidc_login_url": oidc_login_url,
                    "next_url": next_url,
                },
                status=429,
            )
        auth_method = "password"
        user = views_pkg.authenticate(
            request,
            username=form.cleaned_data["username"],
            password=form.cleaned_data["password"],
        )
        if user is None:
            ldap_user = authenticate_ldap(username, form.cleaned_data["password"])
            if ldap_user is not None:
                user = ldap_user
                auth_method = "ldap"
                AuditLog.objects.create(
                    actor=user,
                    action="auth.ldap.login",
                    object_type="User",
                    object_id=str(user.pk),
                    details={"remote_ip": client_ip},
                )
        if user is not None and user.is_active:
            return _begin_2fa_or_complete_login(
                request,
                user,
                client_ip=client_ip,
                next_url=next_url,
                auth_method=auth_method,
            )
        AuditLog.objects.create(
            action="login.failure",
            details={
                "username": username,
                "remote_ip": client_ip,
            },
        )
        form.add_error(None, "用户名或密码不正确，或账户已停用。")
    return render(
        request,
        "library/login.html",
        {
            "form": form,
            "oidc_enabled": oidc_enabled,
            "oidc_login_url": oidc_login_url,
            "next_url": next_url,
        },
    )


@never_cache
def login_2fa(request):
    if request.user.is_authenticated:
        return redirect("home")
    pending_uid = request.session.get("_pending_2fa_user_id")
    pending_expires = request.session.get("_pending_2fa_expires")
    if not pending_uid or not isinstance(pending_expires, (int, float)) or time.time() > float(pending_expires):
        _clear_pending_2fa(request.session)
        messages.warning(request, "双因素认证会话已超时或无效，请重新登录。")
        return redirect("login")

    user = get_user_model().objects.filter(pk=pending_uid, is_active=True).first()
    device = UserTOTPDevice.objects.filter(user=user, is_confirmed=True).first() if user is not None else None
    if user is None or device is None:
        _clear_pending_2fa(request.session)
        return redirect("login")

    error_message = ""
    status_code = 200
    if request.method == "POST":
        client_ip = _compat("_get_client_ip", _get_client_ip, _ORIG_GET_CLIENT_IP, "library.views")(request)
        if _is_login_throttled(user.username, client_ip):
            error_message = "验证尝试过于频繁，请 5 分钟后再试。"
            status_code = 429
        else:
            raw_code = strip_nul(request.POST.get("code") or "").strip()
            compact = re.sub(r"[\s-]+", "", raw_code)
            is_six_digit_totp = bool(re.fullmatch(r"\d{6}", compact))
            verified = False
            if is_six_digit_totp:
                try:
                    verified = verify_device_totp(device, compact)
                except ValueError:
                    logger.warning("TOTP device verification raised ValueError for user_id=%s", user.pk)
                    verified = False
            elif compact:
                if consume_recovery_code(device, raw_code):
                    verified = True
                    AuditLog.objects.create(
                        actor=user,
                        action="auth.totp.recovery_used",
                        object_type="UserTOTPDevice",
                        object_id=str(device.pk),
                        details={
                            "remote_ip": client_ip,
                            "remaining_codes": len(device.recovery_codes_hashes or []),
                        },
                    )
            if verified:
                pending_next = request.session.get("_pending_2fa_next", "")
                auth_method = request.session.get("_pending_2fa_auth_method", "password")
                _clear_pending_2fa(request.session)
                return _complete_user_login(
                    request,
                    user,
                    client_ip=client_ip,
                    next_url=pending_next,
                    auth_method=f"{auth_method}+totp",
                )
            AuditLog.objects.create(
                action="login.failure",
                details={
                    "username": user.username,
                    "remote_ip": client_ip,
                    "reason": "invalid_2fa_code",
                },
            )
            error_message = "验证码无效或安全设备状态异常，请使用恢复码或联系管理员重置。"

    return render(
        request,
        "library/login_2fa.html",
        {
            "pending_username": user.username,
            "error_message": error_message,
        },
        status=status_code,
    )


@never_cache
def oidc_login(request):
    if not is_oidc_enabled():
        raise Http404
    if request.user.is_authenticated:
        return redirect("home")
    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    code_verifier, code_challenge = generate_pkce_pair()
    request.session["_oidc_state"] = state
    request.session["_oidc_nonce"] = nonce
    request.session["_oidc_code_verifier"] = code_verifier
    next_url = (request.GET.get("next") or "").strip()
    if next_url and url_has_allowed_host_and_scheme(next_url, {request.get_host()}, require_https=request.is_secure()):
        request.session["_oidc_next"] = next_url
    else:
        request.session.pop("_oidc_next", None)
    callback_path = _safe_reverse("login_oidc_callback") or "/login/oidc/callback/"
    try:
        authorize_url = build_oidc_authorize_url(
            request,
            state=state,
            nonce=nonce,
            code_challenge=code_challenge,
            code_challenge_method="S256",
            callback_path=callback_path,
        )
    except OIDCAuthError:
        messages.error(request, "统一认证服务配置异常，请联系管理员。")
        return redirect("login")
    return redirect(authorize_url)


@never_cache
def oidc_callback(request):
    if not is_oidc_enabled():
        raise Http404
    client_ip = _compat("_get_client_ip", _get_client_ip, _ORIG_GET_CLIENT_IP, "library.views")(request)
    expected_state = request.session.pop("_oidc_state", "")
    expected_nonce = request.session.pop("_oidc_nonce", "")
    code_verifier = request.session.pop("_oidc_code_verifier", "")
    next_url = request.session.pop("_oidc_next", "")

    received_state = strip_nul(request.GET.get("state") or "").strip()
    if (
        not expected_state
        or not received_state
        or not hmac.compare_digest(expected_state, received_state)
        or not expected_nonce
    ):
        AuditLog.objects.create(
            action="login.failure",
            details={"remote_ip": client_ip, "reason": "oidc_state_mismatch"},
        )
        messages.error(request, "统一认证状态校验失败，请重新发起登录。")
        return redirect("login")

    if request.GET.get("error"):
        AuditLog.objects.create(
            action="login.failure",
            details={"remote_ip": client_ip, "reason": "oidc_provider_error"},
        )
        messages.error(request, "统一认证未完成授权，请重试或使用本地账户登录。")
        return redirect("login")

    code = strip_nul(request.GET.get("code") or "").strip()
    if not code:
        messages.error(request, "统一认证回调缺少授权码。")
        return redirect("login")

    callback_path = _safe_reverse("login_oidc_callback") or "/login/oidc/callback/"
    redirect_uri = resolve_oidc_redirect_uri(request, callback_path=callback_path)
    try:
        token_payload = exchange_oidc_code(code, redirect_uri=redirect_uri, code_verifier=code_verifier)
        claims = fetch_oidc_claims(token_payload, expected_nonce=expected_nonce)
        user = resolve_oidc_user(claims)
    except OIDCAuthError:
        AuditLog.objects.create(
            action="login.failure",
            details={"remote_ip": client_ip, "reason": "oidc_exchange_failed"},
        )
        messages.error(request, "统一认证票据校验失败，请重试。")
        return redirect("login")

    if user is None:
        AuditLog.objects.create(
            action="login.failure",
            details={"remote_ip": client_ip, "reason": "oidc_user_not_found"},
        )
        messages.error(request, "未匹配到有效的本地授权账户，请联系管理员。")
        return redirect("login")

    AuditLog.objects.create(
        actor=user,
        action="auth.oidc.login",
        object_type="User",
        object_id=str(user.pk),
        details={"remote_ip": client_ip},
    )
    return _begin_2fa_or_complete_login(
        request,
        user,
        client_ip=client_ip,
        next_url=next_url,
        auth_method="oidc",
    )


def _revoke_active_pats_for_user(user, *, now=None) -> tuple[list[int], list[str]]:
    revoke_all = getattr(PersonalAccessToken, "revoke_all_active_for_user", None)
    if callable(revoke_all):
        return revoke_all(user, now=now)
    current = now or timezone.now()
    active_pats = list(
        PersonalAccessToken.objects.select_for_update()
        .filter(user=user, revoked_at__isnull=True)
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=current))
        .order_by("pk")
    )
    token_ids = [tok.pk for tok in active_pats]
    token_prefixes = [tok.prefix for tok in active_pats]
    if token_ids:
        PersonalAccessToken.objects.filter(pk__in=token_ids).update(revoked_at=current)
    return token_ids, token_prefixes


def _load_own_tokens(user) -> list[PersonalAccessToken]:
    allowed_ids = set(accessible_groups(user).values_list("pk", flat=True))
    tokens = list(
        PersonalAccessToken.objects.filter(user=user)
        .prefetch_related(Prefetch("allowed_groups", queryset=ArchiveGroup.objects.order_by("name", "pk")))
        .order_by("-created_at", "-pk")
    )
    for tok in tokens:
        raw_groups = list(tok.allowed_groups.all())
        tok.effective_allowed_groups = [g for g in raw_groups if g.is_active and g.pk in allowed_ids]
    return tokens


@login_required
@never_cache
def first_password_change(request):
    must_change_attr = getattr(request, "must_change_password", None)
    if must_change_attr is False:
        return redirect("home")
    if must_change_attr is None and (
        not request.session.get("must_change_password")
        and not UserAccountState.objects.filter(user=request.user, must_change_password=True).exists()
    ):
        return redirect("home")
    form = TeamInfoPasswordChangeForm(request.user, request.POST or None)
    if request.method == "POST" and form.is_valid():
        state_before = UserAccountState.objects.filter(user=request.user).first()
        before_must_change = bool(state_before.must_change_password) if state_before else True
        should_revoke = (
            bool(form.cleaned_data.get("revoke_existing_tokens", False))
            if "revoke_existing_tokens_present" in request.POST
            else True
        )
        now = timezone.now()
        revoked_token_ids: list[int] = []
        revoked_token_prefixes: list[str] = []
        with transaction.atomic():
            user = form.save()
            UserAccountState.objects.update_or_create(user=user, defaults={"must_change_password": False})
            if should_revoke:
                revoked_token_ids, revoked_token_prefixes = _revoke_active_pats_for_user(user, now=now)
        update_session_auth_hash(request, user)
        request.session.pop("must_change_password", None)
        if revoked_token_ids:
            _call_public_audit(
                audit,
                user,
                "token.revoke",
                user,
                token_prefixes=revoked_token_prefixes,
                revoked_token_ids=revoked_token_ids,
                revoked_count=len(revoked_token_ids),
                reason="initial_password_change",
            )
        _call_audit(
            _audit,
            request,
            "account.initial_password.changed",
            user,
            revoke_existing_tokens=should_revoke,
            revoked_token_count=len(revoked_token_ids),
            revoked_token_ids=revoked_token_ids,
            revoked_token_prefixes=revoked_token_prefixes,
            before={"must_change_password": before_must_change},
            after={"must_change_password": False},
        )
        if revoked_token_ids:
            messages.success(request, f"密码已更新，并已吊销 {len(revoked_token_ids)} 个现有访问令牌。")
        else:
            messages.success(request, "密码已更新。")
        return redirect("home")
    return render(request, "library/password_change.html", {"form": form, "must_change_password": True})


@login_required
@require_POST
def logout_view(request):
    _call_audit(_audit, request, "logout")
    session_key = getattr(getattr(request, "session", None), "session_key", None)
    if session_key:
        UserSession.objects.filter(user=request.user, session_key=session_key, revoked_at__isnull=True).update(
            revoked_at=timezone.now()
        )
    logout(request)
    return redirect("login")


@login_required
@require_POST
def account_onboarding_dismiss(request):
    state = UserAccountState.objects.filter(user=request.user).first()
    if state is not None:
        if not state.onboarding_dismissed:
            state.onboarding_dismissed = True
            state.save(update_fields=["onboarding_dismissed"])
    else:
        UserAccountState.objects.create(
            user=request.user,
            must_change_password=bool(getattr(request, "must_change_password", False)),
            onboarding_dismissed=True,
        )
    request._cached_show_onboarding_card = False
    if (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or "application/json" in (request.headers.get("Accept") or "").lower()
    ):
        return JsonResponse({"ok": True, "onboarding_dismissed": True})
    messages.success(request, "已关闭快速上手指南。")
    target = (request.POST.get("next") or request.GET.get("next") or "").strip()
    if target and url_has_allowed_host_and_scheme(target, {request.get_host()}, require_https=request.is_secure()):
        return redirect(target)
    return redirect("home")


@login_required
@never_cache
def account_sessions(request):
    current_key = str(getattr(getattr(request, "session", None), "session_key", "") or "")
    client_ip = _compat("_get_client_ip", _get_client_ip, _ORIG_GET_CLIENT_IP, "library.views")(request)

    if request.method == "POST":
        action = strip_nul(request.POST.get("action") or "").strip()
        if action == "revoke_one":
            session_id = parse_ascii_int(request.POST.get("session_id"), min_value=1, max_value=MAX_DB_INT32)
            if session_id is None:
                raise Http404
            target_sess = get_object_or_404(
                UserSession,
                pk=session_id,
                user=request.user,
                revoked_at__isnull=True,
            )
            is_self = bool(current_key and target_sess.session_key == current_key)
            if revoke_session_record(target_sess):
                _call_audit(
                    _audit,
                    request,
                    "auth.session.revoke",
                    target_sess,
                    device_label=target_sess.device_label,
                    remote_ip=client_ip,
                )
            if is_self:
                logout(request)
                messages.info(request, "当前会话已注销，请重新登录。")
                return redirect("login")
            messages.success(request, f"已注销设备会话：{target_sess.device_label or '未知设备'}。")
            return redirect(_safe_reverse("account_sessions") or "/account/sessions/")

        if action == "revoke_others":
            revoked_count = revoke_user_sessions(request.user, exclude_session_key=current_key or None)
            _call_audit(
                _audit,
                request,
                "auth.session.revoke_all",
                request.user,
                revoked_count=revoked_count,
                remote_ip=client_ip,
            )
            if revoked_count:
                messages.success(request, f"已退出其他 {revoked_count} 台设备的活跃会话。")
            else:
                messages.info(request, "当前没有其他活跃会话需要退出。")
            return redirect(_safe_reverse("account_sessions") or "/account/sessions/")

    active_sessions = list(
        UserSession.objects.filter(user=request.user, revoked_at__isnull=True).order_by("-last_seen_at", "-pk")
    )
    other_count = 0
    for sess in active_sessions:
        sess.is_current = bool(current_key and sess.session_key == current_key)
        if not sess.is_current:
            other_count += 1

    return render(
        request,
        "library/account_sessions.html",
        {
            "sessions": active_sessions,
            "other_sessions_count": other_count,
            "current_session_key": current_key,
            "account_sessions_url": _safe_reverse("account_sessions") or "/account/sessions/",
            "account_security_url": _safe_reverse("account_security"),
            "personal_settings_url": _safe_reverse("personal_settings") or "/account/",
        },
    )


def _verify_user_stepup(user, device: UserTOTPDevice | None, raw_verification: str) -> bool:
    val = strip_nul(raw_verification or "").strip()
    if not val:
        return False
    if user.has_usable_password() and user.check_password(val):
        return True
    if device is not None and device.is_confirmed:
        compact = re.sub(r"[\s-]+", "", val)
        if re.fullmatch(r"\d{6}", compact):
            try:
                if verify_device_totp(device, compact):
                    return True
            except ValueError:
                logger.warning("TOTP step-up verification failed for user_id=%s", getattr(user, "pk", None))
                return False
    return False


@login_required
@never_cache
def account_security(request):
    device = UserTOTPDevice.objects.filter(user=request.user).first()
    recovery_codes: list[str] | None = None
    form_error = ""
    client_ip = _compat("_get_client_ip", _get_client_ip, _ORIG_GET_CLIENT_IP, "library.views")(request)

    if request.method == "POST":
        action = strip_nul(request.POST.get("action") or "").strip()
        if action == "enroll_start":
            if device is not None and device.is_confirmed:
                messages.info(request, "您已启用 TOTP 双因素认证。")
                return redirect(_safe_reverse("account_security") or "/account/security/")
            raw_secret = generate_totp_secret()
            encrypted = encrypt_totp_secret(raw_secret)
            device, _ = UserTOTPDevice.objects.update_or_create(
                user=request.user,
                defaults={
                    "secret_encrypted": encrypted,
                    "is_confirmed": False,
                    "recovery_codes_hashes": [],
                    "last_verified_step": None,
                    "confirmed_at": None,
                },
            )
            return redirect(_safe_reverse("account_security") or "/account/security/")

        if action == "enroll_cancel":
            if device is not None and not device.is_confirmed:
                device.delete()
                messages.info(request, "已取消双因素认证配置。")
            return redirect(_safe_reverse("account_security") or "/account/security/")

        if action == "enroll_confirm":
            if device is None or device.is_confirmed:
                return redirect(_safe_reverse("account_security") or "/account/security/")
            code = strip_nul(request.POST.get("code") or "").strip()
            try:
                secret = decrypt_totp_secret(device.secret_encrypted)
                ok, matched_step = verify_totp_code(
                    secret,
                    code,
                    last_verified_step=device.last_verified_step,
                )
            except ValueError:
                logger.warning("TOTP enrollment confirmation decryption failed for user_id=%s", request.user.pk)
                ok, matched_step = False, None
                form_error = "验证码无效或安全设备状态异常，请取消后重新配置双因素认证。"
            if ok and matched_step is not None:
                plain_codes, hashed_codes = generate_recovery_codes()
                now = timezone.now()
                device.is_confirmed = True
                device.confirmed_at = now
                device.last_used_at = now
                device.last_verified_step = matched_step
                device.recovery_codes_hashes = hashed_codes
                device.save(
                    update_fields=[
                        "is_confirmed",
                        "confirmed_at",
                        "last_used_at",
                        "last_verified_step",
                        "recovery_codes_hashes",
                    ]
                )
                recovery_codes = plain_codes
                _call_audit(
                    _audit,
                    request,
                    "auth.totp.enable",
                    device,
                    remote_ip=client_ip,
                )
                messages.success(request, "TOTP 双因素认证已启用，请立即保存一次性恢复码。")
            elif not form_error:
                form_error = "验证码无效或已过期，请核对手机认证器时间与 6 位数字后重试。"

        elif action == "regenerate_recovery":
            if device is None or not device.is_confirmed:
                return redirect(_safe_reverse("account_security") or "/account/security/")
            verification = request.POST.get("verification") or ""
            if _verify_user_stepup(request.user, device, verification):
                plain_codes, hashed_codes = generate_recovery_codes()
                device.recovery_codes_hashes = hashed_codes
                device.save(update_fields=["recovery_codes_hashes"])
                recovery_codes = plain_codes
                _call_audit(
                    _audit,
                    request,
                    "auth.totp.enable",
                    device,
                    mode="regenerate_recovery_codes",
                    remote_ip=client_ip,
                )
                messages.success(request, "已重新生成 8 组一次性恢复码，旧恢复码已全部作废。")
            else:
                form_error = "当前密码或 6 位动态验证码不正确，无法重置恢复码。"

        elif action == "disable":
            if device is None:
                return redirect(_safe_reverse("account_security") or "/account/security/")
            verification = request.POST.get("verification") or ""
            if _verify_user_stepup(request.user, device, verification):
                device.delete()
                device = None
                _call_audit(
                    _audit,
                    request,
                    "auth.totp.disable",
                    request.user,
                    remote_ip=client_ip,
                )
                messages.success(request, "已停用 TOTP 双因素认证。")
                return redirect(_safe_reverse("account_security") or "/account/security/")
            form_error = "当前密码或 6 位动态验证码不正确，无法停用双因素认证。"

    totp_secret = ""
    otpauth_uri = ""
    qr_svg = ""
    if device is not None and not device.is_confirmed and device.secret_encrypted:
        try:
            totp_secret = decrypt_totp_secret(device.secret_encrypted)
            otpauth_uri = build_totp_uri(request.user.username, totp_secret)
            qr_svg = render_totp_qr_svg(otpauth_uri)
        except ValueError:
            totp_secret = ""
            otpauth_uri = ""
            qr_svg = ""

    remaining_recovery_count = len(device.recovery_codes_hashes or []) if (device and device.is_confirmed) else 0
    response = render(
        request,
        "library/account_security.html",
        {
            "totp_device": device,
            "totp_secret": totp_secret,
            "otpauth_uri": otpauth_uri,
            "qr_svg": qr_svg,
            "recovery_codes": recovery_codes,
            "remaining_recovery_count": remaining_recovery_count,
            "form_error": form_error,
            "has_usable_password": request.user.has_usable_password(),
            "account_security_url": _safe_reverse("account_security") or "/account/security/",
            "account_sessions_url": _safe_reverse("account_sessions"),
            "personal_settings_url": _safe_reverse("personal_settings") or "/account/",
        },
    )
    if recovery_codes is not None or (device is not None and not device.is_confirmed):
        response["Cache-Control"] = "private, no-store"
    return response


def _handle_pat_post(request, *, redirect_name: str):
    section = request.POST.get("section")
    pat_form = PersonalAccessTokenCreateForm(
        request.POST if section == "pat_create" else None,
        user=request.user,
    )
    created_token = None
    if section == "pat_create" and pat_form.is_valid():
        expires_days = pat_form.cleaned_data["expires_in_days"]
        max_ttl = max(0, int(getattr(settings, "MAX_PAT_TTL_DAYS", 365)))
        if expires_days is None and max_ttl > 0:
            expires_days = max_ttl
        expires_at = timezone.now() + timedelta(days=expires_days) if expires_days else None
        selected_groups = sorted(
            pat_form.cleaned_data.get("allowed_groups") or [],
            key=lambda g: (g.name.casefold(), g.pk),
        )
        allowed_group_ids = sorted(g.pk for g in selected_groups)
        allowed_group_names = [g.name for g in selected_groups]
        allowed_cidrs = list(pat_form.cleaned_data.get("allowed_cidrs") or [])
        try:
            with transaction.atomic():
                token, raw_token = PersonalAccessToken.create_token(
                    user=request.user,
                    name=pat_form.cleaned_data["name"],
                    scopes=pat_form.cleaned_data["scopes"],
                    expires_at=expires_at,
                    allowed_groups=selected_groups,
                    allowed_cidrs=allowed_cidrs,
                )
                _call_public_audit(
                    audit,
                    request.user,
                    "token.create",
                    token,
                    token_prefix=token.prefix,
                    scopes=token.scopes,
                    allowed_group_ids=allowed_group_ids,
                    allowed_cidrs=allowed_cidrs,
                    expires_at=expires_at.isoformat() if expires_at else None,
                )
        except ValidationError as exc:
            if hasattr(exc, "message_dict"):
                for field, field_errors in exc.message_dict.items():
                    target_field = field if field in pat_form.fields else None
                    for err in field_errors:
                        pat_form.add_error(target_field, err)
            else:
                for err in exc.messages:
                    pat_form.add_error(None, err)
            return pat_form, None, None
        created_token = {
            "id": token.pk,
            "name": token.name,
            "prefix": token.prefix,
            "plaintext": raw_token,
            "scopes": token.scopes,
            "allowed_group_names": allowed_group_names,
            "allowed_cidrs": allowed_cidrs,
            "expires_at": token.expires_at,
        }
        pat_form = PersonalAccessTokenCreateForm(user=request.user)
        return pat_form, created_token, None
    if section == "pat_revoke":
        token_id = parse_ascii_int(request.POST.get("token_id"), min_value=1, max_value=MAX_DB_INT32)
        if token_id is None:
            raise Http404
        token = get_object_or_404(PersonalAccessToken, pk=token_id, user=request.user)
        if token.revoke():
            _call_public_audit(audit, request.user, "token.revoke", token, token_prefix=token.prefix)
            messages.success(request, f"访问令牌“{token.name}”（{token.prefix}）已吊销。")
        else:
            messages.info(request, f"访问令牌“{token.name}”（{token.prefix}）此前已吊销。")
        return pat_form, None, redirect(redirect_name)
    return pat_form, created_token, None


@login_required
@never_cache
def personal_settings(request):
    section = request.POST.get("section") if request.method == "POST" else None
    profile_form = PersonalProfileForm(
        request.POST if section == "profile" else None,
        instance=request.user,
    )
    password_form = TeamInfoPasswordChangeForm(
        request.user,
        request.POST if section == "password" else None,
    )
    password_form.fields["old_password"].widget.attrs.pop("autofocus", None)
    pat_form = PersonalAccessTokenCreateForm(user=request.user)
    created_token = None
    if request.method == "POST":
        if section == "landing":
            state, _ = UserAccountState.objects.get_or_create(user=request.user)
            state.start_on_workbench = request.POST.get("landing") == "workbench"
            state.save(update_fields=["start_on_workbench"])
            messages.success(request, "已保存登录后首页。")
            return redirect("personal_settings")
        if section == "density":
            density_val = "compact" if request.POST.get("density") == "compact" else "default"
            is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"
            if is_ajax:
                resp = JsonResponse({"ok": True, "density": density_val})
            else:
                raw_next = (request.POST.get("next") or "").strip()
                default_next = reverse("personal_settings")
                if raw_next and url_has_allowed_host_and_scheme(
                    raw_next, {request.get_host()}, require_https=request.is_secure()
                ):
                    next_url = raw_next
                else:
                    next_url = default_next
                resp = redirect(next_url)
                if next_url == default_next:
                    messages.success(request, "列表密度偏好已更新。")
            resp.set_cookie(
                "teaminfo_density",
                density_val,
                max_age=365 * 24 * 3600,
                samesite="Lax",
                httponly=False,
                secure=request.is_secure(),
            )
            return resp
        if section == "profile" and profile_form.is_valid():
            before_profile = {
                "first_name": request.user.first_name,
                "last_name": request.user.last_name,
                "email": request.user.email,
            }
            updated_user = profile_form.save()
            after_profile = {
                "first_name": updated_user.first_name,
                "last_name": updated_user.last_name,
                "email": updated_user.email,
            }
            _call_public_audit(
                audit,
                request.user,
                "account.profile.update",
                request.user,
                **build_audit_diff(before_profile, after_profile),
            )
            messages.success(request, "个人信息已保存。")
            return redirect("personal_settings")
        if section == "password" and password_form.is_valid():
            state_before = UserAccountState.objects.filter(user=request.user).first()
            before_must_change = bool(state_before.must_change_password) if state_before else False
            should_revoke = (
                bool(password_form.cleaned_data.get("revoke_existing_tokens", False))
                if "revoke_existing_tokens_present" in request.POST
                else True
            )
            now = timezone.now()
            revoked_token_ids: list[int] = []
            revoked_token_prefixes: list[str] = []
            with transaction.atomic():
                user = password_form.save()
                UserAccountState.objects.update_or_create(user=user, defaults={"must_change_password": False})
                if should_revoke:
                    revoked_token_ids, revoked_token_prefixes = _revoke_active_pats_for_user(user, now=now)
            update_session_auth_hash(request, user)
            request.session.pop("must_change_password", None)
            if revoked_token_ids:
                _call_public_audit(
                    audit,
                    user,
                    "token.revoke",
                    user,
                    token_prefixes=revoked_token_prefixes,
                    revoked_token_ids=revoked_token_ids,
                    revoked_count=len(revoked_token_ids),
                    reason="password_change",
                )
            _call_public_audit(
                audit,
                user,
                "account.password.changed",
                user,
                revoke_existing_tokens=should_revoke,
                revoked_token_count=len(revoked_token_ids),
                revoked_token_ids=revoked_token_ids,
                revoked_token_prefixes=revoked_token_prefixes,
                before={"must_change_password": before_must_change},
                after={"must_change_password": False},
            )
            if revoked_token_ids:
                messages.success(
                    request, f"密码已修改，当前登录保持有效，并已吊销 {len(revoked_token_ids)} 个现有访问令牌。"
                )
            else:
                messages.success(request, "密码已修改，当前登录保持有效。")
            return redirect("personal_settings")
        if section in {"pat_create", "pat_revoke"}:
            pat_form, created_token, pat_redirect = _handle_pat_post(request, redirect_name="personal_settings")
            if pat_redirect is not None:
                return pat_redirect
    own_tokens = _load_own_tokens(request.user)
    totp_enabled = UserTOTPDevice.objects.filter(user=request.user, is_confirmed=True).exists()
    active_sessions_count = UserSession.objects.filter(user=request.user, revoked_at__isnull=True).count()
    response = render(
        request,
        "library/personal_settings.html",
        {
            "profile_form": profile_form,
            "password_form": password_form,
            "pat_form": pat_form,
            "own_tokens": own_tokens,
            "created_token": created_token,
            "now": timezone.now(),
            "max_pat_ttl_days": max(0, int(getattr(settings, "MAX_PAT_TTL_DAYS", 365))),
            "totp_enabled": totp_enabled,
            "active_sessions_count": active_sessions_count,
            "account_security_url": _safe_reverse("account_security"),
            "account_sessions_url": _safe_reverse("account_sessions"),
        },
    )
    if created_token is not None:
        response["Cache-Control"] = "private, no-store"
    return response


@login_required
@never_cache
def agent_skill(request):
    pat_form = PersonalAccessTokenCreateForm(user=request.user)
    created_token = None
    if request.method == "POST":
        pat_form, created_token, pat_redirect = _handle_pat_post(request, redirect_name="agent_skill")
        if pat_redirect is not None:
            return pat_redirect
    own_tokens = _load_own_tokens(request.user)
    bundle_ctx = {
        "bundle_available": False,
        "bundle_tar_url": "",
        "bundle_zip_url": "",
        "bundle_sha_url": "",
        "bundle_tar_sha256": "",
        "bundle_zip_sha256": "",
    }
    if skill_bundle_available():
        artifacts = get_skill_bundle_artifacts()
        bundle_ctx = {
            "bundle_available": True,
            "bundle_tar_url": reverse("agent_skill_bundle_tar"),
            "bundle_zip_url": reverse("agent_skill_bundle_zip"),
            "bundle_sha_url": reverse("agent_skill_sha256sums"),
            "bundle_tar_sha256": artifacts.tar_sha256,
            "bundle_zip_sha256": artifacts.zip_sha256,
        }
    response = render(
        request,
        "library/agent_skill.html",
        {
            "pat_form": pat_form,
            "own_tokens": own_tokens,
            "created_token": created_token,
            "now": timezone.now(),
            "max_pat_ttl_days": max(0, int(getattr(settings, "MAX_PAT_TTL_DAYS", 365))),
            "server_origin": request.build_absolute_uri("/").rstrip("/"),
            "skill_version": getattr(settings, "TEAMINFO_SKILL_VERSION", "1.0.0"),
            "min_skill_version": getattr(settings, "TEAMINFO_MIN_SKILL_VERSION", "1.0.0"),
            **bundle_ctx,
        },
    )
    if created_token is not None:
        response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_GET
@never_cache
def agent_skill_bundle_tar(request):
    if not skill_bundle_available():
        raise Http404
    artifacts = get_skill_bundle_artifacts()
    response = HttpResponse(artifacts.tar_bytes, content_type="application/gzip")
    response["Content-Disposition"] = 'attachment; filename="bundle.tar.gz"'
    response["Content-Length"] = str(len(artifacts.tar_bytes))
    response["ETag"] = f'"{artifacts.tar_sha256[:24]}"'
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@login_required
@require_GET
@never_cache
def agent_skill_bundle_zip(request):
    if not skill_bundle_available():
        raise Http404
    artifacts = get_skill_bundle_artifacts()
    response = HttpResponse(artifacts.zip_bytes, content_type="application/zip")
    response["Content-Disposition"] = 'attachment; filename="bundle.zip"'
    response["Content-Length"] = str(len(artifacts.zip_bytes))
    response["ETag"] = f'"{artifacts.zip_sha256[:24]}"'
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@login_required
@require_GET
@never_cache
def agent_skill_sha256sums(request):
    if not skill_bundle_available():
        raise Http404
    artifacts = get_skill_bundle_artifacts()
    payload = artifacts.sha256sums_text.encode("utf-8")
    response = HttpResponse(payload, content_type="text/plain; charset=utf-8")
    response["Content-Disposition"] = 'inline; filename="SHA256SUMS"'
    response["Content-Length"] = str(len(payload))
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@staff_view
@never_cache
def reset_member_password(request, user_id):
    if is_auditor(request.user):
        raise Http404
    member = get_object_or_404(get_user_model(), pk=user_id)
    if member.pk == request.user.pk:
        return redirect("personal_settings")
    if is_ops_admin(request.user) or is_restricted_security_role(request.user):
        in_secret_group = (
            GroupMembership.objects.filter(
                user=member,
                group__sensitivity=ArchiveGroup.Sensitivity.SECRET,
            ).exists()
            or ArchiveGroup.objects.filter(sensitivity=ArchiveGroup.Sensitivity.SECRET)
            .filter(Q(members=member) | Q(managers=member))
            .exists()
        )
        if member.is_superuser or member.is_staff or is_restricted_security_role(member) or in_secret_group:
            raise Http404
    elif not request.user.is_superuser and (member.is_superuser or member.is_staff):
        raise Http404
    credentials = None
    if request.method == "POST":
        now = timezone.now()
        with transaction.atomic():
            member = get_user_model().objects.select_for_update().get(pk=member.pk)
            state_before = UserAccountState.objects.filter(user=member).first()
            before_must_change = bool(state_before.must_change_password) if state_before else False
            password = secrets.token_urlsafe(18)
            member.set_password(password)
            member.save(update_fields=["password"])
            UserAccountState.objects.update_or_create(user=member, defaults={"must_change_password": True})
            revoked_token_ids, revoked_token_prefixes = _revoke_active_pats_for_user(member, now=now)
            revoke_user_sessions(member, now=now)
            if revoked_token_ids:
                _call_public_audit(
                    audit,
                    request.user,
                    "token.force_revoke",
                    member,
                    target_user_id=member.pk,
                    target_username=member.username,
                    token_prefixes=revoked_token_prefixes,
                    revoked_token_ids=revoked_token_ids,
                    revoked_count=len(revoked_token_ids),
                    reason="password_reset",
                )
            _call_public_audit(
                audit,
                request.user,
                "account.password.reset",
                member,
                target_username=member.username,
                revoked_token_count=len(revoked_token_ids),
                revoked_token_ids=revoked_token_ids,
                revoked_token_prefixes=revoked_token_prefixes,
                before={"must_change_password": before_must_change},
                after={"must_change_password": True},
            )
        credentials = {
            "username": member.username,
            "password": password,
            "revoked_token_count": len(revoked_token_ids),
        }
    return render(request, "library/reset_password.html", {"member": member, "credentials": credentials})
