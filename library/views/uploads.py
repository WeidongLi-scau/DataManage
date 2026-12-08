import json
import logging
from pathlib import Path

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Prefetch, Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from ..forms import UploadMetadataForm
from ..models import (
    ArchiveGroup,
    Folder,
    Journal,
    Material,
    MaterialCategory,
    MaterialVersion,
    PublicationMetadata,
    UploadBatch,
    UploadBatchItem,
)
from ..permissions import (
    accessible_collections,
    accessible_groups,
    can_manage_material,
    can_publish_to_group,
    managed_group_id_set,
    requires_public_upload_confirmation,
)
from ..services import uploads as uploads_service
from ..services.bib_import import (
    create_imported_publications,
    prepare_bibtex_preview_entries,
)
from ..services.bibliography import (
    annotate_bib_duplicates,
    build_publication_duplicate_maps,
    decode_bib_bytes,
    match_active_journal,
    save_publication,
)
from ..services.bibliography import (
    parse_bibtex as parse_entry,
)
from ..services.folders import (
    folder_choices,
    get_or_create_folder,
    resolve_upload_folder,
    upload_parts,
    visible_folders,
)
from ..services.metadata_schemas import build_extra_metadata_form_groups, extract_extra_metadata_from_post
from ..services.uploads import clean_upload_filename, rollback_blob_cleanup
from ..services.validation import parse_ascii_int as _parse_ascii_int
from ..services.validation import parse_safe_date, strip_nul
from ._helpers import (
    _audit,
    _call_audit,
    _call_enqueue_index_materials,
    _call_enqueue_processing,
    _call_group_queryset,
    _compat,
    _group_queryset,
)

logger = logging.getLogger(__name__)


class _PublicConfirmRequired(Exception):
    def __init__(self, group_names):
        super().__init__("public_confirm_required")
        self.group_names = group_names


def _save_publication(material, values):
    return save_publication(material, values)


_ORIG_SAVE_PUBLICATION = _save_publication


@login_required
def upload(request):
    folder_id = request.POST.get("folder") if request.method == "POST" else request.GET.get("folder")
    folder_pk = _parse_ascii_int(folder_id)
    if folder_id and folder_pk is None:
        raise Http404
    selected_folder = get_object_or_404(visible_folders(request.user), pk=folder_pk) if folder_pk is not None else None
    if selected_folder and not can_publish_to_group(request.user, selected_folder.group):
        raise Http404
    allowed_groups = _call_group_queryset(_group_queryset, request.user)
    allowed_group_list = list(allowed_groups)
    public_group_ids = [group.pk for group in allowed_group_list if group.is_public]
    has_private_groups = any(not group.is_public for group in allowed_group_list)
    allowed_collections = accessible_collections(request.user).filter(groups__in=allowed_groups).distinct()
    form = UploadMetadataForm(
        request.POST if request.method == "POST" else None,
        group_queryset=allowed_groups,
        collection_queryset=allowed_collections,
    )
    if request.method == "GET":
        private_groups = [group for group in allowed_group_list if not group.is_public][:2]
        if selected_folder:
            form.initial["groups"] = [selected_folder.group_id]
        elif len(private_groups) == 1:
            form.initial["groups"] = [private_groups[0].pk]
    extra_metadata_values = {}
    extra_metadata_errors = {}
    public_confirm_required = False
    public_group_names = []
    active_categories = None
    if request.method == "POST":
        is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in (
            request.headers.get("Accept", "")
        )
        files = request.FILES.getlist("files") + request.FILES.getlist("directory_files")
        relative_paths = []
        form.is_valid()
        submitted_rt = strip_nul(request.POST.get("record_type") or Material.RecordType.MATERIAL).strip()
        extra_metadata_values, extra_metadata_errors = extract_extra_metadata_from_post(
            request.POST, record_type=submitted_rt
        )
        for err_msg in extra_metadata_errors.values():
            form.add_error(None, err_msg)
        try:
            raw_paths = json.loads(request.POST.get("relative_paths", "[]"))
            if (
                not isinstance(raw_paths, list)
                or (raw_paths and len(raw_paths) != len(files))
                or any(not isinstance(path, str) for path in raw_paths)
            ):
                raise ValidationError("上传文件与目录路径数量不一致，请重新选择文件。")
            relative_paths = [upload_parts(path) for path in raw_paths] if raw_paths else [[] for _ in files]
            if any(
                parts and parts[-1] != clean_upload_filename(uploaded.name)
                for parts, uploaded in zip(relative_paths, files, strict=True)
            ):
                raise ValidationError("文件名与目录路径不一致，请重新选择文件。")
        except (ValueError, ValidationError) as exc:
            form.add_error(None, "；".join(exc.messages) if isinstance(exc, ValidationError) else "上传路径格式无效。")
        if not files:
            form.add_error(None, "请选择至少一个文件。")
        raw_batch_id = (request.POST.get("batch_id") or "").strip()
        existing_batch = None
        if raw_batch_id:
            batch_pk = _parse_ascii_int(raw_batch_id, min_value=1)
            existing_batch = (
                UploadBatch.objects.filter(pk=batch_pk, created_by=request.user).first()
                if batch_pk is not None
                else None
            )
            if existing_batch is None:
                form.add_error(None, "指定的上传批次不存在或无权追加。")
        max_upload_files = getattr(settings, "MAX_UPLOAD_FILES", 500)
        if len(files) > max_upload_files:
            form.add_error(None, f"单次最多上传 {max_upload_files} 个文件，请分批上传。")
        parsed_file_dates = []
        for file_index in range(len(files)):
            raw_date = request.POST.get(f"file_{file_index}_document_date", "").strip()
            parsed_date = None
            if raw_date:
                parsed_date = parse_safe_date(raw_date)
                if parsed_date is None:
                    form.add_error(None, f"第 {file_index + 1} 个文件的资料日期格式无效（应为 YYYY-MM-DD）。")
            parsed_file_dates.append(parsed_date)
        if form.is_valid() and files and not form.errors:
            if not form.cleaned_data["groups"]:
                form.add_error("groups", "请至少选择一个可见分组。")
            selected_group_ids = set(form.cleaned_data["groups"].values_list("pk", flat=True))
            for collection in form.cleaned_data["collections"]:
                if not collection.groups.filter(pk__in=selected_group_ids).exists():
                    form.add_error("collections", f"资料集合“{collection.name}”与所选项目组不匹配。")
            oversized = [item.name for item in files if item.size > settings.MAX_UPLOAD_SIZE]
            if oversized:
                form.add_error(None, f"以下文件超过 100 MB 上限：{', '.join(oversized[:5])}")
            max_batch_size = getattr(settings, "MAX_BATCH_UPLOAD_SIZE", 1024 * 1024 * 1024)
            if sum(item.size for item in files) > max_batch_size:
                form.add_error(None, "本次批量上传总量超过 1 GB 上限，请分批上传。")
        if form.is_valid() and files and not form.errors:
            selected_group_objs = list(form.cleaned_data["groups"])
            if not all(can_publish_to_group(request.user, g) for g in selected_group_objs):
                form.add_error("groups", "包含无权限或不可用的项目分组。")
            elif (
                requires_public_upload_confirmation(allowed_group_list, selected_group_objs)
                and request.POST.get("confirm_public") != "yes"
            ):
                public_confirm_required = True
                public_group_names = [group.name for group in selected_group_objs if group.is_public]
                form.add_error(
                    None,
                    "所选分组包含公共资料组，上传后将对全站成员可见；请勾选下方确认框后再提交。",
                )
        if form.is_valid() and files and not form.errors:
            if selected_folder and set(form.cleaned_data["groups"].values_list("pk", flat=True)) != {
                selected_folder.group_id
            }:
                form.add_error("groups", "目录上传只能使用该目录所属项目的授权。")
            if selected_folder is None and not form.errors:
                primary = form.cleaned_data["groups"].order_by("is_public", "pk").first()
                selected_folder, _ = get_or_create_folder(primary, None, "待整理资料", request.user)
        if form.is_valid() and files and not form.errors:
            batch = existing_batch
            failed_count = 0
            item_results = []
            selected_group_ids = sorted(form.cleaned_data["groups"].values_list("pk", flat=True))
            shared_title = form.cleaned_data["title"].strip()
            active_categories = {c.pk: c for c in MaterialCategory.objects.filter(is_active=True)}
            for file_index, uploaded in enumerate(files):
                clean_name = clean_upload_filename(uploaded.name)
                prefix = f"file_{file_index}"
                file_category_id = request.POST.get(f"{prefix}_category", "")
                file_category_pk = _parse_ascii_int(file_category_id)
                file_category = (
                    active_categories.get(file_category_pk)
                    if file_category_pk is not None
                    else form.cleaned_data["category"]
                )
                item_values = {
                    "title": (
                        strip_nul(request.POST.get(f"{prefix}_title", "")).strip()
                        or shared_title
                        or Path(clean_name).stem
                    )[:255],
                    "description": strip_nul(request.POST.get(f"{prefix}_description", "")).strip()
                    or form.cleaned_data["description"],
                    "category": file_category,
                    "tags": (strip_nul(request.POST.get(f"{prefix}_tags", "")).strip() or form.cleaned_data["tags"])[
                        :500
                    ],
                    "record_type": form.cleaned_data["record_type"],
                    "document_date": parsed_file_dates[file_index] or form.cleaned_data["document_date"],
                    "journal": form.cleaned_data["journal"],
                    "journal_name": form.cleaned_data["journal_name"],
                    "authors": form.cleaned_data["authors"],
                    "author_role": form.cleaned_data["author_role"],
                    "corresponding_authors": form.cleaned_data["corresponding_authors"],
                    "publication_date": form.cleaned_data["publication_date"],
                    "publication_year": form.cleaned_data["publication_year"],
                    "publication_month": form.cleaned_data["publication_month"],
                    "bibtex_raw": form.cleaned_data["bibtex_raw"],
                    "volume": form.cleaned_data["volume"],
                    "issue": form.cleaned_data["issue"],
                    "pages": form.cleaned_data["pages"],
                    "doi": form.cleaned_data["doi"],
                    "url": form.cleaned_data["url"],
                }
                created_new_batch_in_tx = False
                try:
                    with rollback_blob_cleanup(), transaction.atomic():
                        locked_groups = list(
                            ArchiveGroup.objects.select_for_update()
                            .filter(pk__in=selected_group_ids, is_active=True)
                            .order_by("pk")
                        )
                        if len(locked_groups) != len(selected_group_ids) or any(
                            not can_publish_to_group(request.user, grp) for grp in locked_groups
                        ):
                            raise ValidationError("所选项目分组已停用或不可用。")
                        if (
                            requires_public_upload_confirmation(accessible_groups(request.user), locked_groups)
                            and request.POST.get("confirm_public") != "yes"
                        ):
                            raise _PublicConfirmRequired([grp.name for grp in locked_groups if grp.is_public])
                        locked_folder = (
                            Folder.objects.select_for_update()
                            .filter(pk=selected_folder.pk, deleted_at__isnull=True)
                            .first()
                        )
                        if locked_folder is None:
                            raise ValidationError("目标文件夹已删除或不可用。")
                        if batch is None:
                            batch = UploadBatch.objects.create(
                                created_by=request.user, title=f"批量上传 {timezone.localtime():%Y-%m-%d %H:%M}"
                            )
                            created_new_batch_in_tx = True
                        target_folder = resolve_upload_folder(locked_folder, relative_paths[file_index], request.user)
                        material = Material.objects.create(
                            title=item_values["title"],
                            description=item_values["description"],
                            category=item_values["category"],
                            tags=item_values["tags"],
                            record_type=item_values["record_type"],
                            document_date=(
                                item_values["document_date"]
                                if item_values["record_type"] != Material.RecordType.PUBLICATION
                                else None
                            ),
                            extra_metadata=dict(extra_metadata_values),
                            uploaded_by=request.user,
                            upload_batch=batch,
                            folder=target_folder,
                        )
                        material.groups.set(locked_groups)
                        material.collections.set(form.cleaned_data["collections"])
                        version = uploads_service.create_version(
                            material=material, uploaded_file=uploaded, user=request.user, version_number=1
                        )
                        material.current_version = version
                        material.save(update_fields=["current_version", "updated_at"])
                        if form.cleaned_data["record_type"] == Material.RecordType.PUBLICATION:
                            _compat("_save_publication", _save_publication, _ORIG_SAVE_PUBLICATION, "library.views")(
                                material, item_values
                            )
                        UploadBatchItem.objects.create(
                            batch=batch, material=material, original_name=version.original_name
                        )
                        _call_audit(
                            _audit,
                            request,
                            "material.upload",
                            material,
                            file_name=clean_name,
                            size=uploaded.size,
                            batch=batch.pk,
                        )
                        transaction.on_commit(lambda version_id=version.pk: _call_enqueue_processing(version_id))
                    item_results.append(
                        {
                            "index": file_index,
                            "name": clean_name,
                            "ok": True,
                            "material_id": material.pk,
                            "material_url": reverse("material_detail", args=[material.pk]),
                        }
                    )
                except _PublicConfirmRequired as exc:
                    if created_new_batch_in_tx:
                        batch = None
                    public_confirm_required = True
                    public_group_names = exc.group_names
                    form.add_error(
                        None,
                        "所选分组包含公共资料组，上传后将对全站成员可见；请勾选下方确认框后再提交。",
                    )
                    break
                except Exception as exc:
                    if batch is None or created_new_batch_in_tx:
                        batch = UploadBatch.objects.create(
                            created_by=request.user, title=f"批量上传 {timezone.localtime():%Y-%m-%d %H:%M}"
                        )
                    logger.exception("Could not save uploaded file %s in batch %s", clean_name, batch.pk)
                    UploadBatchItem.objects.create(
                        batch=batch,
                        original_name=clean_name,
                        status=MaterialVersion.Status.FAILED,
                        error_message="资料记录创建失败；请检查文件后重试。",
                    )
                    _call_audit(
                        _audit,
                        request,
                        "material.upload.failure",
                        batch,
                        file_name=clean_name,
                        error=type(exc).__name__,
                    )
                    failed_count += 1
                    item_results.append(
                        {
                            "index": file_index,
                            "name": clean_name,
                            "ok": False,
                            "error": "资料记录创建失败；请检查文件后重试。",
                        }
                    )
            if not public_confirm_required:
                success_count = len(files) - failed_count
                batch_url = reverse("upload_batch_detail", args=[batch.pk])
                if is_ajax:
                    return JsonResponse(
                        {
                            "ok": failed_count == 0,
                            "partial": failed_count > 0 and success_count > 0,
                            "batch_id": batch.pk,
                            "batch_url": batch_url,
                            "success_count": success_count,
                            "failed_count": failed_count,
                            "items": item_results,
                        },
                        status=200 if success_count > 0 or failed_count == 0 else 400,
                    )
                messages.success(request, f"批量上传已处理：{success_count} 个成功，{failed_count} 个失败。")
                return redirect("upload_batch_detail", batch_id=batch.pk)
        if is_ajax:
            error_messages = [msg for msgs in form.errors.values() for msg in msgs]
            field_errors = {field: list(msgs) for field, msgs in form.errors.items() if field != "__all__"}
            payload = {
                "ok": False,
                "errors": error_messages or ["上传校验未通过，请检查表单。"],
                "field_errors": field_errors,
            }
            if public_confirm_required:
                payload["confirm_public_required"] = True
                payload["field_errors"]["confirm_public"] = ["请勾选确认框后再上传至公共资料组。"]
            return JsonResponse(payload, status=400)
    max_files_cap = max(1, int(getattr(settings, "MAX_UPLOAD_FILES", 500)))
    max_batch_mb_cap = max(1, int(getattr(settings, "MAX_BATCH_UPLOAD_SIZE", 1024 * 1024 * 1024)) // (1024 * 1024))
    chunk_max_files = max(1, min(int(getattr(settings, "UPLOAD_CHUNK_MAX_FILES", 50)), max_files_cap))
    chunk_max_size_mb = max(1, min(int(getattr(settings, "UPLOAD_CHUNK_MAX_SIZE_MB", 200)), max_batch_mb_cap))
    active_record_type = (
        strip_nul(request.POST.get("record_type", Material.RecordType.MATERIAL))
        if request.method == "POST"
        else Material.RecordType.MATERIAL
    )
    return render(
        request,
        "library/upload.html",
        {
            "form": form,
            "categories": (
                list(active_categories.values())
                if active_categories is not None
                else MaterialCategory.objects.filter(is_active=True)
            ),
            "journals": Journal.objects.filter(is_active=True),
            "max_size_mb": settings.MAX_UPLOAD_SIZE // (1024 * 1024),
            "chunk_max_files": chunk_max_files,
            "chunk_max_size_mb": chunk_max_size_mb,
            "selected_folder": selected_folder,
            "folder_choices": [
                (f.pk, f"{f.group.name} / {f.display_path}", f.group_id) for f in folder_choices(request.user)
            ],
            "public_group_ids": public_group_ids,
            "has_private_groups": has_private_groups,
            "public_confirm_required": public_confirm_required,
            "public_group_names": public_group_names,
            "extra_metadata_form": build_extra_metadata_form_groups(
                active_record_type, extra_metadata_values, extra_metadata_errors
            ),
        },
    )


@login_required
@never_cache
def upload_batch_detail(request, batch_id):
    batch = get_object_or_404(
        UploadBatch.objects.prefetch_related(
            Prefetch(
                "items",
                queryset=UploadBatchItem.objects.select_related(
                    "material",
                    "material__folder",
                    "material__current_version",
                )
                .defer("material__current_version__extracted_text")
                .prefetch_related("material__groups"),
            )
        ),
        pk=batch_id,
    )
    if not (request.user.is_staff or request.user.is_superuser or batch.created_by_id == request.user.id):
        raise Http404
    is_admin = bool(request.user.is_staff or request.user.is_superuser)
    managed_ids = None if is_admin else managed_group_id_set(request.user)
    all_items = list(batch.items.all())
    for item in all_items:
        ver = item.material.current_version if item.material_id and item.material.current_version_id else None
        if ver is not None:
            item.status = ver.status
            item.error_message = ver.error_message
            item.can_retry = bool(
                ver.status == MaterialVersion.Status.FAILED
                and (is_admin or can_manage_material(request.user, item.material, managed_group_ids=managed_ids))
            )
        else:
            item.can_retry = False
    status_filter = strip_nul(request.GET.get("status", "")).strip().lower()
    if status_filter not in {"", "failed", "pending", "ready"}:
        status_filter = ""
    ready_count = sum(1 for item in all_items if item.status == MaterialVersion.Status.READY)
    failed_count = sum(1 for item in all_items if item.status == MaterialVersion.Status.FAILED)
    pending_count = sum(
        1 for item in all_items if item.status in {MaterialVersion.Status.PENDING, MaterialVersion.Status.PROCESSING}
    )
    if status_filter == "failed":
        filtered_items = [item for item in all_items if item.status == MaterialVersion.Status.FAILED]
    elif status_filter == "pending":
        filtered_items = [
            item
            for item in all_items
            if item.status in {MaterialVersion.Status.PENDING, MaterialVersion.Status.PROCESSING}
        ]
    elif status_filter == "ready":
        filtered_items = [item for item in all_items if item.status == MaterialVersion.Status.READY]
    else:
        filtered_items = all_items
    target_folder_id = next(
        (
            item.material.folder_id
            for item in all_items
            if item.material_id
            and item.material.folder_id
            and item.material.folder
            and item.material.folder.deleted_at is None
        ),
        None,
    )
    reupload_url = f"{reverse('upload')}?folder={target_folder_id}" if target_folder_id else reverse("upload")
    return render(
        request,
        "library/upload_batch.html",
        {
            "batch": batch,
            "items": filtered_items,
            "total_count": len(all_items),
            "ready_count": ready_count,
            "failed_count": failed_count,
            "pending_count": pending_count,
            "status_filter": status_filter,
            "reupload_url": reupload_url,
        },
    )


@login_required
def upload_batch_status(request, batch_id):
    batch = get_object_or_404(UploadBatch.objects.select_related("created_by"), pk=batch_id)
    if not (request.user.is_staff or request.user.is_superuser or batch.created_by_id == request.user.id):
        raise Http404
    items = list(
        batch.items.select_related("material", "material__current_version")
        .defer("material__current_version__extracted_text")
        .prefetch_related("material__groups")
        .order_by("id")
    )
    is_admin = bool(request.user.is_staff or request.user.is_superuser)
    managed_ids = None if is_admin else managed_group_id_set(request.user)
    status_labels = dict(MaterialVersion.Status.choices)
    ready_count = 0
    pending_count = 0
    failed_count = 0
    serialized_items = []
    for item in items:
        ver = item.material.current_version if item.material_id and item.material.current_version_id else None
        effective_status = ver.status if ver is not None else item.status
        err_msg = (ver.error_message if ver is not None else item.error_message) or ""
        if effective_status == MaterialVersion.Status.READY:
            ready_count += 1
        elif effective_status == MaterialVersion.Status.FAILED:
            failed_count += 1
        else:
            pending_count += 1
        can_retry = bool(
            item.material_id
            and ver is not None
            and ver.status == MaterialVersion.Status.FAILED
            and (is_admin or can_manage_material(request.user, item.material, managed_group_ids=managed_ids))
        )
        serialized_items.append(
            {
                "id": item.pk,
                "material_id": item.material_id,
                "original_name": item.original_name,
                "status": effective_status,
                "status_label": status_labels.get(effective_status, effective_status),
                "error_message": err_msg,
                "can_retry": can_retry,
                "retry_url": reverse("retry_processing", args=[item.material_id, ver.pk])
                if can_retry and item.material_id and ver is not None
                else "",
                "detail_url": reverse("material_detail", args=[item.material_id]) if item.material_id else "",
            }
        )
    response = JsonResponse(
        {
            "ok": True,
            "batch_id": batch.pk,
            "total_count": len(items),
            "ready_count": ready_count,
            "pending_count": pending_count,
            "failed_count": failed_count,
            "is_terminal": pending_count == 0,
            "is_complete": pending_count == 0,
            "items": serialized_items,
        }
    )
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
def my_upload_batches(request):
    batches = (
        UploadBatch.objects.filter(created_by=request.user)
        .annotate(
            item_count=Count("items"),
            ready_count=Count("items", filter=Q(items__status=MaterialVersion.Status.READY)),
            failed_count=Count("items", filter=Q(items__status=MaterialVersion.Status.FAILED)),
            pending_count=Count(
                "items",
                filter=Q(items__status__in=[MaterialVersion.Status.PENDING, MaterialVersion.Status.PROCESSING]),
            ),
        )
        .order_by("-created_at", "-pk")
    )
    return render(
        request,
        "library/my_upload_batches.html",
        {"page_obj": Paginator(batches, 20).get_page(request.GET.get("page"))},
    )


@login_required
@require_POST
def parse_bibtex(request):
    try:
        values = parse_entry(strip_nul(request.POST.get("bibtex", "")))
    except Exception:
        return JsonResponse({"error": "无法识别这段 BibTeX；可保留原文并手动填写书目信息。"}, status=400)
    journal_name = values.get("journal_name", "")
    journal = match_active_journal(journal_name)
    values["journal_id"] = journal.pk if journal else None
    values["journal_name"] = journal.name if journal else journal_name
    values["journal_matched"] = bool(journal)
    for field in ("publication_date",):
        if values[field]:
            values[field] = values[field].isoformat()
    return JsonResponse(values)


_decode_bib_bytes = decode_bib_bytes
_build_publication_duplicate_maps = build_publication_duplicate_maps
_annotate_bib_duplicates = annotate_bib_duplicates


@login_required
@never_cache
def publications_import_bib(request):
    allowed_groups = list(_call_group_queryset(_group_queryset, request.user))
    allowed_group_map = {group.pk: group for group in allowed_groups}
    allowed_collections = list(accessible_collections(request.user).filter(groups__in=allowed_groups).distinct())
    allowed_collection_map = {col.pk: col for col in allowed_collections}
    categories = list(MaterialCategory.objects.filter(is_active=True))
    category_map = {cat.pk: cat for cat in categories}

    private_groups = [group.pk for group in allowed_groups if not group.is_public]
    default_group_ids = [private_groups[0]] if len(private_groups) == 1 else []

    context = {
        "step": "upload",
        "groups": allowed_groups,
        "collections": allowed_collections,
        "categories": categories,
        "selected_group_ids": set(default_group_ids),
        "selected_collection_ids": set(),
        "selected_category_id": "",
        "bibtex_text": "",
        "entries": [],
        "failed_count": 0,
        "errors": [],
        "public_confirm_required": False,
        "public_group_names": [],
        "author_role_choices": PublicationMetadata.AuthorRole.choices,
    }

    if request.method != "POST":
        return render(request, "library/publications_import_bib.html", context)

    step = strip_nul(request.POST.get("step") or "preview").strip().lower()
    raw_group_ids = request.POST.getlist("groups")
    parsed_group_ids = [_parse_ascii_int(val) for val in raw_group_ids]
    selected_group_ids = [gid for gid in parsed_group_ids if gid is not None and gid in allowed_group_map]
    if raw_group_ids and len(selected_group_ids) != len(raw_group_ids):
        context["errors"].append("包含无权限或无效的项目分组。")
    context["selected_group_ids"] = set(selected_group_ids) if raw_group_ids else set(default_group_ids)

    raw_cat_id = (request.POST.get("category") or "").strip()
    cat_pk = _parse_ascii_int(raw_cat_id) if raw_cat_id else None
    selected_category = category_map.get(cat_pk) if cat_pk is not None else None
    if raw_cat_id and selected_category is None:
        context["errors"].append("所选资料分类无效。")
    context["selected_category_id"] = str(selected_category.pk) if selected_category else ""

    raw_collection_ids = request.POST.getlist("collections")
    parsed_col_ids = [_parse_ascii_int(val) for val in raw_collection_ids]
    selected_collections = [
        allowed_collection_map[cid] for cid in parsed_col_ids if cid is not None and cid in allowed_collection_map
    ]
    if raw_collection_ids and len(selected_collections) != len(raw_collection_ids):
        context["errors"].append("包含无权限或无效的资料集合。")
    context["selected_collection_ids"] = {col.pk for col in selected_collections}

    if step == "confirm":
        raw_indices = request.POST.getlist("entry_indices")
        parsed_indices = [_parse_ascii_int(val, min_value=0, max_value=199) for val in raw_indices]
        all_indices = list(dict.fromkeys(idx for idx in parsed_indices if idx is not None))
        raw_selected = request.POST.getlist("selected_entries")
        parsed_selected = [_parse_ascii_int(val, min_value=0, max_value=199) for val in raw_selected]
        selected_set = {idx for idx in parsed_selected if idx is not None}

        if not selected_group_ids:
            context["errors"].append("请至少选择一个所属项目/课题组。")
        elif any(not col.groups.filter(pk__in=selected_group_ids).exists() for col in selected_collections):
            context["errors"].append("所选资料集合与项目分组不匹配，请调整。")
        if not raw_selected or any(idx is None for idx in parsed_selected):
            context["errors"].append("请至少勾选 1 条待导入文献。")
        if len(selected_set) > 200:
            context["errors"].append("单次最多导入 200 条文献。")

        url_validator = forms.URLField(required=False, max_length=500, assume_scheme="https")
        entries_for_render = []
        rows_to_create = []
        for idx in all_indices:
            prefix = f"entry_{idx}_"
            title = strip_nul(request.POST.get(f"{prefix}title") or "").strip()
            authors = strip_nul(request.POST.get(f"{prefix}authors") or "").strip()
            author_role = strip_nul(request.POST.get(f"{prefix}author_role") or "").strip()
            if author_role not in set(PublicationMetadata.AuthorRole.values):
                author_role = ""
            corresponding_authors = strip_nul(request.POST.get(f"{prefix}corresponding_authors") or "").strip()[:500]
            journal_name = strip_nul(request.POST.get(f"{prefix}journal_name") or "").strip()[:255]
            year_raw = strip_nul(request.POST.get(f"{prefix}publication_year") or "").strip()
            month_raw = strip_nul(request.POST.get(f"{prefix}publication_month") or "").strip()
            date_raw = strip_nul(request.POST.get(f"{prefix}publication_date") or "").strip()
            volume = strip_nul(request.POST.get(f"{prefix}volume") or "").strip()[:80]
            issue = strip_nul(request.POST.get(f"{prefix}issue") or "").strip()[:80]
            pages = strip_nul(request.POST.get(f"{prefix}pages") or "").strip()[:120]
            doi = strip_nul(request.POST.get(f"{prefix}doi") or "").strip()[:255]
            url_raw = strip_nul(request.POST.get(f"{prefix}url") or "").strip()
            citation_key = strip_nul(request.POST.get(f"{prefix}citation_key") or "").strip()[:120]
            bibtex_raw = strip_nul(request.POST.get(f"{prefix}bibtex_raw") or "").strip()

            row_errors = []
            pub_year = None
            if year_raw:
                pub_year = _parse_ascii_int(year_raw, min_value=1500, max_value=2200)
                if pub_year is None:
                    row_errors.append("发表年份须为 1500–2200。")
            pub_month = None
            if month_raw:
                pub_month = _parse_ascii_int(month_raw, min_value=1, max_value=12)
                if pub_month is None:
                    row_errors.append("发表月份须为 1–12。")
            pub_date = None
            if date_raw:
                pub_date = parse_safe_date(date_raw)
                if pub_date is None:
                    row_errors.append("发表日期格式无效（应为 YYYY-MM-DD）。")
            cleaned_url = ""
            if url_raw:
                try:
                    cleaned_url = url_validator.clean(url_raw)
                except ValidationError:
                    row_errors.append("成果链接格式无效。")

            is_checked = idx in selected_set
            if is_checked:
                if not title:
                    row_errors.append("标题不能为空。")
                elif len(title) > 255:
                    row_errors.append("标题不能超过 255 个字符。")

            entry_obj = {
                "index": idx,
                "title": title,
                "authors": authors,
                "author_role": author_role,
                "corresponding_authors": corresponding_authors,
                "journal_name": journal_name,
                "publication_year": pub_year if pub_year is not None else year_raw,
                "publication_month": pub_month if pub_month is not None else month_raw,
                "publication_date": pub_date.isoformat() if pub_date else date_raw,
                "volume": volume,
                "issue": issue,
                "pages": pages,
                "doi": doi,
                "url": cleaned_url or url_raw,
                "citation_key": citation_key,
                "bibtex_raw": bibtex_raw,
                "row_errors": row_errors,
                "selected": is_checked,
            }
            entries_for_render.append(entry_obj)
            if is_checked and row_errors:
                context["errors"].append(f"第 {idx + 1} 条文献校验未通过：{'；'.join(row_errors)}")
            elif is_checked:
                rows_to_create.append(
                    {
                        "title": title,
                        "authors": authors,
                        "author_role": author_role,
                        "corresponding_authors": corresponding_authors,
                        "journal_name": journal_name,
                        "publication_year": pub_year,
                        "publication_month": pub_month,
                        "publication_date": pub_date,
                        "volume": volume,
                        "issue": issue,
                        "pages": pages,
                        "doi": doi,
                        "url": cleaned_url,
                        "citation_key": citation_key,
                        "bibtex_raw": bibtex_raw,
                    }
                )

        if not context["errors"] and rows_to_create:
            selected_group_objs = [allowed_group_map[gid] for gid in selected_group_ids]
            if not all(can_publish_to_group(request.user, g) for g in selected_group_objs):
                context["errors"].append("包含无权限或无效的项目分组。")
            elif (
                requires_public_upload_confirmation(allowed_groups, selected_group_objs)
                and request.POST.get("confirm_public") != "yes"
            ):
                context["public_confirm_required"] = True
                context["public_group_names"] = [group.name for group in selected_group_objs if group.is_public]
                context["errors"].append("所选分组包含公共资料组，导入后将对全站成员可见；请勾选下方确认框后再提交。")
        if not context["errors"] and rows_to_create:
            created_materials = []
            with transaction.atomic():
                locked_groups = list(
                    ArchiveGroup.objects.select_for_update()
                    .filter(pk__in=sorted(selected_group_ids), is_active=True)
                    .order_by("pk")
                )
                if len(locked_groups) != len(selected_group_ids) or any(
                    not can_publish_to_group(request.user, grp) for grp in locked_groups
                ):
                    context["errors"].append("所选项目分组已停用或不可用。")
                elif (
                    requires_public_upload_confirmation(accessible_groups(request.user), locked_groups)
                    and request.POST.get("confirm_public") != "yes"
                ):
                    context["public_confirm_required"] = True
                    context["public_group_names"] = [group.name for group in locked_groups if group.is_public]
                    context["errors"].append(
                        "所选分组包含公共资料组，导入后将对全站成员可见；请勾选下方确认框后再提交。"
                    )
                else:
                    created_materials = create_imported_publications(
                        rows_to_create,
                        user=request.user,
                        locked_groups=locked_groups,
                        selected_category=selected_category,
                        selected_collections=selected_collections,
                        save_publication_fn=_save_publication,
                        orig_save_publication_fn=_ORIG_SAVE_PUBLICATION,
                        on_created=lambda row, material: _call_audit(
                            _audit,
                            request,
                            "publication.import_bib",
                            material,
                            citation_key=row["citation_key"],
                            doi=row["doi"],
                        ),
                    )
                    created_ids = [m.pk for m in created_materials]
                    if created_ids:
                        transaction.on_commit(lambda ids=list(created_ids): _call_enqueue_index_materials(ids))
            if not context["errors"]:
                messages.success(request, f"已成功导入 {len(created_materials)} 条学术成果。")
                return redirect("publications")

        doi_map, title_map = _build_publication_duplicate_maps(request.user)
        _annotate_bib_duplicates(entries_for_render, doi_map, title_map)
        for entry_obj in entries_for_render:
            entry_obj["selected"] = entry_obj["index"] in selected_set
        context["step"] = "preview"
        context["entries"] = entries_for_render
        return render(request, "library/publications_import_bib.html", context)

    # Preview step (upload .bib or paste BibTeX text)
    bibtex_text = strip_nul(request.POST.get("bibtex_text") or "").strip()
    bib_file = request.FILES.get("bib_file")
    if bib_file is not None:
        if bib_file.size > 2 * 1024 * 1024:
            context["errors"].append("BibTeX 文件不能超过 2 MB。")
            return render(request, "library/publications_import_bib.html", context)
        raw_content = strip_nul(_decode_bib_bytes(bib_file.read())).strip()
        if raw_content:
            bibtex_text = raw_content
    context["bibtex_text"] = bibtex_text

    if not bibtex_text:
        context["errors"].append("请上传 .bib 文件或粘贴 BibTeX 内容。")
        return render(request, "library/publications_import_bib.html", context)

    try:
        parsed_batch = prepare_bibtex_preview_entries(
            bibtex_text,
            user=request.user,
            max_entries=200,
            dup_maps_fn=_build_publication_duplicate_maps,
            annotate_dup_fn=_annotate_bib_duplicates,
            empty_date_value="",
        )
    except ValueError as exc:
        context["errors"].append(str(exc))
        return render(request, "library/publications_import_bib.html", context)
    except Exception:
        context["errors"].append("BibTeX 内容解析失败，请检查条目语法是否完整。")
        return render(request, "library/publications_import_bib.html", context)

    context["step"] = "preview"
    context["entries"] = parsed_batch["entries"]
    context["failed_count"] = parsed_batch["failed_count"]
    return render(request, "library/publications_import_bib.html", context)
