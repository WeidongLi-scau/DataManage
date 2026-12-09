from django.conf import settings

from ..models import PAT_VALID_SCOPES, Journal, Material, MaterialCategory, MaterialRelation, PublicationMetadata
from ..permissions import accessible_collections, accessible_groups, is_restricted_security_role
from ..services.metadata_schemas import serialize_extra_metadata_schemas
from ..services.preview import (
    ARCHIVE_PREVIEW_EXTENSIONS,
    IMAGE_PREVIEW_FORMATS,
    OFFICE_PREVIEW_EXTENSIONS,
    PREVIEWABLE_EXTENSIONS,
    TEXT_PREVIEW_EXTENSIONS,
)
from ..templatetags.library_extras import display_name
from .auth import agent_method_dispatch, api_json_response
from .openapi import build_openapi_schema
from .serializers import (
    serialize_category_summary,
    serialize_collection_summary,
    serialize_group_summary,
    serialize_journal_summary,
)

EXTRACTED_TEXT_MAX_CHARS = 1_000_000


def _capabilities_view(request):
    meili_enabled = bool(getattr(settings, "MEILI_ENABLED", False))
    x_accel_prefix = getattr(settings, "NGINX_X_ACCEL_REDIRECT_PREFIX", "")
    return api_json_response(
        {
            "api_version": "v1",
            "server_version": getattr(settings, "TEAMINFO_SERVER_VERSION", "1.0.0"),
            "skill_version": getattr(settings, "TEAMINFO_SKILL_VERSION", "1.0.0"),
            "min_skill_version": getattr(settings, "TEAMINFO_MIN_SKILL_VERSION", "1.0.0"),
            "meili_enabled": meili_enabled,
            "limits": {
                "max_upload_size": int(getattr(settings, "MAX_UPLOAD_SIZE", 100 * 1024 * 1024)),
                "max_batch_upload_size": int(getattr(settings, "MAX_BATCH_UPLOAD_SIZE", 1024 * 1024 * 1024)),
                "max_upload_files": int(getattr(settings, "MAX_UPLOAD_FILES", 500)),
                "upload_chunk_max_files": int(getattr(settings, "UPLOAD_CHUNK_MAX_FILES", 50)),
                "upload_chunk_max_size_mb": int(getattr(settings, "UPLOAD_CHUNK_MAX_SIZE_MB", 200)),
                "preview_text_max_bytes": int(getattr(settings, "PREVIEW_TEXT_MAX_BYTES", 2 * 1024 * 1024)),
                "max_text_slice_limit": int(getattr(settings, "AGENT_API_MAX_TEXT_SLICE", 50000)),
                "extracted_text_max_chars": EXTRACTED_TEXT_MAX_CHARS,
                "rate_limit_requests": int(getattr(settings, "AGENT_API_RATE_LIMIT", 120)),
                "rate_limit_window_seconds": int(getattr(settings, "AGENT_API_RATE_WINDOW_SECONDS", 60)),
                "pagination_default_page_size": 20,
                "pagination_max_page_size": 100,
            },
            "supported_formats": {
                "upload_any_extension": True,
                "previewable_extensions": sorted(PREVIEWABLE_EXTENSIONS),
                "text_extraction_extensions": sorted(
                    {".pdf"} | OFFICE_PREVIEW_EXTENSIONS | TEXT_PREVIEW_EXTENSIONS | ARCHIVE_PREVIEW_EXTENSIONS
                ),
                "office_extensions": sorted(OFFICE_PREVIEW_EXTENSIONS),
                "image_extensions": sorted(IMAGE_PREVIEW_FORMATS),
                "text_extensions": sorted(TEXT_PREVIEW_EXTENSIONS),
                "archive_preview_extensions": sorted(ARCHIVE_PREVIEW_EXTENSIONS),
            },
            "record_types": [{"value": val, "label": label} for val, label in Material.RecordType.choices],
            "author_roles": [{"value": val, "label": label} for val, label in PublicationMetadata.AuthorRole.choices],
            "extra_metadata_schemas": serialize_extra_metadata_schemas(),
            "relation_types": [{"value": val, "label": label} for val, label in MaterialRelation.RelationType.choices],
            "features": {
                "meilisearch_enabled": meili_enabled,
                "sync_file_processing": bool(getattr(settings, "DEV_SYNC_FILE_PROCESSING", False)),
                "optimistic_locking": True,
                "soft_delete_only": True,
                "hard_purge_exposed": False,
                "range_downloads": True,
                "x_accel_redirect_enabled": bool(x_accel_prefix),
            },
            "scopes": list(PAT_VALID_SCOPES),
            "citation_formats": ["bibtex", "gbt7714", "apa", "ris", "csljson", "ieee"],
        }
    )


def _me_view(request):
    user = request.agent_user
    token = request.agent_token
    is_admin = bool((user.is_staff or user.is_superuser) and not is_restricted_security_role(user))
    is_group_scoped = bool(token.is_group_scoped)
    is_unrestricted = is_admin and not is_group_scoped
    groups = list(accessible_groups(user, token=token).order_by("name", "pk"))
    allowed_group_id_set = {g.pk for g in groups}
    allowed_group_ids = None if is_unrestricted else [g.pk for g in groups]

    managed_group_ids = (
        set(user.managed_archive_groups.filter(is_active=True).values_list("pk", flat=True)) if not is_admin else set()
    )
    member_group_ids = (
        set(user.archive_groups.filter(is_active=True).values_list("pk", flat=True)) if not is_admin else set()
    )

    serialized_groups = []
    for group in groups:
        if is_admin:
            role = "staff"
            group_can_create = True
            group_can_manage_folders = True
        elif group.pk in managed_group_ids:
            role = "manager"
            group_can_create = True
            group_can_manage_folders = True
        elif group.pk in member_group_ids:
            role = "member"
            group_can_create = True
            group_can_manage_folders = False
        else:
            role = "public"
            group_can_create = False
            group_can_manage_folders = False
        serialized_groups.append(
            serialize_group_summary(
                group,
                role=role,
                can_create=group_can_create,
                can_manage_folders=group_can_manage_folders,
            )
        )

    collections = list(
        accessible_collections(user, allowed_group_ids=allowed_group_ids, token=token)
        .prefetch_related("groups")
        .order_by("name", "pk")
    )
    categories = list(MaterialCategory.objects.filter(is_active=True).order_by("sort_order", "name", "pk"))
    journals = list(Journal.objects.filter(is_active=True).order_by("name", "pk"))

    return api_json_response(
        {
            "user": {
                "id": user.pk,
                "username": user.username,
                "display_name": display_name(user),
                "is_staff": bool(user.is_staff),
                "is_superuser": bool(user.is_superuser),
            },
            "token": {
                "id": token.pk,
                "name": token.name,
                "prefix": token.prefix,
                "scopes": list(token.scopes),
                "is_group_scoped": is_group_scoped,
                "allowed_group_ids": sorted(allowed_group_id_set) if is_group_scoped else [],
                "expires_at": token.expires_at.isoformat() if token.expires_at else None,
                "last_used_at": token.last_used_at.isoformat() if token.last_used_at else None,
            },
            "accessible_groups": serialized_groups,
            "accessible_collections": [
                serialize_collection_summary(col, allowed_group_id_set=allowed_group_id_set) for col in collections
            ],
            "categories": [serialize_category_summary(cat) for cat in categories],
            "journals": [serialize_journal_summary(j) for j in journals],
        }
    )


def _openapi_spec_view(request):
    return api_json_response(build_openapi_schema())


capabilities = agent_method_dispatch({"GET": ("read", _capabilities_view)})
me = agent_method_dispatch({"GET": ("read", _me_view)})
openapi_spec = agent_method_dispatch({"GET": ("read", _openapi_spec_view)})
