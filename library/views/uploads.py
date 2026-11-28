import json
import logging
from pathlib import Path

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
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
from ..permissions import accessible_collections
from ..services import uploads as uploads_service
from ..services.bibliography import parse_bibtex as parse_entry
from ..services.folders import (
    can_create,
    folder_path,
    get_or_create_folder,
    resolve_upload_folder,
    upload_parts,
    visible_folders,
)
from ..services.uploads import clean_upload_filename, rollback_blob_cleanup
from ..services.validation import parse_ascii_int as _parse_ascii_int
from ..services.validation import parse_safe_date
from ._helpers import _audit, _call_audit, _call_enqueue_processing, _call_group_queryset, _compat, _group_queryset

logger = logging.getLogger(__name__)


def _save_publication(material, values):
    journal = values.get("journal")
    journal_name = values.get("journal_name", "").strip()
    if not journal and journal_name:
        normalized_name = " ".join(journal_name.split()).casefold()
        journal = Journal.objects.filter(
            Q(normalized_name=normalized_name) | Q(abbreviation__iexact=journal_name), is_active=True
        ).first()
    if journal and not journal_name:
        journal_name = journal.name
    publication_date = values.get("publication_date")
    publication_year = values.get("publication_year") or (publication_date.year if publication_date else None)
    publication_month = values.get("publication_month") or (publication_date.month if publication_date else None)
    publication, _ = PublicationMetadata.objects.update_or_create(
        material=material,
        defaults={
            "bibtex_raw": values.get("bibtex_raw", ""),
            "authors": values.get("authors", ""),
            "publication_date": values.get("publication_date"),
            "publication_year": publication_date.year if publication_date else publication_year,
            "publication_month": publication_date.month if publication_date else publication_month,
            "journal": journal,
            "journal_name": journal_name,
            "volume": values.get("volume", ""),
            "issue": values.get("issue", ""),
            "pages": values.get("pages", ""),
            "doi": values.get("doi", ""),
            "url": values.get("url", ""),
        },
    )
    return publication


_ORIG_SAVE_PUBLICATION = _save_publication


@login_required
def upload(request):
    folder_id = request.POST.get("folder") if request.method == "POST" else request.GET.get("folder")
    folder_pk = _parse_ascii_int(folder_id)
    if folder_id and folder_pk is None:
        raise Http404
    selected_folder = get_object_or_404(visible_folders(request.user), pk=folder_pk) if folder_pk is not None else None
    if selected_folder and not can_create(request.user, selected_folder.group):
        raise Http404
    allowed_groups = _call_group_queryset(_group_queryset, request.user)
    allowed_collections = accessible_collections(request.user).filter(groups__in=allowed_groups).distinct()
    form = UploadMetadataForm(
        request.POST if request.method == "POST" else None,
        group_queryset=allowed_groups,
        collection_queryset=allowed_collections,
    )
    if request.method == "GET":
        private_groups = list(allowed_groups.filter(is_public=False)[:2])
        if selected_folder:
            form.initial["groups"] = [selected_folder.group_id]
        elif len(private_groups) == 1:
            form.initial["groups"] = [private_groups[0].pk]
    if request.method == "POST":
        is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in (
            request.headers.get("Accept", "")
        )
        files = request.FILES.getlist("files") + request.FILES.getlist("directory_files")
        relative_paths = []
        form.is_valid()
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
            if selected_folder and set(form.cleaned_data["groups"].values_list("pk", flat=True)) != {
                selected_folder.group_id
            }:
                form.add_error("groups", "目录上传只能使用该目录所属项目的授权。")
            if selected_folder is None and not form.errors:
                primary = form.cleaned_data["groups"].order_by("is_public", "pk").first()
                selected_folder, _ = get_or_create_folder(primary, None, "待整理资料", request.user)
        if form.is_valid() and files and not form.errors:
            batch = UploadBatch.objects.create(
                created_by=request.user, title=f"批量上传 {timezone.localtime():%Y-%m-%d %H:%M}"
            )
            failed_count = 0
            item_results = []
            selected_group_ids = sorted(form.cleaned_data["groups"].values_list("pk", flat=True))
            shared_title = form.cleaned_data["title"].strip()
            for file_index, uploaded in enumerate(files):
                clean_name = clean_upload_filename(uploaded.name)
                prefix = f"file_{file_index}"
                file_category_id = request.POST.get(f"{prefix}_category", "")
                file_category_pk = _parse_ascii_int(file_category_id)
                file_category = (
                    MaterialCategory.objects.filter(pk=file_category_pk, is_active=True).first()
                    if file_category_pk is not None
                    else form.cleaned_data["category"]
                )
                item_values = {
                    "title": (request.POST.get(f"{prefix}_title", "").strip() or shared_title or Path(clean_name).stem)[
                        :255
                    ],
                    "description": request.POST.get(f"{prefix}_description", "").strip()
                    or form.cleaned_data["description"],
                    "category": file_category,
                    "tags": (request.POST.get(f"{prefix}_tags", "").strip() or form.cleaned_data["tags"])[:500],
                    "record_type": form.cleaned_data["record_type"],
                    "document_date": parsed_file_dates[file_index] or form.cleaned_data["document_date"],
                    "journal": form.cleaned_data["journal"],
                    "journal_name": form.cleaned_data["journal_name"],
                    "authors": form.cleaned_data["authors"],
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
                try:
                    with rollback_blob_cleanup(), transaction.atomic():
                        locked_groups = list(
                            ArchiveGroup.objects.select_for_update()
                            .filter(pk__in=selected_group_ids, is_active=True)
                            .order_by("pk")
                        )
                        if len(locked_groups) != len(selected_group_ids):
                            raise ValidationError("所选项目分组已停用或不可用。")
                        locked_folder = (
                            Folder.objects.select_for_update()
                            .filter(pk=selected_folder.pk, deleted_at__isnull=True)
                            .first()
                        )
                        if locked_folder is None:
                            raise ValidationError("目标文件夹已删除或不可用。")
                        target_folder = resolve_upload_folder(locked_folder, relative_paths[file_index], request.user)
                        material = Material.objects.create(
                            title=item_values["title"],
                            description=item_values["description"],
                            category=item_values["category"],
                            tags=item_values["tags"],
                            record_type=item_values["record_type"],
                            document_date=(
                                item_values["document_date"]
                                if item_values["record_type"] == Material.RecordType.MATERIAL
                                else None
                            ),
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
                except Exception as exc:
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
            return JsonResponse(
                {
                    "ok": False,
                    "errors": error_messages or ["上传校验未通过，请检查表单。"],
                    "field_errors": field_errors,
                },
                status=400,
            )
    return render(
        request,
        "library/upload.html",
        {
            "form": form,
            "categories": MaterialCategory.objects.filter(is_active=True),
            "journals": Journal.objects.filter(is_active=True),
            "max_size_mb": settings.MAX_UPLOAD_SIZE // (1024 * 1024),
            "selected_folder": selected_folder,
            "folder_choices": [(f.pk, folder_path(f), f.group_id) for f in visible_folders(request.user)],
        },
    )


@login_required
@never_cache
def upload_batch_detail(request, batch_id):
    batch = get_object_or_404(
        UploadBatch.objects.prefetch_related("items__material", "items__material__folder"),
        pk=batch_id,
    )
    if not (request.user.is_staff or request.user.is_superuser or batch.created_by_id == request.user.id):
        raise Http404
    all_items = list(batch.items.all())
    status_filter = request.GET.get("status", "").strip().lower()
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
        values = parse_entry(request.POST.get("bibtex", ""))
    except Exception:
        return JsonResponse({"error": "无法识别这段 BibTeX；可保留原文并手动填写书目信息。"}, status=400)
    journal_name = values.get("journal_name", "")
    normalized_journal = " ".join(journal_name.split()).casefold()
    journal = (
        Journal.objects.filter(
            (Q(normalized_name=normalized_journal) | Q(abbreviation__iexact=journal_name)) & Q(is_active=True)
        ).first()
        if normalized_journal
        else None
    )
    values["journal_id"] = journal.pk if journal else None
    values["journal_name"] = journal.name if journal else journal_name
    values["journal_matched"] = bool(journal)
    for field in ("publication_date",):
        if values[field]:
            values[field] = values[field].isoformat()
    return JsonResponse(values)
