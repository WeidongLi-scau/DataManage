from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from ..models import ExternalShareLink
from ..permissions import accessible_materials, can_manage_material
from ..services.audit import audit_agent_api
from ..services.shares import (
    MAX_SHARE_TTL_DAYS,
    ShareLinkBlockedError,
    ShareLinkPermissionError,
    ShareLinkValidationError,
    create_external_share_link,
    is_material_share_blocked,
    revoke_external_share_link,
)
from ..services.validation import parse_ascii_int, strip_nul
from .auth import agent_method_dispatch, api_error, api_json_response, parse_bool_value, parse_json_body
from .serializers import iso_dt


def _safe_share_public_path(raw_token: str) -> str:
    try:
        return reverse("share_public", args=[raw_token])
    except NoReverseMatch:
        return f"/s/{raw_token}/"


def _serialize_share_link(link: ExternalShareLink) -> dict:
    return {
        "id": link.pk,
        "token_prefix": link.token_prefix,
        "label": link.label,
        "has_passcode": bool(link.passcode_hash),
        "expires_at": iso_dt(link.expires_at),
        "max_views": link.max_views,
        "view_count": link.view_count,
        "allow_download": bool(link.allow_download),
        "is_revoked": bool(link.is_revoked),
        "revoked_at": iso_dt(link.revoked_at),
        "created_at": iso_dt(link.created_at),
        "last_accessed_at": iso_dt(link.last_accessed_at),
    }


def _resolve_manageable_material(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    material = (
        accessible_materials(user, token=token)
        .select_related("folder", "folder__group")
        .prefetch_related("groups")
        .filter(pk=material_id)
        .first()
    )
    if material is None:
        return None, api_error("NOT_FOUND", "Material not found.", status=404)
    if not can_manage_material(user, material, token=token):
        return None, api_error(
            "PERMISSION_DENIED",
            "You do not have permission to manage external share links for this material.",
            status=403,
        )
    return material, None


def _parse_positive_int_field(data: dict, field_name: str, *, min_value: int, max_value: int):
    if field_name not in data or data[field_name] is None:
        return None, None
    raw = data[field_name]
    if isinstance(raw, bool):
        return None, api_error(
            "VALIDATION_ERROR",
            f"Invalid integer for {field_name}.",
            details={"field": field_name, "min": min_value, "max": max_value},
        )
    parsed = parse_ascii_int(raw, min_value=min_value, max_value=max_value)
    if parsed is None:
        return None, api_error(
            "VALIDATION_ERROR",
            f"Invalid integer for {field_name}.",
            details={"field": field_name, "min": min_value, "max": max_value},
        )
    return parsed, None


def _material_shares_list_view(request, material_id: int):
    material, err = _resolve_manageable_material(request, material_id)
    if err is not None:
        return err

    blocked, blocked_reason = is_material_share_blocked(material)
    links = [_serialize_share_link(item) for item in material.external_share_links.order_by("-created_at", "-pk")[:100]]
    return api_json_response(
        {
            "material_id": material.pk,
            "blocked": blocked,
            "blocked_reason": blocked_reason,
            "links": links,
        }
    )


def _material_shares_create_view(request, material_id: int):
    material, err = _resolve_manageable_material(request, material_id)
    if err is not None:
        return err

    data, err = parse_json_body(request, required=False)
    if err is not None:
        return err

    ttl_hours, err = _parse_positive_int_field(
        data,
        "ttl_hours",
        min_value=1,
        max_value=MAX_SHARE_TTL_DAYS * 24,
    )
    if err is not None:
        return err

    ttl_days, err = _parse_positive_int_field(
        data,
        "ttl_days",
        min_value=1,
        max_value=MAX_SHARE_TTL_DAYS,
    )
    if err is not None:
        return err
    if ttl_hours is None and ttl_days is not None:
        ttl_hours = ttl_days * 24

    expires_at = None
    if "expires_at" in data and data["expires_at"] is not None:
        raw_expires = data["expires_at"]
        if not isinstance(raw_expires, str):
            return api_error(
                "VALIDATION_ERROR",
                "expires_at must be an ISO-8601 datetime string.",
                details={"field": "expires_at"},
            )
        cleaned_expires = strip_nul(raw_expires).strip()
        if cleaned_expires:
            try:
                parsed_dt = parse_datetime(cleaned_expires)
            except ValueError:
                parsed_dt = None
            if parsed_dt is None:
                return api_error(
                    "VALIDATION_ERROR",
                    "Invalid ISO-8601 datetime for expires_at.",
                    details={"field": "expires_at"},
                )
            if timezone.is_naive(parsed_dt):
                parsed_dt = timezone.make_aware(parsed_dt, timezone.get_current_timezone())
            expires_at = parsed_dt

    max_views, err = _parse_positive_int_field(
        data,
        "max_views",
        min_value=1,
        max_value=1_000_000,
    )
    if err is not None:
        return err

    passcode = ""
    if "passcode" in data and data["passcode"] is not None:
        raw_passcode = data["passcode"]
        if not isinstance(raw_passcode, str):
            return api_error(
                "VALIDATION_ERROR",
                "passcode must be a string.",
                details={"field": "passcode"},
            )
        passcode = strip_nul(raw_passcode).strip()
        if len(passcode) > 64:
            return api_error(
                "VALIDATION_ERROR",
                "passcode must not exceed 64 characters.",
                details={"field": "passcode", "max_length": 64},
            )

    label = ""
    if "label" in data and data["label"] is not None:
        raw_label = data["label"]
        if not isinstance(raw_label, str):
            return api_error(
                "VALIDATION_ERROR",
                "label must be a string.",
                details={"field": "label"},
            )
        label = strip_nul(raw_label).strip()
        if len(label) > 120:
            return api_error(
                "VALIDATION_ERROR",
                "label must not exceed 120 characters.",
                details={"field": "label", "max_length": 120},
            )

    allow_download, err = parse_bool_value(
        data.get("allow_download"),
        field_name="allow_download",
        default=True,
    )
    if err is not None:
        return err

    try:
        link, raw_token = create_external_share_link(
            material=material,
            created_by=request.agent_user,
            expires_at=expires_at,
            ttl_hours=ttl_hours,
            max_views=max_views,
            passcode=passcode,
            allow_download=bool(allow_download),
            label=label,
            emit_audit=False,
            token=request.agent_token,
        )
    except ShareLinkPermissionError as exc:
        return api_error("PERMISSION_DENIED", str(exc), status=403)
    except (ShareLinkBlockedError, ShareLinkValidationError) as exc:
        return api_error("VALIDATION_ERROR", str(exc), status=400)

    audit_agent_api(
        request,
        "share_link.create",
        link,
        details={
            "material_id": material.pk,
            "token_prefix": link.token_prefix,
            "expires_at": iso_dt(link.expires_at),
            "max_views": link.max_views,
            "has_passcode": bool(link.passcode_hash),
            "allow_download": bool(link.allow_download),
            "label": link.label,
        },
    )
    share_path = _safe_share_public_path(raw_token)
    return api_json_response(
        {
            "id": link.pk,
            "material_id": material.pk,
            "token_prefix": link.token_prefix,
            "raw_token": raw_token,
            "share_path": share_path,
            "expires_at": iso_dt(link.expires_at),
            "max_views": link.max_views,
            "allow_download": bool(link.allow_download),
            "has_passcode": bool(link.passcode_hash),
            "label": link.label,
        },
        status=201,
    )


def _material_share_revoke_view(request, material_id: int, share_id: int):
    material, err = _resolve_manageable_material(request, material_id)
    if err is not None:
        return err

    link = ExternalShareLink.objects.filter(pk=share_id, material_id=material.pk).first()
    if link is None:
        return api_error("NOT_FOUND", "External share link not found.", status=404)
    link.material = material

    try:
        locked = revoke_external_share_link(
            link,
            revoked_by=request.agent_user,
            emit_audit=False,
            token=request.agent_token,
        )
    except ShareLinkPermissionError as exc:
        return api_error("PERMISSION_DENIED", str(exc), status=403)
    except ShareLinkValidationError as exc:
        return api_error("VALIDATION_ERROR", str(exc), status=400)

    audit_agent_api(
        request,
        "share_link.revoke",
        locked,
        details={
            "material_id": material.pk,
            "token_prefix": locked.token_prefix,
        },
    )
    return api_json_response(
        {
            "id": locked.pk,
            "material_id": material.pk,
            "token_prefix": locked.token_prefix,
            "is_revoked": True,
            "revoked_at": iso_dt(locked.revoked_at),
        }
    )


material_shares = agent_method_dispatch(
    {
        "GET": ("read", _material_shares_list_view),
        "POST": ("write", _material_shares_create_view),
    }
)
material_share_detail = agent_method_dispatch(
    {
        "DELETE": ("write", _material_share_revoke_view),
    }
)
material_share_revoke = agent_method_dispatch(
    {
        "POST": ("write", _material_share_revoke_view),
    }
)
