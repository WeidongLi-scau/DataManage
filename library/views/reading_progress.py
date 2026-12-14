from collections import Counter
import json
import math
import re

from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from ..models import MaterialAnnotation, MaterialVersion, RecentMaterialAccess
from ..permissions import accessible_materials
from ..services.validation import strip_nul
from ..templatetags.library_extras import parse_location_hint

_SCALE_RE = re.compile(r"^(?:auto|page-width|\d+(?:\.\d{1,2})?)$")
MAX_READING_PROGRESS_PAGE = 50_000
_UNSET = object()


class ReadingProgressValidationError(ValueError):
    def __init__(self, message: str, *, field: str = "", status: int = 400, code: str = "VALIDATION_ERROR"):
        super().__init__(message)
        self.message = message
        self.field = field
        self.status = status
        self.code = code


def _progress_timestamp_ms(dt) -> int:
    if dt is None:
        return 0
    try:
        return max(0, int(round(dt.timestamp() * 1000)))
    except (OSError, OverflowError, ValueError):
        return 0


def parse_reading_progress_page(raw_page) -> int:
    if raw_page is None or isinstance(raw_page, bool):
        raise ReadingProgressValidationError("page must be an integer between 1 and 50000.", field="page")
    if isinstance(raw_page, int):
        page = raw_page
    elif isinstance(raw_page, str):
        cleaned = strip_nul(raw_page).strip()
        if not cleaned or not cleaned.isascii() or not cleaned.isdigit():
            raise ReadingProgressValidationError("page must be an integer between 1 and 50000.", field="page")
        page = int(cleaned)
    else:
        raise ReadingProgressValidationError("page must be an integer between 1 and 50000.", field="page")
    if page < 1 or page > MAX_READING_PROGRESS_PAGE:
        raise ReadingProgressValidationError("page must be between 1 and 50000.", field="page")
    return page


def normalize_reading_progress_scale(raw_scale) -> str:
    if raw_scale is None or raw_scale == "":
        return ""
    if isinstance(raw_scale, bool):
        raise ReadingProgressValidationError("Invalid reading scale.", field="scale")
    if isinstance(raw_scale, (int, float)):
        if not math.isfinite(raw_scale) or raw_scale < 0:
            raise ReadingProgressValidationError("Invalid reading scale.", field="scale")
        clamped = max(0.25, min(4.0, float(raw_scale)))
        return f"{clamped:.2f}".rstrip("0").rstrip(".")
    if not isinstance(raw_scale, str):
        raise ReadingProgressValidationError("Invalid reading scale.", field="scale")
    cleaned = strip_nul(raw_scale).strip()
    if not cleaned:
        return ""
    if not _SCALE_RE.fullmatch(cleaned):
        raise ReadingProgressValidationError("Invalid reading scale.", field="scale")
    if cleaned in {"auto", "page-width"}:
        return cleaned
    val = float(cleaned)
    if not math.isfinite(val):
        raise ReadingProgressValidationError("Invalid reading scale.", field="scale")
    clamped = max(0.25, min(4.0, val))
    return f"{clamped:.2f}".rstrip("0").rstrip(".")


def resolve_reading_progress_version(material, raw_version_id):
    if raw_version_id is None or raw_version_id == "":
        return material.current_version
    if isinstance(raw_version_id, bool):
        raise ReadingProgressValidationError("Invalid version_id.", field="version_id")
    if isinstance(raw_version_id, int):
        vid = raw_version_id
    elif isinstance(raw_version_id, str):
        cleaned = strip_nul(raw_version_id).strip()
        if not cleaned:
            return material.current_version
        if not cleaned.isascii() or not cleaned.isdigit():
            raise ReadingProgressValidationError("Invalid version_id.", field="version_id")
        vid = int(cleaned)
    else:
        raise ReadingProgressValidationError("Invalid version_id.", field="version_id")
    if vid < 1:
        raise ReadingProgressValidationError("Invalid version_id.", field="version_id")
    version = MaterialVersion.objects.filter(pk=vid, material=material).defer("extracted_text").first()
    if version is None:
        raise ReadingProgressValidationError(
            "Version not found for this material.",
            field="version_id",
            status=404,
            code="NOT_FOUND",
        )
    return version


def serialize_reading_progress(material, entry) -> dict:
    if entry is None:
        return {
            "material_id": material.pk,
            "last_page": None,
            "last_scale": "",
            "last_version_id": None,
            "progress_updated_at": "",
            "progress_ts": 0,
            "current_version_id": material.current_version_id,
            "version_matches": False,
        }
    last_page = entry.get("last_page") if isinstance(entry, dict) else entry.last_page
    last_scale = (entry.get("last_scale") if isinstance(entry, dict) else entry.last_scale) or ""
    last_version_id = entry.get("last_version_id") if isinstance(entry, dict) else entry.last_version_id
    updated_at = entry.get("progress_updated_at") if isinstance(entry, dict) else entry.progress_updated_at
    version_matches = bool(
        last_page is not None
        and last_version_id is not None
        and material.current_version_id is not None
        and last_version_id == material.current_version_id
    )
    return {
        "material_id": material.pk,
        "last_page": last_page,
        "last_scale": last_scale,
        "last_version_id": last_version_id,
        "progress_updated_at": updated_at.isoformat() if updated_at else "",
        "progress_ts": _progress_timestamp_ms(updated_at),
        "current_version_id": material.current_version_id,
        "version_matches": version_matches,
    }


def save_reading_progress_payload(user, material, payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ReadingProgressValidationError("Payload must be a JSON object or form data.")
    page = parse_reading_progress_page(payload.get("page"))
    scale = normalize_reading_progress_scale(payload.get("scale"))
    version = resolve_reading_progress_version(material, payload.get("version_id"))
    entry, _ = RecentMaterialAccess.record_reading_progress(
        user,
        material,
        page=page,
        scale=scale,
        version=version,
    )
    return serialize_reading_progress(material, entry)


def get_reading_progress_preview_attrs(
    user,
    material,
    version,
    *,
    recent_entry=_UNSET,
    preloaded_annotations=_UNSET,
) -> dict:
    empty = {
        "initial_last_page": None,
        "initial_last_scale": "",
        "initial_last_version_id": None,
        "initial_progress_ts": 0,
        "annotation_page_counts_json": "{}",
    }
    if material is None or not getattr(material, "pk", None):
        return empty
    if not getattr(user, "is_authenticated", False):
        return empty

    if recent_entry is _UNSET:
        entry = (
            RecentMaterialAccess.objects.filter(user=user, material=material)
            .values("last_page", "last_scale", "last_version_id", "progress_updated_at")
            .first()
        )
    else:
        entry = recent_entry

    version_pk = getattr(version, "pk", None)
    initial_last_page = None
    initial_last_scale = ""
    if entry is None:
        entry_last_version_id = None
        entry_last_page = None
        entry_last_scale = ""
        entry_updated_at = None
    elif isinstance(entry, dict):
        entry_last_version_id = entry.get("last_version_id")
        entry_last_page = entry.get("last_page")
        entry_last_scale = entry.get("last_scale") or ""
        entry_updated_at = entry.get("progress_updated_at")
    else:
        entry_last_version_id = entry.last_version_id
        entry_last_page = entry.last_page
        entry_last_scale = entry.last_scale or ""
        entry_updated_at = entry.progress_updated_at

    initial_last_version_id = entry_last_version_id
    initial_progress_ts = 0

    if entry is not None and version_pk is not None and entry_last_version_id == version_pk:
        if isinstance(entry_last_page, int) and 1 <= entry_last_page <= MAX_READING_PROGRESS_PAGE:
            initial_last_page = entry_last_page
            initial_last_scale = entry_last_scale
            initial_progress_ts = _progress_timestamp_ms(entry_updated_at)

    page_counts: Counter[str] = Counter()
    if preloaded_annotations is _UNSET:
        ann_qs = MaterialAnnotation.objects.filter(material=material, parent__isnull=True).exclude(location_hint="")
        if version is not None and version_pk is not None:
            ann_qs = ann_qs.filter(
                Q(version_id=version_pk) | Q(version__isnull=True, version_number=version.version_number)
            )
        for hint in ann_qs.values_list("location_hint", flat=True):
            parsed = parse_location_hint(hint)
            if parsed and parsed.get("kind") == "page":
                page_counts[str(parsed["num"])] += 1
    else:
        for ann in preloaded_annotations or ():
            if getattr(ann, "parent_id", None) is not None:
                continue
            hint = getattr(ann, "location_hint", "") or ""
            if not hint:
                continue
            if version is not None and version_pk is not None:
                ann_vid = getattr(ann, "version_id", None)
                ann_vnum = getattr(ann, "version_number", None)
                if ann_vid != version_pk and not (ann_vid is None and ann_vnum == version.version_number):
                    continue
            parsed = parse_location_hint(hint)
            if parsed and parsed.get("kind") == "page":
                page_counts[str(parsed["num"])] += 1

    return {
        "initial_last_page": initial_last_page,
        "initial_last_scale": initial_last_scale,
        "initial_last_version_id": initial_last_version_id,
        "initial_progress_ts": initial_progress_ts,
        "annotation_page_counts_json": (
            json.dumps(dict(page_counts), ensure_ascii=False, separators=(",", ":")) if page_counts else "{}"
        ),
    }


def _parse_web_payload(request) -> tuple[dict | None, str | None]:
    content_type = (request.content_type or "").split(";")[0].strip().lower()
    if content_type == "application/json" or (request.body and request.body.lstrip().startswith(b"{")):
        try:
            raw_text = request.body.decode("utf-8")
        except UnicodeDecodeError:
            return None, "请求体必须是有效的 UTF-8 JSON。"
        if "\x00" in raw_text:
            return None, "请求内容包含非法空字符。"
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError:
            return None, "JSON 请求格式无效。"
        if not isinstance(data, dict):
            return None, "JSON 请求体必须是对象。"
        return data, None
    return {
        "page": request.POST.get("page"),
        "scale": request.POST.get("scale", ""),
        "version_id": request.POST.get("version_id"),
    }, None


def _web_json_response(payload: dict, *, status: int = 200) -> JsonResponse:
    response = JsonResponse(payload, status=status)
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def material_reading_progress(request, material_id):
    material = get_object_or_404(
        accessible_materials(request.user)
        .select_related("current_version")
        .defer("current_version__extracted_text")
        .prefetch_related(None),
        pk=material_id,
    )
    if request.method == "GET":
        entry = (
            RecentMaterialAccess.objects.filter(user=request.user, material=material)
            .values("last_page", "last_scale", "last_version_id", "progress_updated_at")
            .first()
        )
        return _web_json_response({"ok": True, **serialize_reading_progress(material, entry)})

    payload, parse_err = _parse_web_payload(request)
    if parse_err is not None or payload is None:
        return _web_json_response({"ok": False, "error": parse_err or "无效请求。"}, status=400)

    try:
        result = save_reading_progress_payload(request.user, material, payload)
    except ReadingProgressValidationError as exc:
        return _web_json_response({"ok": False, "error": exc.message, "field": exc.field}, status=exc.status)

    return _web_json_response({"ok": True, **result})
