from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from ...models import ArchiveGroup, Folder, Material
from ...services import uploads as uploads_service
from ...services.uploads import (
    ChunkUploadError,
    abort_chunked_upload,
    complete_chunked_upload,
    get_chunked_upload_status,
    init_chunked_upload,
    store_chunk,
)
from ...services.validation import parse_ascii_int as _parse_ascii_int
from ...services.validation import strip_nul
from .._helpers import _call_enqueue_processing, _call_save_publication
from ._helpers import _chunk_error_json, _chunk_json_body, _pkg_attr


@login_required
@require_POST
def chunked_upload_init(request):
    payload, valid_json = _chunk_json_body(request)
    if not valid_json:
        return JsonResponse({"ok": False, "error": "请求体 JSON 格式无效。"}, status=400)
    data = payload if payload else request.POST

    filename = strip_nul(str(data.get("filename") or "")).strip()
    total_size = _parse_ascii_int(data.get("total_size"), min_value=0)
    if total_size is None:
        return JsonResponse({"ok": False, "error": "total_size 必须是非负整数。"}, status=400)
    raw_chunk_size = data.get("chunk_size")
    chunk_size = None
    if raw_chunk_size not in (None, ""):
        chunk_size = _parse_ascii_int(raw_chunk_size, min_value=1)
        if chunk_size is None:
            return JsonResponse({"ok": False, "error": "chunk_size 必须是正整数。"}, status=400)

    expected_sha256 = strip_nul(str(data.get("expected_sha256") or "")).strip()

    target_material = None
    raw_material_id = data.get("material_id")
    if raw_material_id not in (None, ""):
        mat_pk = _parse_ascii_int(raw_material_id, min_value=1)
        if mat_pk is None:
            return JsonResponse({"ok": False, "error": "material_id 参数无效。"}, status=400)
        target_material = Material.objects.filter(pk=mat_pk, deleted_at__isnull=True).first()
        if target_material is None:
            return JsonResponse({"ok": False, "error": "目标资料不存在。"}, status=404)

    target_folder = None
    raw_folder_id = data.get("folder_id")
    if raw_folder_id not in (None, ""):
        fld_pk = _parse_ascii_int(raw_folder_id, min_value=1)
        if fld_pk is None:
            return JsonResponse({"ok": False, "error": "folder_id 参数无效。"}, status=400)
        target_folder = Folder.objects.filter(pk=fld_pk, deleted_at__isnull=True).first()
        if target_folder is None:
            return JsonResponse({"ok": False, "error": "目标文件夹不存在。"}, status=404)

    target_group = None
    raw_group_id = data.get("group_id")
    if raw_group_id not in (None, ""):
        grp_pk = _parse_ascii_int(raw_group_id, min_value=1)
        if grp_pk is None:
            return JsonResponse({"ok": False, "error": "group_id 参数无效。"}, status=400)
        target_group = ArchiveGroup.objects.filter(pk=grp_pk, is_active=True).first()
        if target_group is None:
            return JsonResponse({"ok": False, "error": "目标项目分组不存在。"}, status=404)

    group_ids: list[int] | None = None
    raw_group_ids = payload.get("group_ids") if payload else request.POST.getlist("group_ids")
    if raw_group_ids not in (None, "", []):
        if not isinstance(raw_group_ids, list):
            return JsonResponse({"ok": False, "error": "group_ids 必须是列表。"}, status=400)
        group_ids = []
        for raw_gid in raw_group_ids:
            gid = _parse_ascii_int(raw_gid, min_value=1)
            if gid is None:
                return JsonResponse({"ok": False, "error": "group_ids 包含无效 ID。"}, status=400)
            if gid not in group_ids:
                group_ids.append(gid)

    raw_meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    metadata = dict(raw_meta)
    for meta_key in (
        "title",
        "description",
        "tags",
        "record_type",
        "lifecycle_status",
        "category_id",
        "document_date",
        "extra_metadata",
        "change_note",
        "version_label",
        "relative_path",
        "content_type",
        "batch_id",
        "collection_ids",
        "publication",
        "expected_updated_at",
    ):
        if meta_key not in metadata and data.get(meta_key) not in (None, ""):
            metadata[meta_key] = data.get(meta_key)

    confirm_public = bool(
        data.get("confirm_public") in {True, "true", "True", "1", "yes", "on"} or metadata.get("confirm_public")
    )

    init_fn = _pkg_attr("init_chunked_upload", init_chunked_upload)
    uploads_mod = _pkg_attr("uploads_service", uploads_service)
    try:
        session = init_fn(
            request.user,
            filename=filename,
            total_size=total_size,
            group=target_group,
            group_ids=group_ids,
            folder=target_folder,
            material=target_material,
            chunk_size=chunk_size,
            expected_sha256=expected_sha256,
            metadata=metadata,
            confirm_public=confirm_public,
        )
    except ChunkUploadError as exc:
        return _chunk_error_json(exc)
    return JsonResponse(
        {"ok": True, **uploads_mod.serialize_chunked_session_status(session, is_api=False)},
        status=201,
    )


@login_required
@require_http_methods(["PUT", "POST"])
def chunked_upload_part(request, upload_id, chunk_index):
    parsed_idx = _parse_ascii_int(chunk_index, min_value=0)
    if parsed_idx is None:
        return JsonResponse({"ok": False, "error": "chunk_index 必须是非负整数。"}, status=400)
    ctype = (request.content_type or "").split(";")[0].strip().lower()
    if ctype.startswith("multipart/"):
        if (request.method or "").upper() == "POST":
            post_data, files_data = request.POST, request.FILES
        else:
            from django.http.multipartparser import MultiPartParserError

            try:
                post_data, files_data = request.parse_file_upload(request.META, request)
            except (MultiPartParserError, Exception):
                return JsonResponse({"ok": False, "error": "分片表单解析失败。"}, status=400)
        chunk_file = files_data.get("chunk") or files_data.get("file")
        if chunk_file is None:
            return JsonResponse({"ok": False, "error": "缺少分片文件字段 chunk。"}, status=400)
        chunk_data = chunk_file
        chunk_sha256 = strip_nul(
            request.META.get("HTTP_X_CHUNK_SHA256")
            or request.GET.get("chunk_sha256")
            or post_data.get("chunk_sha256")
            or ""
        ).strip()
    else:
        preloaded_body = getattr(request, "_body", None)
        chunk_data = preloaded_body if preloaded_body is not None else request
        chunk_sha256 = strip_nul(
            request.META.get("HTTP_X_CHUNK_SHA256") or request.GET.get("chunk_sha256") or ""
        ).strip()
    store_fn = _pkg_attr("store_chunk", store_chunk)
    try:
        status_payload = store_fn(
            request.user,
            upload_id,
            parsed_idx,
            chunk_data,
            chunk_sha256=chunk_sha256,
            is_api=False,
        )
    except ChunkUploadError as exc:
        return _chunk_error_json(exc)
    return JsonResponse({"ok": True, **status_payload}, status=200)


@login_required
@require_http_methods(["GET"])
@never_cache
def chunked_upload_status(request, upload_id):
    get_status_fn = _pkg_attr("get_chunked_upload_status", get_chunked_upload_status)
    try:
        status_payload = get_status_fn(request.user, upload_id, is_api=False)
    except ChunkUploadError as exc:
        return _chunk_error_json(exc)
    return JsonResponse({"ok": True, **status_payload}, status=200)


@login_required
@require_POST
def chunked_upload_complete(request, upload_id):
    payload, valid_json = _chunk_json_body(request)
    if not valid_json:
        return JsonResponse({"ok": False, "error": "请求体 JSON 格式无效。"}, status=400)
    data = payload if payload else request.POST

    expected_sha256 = strip_nul(str(data.get("expected_sha256") or "")).strip()
    allow_duplicate = data.get("allow_duplicate") in {True, "true", "True", "1", "yes", "on"}
    duplicate_resolution = strip_nul(str(data.get("duplicate_resolution") or "")).strip()
    raw_target = data.get("duplicate_target_material_id")
    duplicate_target_material_id = None
    if raw_target not in (None, ""):
        duplicate_target_material_id = _parse_ascii_int(raw_target, min_value=1)
        if duplicate_target_material_id is None:
            return JsonResponse({"ok": False, "error": "duplicate_target_material_id 参数无效。"}, status=400)
    confirm_public = data.get("confirm_public") in {True, "true", "True", "1", "yes", "on"}

    complete_fn = _pkg_attr("complete_chunked_upload", complete_chunked_upload)
    enqueue_proc_fn = _pkg_attr("_call_enqueue_processing", _call_enqueue_processing)
    call_save_pub_fn = _pkg_attr("_call_save_publication", _call_save_publication)
    try:
        result = complete_fn(
            request.user,
            upload_id,
            expected_sha256=expected_sha256,
            allow_duplicate=allow_duplicate,
            duplicate_resolution=duplicate_resolution,
            duplicate_target_material_id=duplicate_target_material_id,
            confirm_public=confirm_public,
            enqueue_processing_fn=enqueue_proc_fn,
            save_publication_fn=call_save_pub_fn,
            is_api=False,
        )
    except ChunkUploadError as exc:
        return _chunk_error_json(exc)
    response_payload = {k: v for k, v in result.items() if k not in {"material", "version", "session"}}
    return JsonResponse({"ok": True, **response_payload}, status=200)


@login_required
@require_http_methods(["POST", "DELETE"])
def chunked_upload_abort(request, upload_id):
    abort_fn = _pkg_attr("abort_chunked_upload", abort_chunked_upload)
    try:
        status_payload = abort_fn(request.user, upload_id, is_api=False)
    except ChunkUploadError as exc:
        return _chunk_error_json(exc)
    return JsonResponse({"ok": True, **status_payload}, status=200)


__all__ = [
    "chunked_upload_abort",
    "chunked_upload_complete",
    "chunked_upload_init",
    "chunked_upload_part",
    "chunked_upload_status",
]
