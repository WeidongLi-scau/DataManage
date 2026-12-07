from datetime import timedelta
import ipaddress
import logging
import secrets

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.models import Prefetch, Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

import library.views as views_pkg

from ..forms import LoginForm, PersonalAccessTokenCreateForm, PersonalProfileForm, TeamInfoPasswordChangeForm
from ..models import ArchiveGroup, AuditLog, PersonalAccessToken, UserAccountState
from ..permissions import accessible_groups
from ..services.audit import build_audit_diff
from ..services.skill_bundle import get_skill_bundle_artifacts, skill_bundle_available
from ..services.validation import MAX_DB_INT32, parse_ascii_int
from ._helpers import _audit, _call_audit, _call_public_audit, _compat, audit, staff_view

logger = logging.getLogger(__name__)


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


def _is_login_throttled(username, client_ip):
    window_seconds = getattr(settings, "LOGIN_THROTTLE_WINDOW_SECONDS", 300)
    user_limit = getattr(settings, "LOGIN_THROTTLE_LIMIT", 5)
    ip_limit = getattr(settings, "LOGIN_THROTTLE_IP_LIMIT", 20)
    if window_seconds <= 0 or (user_limit <= 0 and ip_limit <= 0):
        return False

    cutoff = timezone.now() - timedelta(seconds=window_seconds)
    ip_filter = (
        {"details__contains": {"remote_ip": client_ip}}
        if connection.features.supports_json_field_contains
        else {"details__remote_ip": client_ip}
    )
    if ip_limit > 0:
        ip_failures = AuditLog.objects.filter(
            action="login.failure",
            created_at__gte=cutoff,
            **ip_filter,
        ).count()
        if ip_failures >= ip_limit:
            return True

    raw_username = (username or "").strip()
    user_key = raw_username.casefold()
    if user_limit > 0 and user_key:
        entries = (
            AuditLog.objects.filter(created_at__gte=cutoff)
            .filter(
                Q(action="login.failure", **ip_filter)
                | Q(action="login.success", actor__username__iexact=raw_username, **ip_filter)
            )
            .select_related("actor")
            .order_by("-created_at", "-pk")
        )
        consecutive_user_failures = 0
        for entry in entries:
            details = entry.details or {}
            if entry.action == "login.success":
                if (
                    entry.actor_id
                    and entry.actor.username.casefold() == user_key
                    and details.get("remote_ip") == client_ip
                ):
                    break
                continue
            if (details.get("username") or "").strip().casefold() == user_key and details.get("remote_ip") == client_ip:
                consecutive_user_failures += 1
                if consecutive_user_failures >= user_limit:
                    return True
    return False


@never_cache
def login_view(request):
    if request.user.is_authenticated:
        return redirect("home")
    form = LoginForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        client_ip = _compat("_get_client_ip", _get_client_ip, _ORIG_GET_CLIENT_IP, "library.views")(request)
        username = form.cleaned_data["username"].strip()
        if _is_login_throttled(username, client_ip):
            form.add_error(None, "登录尝试过于频繁，请 5 分钟后再试。")
            return render(request, "library/login.html", {"form": form}, status=429)
        user = views_pkg.authenticate(
            request,
            username=form.cleaned_data["username"],
            password=form.cleaned_data["password"],
        )
        if user is not None and user.is_active:
            account_state, _ = UserAccountState.objects.get_or_create(
                user=user, defaults={"must_change_password": user.last_login is None}
            )
            login(request, user)
            AuditLog.objects.create(actor=user, action="login.success", details={"remote_ip": client_ip})
            if account_state.must_change_password:
                request.session["must_change_password"] = True
                return redirect("first_password_change")
            target = request.POST.get("next") or request.GET.get("next", "")
            if url_has_allowed_host_and_scheme(target, {request.get_host()}, require_https=request.is_secure()):
                return redirect(target)
            return redirect("home")
        AuditLog.objects.create(
            action="login.failure",
            details={
                "username": username,
                "remote_ip": client_ip,
            },
        )
        form.add_error(None, "用户名或密码不正确，或账户已停用。")
    return render(request, "library/login.html", {"form": form})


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
    logout(request)
    return redirect("login")


def _handle_pat_post(request, *, redirect_name: str):
    section = request.POST.get("section")
    pat_form = PersonalAccessTokenCreateForm(
        request.POST if section == "pat_create" else None,
        user=request.user,
    )
    created_token = None
    if section == "pat_create" and pat_form.is_valid():
        expires_days = pat_form.cleaned_data["expires_in_days"]
        expires_at = timezone.now() + timedelta(days=expires_days) if expires_days else None
        selected_groups = sorted(
            pat_form.cleaned_data.get("allowed_groups") or [],
            key=lambda g: (g.name.casefold(), g.pk),
        )
        allowed_group_ids = sorted(g.pk for g in selected_groups)
        allowed_group_names = [g.name for g in selected_groups]
        try:
            with transaction.atomic():
                token, raw_token = PersonalAccessToken.create_token(
                    user=request.user,
                    name=pat_form.cleaned_data["name"],
                    scopes=pat_form.cleaned_data["scopes"],
                    expires_at=expires_at,
                    allowed_groups=selected_groups,
                )
                _call_public_audit(
                    audit,
                    request.user,
                    "token.create",
                    token,
                    token_prefix=token.prefix,
                    scopes=token.scopes,
                    allowed_group_ids=allowed_group_ids,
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
    member = get_object_or_404(get_user_model(), pk=user_id)
    if member.pk == request.user.pk:
        return redirect("personal_settings")
    if not request.user.is_superuser and (member.is_superuser or member.is_staff):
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
