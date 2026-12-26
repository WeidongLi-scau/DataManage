import json
from pathlib import Path
import tempfile
from urllib.parse import urlencode
import zipfile

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Case, Count, Exists, IntegerField, OuterRef, Q, Value, When
from django.db.models.functions import Coalesce, NullIf
from django.http import FileResponse, Http404, HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from ..forms import BulkOrganizeForm, VersionNotesForm
from ..models import (
    ArchiveGroup,
    Folder,
    FolderTemplate,
    GroupMembership,
    Material,
    MaterialCategory,
    MaterialVersion,
    PublicationMetadata,
    SavedFilter,
    StarredMaterial,
)
from ..permissions import (
    _UNSET,
    accessible_collections,
    accessible_groups,
    accessible_materials,
    can_apply_folder_template,
    can_edit_material,
    can_manage_collection,
    can_manage_group_membership,
    can_manage_material,
    can_modify_material_content,
    can_publish_to_group,
    is_restricted_security_role,
    is_unrestricted_staff,
    managed_group_id_set,
)
from ..services.bibliography import (
    AUTHOR_ROLE_FILTER_CHOICES,
    AUTHOR_ROLE_FILTER_VALUES,
    extract_publication_arxiv_id,
    infer_author_role,
)
from ..services.exports import (
    MAX_COMPILATION_ITEMS,
    bibliography,
    build_materials_notes_markdown_batch,
    export_response,
    format_citation_apa,
    format_citation_csljson,
    format_citation_gbt7714,
    format_citation_ieee,
    format_citation_ris,
    search_export_response,
)
from ..services.folders import (
    compute_deliverable_checklist,
    folder_choices,
    preview_folder_template_application,
)
from ..services.material_ops import (
    BulkOrganizeConflictError,
    BulkOrganizeNotFoundError,
    BulkOrganizePermissionError,
    BulkOrganizePublicConfirmationError,
    BulkOrganizeValidationError,
    bulk_update_lifecycle,
    execute_bulk_organize,
    matches_version_token,
    merge_tags_value,
    restore_material_version,
    upsert_collection_item,
)
from ..services.material_ops.organize import eligible_reviewers_for_groups
from ..services.material_query import (
    AUTHOR_ROLE_UNSPECIFIED_SENTINEL,
    CAS_PARTITION_FILTER_CHOICES,
    CAS_UNCLASSIFIED_SENTINEL,
    CCF_RANK_FILTER_CHOICES,
    CCF_UNCLASSIFIED_SENTINEL,
    MATERIAL_SORT_KEYS,
    PUBLICATION_SORT_CHOICES,
    PUBLICATION_SORT_KEYS,
    VALID_LIFECYCLE_STATUS_FILTERS,
    VALID_MATERIAL_STATUS_FILTERS,
    PublicationFilterValidationError,
    PublicationGroupNotFoundError,
    apply_material_list_filters,
    apply_material_list_sort,
    apply_material_queryset_filters,
    apply_material_queryset_sort,
    build_meili_material_filters,
    build_publication_queryset,
    cas_partition_bucket,
    map_sort_to_meili,
    normalize_cas_partition,
    normalize_ccf_rank,
    parse_optional_bool_param,
    parse_tag_filter_values,
    parse_year_bound,
    resolve_folder_filter_ids,
    validate_year_range,
)
from ..services.metadata_extract import (
    enrich_material_from_external,
    enrich_metadata_from_external,
    merge_suggested_metadata,
    normalize_doi_value,
)
from ..services.project_plan import plan_groups
from ..services.publication_compile import (
    VALID_COMPILE_CITATION_FORMATS,
    build_configured_compilation_bundle,
    estimate_compilation_summary,
    parse_compile_ids,
)
from ..services.search import search_collection_candidate_materials
from ..services.validation import MAX_DB_INT32, parse_safe_date, strip_nul
from ..services.validation import parse_ascii_int as _parse_ascii_int
from ..templatetags.library_extras import can_preview_version, split_tags
from . import search as search_views
from ._helpers import (
    _audit,
    _call_enqueue_index_materials,
    _call_enqueue_processing,
    _call_group_queryset,
    _call_public_audit,
    _call_search_materials,
    _call_selected_materials,
    _group_queryset,
    _is_search_materials_patched,
    _version_token,
    audit,
    selected_materials,
)
from .workspace import _default_filter_name, sanitize_filter_query


@login_required
def projects(request, group_id=None):
    groups = accessible_groups(request.user).prefetch_related("managers")
    is_admin = is_unrestricted_staff(request.user)
    managed_ids = None if is_admin else (managed_group_id_set(request.user) or set())
    if group_id is None:
        counts = dict(
            accessible_materials(request.user)
            .values("groups")
            .annotate(total=Count("pk", distinct=True))
            .values_list("groups", "total")
        )
        for group in groups:
            group.visible_material_count = counts.get(group.pk, 0)
            group.can_manage_group = bool(is_admin or (managed_ids and group.pk in managed_ids))
        return render(request, "library/projects.html", {"groups": groups})
    group = get_object_or_404(groups, pk=group_id)
    materials = (
        accessible_materials(request.user)
        .filter(groups=group)
        .select_related("category", "publication")
        .order_by("-updated_at")
    )
    collections = accessible_collections(request.user).filter(groups=group)
    page_obj = Paginator(materials, 20).get_page(request.GET.get("page"))
    deliverable_progress = compute_deliverable_checklist(request.user, group)
    can_manage_grp = can_manage_group_membership(request.user, group)
    can_apply_templates = can_apply_folder_template(request.user, group)
    folder_templates = (
        list(
            FolderTemplate.objects.filter(is_active=True)
            .filter(Q(group__isnull=True) | Q(group=group))
            .order_by("group_id", "name", "pk")
        )
        if can_apply_templates
        else []
    )
    preview_template_id = _parse_ascii_int(request.GET.get("preview_template_id"), min_value=1)
    template_preview = None
    if can_apply_templates and preview_template_id:
        preview_tpl = next((t for t in folder_templates if t.pk == preview_template_id), None)
        if preview_tpl is not None:
            try:
                template_preview = preview_folder_template_application(request.user, group, preview_tpl)
            except (ValidationError, PermissionDenied):
                template_preview = None
    has_bound_templates = (
        Folder.objects.filter(group=group, deleted_at__isnull=True, template__isnull=False).exists()
        if can_apply_templates
        else False
    )
    deliverable_missing_count = (
        sum(1 for item in deliverable_progress["items"] if item.get("missing")) if deliverable_progress else 0
    )
    return render(
        request,
        "library/project_detail.html",
        {
            "group": group,
            "collections": collections,
            "page_obj": page_obj,
            "material_count": page_obj.paginator.count,
            "can_plan": can_manage_grp or plan_groups(request.user).filter(pk=group.pk).exists(),
            "can_manage_group": can_manage_grp,
            "can_apply_templates": can_apply_templates,
            "folder_templates": folder_templates,
            "preview_template_id": preview_template_id or 0,
            "template_preview": template_preview,
            "has_bound_templates": has_bound_templates,
            "deliverable_missing_count": deliverable_missing_count,
            "deliverable_progress": deliverable_progress,
        },
    )


@login_required
def restore_version(request, material_id, version_id):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    if not can_modify_material_content(request.user, material):
        if material.lifecycle_status == Material.LifecycleStatus.ARCHIVED:
            return HttpResponseForbidden("资料已归档锁定，仅项目负责人或无限制管理员可恢复历史版本。")
        raise Http404
    source = get_object_or_404(material.versions.defer("extracted_text"), pk=version_id)
    form = VersionNotesForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        change_note = form.cleaned_data.get("change_note", "")
        version_label = form.cleaned_data.get("version_label", "")
        with transaction.atomic():
            if material.folder_id:
                Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
            locked = (
                Material.objects.select_for_update(of=("self",))
                .select_related("folder")
                .filter(pk=material.pk, deleted_at__isnull=True)
                .first()
            )
            if (
                not locked
                or (locked.folder_id and locked.folder.deleted_at is not None)
                or not accessible_materials(request.user).filter(pk=locked.pk).exists()
            ):
                raise Http404
            if not can_modify_material_content(request.user, locked):
                if locked.lifecycle_status == Material.LifecycleStatus.ARCHIVED:
                    return HttpResponseForbidden("资料已归档锁定，仅项目负责人或无限制管理员可恢复历史版本。")
                raise Http404
            source = get_object_or_404(locked.versions.select_for_update(), pk=version_id)
            version = restore_material_version(
                locked,
                source,
                user=request.user,
                change_note=change_note,
                version_label=version_label,
            )
            audit_kwargs = {
                "source_version": source.version_number,
                "new_version": version.version_number,
            }
            if change_note:
                audit_kwargs["change_note"] = change_note
            if version_label:
                audit_kwargs["version_label"] = version_label
            _call_public_audit(
                audit,
                request.user,
                "material.version.restore",
                locked,
                **audit_kwargs,
            )
            transaction.on_commit(lambda version_id=version.pk: _call_enqueue_processing(version_id))
        messages.success(
            request,
            f"已将 v{source.version_number} 恢复为新版本 v{version.version_number}，全部历史仍保留。",
        )
        return redirect("material_detail", material_id=material.pk)
    return render(
        request,
        "library/restore_version.html",
        {"material": material, "source": source, "form": form},
    )


def _friendly_bulk_error(exc: BulkOrganizeValidationError) -> str:
    msg = exc.message or "批量整理参数无效。"
    if "No organize operations specified" in msg:
        return "请至少选择或填写一项要修改的整理操作。"
    if "no remaining groups" in msg or "cannot remove folder group" in msg:
        return "移除后会有资料失去全部项目归属，或所属目录项目授权不可移除，请先逐项调整。"
    if "incompatible with final groups" in msg:
        return "所选集合与部分资料的项目组不匹配，集合与项目不再匹配，请分开处理。"
    if "Cross-project folder move changes group authorization" in msg:
        return "跨项目目录移动会替换原项目授权，请勾选下方跨项目授权确认框后再提交。"
    if "exceeds maximum length" in msg or "Resulting tags exceed" in msg:
        return "合并后的标签总长度超过 500 个字符上限，请精简后再试。"
    return msg


def _summarize_bulk_organize(cleaned: dict, *, categories_map: dict, folders_map: dict) -> list[str]:
    summary: list[str] = []
    tags_mode = cleaned.get("tags_mode") or ""
    tags_val = (cleaned.get("tags_value") or "").strip()
    if tags_mode == "add" and tags_val:
        summary.append(f"追加标签：{tags_val}")
    elif tags_mode == "remove" and tags_val:
        summary.append(f"移除标签：{tags_val}")
    elif tags_mode == "overwrite":
        summary.append(f"覆盖标签：{tags_val or '（清空全部标签）'}")

    rt = cleaned.get("record_type") or ""
    if rt:
        summary.append(f"资料类型 → {dict(Material.RecordType.choices).get(rt, rt)}")

    if cleaned.get("clear_document_date"):
        summary.append("资料日期 → （清空）")
    elif cleaned.get("document_date"):
        summary.append(f"资料日期 → {cleaned['document_date'].isoformat()}")

    cat_val = cleaned.get("category") or ""
    if cat_val == "__clear__":
        summary.append("分类 → 未分类")
    elif cat_val:
        cat_obj = categories_map.get(int(cat_val))
        summary.append(f"分类 → {cat_obj.name if cat_obj else cat_val}")

    folder_obj = cleaned.get("folder_id")
    if folder_obj:
        summary.append(f"移动到目录 → {folder_obj.group.name} / {getattr(folder_obj, 'display_path', folder_obj.name)}")

    groups_mode = cleaned.get("groups_mode") or ""
    selected_groups = list(cleaned.get("group_ids") or [])
    if groups_mode and selected_groups:
        mode_labels = {"add": "增加项目授权", "remove": "移除项目授权", "set": "覆盖项目授权"}
        summary.append(f"{mode_labels.get(groups_mode, groups_mode)}：{'、'.join(g.name for g in selected_groups)}")

    add_cols = list(cleaned.get("add_collection_ids") or [])
    if add_cols:
        summary.append(f"加入专题合集：{'、'.join(c.name for c in add_cols)}")
    rem_cols = list(cleaned.get("remove_collection_ids") or [])
    if rem_cols:
        summary.append(f"移出专题合集：{'、'.join(c.name for c in rem_cols)}")

    lc = cleaned.get("lifecycle_status") or ""
    if lc:
        summary.append(f"生命周期状态 → {dict(Material.LifecycleStatus.choices).get(lc, lc)}")

    if cleaned.get("clear_assigned_reviewer"):
        summary.append("指派审阅人 → （清空）")
    elif cleaned.get("assigned_reviewer"):
        rev = cleaned["assigned_reviewer"]
        summary.append(f"指派审阅人 → {rev.username}")

    if cleaned.get("clear_due_date"):
        summary.append("审阅截止日期 → （清空）")
    elif cleaned.get("due_date"):
        summary.append(f"审阅截止日期 → {cleaned['due_date'].isoformat()}")

    if cleaned.get("clear_due_note"):
        summary.append("审阅备注 → （清空）")
    elif (cleaned.get("due_note") or "").strip():
        summary.append(f"审阅备注 → {cleaned['due_note'].strip()}")
    return summary


@login_required
@require_POST
def bulk_materials(request):
    materials = _call_selected_materials(selected_materials, request)
    if materials is None:
        messages.error(request, "请先选择 1–200 份资料。")
        return redirect("home")
    action = strip_nul(request.POST.get("action", "")).strip()
    managed_ids = managed_group_id_set(request.user)
    editable = all(can_manage_material(request.user, item, managed_group_ids=managed_ids) for item in materials)

    categories_qs = MaterialCategory.objects.filter(is_active=True)
    categories_list = list(categories_qs)
    categories_map = {c.pk: c for c in categories_list}
    collections_qs = accessible_collections(request.user)
    groups_qs = accessible_groups(request.user)
    folder_options = folder_choices(request.user)
    folders_map = {f.pk: f for f in folder_options}
    folder_qs = Folder.objects.filter(pk__in=[f.pk for f in folder_options]).select_related("group")
    selected_active_groups = {g.pk: g for item in materials for g in item.groups.all() if g.is_active}
    reviewer_qs = eligible_reviewers_for_groups(selected_active_groups.values()) if editable else None

    for item in materials:
        item.expected_updated_at = _version_token(item.updated_at)

    raw_next = strip_nul(request.POST.get("next") or request.GET.get("next") or "").strip()
    next_url = (
        raw_next
        if raw_next
        and url_has_allowed_host_and_scheme(
            raw_next, allowed_hosts={request.get_host()}, require_https=request.is_secure()
        )
        else ""
    )

    organize_form = BulkOrganizeForm(
        request.POST if action == "organize" else None,
        category_queryset=categories_list,
        folder_queryset=folder_qs,
        group_queryset=groups_qs,
        collection_queryset=collections_qs,
        reviewer_queryset=reviewer_qs,
    )
    if action == "organize":
        organize_form.fields["folder_id"].label_from_instance = lambda fld: (
            f"{fld.group.name} / {getattr(folders_map.get(fld.pk), 'display_path', fld.name)}"
        )
    else:
        organize_form.fields["folder_id"].label_from_instance = lambda fld: (
            f"{fld.group.name} / {getattr(folders_map.get(fld.pk), 'display_path', fld.name)}"
        )

    submitted_tokens_map: dict[int, str] = {}
    raw_expected_map = strip_nul(request.POST.get("expected_updated_ats") or "").strip()
    if raw_expected_map:
        try:
            parsed_map = json.loads(raw_expected_map)
        except json.JSONDecodeError:
            parsed_map = None
        if isinstance(parsed_map, dict):
            for k, v in parsed_map.items():
                mid_tok = _parse_ascii_int(str(k), min_value=1, max_value=MAX_DB_INT32)
                if mid_tok is not None:
                    submitted_tokens_map[mid_tok] = strip_nul(str(v or "")).strip()
    has_submitted_tokens = bool(submitted_tokens_map) or any(
        f"expected_updated_at_{m.pk}" in request.POST for m in materials
    )
    items_payload = [
        {
            "material_id": item.pk,
            "expected_updated_at": strip_nul(request.POST.get(f"expected_updated_at_{item.pk}", "")).strip()
            or submitted_tokens_map.get(item.pk, "")
            or (item.expected_updated_at if not has_submitted_tokens else ""),
        }
        for item in materials
    ]

    context = {
        "materials": materials,
        "editable": editable,
        "categories": categories_list,
        "collections": collections_qs,
        "groups": groups_qs,
        "folder_options": folder_options,
        "organize_form": organize_form,
        "action": action,
        "next_url": next_url,
        "concurrency_conflict": False,
        "conflicts": [],
    }
    response_status = 200

    if action == "download":
        size = sum(item.current_version.file_size for item in materials if item.current_version_id)
        if size > 1024**3:
            context["error"] = "打包总量超过 1 GB，请分批下载。"
        elif any(not item.current_version_id for item in materials):
            context["error"] = "部分资料没有可下载版本，请重新选择。"
        else:
            output = tempfile.TemporaryFile()
            try:
                with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
                    for item in materials:
                        version = item.current_version
                        name = Path(version.original_name.replace("\\", "/")).name
                        with (
                            version.original_file.open("rb") as source,
                            archive.open(f"{item.pk}/{name}", "w", force_zip64=True) as target,
                        ):
                            while chunk := source.read(1024 * 1024):
                                target.write(chunk)
                output.seek(0)
            except OSError:
                output.close()
                context["error"] = "部分原文件暂时无法读取，请检查后重试。"
            else:
                _call_public_audit(
                    audit,
                    request.user,
                    "material.bulk.download",
                    materials[0],
                    material_ids=[item.pk for item in materials],
                )
                response = FileResponse(
                    output, as_attachment=True, filename="team-materials.zip", content_type="application/zip"
                )
                response["Cache-Control"] = "private, no-store"
                return response
    elif action == "organize":
        if not editable:
            raise Http404
        if organize_form.is_valid():
            cleaned = organize_form.cleaned_data
            cat_val = cleaned.get("category") or ""
            category_kwarg = None if cat_val == "__clear__" else (int(cat_val) if cat_val else _UNSET)
            doc_date_kwarg = (
                None
                if cleaned.get("clear_document_date")
                else (cleaned["document_date"] if cleaned.get("document_date") else _UNSET)
            )
            groups_mode = cleaned.get("groups_mode") or ""
            selected_group_ids = [g.pk for g in (cleaned.get("group_ids") or [])]
            add_gids = selected_group_ids if groups_mode == "add" else None
            remove_gids = selected_group_ids if groups_mode == "remove" else None
            set_gids = selected_group_ids if groups_mode == "set" else _UNSET
            add_cids = [c.pk for c in (cleaned.get("add_collection_ids") or [])] or None
            remove_cids = [c.pk for c in (cleaned.get("remove_collection_ids") or [])] or None
            folder_obj = cleaned.get("folder_id")
            lifecycle_kwarg = cleaned["lifecycle_status"] if cleaned.get("lifecycle_status") else _UNSET
            reviewer_kwarg = (
                None
                if cleaned.get("clear_assigned_reviewer")
                else (cleaned["assigned_reviewer"] if cleaned.get("assigned_reviewer") else _UNSET)
            )
            due_date_kwarg = (
                None if cleaned.get("clear_due_date") else (cleaned["due_date"] if cleaned.get("due_date") else _UNSET)
            )
            due_note_kwarg = (
                ""
                if cleaned.get("clear_due_note")
                else (cleaned["due_note"].strip() if (cleaned.get("due_note") or "").strip() else _UNSET)
            )
            expected_tokens_map = cleaned.get("expected_updated_ats") or None
            if expected_tokens_map:
                items_payload = [
                    {
                        "material_id": row["material_id"],
                        "expected_updated_at": strip_nul(
                            request.POST.get(f"expected_updated_at_{row['material_id']}", "")
                        ).strip()
                        or expected_tokens_map.get(row["material_id"], ""),
                    }
                    for row in items_payload
                ]

            bulk_kwargs = {
                "folder_id": folder_obj.pk if folder_obj else _UNSET,
                "category_id": category_kwarg,
                "record_type": cleaned["record_type"] if cleaned.get("record_type") else _UNSET,
                "document_date": doc_date_kwarg,
                "lifecycle_status": lifecycle_kwarg,
                "assigned_reviewer": reviewer_kwarg,
                "due_date": due_date_kwarg,
                "due_note": due_note_kwarg,
                "expected_updated_ats": expected_tokens_map,
                "tags_mode": cleaned.get("tags_mode") or None,
                "tags_value": cleaned.get("tags_value"),
                "add_group_ids": add_gids,
                "remove_group_ids": remove_gids,
                "set_group_ids": set_gids,
                "add_collection_ids": add_cids,
                "remove_collection_ids": remove_cids,
                "authorization_confirmed": bool(cleaned.get("authorization_confirmed")),
                "confirm_public": request.POST.get("confirm_public") == "yes",
                "require_expected_updated_at": True,
                "audit_fn": lambda item, details: _call_public_audit(
                    audit, request.user, "material.batch_organize", item, **details
                ),
                "enqueue_index_fn": _call_enqueue_index_materials,
            }
            is_confirmed = request.POST.get("confirmed") == "yes"
            try:
                if not is_confirmed:
                    dry_res = execute_bulk_organize(
                        request.user,
                        items_payload,
                        **{**bulk_kwargs, "dry_run": True, "require_expected_updated_at": False},
                    )
                    context.update(
                        confirm=True,
                        action="organize",
                        action_label="批量整理",
                        organize_summary=_summarize_bulk_organize(
                            cleaned, categories_map=categories_map, folders_map=folders_map
                        ),
                        exposing_private_to_public=dry_res["public_exposure_confirmation_required"],
                    )
                else:
                    res = execute_bulk_organize(request.user, items_payload, **bulk_kwargs)
                    search_views.bump_facet_catalog_version()
                    messages.success(request, f"已完成批量整理，共更新 {res['updated_count']} 份资料。")
                    return redirect(next_url or "home")
            except BulkOrganizePublicConfirmationError as exc:
                context.update(
                    confirm=True,
                    action="organize",
                    action_label="批量整理",
                    organize_summary=_summarize_bulk_organize(
                        cleaned, categories_map=categories_map, folders_map=folders_map
                    ),
                    exposing_private_to_public=True,
                    public_groups=exc.public_groups,
                    error="请先勾选下方的公开访问确认复选框，再执行公开操作。",
                )
            except BulkOrganizeConflictError as exc:
                response_status = 409
                token_updates = {
                    c["material_id"]: c.get("current_version_token") or "" for c in exc.conflicts if "material_id" in c
                }
                for item in materials:
                    if item.pk in token_updates:
                        item.expected_updated_at = token_updates[item.pk]
                context.update(
                    confirm=True,
                    action="organize",
                    action_label="批量整理",
                    organize_summary=_summarize_bulk_organize(
                        cleaned, categories_map=categories_map, folders_map=folders_map
                    ),
                    concurrency_conflict=True,
                    conflicts=exc.conflicts,
                    error="检测到并发修改冲突：部分资料在您打开页面后已被更新，请确认最新状态后再提交。",
                )
            except (BulkOrganizeNotFoundError, BulkOrganizePermissionError):
                raise Http404
            except BulkOrganizeValidationError as exc:
                context["error"] = _friendly_bulk_error(exc)
        else:
            first_err = next((msg for msgs in organize_form.errors.values() for msg in msgs), "请检查批量整理表单。")
            context["error"] = first_err
    elif action == "lifecycle":
        if not all(can_edit_material(request.user, item) for item in materials):
            raise Http404
        target_status = (
            strip_nul(request.POST.get("target") or request.POST.get("lifecycle_status") or "").strip().lower()
        )
        if target_status not in Material.LifecycleStatus.values:
            context["error"] = "请选择有效的生命周期状态。"
            response_status = 400
        else:

            class _BulkLifecycleTarget:
                def __init__(self, pk: str, label: str):
                    self.pk = pk
                    self.label = label

                def __str__(self) -> str:
                    return self.label

            target_obj = _BulkLifecycleTarget(target_status, str(Material.LifecycleStatus(target_status).label))
            if request.POST.get("confirmed") != "yes":
                context.update(
                    confirm=True,
                    action_label="变更生命周期状态",
                    target=target_obj,
                )
            else:
                try:
                    res = bulk_update_lifecycle(
                        items_payload,
                        target_status,
                        request.user,
                        require_expected_updated_at=has_submitted_tokens,
                        audit_fn=lambda item, details: _call_public_audit(
                            audit,
                            request.user,
                            "material.bulk.lifecycle",
                            item,
                            before=details.get("before", {}),
                            after=details.get("after", {}),
                        ),
                        enqueue_index_fn=_call_enqueue_index_materials,
                    )
                    search_views.bump_facet_catalog_version()
                    messages.success(request, f"已完成：变更生命周期状态，共更新 {res['updated_count']} 份资料。")
                    return redirect(next_url or "home")
                except (BulkOrganizeNotFoundError, BulkOrganizePermissionError):
                    raise Http404
                except BulkOrganizeConflictError as exc:
                    response_status = 409
                    token_updates = {
                        c["material_id"]: c.get("current_version_token") or ""
                        for c in exc.conflicts
                        if "material_id" in c
                    }
                    for item in materials:
                        if item.pk in token_updates:
                            item.expected_updated_at = token_updates[item.pk]
                    context.update(
                        confirm=True,
                        action_label="变更生命周期状态",
                        target=target_obj,
                        concurrency_conflict=True,
                        conflicts=exc.conflicts,
                        error="检测到并发修改冲突：部分资料在您打开页面后已被更新，请确认最新状态后再提交。",
                    )
                except BulkOrganizeValidationError as exc:
                    context["error"] = _friendly_bulk_error(exc)
                    response_status = 400
    elif action:
        if not editable:
            raise Http404
        actions = {
            "category": "修改分类",
            "add_collection": "加入集合",
            "remove_collection": "移出集合",
            "add_group": "增加项目授权",
            "remove_group": "移除项目授权",
            "delete": "移入回收站",
        }
        target = None
        if action not in actions:
            context["error"] = "请选择有效操作。"
        elif action == "delete":
            context.update(confirm=True, action_label=actions[action], target=None)
            if request.POST.get("confirmed") == "yes":
                with transaction.atomic():
                    material_pks = sorted(item.pk for item in materials)
                    group_ids_to_lock = sorted(
                        set(ArchiveGroup.objects.filter(materials__in=material_pks).values_list("pk", flat=True))
                    )
                    if group_ids_to_lock:
                        list(ArchiveGroup.objects.select_for_update().filter(pk__in=group_ids_to_lock).order_by("pk"))
                    folder_ids_to_lock = sorted({item.folder_id for item in materials if item.folder_id})
                    if folder_ids_to_lock:
                        list(Folder.objects.select_for_update().filter(pk__in=folder_ids_to_lock).order_by("pk"))
                    locked = list(
                        Material.objects.select_for_update(of=("self",))
                        .select_related("folder")
                        .prefetch_related("groups", "collections")
                        .filter(pk__in=material_pks, deleted_at__isnull=True)
                        .order_by("pk")
                    )
                    visible_ids = set(
                        accessible_materials(request.user).filter(pk__in=material_pks).values_list("pk", flat=True)
                    )
                    if (
                        len(locked) != len(materials)
                        or len(visible_ids) != len(materials)
                        or any(
                            not can_manage_material(request.user, item, managed_group_ids=managed_ids)
                            for item in locked
                        )
                    ):
                        raise Http404
                    if has_submitted_tokens:
                        locked_by_pk = {item.pk: item for item in locked}
                        conflicts = []
                        for entry in items_payload:
                            l_item = locked_by_pk[entry["material_id"]]
                            if entry["expected_updated_at"] != _version_token(l_item.updated_at):
                                conflicts.append(
                                    {
                                        "material_id": l_item.pk,
                                        "current_version_token": _version_token(l_item.updated_at),
                                        "material": l_item,
                                    }
                                )
                        if conflicts:
                            for item in materials:
                                item.expected_updated_at = _version_token(locked_by_pk[item.pk].updated_at)
                            context.update(
                                concurrency_conflict=True,
                                conflicts=conflicts,
                                error="检测到并发修改冲突：部分资料在您打开页面后已被更新，请确认最新状态后再删除。",
                            )
                            return render(request, "library/bulk_materials.html", context, status=409)
                    material_ids = []
                    version_ids = []
                    now = timezone.now()
                    for item in locked:
                        item.deleted_at = now
                        item.deleted_by = request.user
                        item.save(update_fields=["deleted_at", "deleted_by", "updated_at"])
                        _call_public_audit(
                            audit,
                            request.user,
                            "material.bulk.delete",
                            item,
                            target_id=None,
                            before={"deleted_at": None},
                            after={"deleted_at": item.deleted_at.isoformat()},
                        )
                        material_ids.append(item.pk)
                        if item.current_version_id:
                            version_ids.append(item.current_version_id)
                    if material_ids:
                        transaction.on_commit(
                            lambda mids=material_ids, vids=version_ids: _call_enqueue_index_materials(
                                mids, version_ids=vids
                            )
                        )
                search_views.bump_facet_catalog_version()
                messages.success(request, f"已完成：{actions[action]}，共 {len(materials)} 份资料。")
                return redirect("home")
        else:
            target_id = request.POST.get("target", "")
            target_pk = _parse_ascii_int(target_id)
            if action == "category":
                if target_id and target_pk is None:
                    context["error"] = "请选择有效分类。"
                else:
                    target = get_object_or_404(categories_qs, pk=target_pk) if target_pk is not None else None
            elif action.endswith("collection"):
                target = get_object_or_404(collections_qs, pk=target_pk) if target_pk is not None else None
                if target is None:
                    context["error"] = "请选择资料集合。"
            elif action.endswith("group"):
                target = get_object_or_404(groups_qs, pk=target_pk) if target_pk is not None else None
                if target is None:
                    context["error"] = "请选择项目组。"
                elif action == "add_group" and not can_publish_to_group(request.user, target):
                    raise Http404
            if "error" not in context:
                legacy_kwargs = {
                    "category_id": (target.pk if target else None) if action == "category" else _UNSET,
                    "add_collection_ids": [target.pk] if action == "add_collection" and target else None,
                    "remove_collection_ids": [target.pk] if action == "remove_collection" and target else None,
                    "add_group_ids": [target.pk] if action == "add_group" and target else None,
                    "remove_group_ids": [target.pk] if action == "remove_group" and target else None,
                    "confirm_public": request.POST.get("confirm_public") == "yes",
                    "require_expected_updated_at": has_submitted_tokens,
                    "audit_fn": lambda item, details, act=action, tgt=target: _call_public_audit(
                        audit,
                        request.user,
                        f"material.bulk.{act}",
                        item,
                        target_id=tgt.pk if tgt else None,
                        before=details.get("before", {}),
                        after=details.get("after", {}),
                    ),
                    "enqueue_index_fn": _call_enqueue_index_materials,
                }
                if request.POST.get("confirmed") != "yes":
                    try:
                        dry_res = execute_bulk_organize(
                            request.user,
                            items_payload,
                            **{**legacy_kwargs, "dry_run": True, "require_expected_updated_at": False},
                        )
                        context.update(
                            confirm=True,
                            action_label=actions[action],
                            target=target,
                            exposing_private_to_public=dry_res["public_exposure_confirmation_required"],
                        )
                    except (BulkOrganizeNotFoundError, BulkOrganizePermissionError):
                        raise Http404
                    except BulkOrganizeValidationError as exc:
                        context["error"] = _friendly_bulk_error(exc)
                else:
                    try:
                        execute_bulk_organize(request.user, items_payload, **legacy_kwargs)
                        search_views.bump_facet_catalog_version()
                        messages.success(request, f"已完成：{actions[action]}，共 {len(materials)} 份资料。")
                        return redirect("home")
                    except BulkOrganizePublicConfirmationError:
                        context.update(
                            confirm=True,
                            action_label=actions[action],
                            target=target,
                            exposing_private_to_public=True,
                            error="请先勾选下方的公开访问确认复选框，再执行公开操作。",
                        )
                    except BulkOrganizeConflictError as exc:
                        response_status = 409
                        token_updates = {
                            c["material_id"]: c.get("current_version_token") or ""
                            for c in exc.conflicts
                            if "material_id" in c
                        }
                        for item in materials:
                            if item.pk in token_updates:
                                item.expected_updated_at = token_updates[item.pk]
                        context.update(
                            confirm=True,
                            action_label=actions[action],
                            target=target,
                            concurrency_conflict=True,
                            conflicts=exc.conflicts,
                            error="检测到并发修改冲突：部分资料在您打开页面后已被更新，请确认最新状态后再提交。",
                        )
                    except (BulkOrganizeNotFoundError, BulkOrganizePermissionError):
                        raise Http404
                    except BulkOrganizeValidationError as exc:
                        context["error"] = _friendly_bulk_error(exc)
    return render(request, "library/bulk_materials.html", context, status=response_status)


_PUBLICATION_EXPORT_FORMATS = frozenset({"csv", "xlsx", "bib", "gbt7714", "apa", "ris", "csljson", "ieee"})


def _pub_remove_filter_url(request, keys_to_remove) -> str:
    params = request.GET.copy()
    params.pop("page", None)
    for key in keys_to_remove:
        params.pop(key, None)
    encoded = params.urlencode()
    base = reverse("publications")
    return f"{base}?{encoded}" if encoded else base


def _pub_toggle_param_url(request, key: str, value: str, current_value: str) -> str:
    params = request.GET.copy()
    params.pop("page", None)
    if current_value == value:
        params.pop(key, None)
    else:
        params[key] = value
    encoded = params.urlencode()
    base = reverse("publications")
    return f"{base}?{encoded}" if encoded else base


def _pub_toggle_tag_url(request, tag_name: str, active_tags: list[str]) -> str:
    params = request.GET.copy()
    params.pop("page", None)
    params.pop("tag", None)
    params.pop("tags", None)
    target_cf = tag_name.casefold()
    if any(t.casefold() == target_cf for t in active_tags):
        next_tags = [t for t in active_tags if t.casefold() != target_cf]
    else:
        next_tags = [*active_tags, tag_name]
    if next_tags:
        params["tags"] = ", ".join(next_tags)
    encoded = params.urlencode()
    base = reverse("publications")
    return f"{base}?{encoded}" if encoded else base


def _parse_bulk_publication_ids(request) -> list[int]:
    raw_ids = [*request.POST.getlist("material_ids"), *request.POST.getlist("pub_select")]
    if not raw_ids and request.POST.get("ids"):
        raw_ids = [x.strip() for x in str(request.POST.get("ids") or "").split(",") if x.strip()]
    out: list[int] = []
    seen: set[int] = set()
    for raw in raw_ids:
        pid = _parse_ascii_int(raw, min_value=1, max_value=MAX_DB_INT32)
        if pid is not None and pid not in seen:
            seen.add(pid)
            out.append(pid)
        if len(out) >= 200:
            break
    return out


def _publications_redirect_url(request) -> str:
    base = reverse("publications")
    fq = strip_nul(request.POST.get("filter_query") or "").strip().lstrip("?")
    if fq:
        clean_qs, _ = sanitize_filter_query(fq)
        if clean_qs:
            return f"{base}?{clean_qs}"
    return base


def _handle_publications_bulk_post(request):
    from .materials._helpers import _is_json_request

    is_json = _is_json_request(request)
    action = strip_nul(request.POST.get("action") or "").strip()
    mat_ids = _parse_bulk_publication_ids(request)
    redirect_url = _publications_redirect_url(request)

    if action == "batch_enrich" and not bool(getattr(settings, "ENABLE_EXTERNAL_METADATA_ENRICHER", False)):
        msg = "外部 DOI/arXiv 自动补全当前处于关闭状态，请前往 /system/ 系统配置概览核查 ENABLE_EXTERNAL_METADATA_ENRICHER。"
        if is_json:
            return JsonResponse({"ok": False, "error": msg}, status=403), None
        messages.error(request, msg)
        return None, {"status": 403}

    if not mat_ids:
        msg = "请先勾选至少一篇成果。"
        if is_json:
            return JsonResponse({"ok": False, "error": msg}, status=400), None
        messages.warning(request, msg)
        return redirect(redirect_url), None

    if action == "bulk_export_notes":
        mats_by_id = {
            m.pk: m
            for m in accessible_materials(request.user)
            .filter(pk__in=mat_ids, record_type=Material.RecordType.PUBLICATION, deleted_at__isnull=True)
            .select_related("publication", "publication__journal", "folder", "current_version")
            .defer("current_version__extracted_text")
            .prefetch_related("groups")
        }
        ordered_mats = [mats_by_id[mid] for mid in mat_ids if mid in mats_by_id]
        if not ordered_mats:
            msg = "所选成果均无权访问或已删除。"
            if is_json:
                return JsonResponse({"ok": False, "error": msg}, status=404), None
            messages.error(request, msg)
            return None, {"status": 404}
        notes_by_id = build_materials_notes_markdown_batch(ordered_mats, request.user)
        sections = [notes_by_id[m.pk] for m in ordered_mats if m.pk in notes_by_id]
        header = f"# 科研成果笔记合集（共 {len(ordered_mats)} 篇）\n\n"
        body = header + "\n\n---\n\n".join(sections) + "\n"
        resp = HttpResponse(body.encode("utf-8"), content_type="text/markdown; charset=utf-8")
        resp["Content-Disposition"] = 'attachment; filename="publications-notes.md"'
        return resp, None

    if is_restricted_security_role(request.user):
        msg = "当前安全角色账户（运维/审计）无权对成果执行批量修改。"
        if is_json:
            return JsonResponse({"ok": False, "error": msg}, status=403), None
        messages.error(request, msg)
        return None, {"status": 403}

    is_admin = is_unrestricted_staff(request.user)
    managed_ids = None if is_admin else (managed_group_id_set(request.user) or set())

    if action == "preview_author_roles":
        first_names = strip_nul(request.POST.get("first_author_names") or "").strip()[:500]
        corr_names = strip_nul(request.POST.get("corresponding_names") or "").strip()[:500]
        candidates = (
            accessible_materials(request.user)
            .filter(pk__in=mat_ids, record_type=Material.RecordType.PUBLICATION, deleted_at__isnull=True)
            .select_related("publication", "folder", "folder__group", "folder__parent")
            .prefetch_related("groups")
        )
        by_id = {m.pk: m for m in candidates}
        preview_rows = []
        for mid in mat_ids:
            m = by_id.get(mid)
            if m is None or not can_edit_material(request.user, m, managed_group_ids=managed_ids):
                continue
            pub = getattr(m, "publication", None)
            authors_text = pub.authors if pub else ""
            current_role = pub.author_role if pub else ""
            suggested = ""
            active_groups = [g for g in m.groups.all() if g.is_active]
            if active_groups:
                for grp in active_groups:
                    suggested = infer_author_role(
                        authors_text,
                        first_author_names=first_names,
                        corresponding_names=corr_names,
                        group=grp,
                    )
                    if suggested:
                        break
            else:
                suggested = infer_author_role(
                    authors_text,
                    first_author_names=first_names,
                    corresponding_names=corr_names,
                )
            preview_rows.append(
                {
                    "material_id": m.pk,
                    "title": m.title,
                    "authors": authors_text,
                    "current_role": current_role,
                    "suggested_role": suggested,
                    "expected_updated_at": _version_token(m.updated_at),
                }
            )
        return None, {
            "role_infer_preview": preview_rows,
            "first_author_names": first_names,
            "corresponding_names": corr_names,
        }

    if action == "batch_enrich":
        if not bool(getattr(settings, "ENABLE_EXTERNAL_METADATA_ENRICHER", False)):
            msg = "外部 DOI/arXiv 自动补全当前处于关闭状态，请前往 /system/ 系统配置概览核查 ENABLE_EXTERNAL_METADATA_ENRICHER。"
            if is_json:
                return JsonResponse({"ok": False, "error": msg}, status=403), None
            messages.error(request, msg)
            return None, {"status": 403}

        succeeded = 0
        conflicts = 0
        forbidden = 0
        not_found = 0
        skipped = 0
        reindexed_ids: list[int] = []

        # Phase 1: Read-only DB lookup & external HTTP fetches outside transaction/locks
        candidates_by_id = {
            m.pk: m
            for m in accessible_materials(request.user)
            .filter(pk__in=mat_ids, record_type=Material.RecordType.PUBLICATION, deleted_at__isnull=True)
            .select_related(
                "folder",
                "folder__group",
                "folder__parent",
                "publication",
                "current_version",
            )
            .defer("current_version__extracted_text")
            .prefetch_related("groups")
        }
        fetched_by_mid: dict[int, tuple[str, str, dict]] = {}
        for mid in mat_ids:
            cand = candidates_by_id.get(mid)
            if cand is None or (cand.folder_id and cand.folder.deleted_at is not None):
                not_found += 1
                continue
            if not can_modify_material_content(request.user, cand, managed_group_ids=managed_ids):
                forbidden += 1
                continue
            exp_tok = strip_nul(
                request.POST.get(f"expected_updated_at_{mid}") or request.POST.get("expected_updated_at") or ""
            ).strip()
            if exp_tok and not matches_version_token(exp_tok, cand.updated_at)[0]:
                conflicts += 1
                continue
            pub_obj = getattr(cand, "publication", None)
            cur_ver = cand.current_version
            sugg_raw = getattr(cur_ver, "suggested_metadata", None) if cur_ver else None
            req_doi = normalize_doi_value(
                (pub_obj.doi if pub_obj else "") or (sugg_raw.get("doi", "") if isinstance(sugg_raw, dict) else "")
            )
            req_arxiv = extract_publication_arxiv_id(
                url=pub_obj.url if pub_obj else "",
                doi=pub_obj.doi if pub_obj else "",
                bibtex_raw=pub_obj.bibtex_raw if pub_obj else "",
                extra_metadata=cand.extra_metadata,
                suggested_metadata=sugg_raw,
            )
            if not req_doi and not req_arxiv:
                skipped += 1
                continue
            enriched = enrich_metadata_from_external(doi=req_doi, arxiv_id=req_arxiv)
            if not enriched:
                skipped += 1
                continue
            fetched_by_mid[mid] = (req_doi, req_arxiv, enriched)

        # Phase 2: Acquire row locks and write inside short atomic transactions
        for mid, (req_doi, req_arxiv, enriched) in fetched_by_mid.items():
            exp_tok = strip_nul(
                request.POST.get(f"expected_updated_at_{mid}") or request.POST.get("expected_updated_at") or ""
            ).strip()
            with transaction.atomic():
                raw_fid = (
                    Material.objects.filter(pk=mid, deleted_at__isnull=True).values_list("folder_id", flat=True).first()
                )
                if raw_fid:
                    Folder.objects.select_for_update().filter(pk=raw_fid, deleted_at__isnull=True).first()
                locked = (
                    Material.objects.select_for_update(of=("self",))
                    .select_related(
                        "folder",
                        "folder__group",
                        "folder__parent",
                        "publication",
                        "publication__journal",
                        "current_version",
                    )
                    .defer("current_version__extracted_text")
                    .prefetch_related("groups")
                    .filter(pk=mid, record_type=Material.RecordType.PUBLICATION, deleted_at__isnull=True)
                    .first()
                )
                if (
                    locked is None
                    or (locked.folder_id and locked.folder.deleted_at is not None)
                    or not accessible_materials(request.user).filter(pk=locked.pk).exists()
                ):
                    not_found += 1
                    continue
                if not can_modify_material_content(request.user, locked, managed_group_ids=managed_ids):
                    forbidden += 1
                    continue
                if exp_tok and not matches_version_token(exp_tok, locked.updated_at)[0]:
                    conflicts += 1
                    continue

                cur_ver = locked.current_version
                if locked.current_version_id and cur_ver is not None:
                    cur_ver.suggested_metadata = merge_suggested_metadata(cur_ver.suggested_metadata, enriched)
                    cur_ver.save(update_fields=["suggested_metadata", "updated_at"])
                res = enrich_material_from_external(locked, actor=request.user, enriched=enriched, record_audit=False)
                _audit(
                    request,
                    "material.metadata.enrich",
                    locked,
                    batch=True,
                    source=enriched.get("source", ""),
                    doi=req_doi,
                    arxiv_id=req_arxiv,
                    updated_fields=res.get("updated_fields", []),
                    journal_linked=res.get("journal_linked", False),
                )
                succeeded += 1
                reindexed_ids.append(locked.pk)

        if reindexed_ids:
            search_views.bump_facet_catalog_version()
            _call_enqueue_index_materials(reindexed_ids)

        if succeeded == 0 and conflicts > 0 and forbidden == 0 and not_found == 0:
            msg = f"{conflicts} 篇成果在操作期间已被他人更新，请刷新后重试。"
            if is_json:
                return JsonResponse(
                    {"ok": False, "conflict": True, "conflicts": conflicts, "error": msg}, status=409
                ), None
            messages.warning(request, msg)
            return None, {"status": 409}
        if succeeded == 0 and forbidden > 0 and not_found == 0 and conflicts == 0:
            msg = f"{forbidden} 篇成果已锁定或无编辑权限。"
            if is_json:
                return JsonResponse({"ok": False, "error": msg}, status=403), None
            messages.error(request, msg)
            return None, {"status": 403}

        summary = f"批量 DOI/arXiv 补全完成：成功 {succeeded} 篇"
        if skipped:
            summary += f"，跳过（无 DOI/arXiv 或未命中）{skipped} 篇"
        if conflicts:
            summary += f"，版本冲突 {conflicts} 篇"
        if forbidden:
            summary += f"，锁定/无权限 {forbidden} 篇"
        if is_json:
            return JsonResponse(
                {"ok": True, "succeeded": succeeded, "skipped": skipped, "conflicts": conflicts, "forbidden": forbidden}
            ), None
        messages.success(request, summary)
        return redirect(redirect_url), None

    if action == "bulk_set_author_role":
        role_mode = strip_nul(request.POST.get("author_role_mode") or "").strip()
        raw_role = strip_nul(request.POST.get("author_role") or "").strip()
        valid_roles = set(PublicationMetadata.AuthorRole.values) | {""}
        if role_mode != "per_row" and raw_role not in valid_roles:
            msg = "无效的署名角色值。"
            if is_json:
                return JsonResponse({"ok": False, "error": msg}, status=400), None
            messages.error(request, msg)
            return None, {"status": 400}

        succeeded = 0
        conflicts = 0
        forbidden = 0
        not_found = 0
        reindexed_ids: list[int] = []

        for mid in mat_ids:
            target_role = (
                strip_nul(request.POST.get(f"inferred_role_{mid}") or "").strip()
                if role_mode == "per_row"
                else raw_role
            )
            if target_role not in valid_roles:
                continue
            exp_tok = strip_nul(
                request.POST.get(f"expected_updated_at_{mid}") or request.POST.get("expected_updated_at") or ""
            ).strip()
            with transaction.atomic():
                raw_fid = (
                    Material.objects.filter(pk=mid, deleted_at__isnull=True).values_list("folder_id", flat=True).first()
                )
                if raw_fid:
                    Folder.objects.select_for_update().filter(pk=raw_fid, deleted_at__isnull=True).first()
                locked = (
                    Material.objects.select_for_update(of=("self",))
                    .select_related("folder", "folder__group", "folder__parent", "publication")
                    .prefetch_related("groups")
                    .filter(pk=mid, record_type=Material.RecordType.PUBLICATION, deleted_at__isnull=True)
                    .first()
                )
                if locked is None or not accessible_materials(request.user).filter(pk=locked.pk).exists():
                    not_found += 1
                    continue
                if not can_modify_material_content(request.user, locked, managed_group_ids=managed_ids):
                    forbidden += 1
                    continue
                if exp_tok and not matches_version_token(exp_tok, locked.updated_at)[0]:
                    conflicts += 1
                    continue

                pub = getattr(locked, "publication", None)
                if pub is None:
                    pub = PublicationMetadata(material=locked)
                before_role = pub.author_role
                pub.author_role = target_role
                pub.save()
                locked.save(update_fields=["updated_at"])
                _audit(
                    request,
                    "publication.author_role.bulk_update",
                    locked,
                    before_author_role=before_role,
                    after_author_role=target_role,
                )
                succeeded += 1
                reindexed_ids.append(locked.pk)

        if reindexed_ids:
            search_views.bump_facet_catalog_version()
            _call_enqueue_index_materials(reindexed_ids)

        if succeeded == 0 and conflicts > 0 and forbidden == 0 and not_found == 0:
            msg = f"{conflicts} 篇成果在操作期间已被他人更新，请刷新后重试。"
            if is_json:
                return JsonResponse(
                    {"ok": False, "conflict": True, "conflicts": conflicts, "error": msg}, status=409
                ), None
            messages.warning(request, msg)
            return None, {"status": 409}
        if succeeded == 0 and forbidden > 0 and not_found == 0 and conflicts == 0:
            msg = f"{forbidden} 篇成果已锁定或无编辑权限。"
            if is_json:
                return JsonResponse({"ok": False, "error": msg}, status=403), None
            messages.error(request, msg)
            return None, {"status": 403}

        summary = f"已更新 {succeeded} 篇成果的署名角色"
        if conflicts:
            summary += f"，版本冲突 {conflicts} 篇"
        if forbidden:
            summary += f"，锁定/无权限 {forbidden} 篇"
        if is_json:
            return JsonResponse(
                {"ok": True, "succeeded": succeeded, "conflicts": conflicts, "forbidden": forbidden}
            ), None
        messages.success(request, summary)
        return redirect(redirect_url), None

    if action == "bulk_tag_or_collect":
        add_tags = strip_nul(request.POST.get("add_tags") or "").strip()[:500]
        raw_col_id = strip_nul(request.POST.get("collection_id") or "").strip()
        target_col = None
        if raw_col_id:
            col_pk = _parse_ascii_int(raw_col_id, min_value=1, max_value=MAX_DB_INT32)
            if col_pk is None:
                msg = "无效的合集 ID。"
                if is_json:
                    return JsonResponse({"ok": False, "error": msg}, status=400), None
                messages.error(request, msg)
                return None, {"status": 400}
            target_col = accessible_collections(request.user).prefetch_related("groups").filter(pk=col_pk).first()
            if target_col is None or not can_manage_collection(request.user, target_col):
                msg = "无权管理目标合集或合集不存在。"
                if is_json:
                    return JsonResponse({"ok": False, "error": msg}, status=403), None
                messages.error(request, msg)
                return None, {"status": 403}

        if not add_tags and target_col is None:
            msg = "请填写要追加的标签或选择目标专题合集。"
            if is_json:
                return JsonResponse({"ok": False, "error": msg}, status=400), None
            messages.warning(request, msg)
            return None, {"status": 400}

        col_group_ids = set(target_col.groups.values_list("pk", flat=True)) if target_col is not None else set()
        succeeded = 0
        conflicts = 0
        forbidden = 0
        not_found = 0
        reindexed_ids: list[int] = []

        for mid in mat_ids:
            exp_tok = strip_nul(
                request.POST.get(f"expected_updated_at_{mid}") or request.POST.get("expected_updated_at") or ""
            ).strip()
            with transaction.atomic():
                raw_fid = (
                    Material.objects.filter(pk=mid, deleted_at__isnull=True).values_list("folder_id", flat=True).first()
                )
                if raw_fid:
                    Folder.objects.select_for_update().filter(pk=raw_fid, deleted_at__isnull=True).first()
                locked = (
                    Material.objects.select_for_update(of=("self",))
                    .select_related("folder", "folder__group", "folder__parent")
                    .prefetch_related("groups")
                    .filter(pk=mid, record_type=Material.RecordType.PUBLICATION, deleted_at__isnull=True)
                    .first()
                )
                if locked is None or not accessible_materials(request.user).filter(pk=locked.pk).exists():
                    not_found += 1
                    continue
                if not can_modify_material_content(request.user, locked, managed_group_ids=managed_ids):
                    forbidden += 1
                    continue
                if exp_tok and not matches_version_token(exp_tok, locked.updated_at)[0]:
                    conflicts += 1
                    continue

                if target_col is not None and col_group_ids and not is_admin:
                    mat_gids = {g.pk for g in locked.groups.all() if g.is_active}
                    if not (mat_gids & col_group_ids):
                        forbidden += 1
                        continue

                changed = False
                if add_tags:
                    merged_tags = merge_tags_value(locked.tags, add_raw=add_tags)[:500]
                    if merged_tags != locked.tags:
                        locked.tags = merged_tags
                        locked.save(update_fields=["tags", "updated_at"])
                        changed = True
                if target_col is not None:
                    upsert_collection_item(target_col, locked, added_by=request.user)
                    if not changed:
                        locked.save(update_fields=["updated_at"])
                    changed = True

                if changed:
                    _audit(
                        request,
                        "publication.bulk_organize",
                        locked,
                        added_tags=add_tags,
                        collection_id=target_col.pk if target_col else None,
                    )
                    reindexed_ids.append(locked.pk)
                succeeded += 1

        if reindexed_ids:
            search_views.bump_facet_catalog_version()
            _call_enqueue_index_materials(reindexed_ids)

        if succeeded == 0 and conflicts > 0 and forbidden == 0 and not_found == 0:
            msg = f"{conflicts} 篇成果在操作期间已被他人更新，请刷新后重试。"
            if is_json:
                return JsonResponse(
                    {"ok": False, "conflict": True, "conflicts": conflicts, "error": msg}, status=409
                ), None
            messages.warning(request, msg)
            return None, {"status": 409}
        if succeeded == 0 and forbidden > 0 and not_found == 0 and conflicts == 0:
            msg = f"{forbidden} 篇成果已锁定或不符合合集权限范围。"
            if is_json:
                return JsonResponse({"ok": False, "error": msg}, status=403), None
            messages.error(request, msg)
            return None, {"status": 403}

        summary = f"已批量整理 {succeeded} 篇成果"
        if conflicts:
            summary += f"，版本冲突 {conflicts} 篇"
        if forbidden:
            summary += f"，锁定/跨组受限 {forbidden} 篇"
        if is_json:
            return JsonResponse(
                {"ok": True, "succeeded": succeeded, "conflicts": conflicts, "forbidden": forbidden}
            ), None
        messages.success(request, summary)
        return redirect(redirect_url), None

    msg = "未知批量操作。"
    if is_json:
        return JsonResponse({"ok": False, "error": msg}, status=400), None
    messages.error(request, msg)
    return None, {"status": 400}


@login_required
@require_http_methods(["GET", "POST"])
def publications(request):
    post_extra_ctx: dict = {}
    if request.method == "POST":
        immediate_resp, extra_state = _handle_publications_bulk_post(request)
        if immediate_resp is not None:
            return immediate_resp
        if isinstance(extra_state, dict):
            post_extra_ctx = extra_state
    params = _parse_publication_filter_params(request)
    raw_tags_inputs = [*request.GET.getlist("tag"), *request.GET.getlist("tags")]
    parsed_tags = parse_tag_filter_values(raw_tags_inputs)
    display_tags = [t for t in split_tags(params["tags"]) if t]

    filter_warnings: list[str] = []
    if params["group"]:
        parsed_group_id = _parse_ascii_int(params["group"], min_value=1, max_value=2_147_483_647)
        params["group"] = str(parsed_group_id) if parsed_group_id is not None else ""
    if params["cas_partition"]:
        try:
            cas_canon, _ = normalize_cas_partition(params["cas_partition"], allow_unclassified=True)
            params["cas_partition"] = cas_canon
        except PublicationFilterValidationError:
            filter_warnings.append("无效的中科院分区筛选条件，已忽略。")
            params["cas_partition"] = ""
    if params["ccf_rank"]:
        try:
            params["ccf_rank"] = normalize_ccf_rank(params["ccf_rank"], allow_unclassified=True)
        except PublicationFilterValidationError:
            filter_warnings.append("无效的 CCF 等级筛选条件，已忽略。")
            params["ccf_rank"] = ""
    parsed_year_from = None
    if params["year_from"]:
        try:
            parsed_year_from = parse_year_bound(params["year_from"], field_name="year_from")
            params["year_from"] = str(parsed_year_from)
        except PublicationFilterValidationError:
            filter_warnings.append("起始年份须为 1900–2100 之间的 4 位整数，已忽略。")
            params["year_from"] = ""
    parsed_year_to = None
    if params["year_to"]:
        try:
            parsed_year_to = parse_year_bound(params["year_to"], field_name="year_to")
            params["year_to"] = str(parsed_year_to)
        except PublicationFilterValidationError:
            filter_warnings.append("结束年份须为 1900–2100 之间的 4 位整数，已忽略。")
            params["year_to"] = ""
    if parsed_year_from is not None and parsed_year_to is not None and parsed_year_from > parsed_year_to:
        filter_warnings.append("起始年份不能大于结束年份，已忽略年份区间。")
        params["year_from"] = ""
        params["year_to"] = ""
    for warn_msg in filter_warnings:
        messages.warning(request, warn_msg)

    try:
        items = build_publication_queryset(request.user, params, search_fn=_call_search_materials).annotate(
            _is_starred=Exists(StarredMaterial.objects.filter(user=request.user, material_id=OuterRef("pk")))
        )
    except PublicationGroupNotFoundError:
        raise Http404
    except PublicationFilterValidationError as exc:
        messages.warning(request, exc.message)
        params[exc.field] = ""
        items = build_publication_queryset(request.user, params, search_fn=_call_search_materials).annotate(
            _is_starred=Exists(StarredMaterial.objects.filter(user=request.user, material_id=OuterRef("pk")))
        )

    export_format = strip_nul(request.GET.get("format") or "").strip().lower()
    if export_format in _PUBLICATION_EXPORT_FORMATS:
        max_rows = max(1, int(getattr(settings, "PUBLICATION_EXPORT_MAX_ROWS", 2000)))
        export_qs = (
            items.select_related(None)
            .select_related("publication", "publication__journal")
            .only(
                "id",
                "title",
                "description",
                "tags",
                "record_type",
                "created_at",
                "publication__entry_type",
                "publication__citation_key",
                "publication__authors",
                "publication__author_role",
                "publication__corresponding_authors",
                "publication__publication_year",
                "publication__publication_month",
                "publication__publication_date",
                "publication__journal_name",
                "publication__booktitle",
                "publication__publisher",
                "publication__journal__name",
                "publication__journal__abbreviation",
                "publication__journal__cas_partition",
                "publication__journal__ccf_rank",
                "publication__journal__impact_factor",
                "publication__journal__issn",
                "publication__volume",
                "publication__issue",
                "publication__pages",
                "publication__doi",
                "publication__url",
            )
        )
        export_items = list(export_qs[: max_rows + 1])
        if len(export_items) > max_rows:
            clean_query = request.GET.copy()
            clean_query.pop("format", None)
            encoded = clean_query.urlencode()
            target_url = f"{reverse('publications')}?{encoded}" if encoded else reverse("publications")
            messages.warning(
                request,
                f"单次最多导出 {max_rows} 条成果，请先通过关键词、年份、作者或期刊缩小筛选范围后再导出。",
            )
            return redirect(target_url)
        _call_public_audit(
            audit, request.user, "publication.export", request.user, format=export_format, count=len(export_items)
        )
        return export_response(export_items, export_format, user=request.user)
    summary_rows = list(
        items.annotate(
            resolved_journal=Coalesce(
                NullIf("publication__journal_name", Value("")),
                "publication__journal__name",
                Value(""),
            ),
            resolved_abbr=Coalesce("publication__journal__abbreviation", Value("")),
            resolved_role=Coalesce("publication__author_role", Value("")),
            resolved_cas=Coalesce("publication__journal__cas_partition", Value("")),
            resolved_ccf=Coalesce("publication__journal__ccf_rank", Value("")),
        )
        .values(
            "publication__publication_year",
            "resolved_journal",
            "resolved_abbr",
            "resolved_role",
            "resolved_cas",
            "resolved_ccf",
        )
        .annotate(total=Count("pk", distinct=True))
    )
    year_totals: dict[int, int] = {}
    journal_totals: dict[str, int] = {}
    journal_abbrs: dict[str, str] = {}
    role_counts: dict[str, int] = {}
    partition_totals: dict[str, int] = {}
    ccf_totals: dict[str, int] = {}
    for row in summary_rows:
        cnt = row["total"]
        year_val = row["publication__publication_year"]
        if year_val is not None:
            year_totals[year_val] = year_totals.get(year_val, 0) + cnt
        j_name = (row["resolved_journal"] or "").strip()
        if j_name:
            journal_totals[j_name] = journal_totals.get(j_name, 0) + cnt
            j_abbr = (row["resolved_abbr"] or "").strip()
            if j_abbr and j_name not in journal_abbrs:
                journal_abbrs[j_name] = j_abbr
        role_val = (row["resolved_role"] or "").strip()
        if role_val:
            role_counts[role_val] = role_counts.get(role_val, 0) + cnt
        else:
            role_counts[AUTHOR_ROLE_UNSPECIFIED_SENTINEL] = role_counts.get(AUTHOR_ROLE_UNSPECIFIED_SENTINEL, 0) + cnt
        cas_val = cas_partition_bucket(row["resolved_cas"]) or CAS_UNCLASSIFIED_SENTINEL
        partition_totals[cas_val] = partition_totals.get(cas_val, 0) + cnt
        ccf_val = (row["resolved_ccf"] or "").strip().upper() or CCF_UNCLASSIFIED_SENTINEL
        ccf_totals[ccf_val] = ccf_totals.get(ccf_val, 0) + cnt

    year_summary = [
        {"publication__publication_year": yr, "total": total}
        for yr, total in sorted(year_totals.items(), key=lambda kv: -kv[0])[:6]
    ]
    journal_summary = []
    for j_name, total in sorted(journal_totals.items(), key=lambda kv: (-kv[1], kv[0]))[:5]:
        j_abbr = journal_abbrs.get(j_name, "")
        show_abbr = bool(j_abbr and j_abbr.casefold() not in j_name.casefold())
        journal_summary.append(
            {
                "resolved_journal": j_name,
                "resolved_abbr": j_abbr,
                "show_abbr": show_abbr,
                "total": total,
                "display_label": f"{j_name} ({j_abbr})" if show_abbr else j_name,
            }
        )
    role_summary = []
    if role_counts:
        first_total = role_counts.get("first", 0) + role_counts.get("first_corresponding", 0)
        corr_total = role_counts.get("corresponding", 0) + role_counts.get("first_corresponding", 0)
        co_first_total = role_counts.get("co_first", 0)
        if first_total:
            role_summary.append({"key": "first", "label": "第一作者", "total": first_total, "css_class": "role-first"})
        if corr_total:
            role_summary.append(
                {"key": "corresponding", "label": "通讯作者", "total": corr_total, "css_class": "role-corresponding"}
            )
        if co_first_total:
            role_summary.append(
                {"key": "co_first", "label": "共同第一作者", "total": co_first_total, "css_class": "role-co-first"}
            )
        unspecified_total = role_counts.get(AUTHOR_ROLE_UNSPECIFIED_SENTINEL, 0)
        if unspecified_total:
            role_summary.append(
                {
                    "key": AUTHOR_ROLE_UNSPECIFIED_SENTINEL,
                    "label": "其他 / 未标注",
                    "total": unspecified_total,
                    "css_class": "role-unspecified",
                }
            )
    groups_qs = accessible_groups(request.user)
    user_restricted = is_restricted_security_role(request.user)
    annotate_managed = (
        request.user.is_authenticated
        and not is_unrestricted_staff(request.user)
        and not user_restricted
        and getattr(groups_qs, "model", None) is ArchiveGroup
        and hasattr(groups_qs, "annotate")
    )
    if annotate_managed:
        non_manager_override = GroupMembership.objects.filter(
            group_id=OuterRef("pk"),
            user=request.user,
        ).exclude(role=GroupMembership.Role.MANAGER)
        manager_membership = GroupMembership.objects.filter(
            group_id=OuterRef("pk"),
            user=request.user,
            role=GroupMembership.Role.MANAGER,
        )
        groups_qs = groups_qs.annotate(
            _is_managed=Case(
                When(
                    Exists(manager_membership)
                    | (
                        Exists(
                            ArchiveGroup.managers.through.objects.filter(
                                archivegroup_id=OuterRef("pk"),
                                user=request.user,
                            )
                        )
                        & ~Exists(non_manager_override)
                    ),
                    then=Value(True),
                ),
                default=Value(False),
            )
        )
    accessible_groups_list = list(groups_qs)
    if user_restricted:
        request._cached_can_manage_any_group = False
    elif annotate_managed:
        can_manage_any = any(bool(getattr(g, "_is_managed", False)) for g in accessible_groups_list)
        request._cached_can_manage_any_group = can_manage_any
        if can_manage_any:
            request._cached_can_access_recycle_bin = True
    group_name_map = {str(g.pk): g.name for g in accessible_groups_list}
    role_label_map = dict(AUTHOR_ROLE_FILTER_CHOICES)
    status_label_map = {
        "ready": "已完成",
        "pending": "排队中",
        "processing": "处理中",
        "failed": "解析失败",
        "none": "无附件",
    }

    for row in year_summary:
        row["toggle_url"] = _pub_toggle_param_url(
            request, "year", str(row["publication__publication_year"]), params["year"]
        )
        row["is_active"] = params["year"] == str(row["publication__publication_year"])
    for row in journal_summary:
        row["toggle_url"] = _pub_toggle_param_url(request, "journal", row["resolved_journal"], params["journal"])
        row["is_active"] = params["journal"].casefold() == row["resolved_journal"].casefold()
    for row in role_summary:
        row["toggle_url"] = _pub_toggle_param_url(request, "author_role", row["key"], params["author_role"])

    partition_order = {"1区": 1, "2区": 2, "3区": 3, "4区": 4, CAS_UNCLASSIFIED_SENTINEL: 98}
    partition_summary = [
        {
            "key": part_key,
            "label": "未分区" if part_key == CAS_UNCLASSIFIED_SENTINEL else f"中科院 {part_key}",
            "total": total,
            "toggle_url": _pub_toggle_param_url(request, "cas_partition", part_key, params["cas_partition"]),
            "is_active": params["cas_partition"] == part_key,
        }
        for part_key, total in sorted(
            partition_totals.items(),
            key=lambda kv: (partition_order.get(kv[0], 99), kv[0]),
        )
    ]
    ccf_order = {"A": 1, "B": 2, "C": 3, CCF_UNCLASSIFIED_SENTINEL: 98}
    ccf_summary = [
        {
            "key": ccf_key,
            "label": "未评级" if ccf_key == CCF_UNCLASSIFIED_SENTINEL else f"CCF {ccf_key}",
            "total": total,
            "toggle_url": _pub_toggle_param_url(request, "ccf_rank", ccf_key, params["ccf_rank"]),
            "is_active": params["ccf_rank"] == ccf_key,
        }
        for ccf_key, total in sorted(
            ccf_totals.items(),
            key=lambda kv: (ccf_order.get(kv[0], 99), kv[0]),
        )
    ]

    active_filter_chips = []
    if params["q"]:
        active_filter_chips.append(
            {"label": "关键词", "value": params["q"], "remove_url": _pub_remove_filter_url(request, ["q"])}
        )
    if params["year"]:
        active_filter_chips.append(
            {"label": "发表年份", "value": params["year"], "remove_url": _pub_remove_filter_url(request, ["year"])}
        )
    if params["year_from"]:
        active_filter_chips.append(
            {
                "label": "起始年份",
                "value": params["year_from"],
                "remove_url": _pub_remove_filter_url(request, ["year_from"]),
            }
        )
    if params["year_to"]:
        active_filter_chips.append(
            {
                "label": "结束年份",
                "value": params["year_to"],
                "remove_url": _pub_remove_filter_url(request, ["year_to"]),
            }
        )
    if params["author"]:
        active_filter_chips.append(
            {"label": "作者", "value": params["author"], "remove_url": _pub_remove_filter_url(request, ["author"])}
        )
    if params["author_role"]:
        active_filter_chips.append(
            {
                "label": "署名角色",
                "value": role_label_map.get(params["author_role"], params["author_role"]),
                "remove_url": _pub_remove_filter_url(request, ["author_role"]),
            }
        )
    if params["journal"]:
        active_filter_chips.append(
            {
                "label": "期刊 / 来源",
                "value": params["journal"],
                "remove_url": _pub_remove_filter_url(request, ["journal"]),
            }
        )
    if params["cas_partition"]:
        active_filter_chips.append(
            {
                "label": "中科院分区",
                "value": "未分区" if params["cas_partition"] == CAS_UNCLASSIFIED_SENTINEL else params["cas_partition"],
                "remove_url": _pub_remove_filter_url(request, ["cas_partition"]),
            }
        )
    if params["ccf_rank"]:
        active_filter_chips.append(
            {
                "label": "CCF 等级",
                "value": "未评级" if params["ccf_rank"] == CCF_UNCLASSIFIED_SENTINEL else f"CCF {params['ccf_rank']}",
                "remove_url": _pub_remove_filter_url(request, ["ccf_rank"]),
            }
        )
    if params["group"]:
        active_filter_chips.append(
            {
                "label": "项目",
                "value": group_name_map.get(params["group"], params["group"]),
                "remove_url": _pub_remove_filter_url(request, ["group"]),
            }
        )
    if params["tags"]:
        active_filter_chips.append(
            {
                "label": "标签",
                "value": params["tags"],
                "remove_url": _pub_remove_filter_url(request, ["tag", "tags"]),
            }
        )
    if params["starred"]:
        active_filter_chips.append(
            {
                "label": "星标",
                "value": "仅已星标" if params["starred"] == "1" else "未星标",
                "remove_url": _pub_remove_filter_url(request, ["starred"]),
            }
        )
    if params["has_file"]:
        active_filter_chips.append(
            {
                "label": "附件",
                "value": "含附件文件" if params["has_file"] == "1" else "仅书目记录",
                "remove_url": _pub_remove_filter_url(request, ["has_file"]),
            }
        )
    if params["status"]:
        active_filter_chips.append(
            {
                "label": "解析状态",
                "value": status_label_map.get(params["status"], params["status"]),
                "remove_url": _pub_remove_filter_url(request, ["status"]),
            }
        )

    has_filters = bool(active_filter_chips)
    empty_relax_links = [
        {"label": chip["label"], "value": chip["value"], "url": chip["remove_url"]} for chip in active_filter_chips
    ]

    paginator = Paginator(items, 20)
    paginator.__dict__["count"] = sum(row["total"] for row in summary_rows)
    page_obj = paginator.get_page(request.GET.get("page"))
    page_items = list(page_obj.object_list)
    active_tag_key_set = set(parsed_tags)
    for item in page_items:
        item.is_starred = bool(getattr(item, "_is_starred", False))
        item.expected_updated_at = _version_token(item.updated_at)
        item.is_previewable = bool(
            item.current_version_id
            and item.current_version.status != MaterialVersion.Status.FAILED
            and can_preview_version(item.current_version)
        )
        item.tag_list = split_tags(item.tags)
        item.tag_links = [
            {
                "name": tag,
                "url": _pub_toggle_tag_url(request, tag, display_tags),
                "is_active": tag.casefold() in active_tag_key_set,
            }
            for tag in item.tag_list
        ]

    filter_query = urlencode({k: v for k, v in params.items() if v and not (k == "sort" and v == "-year")})
    try:
        compile_base_url = reverse("publications_compile")
    except NoReverseMatch:
        compile_base_url = "/publications/compile/"
    compile_publications_url = f"{compile_base_url}?{filter_query}" if filter_query else compile_base_url

    user_saved_filters = list(
        SavedFilter.objects.filter(user=request.user, scope=SavedFilter.Scope.PUBLICATIONS).order_by(
            "-updated_at", "-pk"
        )[:12]
    )
    for sf in user_saved_filters:
        sf.edit_url = reverse("saved_filter_edit", args=[sf.pk])
        sf.delete_url = reverse("saved_filter_delete", args=[sf.pk])
    clean_filter_qs, clean_filter_params = sanitize_filter_query(filter_query)
    is_restricted = user_restricted
    bulk_collections = (
        []
        if (is_restricted or not page_items)
        else list(
            accessible_collections(
                request.user,
                allowed_group_ids=[g.pk for g in accessible_groups_list],
            )
            .only("id", "name")
            .order_by("name")[:50]
        )
    )
    render_status = int(post_extra_ctx.get("status") or 200)
    return render(
        request,
        "library/publications.html",
        {
            "page_obj": page_obj,
            "publications_url": reverse("publications"),
            "filters": params,
            "filter_query": filter_query,
            "current_filter_query": clean_filter_qs,
            "default_filter_name": _default_filter_name(clean_filter_params) if clean_filter_qs else "",
            "compile_publications_url": compile_publications_url,
            "groups": accessible_groups_list,
            "year_summary": year_summary,
            "journal_summary": journal_summary,
            "role_summary": role_summary,
            "partition_summary": partition_summary,
            "ccf_summary": ccf_summary,
            "cas_partition_choices": CAS_PARTITION_FILTER_CHOICES,
            "ccf_rank_choices": CCF_RANK_FILTER_CHOICES,
            "author_role_choices": AUTHOR_ROLE_FILTER_CHOICES,
            "author_role_set_choices": PublicationMetadata.AuthorRole.choices,
            "sort_choices": PUBLICATION_SORT_CHOICES,
            "active_filter_chips": active_filter_chips,
            "has_filters": has_filters,
            "empty_relax_links": empty_relax_links,
            "saved_filters": user_saved_filters,
            "external_enricher_enabled": bool(getattr(settings, "ENABLE_EXTERNAL_METADATA_ENRICHER", False)),
            "is_restricted_role": is_restricted,
            "bulk_collections": bulk_collections,
            "role_infer_preview": post_extra_ctx.get("role_infer_preview"),
            "infer_first_author_names": post_extra_ctx.get("first_author_names", ""),
            "infer_corresponding_names": post_extra_ctx.get("corresponding_names", ""),
        },
        status=render_status,
    )


_VALID_CITATION_ENDPOINT_FORMATS = frozenset({"all", "bibtex", "gbt7714", "apa", "ieee", "ris", "csljson"})


def _format_single_citation(material, fmt: str) -> str:
    if fmt == "bibtex":
        return bibliography(material).strip()
    if fmt == "gbt7714":
        return format_citation_gbt7714(material)
    if fmt == "apa":
        return format_citation_apa(material)
    if fmt == "ieee":
        return format_citation_ieee(material)
    if fmt == "ris":
        return format_citation_ris(material).strip()
    if fmt == "csljson":
        return json.dumps(format_citation_csljson(material), ensure_ascii=False, indent=2)
    raise ValueError(f"Unsupported citation format: {fmt}")


@login_required
@never_cache
@require_GET
def publications_citations(request):
    if is_restricted_security_role(request.user):
        resp = JsonResponse({"ok": False, "error": "Not found"}, status=404)
        resp["Cache-Control"] = "private, no-store"
        resp["X-Content-Type-Options"] = "nosniff"
        return resp

    raw_fmt = strip_nul(request.GET.get("format") or "all").strip().lower()
    fmt = "gbt7714" if raw_fmt == "gbt" else raw_fmt
    if fmt not in _VALID_CITATION_ENDPOINT_FORMATS:
        resp = JsonResponse({"ok": False, "error": "不支持的引文格式。"}, status=400)
        resp["Cache-Control"] = "private, no-store"
        resp["X-Content-Type-Options"] = "nosniff"
        return resp

    qs = (
        accessible_materials(request.user)
        .select_related(None)
        .prefetch_related(None)
        .select_related("publication", "publication__journal")
        .only(
            "id",
            "title",
            "description",
            "tags",
            "record_type",
            "publication__entry_type",
            "publication__citation_key",
            "publication__authors",
            "publication__publication_year",
            "publication__publication_month",
            "publication__publication_date",
            "publication__journal_name",
            "publication__booktitle",
            "publication__publisher",
            "publication__journal__name",
            "publication__journal__abbreviation",
            "publication__journal__issn",
            "publication__volume",
            "publication__issue",
            "publication__pages",
            "publication__doi",
            "publication__url",
        )
    )

    raw_material_id = strip_nul(request.GET.get("material_id") or "").strip()
    if "material_id" in request.GET and raw_material_id:
        mid = _parse_ascii_int(raw_material_id, min_value=1, max_value=MAX_DB_INT32)
        mat = qs.filter(pk=mid).first() if mid is not None else None
        if mat is None:
            resp = JsonResponse({"ok": False, "error": "Not found"}, status=404)
            resp["Cache-Control"] = "private, no-store"
            resp["X-Content-Type-Options"] = "nosniff"
            return resp
        ordered_mats = [mat]
    else:
        ids_list = parse_compile_ids(request.GET.getlist("ids"))
        if ids_list:
            mats_by_id = {m.pk: m for m in qs.filter(pk__in=ids_list)}
            ordered_mats = [mats_by_id[mid] for mid in ids_list if mid in mats_by_id]
        else:
            ordered_mats = []

    target_formats = ("bibtex", "gbt7714", "apa", "ieee", "ris", "csljson") if fmt == "all" else (fmt,)
    items_payload = []
    combined_entries = []
    for mat in ordered_mats:
        cites = {f_name: _format_single_citation(mat, f_name) for f_name in target_formats}
        items_payload.append({"id": mat.pk, "title": mat.title, "citations": cites})
        if fmt != "all":
            combined_entries.append(cites[fmt])

    if fmt == "all" or not combined_entries:
        combined = ""
    elif fmt == "csljson":
        combined = f"[\n{',\n'.join(combined_entries)}\n]"
    elif fmt in {"bibtex", "ris"}:
        combined = "\n\n".join(combined_entries)
    else:
        combined = "\n".join(combined_entries)

    resp = JsonResponse(
        {
            "ok": True,
            "format": fmt,
            "items": items_payload,
            "combined": combined,
        }
    )
    resp["Cache-Control"] = "private, no-store"
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


def _parse_publication_filter_params(request, *, data=None) -> dict[str, str]:
    src = data if data is not None else request.GET
    params = {
        key: strip_nul(src.get(key, "")).strip()[:200]
        for key in (
            "q",
            "year",
            "year_from",
            "year_to",
            "author",
            "journal",
            "group",
            "author_role",
            "cas_partition",
            "ccf_rank",
            "sort",
            "starred",
            "has_file",
            "status",
        )
    }
    raw_tags_inputs = [*src.getlist("tag"), *src.getlist("tags")] if hasattr(src, "getlist") else []
    display_tags = []
    seen_display_tags = set()
    for raw_tag_str in raw_tags_inputs:
        for t in split_tags(strip_nul(str(raw_tag_str or ""))):
            k = t.casefold()
            if k and k not in seen_display_tags:
                seen_display_tags.add(k)
                display_tags.append(t)
    params["tags"] = ", ".join(display_tags)
    if params["author_role"] not in AUTHOR_ROLE_FILTER_VALUES:
        params["author_role"] = ""
    if params["sort"] not in PUBLICATION_SORT_KEYS:
        params["sort"] = "-year"
    starred_bool = parse_optional_bool_param(params["starred"])
    params["starred"] = "1" if starred_bool is True else ("0" if starred_bool is False else "")
    has_file_bool = parse_optional_bool_param(params["has_file"])
    params["has_file"] = "1" if has_file_bool is True else ("0" if has_file_bool is False else "")
    status_cleaned = params["status"].lower()
    params["status"] = status_cleaned if status_cleaned in VALID_MATERIAL_STATUS_FILTERS else ""
    return params


def _resolve_compile_bool(data, key: str, *, default_when_missing: bool) -> bool:
    if key in data:
        return strip_nul(str(data.get(key) or "")).strip().lower() in {"1", "true", "on", "yes"}
    if "_compile_form" in data:
        return False
    return default_when_missing


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def compile_publications(request):
    src = request.POST if request.method == "POST" else request.GET
    params = _parse_publication_filter_params(request, data=src)
    ids_list = parse_compile_ids(src.getlist("ids") if hasattr(src, "getlist") else src.get("ids"))
    raw_ids_str = ",".join(str(pid) for pid in ids_list)
    raw_format = strip_nul(src.get("format") or "bibtex").strip().lower()
    selected_format = raw_format if raw_format in VALID_COMPILE_CITATION_FORMATS else "bibtex"

    try:
        items = build_publication_queryset(request.user, params, search_fn=_call_search_materials)
    except PublicationGroupNotFoundError:
        raise Http404
    except PublicationFilterValidationError as exc:
        messages.warning(request, exc.message)
        return redirect("publications")
    if ids_list:
        items = items.filter(pk__in=ids_list)

    active_filters = {k: v for k, v in params.items() if v and not (k == "sort" and v == "-year")}
    if raw_ids_str:
        active_filters["ids"] = raw_ids_str

    download_flag = strip_nul(str(request.GET.get("download") or "")).strip().lower() in {"1", "true"}
    if request.method == "GET" and not download_flag:
        preview_items = list(items[: MAX_COMPILATION_ITEMS + 1])
        summary = estimate_compilation_summary(preview_items)
        filter_query = urlencode(active_filters)
        quick_params = dict(active_filters)
        if selected_format != "bibtex":
            quick_params["format"] = selected_format
        quick_params["download"] = "1"
        quick_download_url = f"{reverse('publications_compile')}?{urlencode(quick_params)}"
        groups = list(accessible_groups(request.user).only("id", "name").order_by("name"))
        citation_format_choices = [
            ("bibtex", "BibTeX (.bib)"),
            ("gbt7714", "GB/T 7714 (.txt)"),
            ("apa", "APA (.txt)"),
            ("ieee", "IEEE (.txt)"),
            ("ris", "RIS (.ris)"),
            ("csljson", "CSL-JSON (.json)"),
        ]
        return render(
            request,
            "library/publications_compile.html",
            {
                "filters": params,
                "filter_query": filter_query,
                "raw_ids_str": raw_ids_str,
                "selected_format": selected_format,
                "citation_format_choices": citation_format_choices,
                "groups": groups,
                "cas_partition_choices": CAS_PARTITION_FILTER_CHOICES,
                "ccf_rank_choices": CCF_RANK_FILTER_CHOICES,
                "author_role_choices": AUTHOR_ROLE_FILTER_CHOICES,
                "summary": summary,
                "max_items": MAX_COMPILATION_ITEMS,
                "quick_download_url": quick_download_url,
                "bundle_title": "年度 / 基金科研成果汇编",
                "include_pdfs": True,
                "include_notes": False,
                "include_stats_sheet": True,
            },
        )

    bundle_title = (
        strip_nul(src.get("bundle_title") or "年度 / 基金科研成果汇编").strip()[:120] or "年度 / 基金科研成果汇编"
    )
    include_pdfs = _resolve_compile_bool(src, "include_pdfs", default_when_missing=True)
    include_notes = _resolve_compile_bool(src, "include_notes", default_when_missing=False)
    include_stats_sheet = _resolve_compile_bool(src, "include_stats_sheet", default_when_missing=True)

    compiled_items = list(items[: MAX_COMPILATION_ITEMS + 1])
    try:
        output, stats = build_configured_compilation_bundle(
            compiled_items,
            user=request.user,
            title=bundle_title,
            filters=active_filters,
            include_pdfs=include_pdfs,
            include_notes=include_notes,
            include_stats_sheet=include_stats_sheet,
            citation_format=selected_format,
        )
    except ValueError as exc:
        messages.warning(request, str(exc))
        encoded = urlencode(active_filters)
        target = f"{reverse('publications')}?{encoded}" if encoded else reverse("publications")
        return redirect(target)

    _call_public_audit(
        audit,
        request.user,
        "publication.compile",
        request.user,
        count=stats["item_count"],
        attachment_count=stats["attachment_count"],
        filters=active_filters,
        include_pdfs=include_pdfs,
        include_notes=include_notes,
        include_stats_sheet=include_stats_sheet,
    )
    response = FileResponse(
        output,
        as_attachment=True,
        filename="publications-compilation.zip",
        content_type="application/zip",
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@login_required
@never_cache
@require_http_methods(["GET"])
def export_search_results(request):
    fmt = strip_nul(request.GET.get("format") or "csv").strip().lower()
    if fmt not in {"csv", "xlsx"}:
        return HttpResponse(
            "不支持的导出格式（仅支持 csv 或 xlsx）。", status=400, content_type="text/plain; charset=utf-8"
        )

    allowed_groups = list(_call_group_queryset(_group_queryset, request.user))
    allowed_group_ids = [group.pk for group in allowed_groups]
    allowed_group_id_set = set(allowed_group_ids)
    group_obj_map = (
        {group.pk: group for group in allowed_groups}
        if all(isinstance(group, ArchiveGroup) for group in allowed_groups)
        else None
    )
    collections = list(accessible_collections(request.user, allowed_group_ids=allowed_group_ids))
    allowed_collection_id_set = {item.pk for item in collections}
    folder_options = folder_choices(request.user, allowed_group_ids=allowed_group_ids, group_map=group_obj_map)
    folder_map = {folder.pk: folder for folder in folder_options}
    folder_path_map = {folder.pk: f"{folder.group.name} / {folder.display_path}" for folder in folder_options}

    query = strip_nul(request.GET.get("q", "")).strip()[:200]
    extension = strip_nul(request.GET.get("type", "")).strip().lower().lstrip(".")
    category = strip_nul(request.GET.get("category", "")).strip()[:120]
    group_id = strip_nul(request.GET.get("group", "")).strip()
    folder_id = strip_nul(request.GET.get("folder", "")).strip()
    recursive_raw = strip_nul(request.GET.get("recursive", "")).strip()
    recursive_bool = parse_optional_bool_param(recursive_raw)
    recursive = True if recursive_bool is None else recursive_bool
    category_pk = _parse_ascii_int(category)
    group_pk = _parse_ascii_int(group_id)
    folder_pk = _parse_ascii_int(folder_id)
    selected_folder = None
    folder_ids = set()
    if folder_id:
        if folder_pk is not None:
            candidate_folder = folder_map.get(folder_pk)
            if candidate_folder and (group_pk is None or candidate_folder.group_id == group_pk):
                selected_folder = candidate_folder
        if selected_folder:
            folder_ids = resolve_folder_filter_ids(selected_folder.pk, folder_options, recursive=recursive) or set()

    uploader_id = strip_nul(request.GET.get("uploader", "")).strip()
    uploaded_after = parse_safe_date(strip_nul(request.GET.get("after", "")))
    uploaded_before = parse_safe_date(strip_nul(request.GET.get("before", "")))
    document_after = parse_safe_date(strip_nul(request.GET.get("document_after", "")))
    document_before = parse_safe_date(strip_nul(request.GET.get("document_before", "")))
    collection_id = strip_nul(request.GET.get("collection", "")).strip()
    record_type = strip_nul(request.GET.get("record_type", "")).strip()
    author_filter = strip_nul(request.GET.get("author", "")).strip()[:200]
    author_role_filter = strip_nul(request.GET.get("author_role", "")).strip()
    if author_role_filter not in AUTHOR_ROLE_FILTER_VALUES:
        author_role_filter = ""
    journal_filter = strip_nul(request.GET.get("journal", "")).strip()[:200]
    try:
        cas_partition, _ = normalize_cas_partition(request.GET.get("cas_partition", ""), allow_unclassified=True)
    except PublicationFilterValidationError:
        cas_partition = ""
    try:
        ccf_rank = normalize_ccf_rank(request.GET.get("ccf_rank", ""), allow_unclassified=True)
    except PublicationFilterValidationError:
        ccf_rank = ""
    year_filter = strip_nul(request.GET.get("year", "")).strip()
    try:
        year_from = parse_year_bound(request.GET.get("year_from"), field_name="year_from")
    except PublicationFilterValidationError:
        year_from = None
    try:
        year_to = parse_year_bound(request.GET.get("year_to"), field_name="year_to")
    except PublicationFilterValidationError:
        year_to = None
    if year_from is not None and year_to is not None:
        try:
            validate_year_range(year_from, year_to)
        except PublicationFilterValidationError:
            year_from, year_to = None, None
    uploader_pk = _parse_ascii_int(uploader_id, min_value=1, max_value=MAX_DB_INT32)
    collection_pk = _parse_ascii_int(collection_id)
    year_int = _parse_ascii_int(year_filter, min_value=1, max_value=9999)
    volume_filter = strip_nul(request.GET.get("volume", "")).strip()[:80]
    issue_filter = strip_nul(request.GET.get("issue", "")).strip()[:80]
    doi_filter = strip_nul(request.GET.get("doi", "")).strip()[:255]

    raw_tags_inputs = [*request.GET.getlist("tag"), *request.GET.getlist("tags")]
    tag_filters = parse_tag_filter_values(raw_tags_inputs)

    starred_filter = parse_optional_bool_param(strip_nul(request.GET.get("starred", "")).strip())
    has_file = parse_optional_bool_param(strip_nul(request.GET.get("has_file", "")).strip())
    status_filter = strip_nul(request.GET.get("status", "")).strip().lower()
    if status_filter not in VALID_MATERIAL_STATUS_FILTERS:
        status_filter = ""

    lifecycle_status = strip_nul(request.GET.get("lifecycle_status", "")).strip().lower()
    if lifecycle_status not in VALID_LIFECYCLE_STATUS_FILTERS:
        lifecycle_status = ""
    legal_status = strip_nul(request.GET.get("legal_status", "")).strip()[:100]
    project_stage = strip_nul(request.GET.get("project_stage", "")).strip()[:100]
    degree_level = strip_nul(request.GET.get("degree_level", "")).strip()[:100]
    semester = strip_nul(request.GET.get("semester", "")).strip()[:100]

    raw_sort = strip_nul(request.GET.get("sort", "")).strip()
    if raw_sort in MATERIAL_SORT_KEYS:
        sort = "-created_at" if (raw_sort == "relevance" and not query) else raw_sort
    else:
        sort = "relevance" if query else "-created_at"

    unauthorized_group = group_pk is not None and group_pk not in allowed_group_id_set
    unauthorized_collection = collection_pk is not None and collection_pk not in allowed_collection_id_set
    valid_record_type = record_type if record_type in dict(Material.RecordType.choices) else ""

    meili_filters = build_meili_material_filters(
        folder_ids=(folder_ids if folder_id and selected_folder else None),
        raw_ext=extension,
        category_pk=category_pk,
        group_pk=(group_pk if group_pk is not None and not unauthorized_group else None),
        uploader_pk=uploader_pk,
        uploaded_after=uploaded_after,
        uploaded_before=uploaded_before,
        collection_pk=(collection_pk if collection_pk is not None and not unauthorized_collection else None),
        record_type=valid_record_type,
        document_after=document_after,
        document_before=document_before,
        year_int=year_int,
        year_from=year_from,
        year_to=year_to,
        author_role_filter=author_role_filter,
        cas_partition=cas_partition,
        ccf_rank=ccf_rank,
        has_file=has_file,
        status_filter=status_filter,
        tag_filters=tag_filters,
        lifecycle_status=lifecycle_status,
        legal_status=legal_status,
        project_stage=project_stage,
        degree_level=degree_level,
        semester=semester,
    )
    meili_sort = map_sort_to_meili(sort, has_query=bool(query))
    is_patched = _is_search_materials_patched()

    if (folder_id and not selected_folder) or unauthorized_group or unauthorized_collection:
        results = accessible_materials(request.user, allowed_group_ids=allowed_group_ids).none()
    else:
        search_kwargs = {}
        if query:
            search_kwargs["meili_filters"] = meili_filters
            search_kwargs["meili_sort"] = meili_sort
        if not is_patched:
            search_kwargs["allowed_group_ids"] = allowed_group_ids
        results = _call_search_materials(request.user, query, **search_kwargs)

    if isinstance(results, list):
        results = apply_material_list_filters(
            results,
            user=request.user,
            folder_ids=(folder_ids if folder_id else None),
            recursive=recursive,
            raw_ext=extension,
            category_pk=category_pk,
            group_pk=group_pk,
            uploader_pk=uploader_pk,
            uploaded_after=uploaded_after,
            uploaded_before=uploaded_before,
            collection_pk=collection_pk,
            record_type=valid_record_type,
            document_after=document_after,
            document_before=document_before,
            year_int=year_int,
            year_from=year_from,
            year_to=year_to,
            author_filter=author_filter,
            author_role_filter=author_role_filter,
            journal_filter=journal_filter,
            cas_partition=cas_partition,
            ccf_rank=ccf_rank,
            volume_filter=volume_filter,
            issue_filter=issue_filter,
            doi_filter=doi_filter,
            starred_filter=starred_filter,
            has_file=has_file,
            status_filter=status_filter,
            tag_filters=tag_filters,
            lifecycle_status=lifecycle_status,
            legal_status=legal_status,
            project_stage=project_stage,
            degree_level=degree_level,
            semester=semester,
        )
        if sort != "relevance":
            results = apply_material_list_sort(results, sort)
    else:
        results = apply_material_queryset_filters(
            results,
            user=request.user,
            folder_ids=(folder_ids if folder_id else None),
            recursive=recursive,
            raw_ext=extension,
            category_pk=category_pk,
            group_pk=group_pk,
            uploader_pk=uploader_pk,
            uploaded_after=uploaded_after,
            uploaded_before=uploaded_before,
            collection_pk=collection_pk,
            record_type=valid_record_type,
            document_after=document_after,
            document_before=document_before,
            year_int=year_int,
            year_from=year_from,
            year_to=year_to,
            author_filter=author_filter,
            author_role_filter=author_role_filter,
            journal_filter=journal_filter,
            cas_partition=cas_partition,
            ccf_rank=ccf_rank,
            volume_filter=volume_filter,
            issue_filter=issue_filter,
            doi_filter=doi_filter,
            starred_filter=starred_filter,
            has_file=has_file,
            status_filter=status_filter,
            tag_filters=tag_filters,
            lifecycle_status=lifecycle_status,
            legal_status=legal_status,
            project_stage=project_stage,
            degree_level=degree_level,
            semester=semester,
        )
        if sort == "relevance" and query:
            results = results.annotate(
                _rel_rank=Case(
                    When(title__iexact=query, then=Value(0)),
                    When(title__icontains=query, then=Value(1)),
                    When(tags__icontains=query, then=Value(2)),
                    When(description__icontains=query, then=Value(3)),
                    default=Value(4),
                    output_field=IntegerField(),
                )
            ).order_by("_rel_rank", "-updated_at", "-pk")
        elif sort != "relevance":
            results = apply_material_queryset_sort(results, sort)

    max_rows = max(1, int(getattr(settings, "SEARCH_EXPORT_MAX_ROWS", 2000)))
    if isinstance(results, list):
        if len(results) > max_rows:
            clean_query = request.GET.copy()
            clean_query.pop("format", None)
            encoded = clean_query.urlencode()
            target_url = f"{reverse('home')}?{encoded}" if encoded else reverse("home")
            messages.warning(request, f"单次最多导出 {max_rows} 条检索结果，请先缩小筛选范围后再导出。")
            return redirect(target_url)
        matched_ids = [item.pk for item in results]
        hydrated_by_id = {
            m.pk: m
            for m in accessible_materials(request.user, allowed_group_ids=allowed_group_ids)
            .filter(pk__in=matched_ids)
            .select_related(
                "current_version",
                "uploaded_by",
                "category",
                "folder",
                "folder__group",
                "publication",
                "publication__journal",
            )
            .defer("current_version__extracted_text")
            .prefetch_related("groups")
        }
        export_items = [hydrated_by_id[mid] for mid in matched_ids if mid in hydrated_by_id]
    else:
        export_qs = (
            results.select_related(
                "current_version",
                "uploaded_by",
                "category",
                "folder",
                "folder__group",
                "publication",
                "publication__journal",
            )
            .defer("current_version__extracted_text")
            .prefetch_related("groups")
        )
        export_items = list(export_qs[: max_rows + 1])
        if len(export_items) > max_rows:
            clean_query = request.GET.copy()
            clean_query.pop("format", None)
            encoded = clean_query.urlencode()
            target_url = f"{reverse('home')}?{encoded}" if encoded else reverse("home")
            messages.warning(request, f"单次最多导出 {max_rows} 条检索结果，请先缩小筛选范围后再导出。")
            return redirect(target_url)

    _call_public_audit(
        audit,
        request.user,
        "publication.export",
        request.user,
        scope="search",
        format=fmt,
        count=len(export_items),
    )
    return search_export_response(
        export_items,
        fmt,
        user=request.user,
        allowed_group_ids=allowed_group_id_set,
        folder_path_map=folder_path_map,
    )


@login_required
@never_cache
def collection_candidate_materials_search(request, collection_id):
    collection = get_object_or_404(accessible_collections(request.user), pk=collection_id)
    if not can_manage_collection(request.user, collection):
        raise Http404
    q = strip_nul(request.GET.get("q") or "").strip()[:120]
    limit = _parse_ascii_int(request.GET.get("limit"), min_value=1, max_value=50) or 20
    candidates = search_collection_candidate_materials(collection, request.user, query=q, limit=limit)
    return JsonResponse(
        {
            "ok": True,
            "query": q,
            "results": [
                {
                    "id": item.pk,
                    "title": item.title,
                    "record_type": item.get_record_type_display(),
                    "extension": item.extension,
                    "original_name": item.original_name,
                }
                for item in candidates
            ],
        }
    )
