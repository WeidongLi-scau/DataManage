from pathlib import Path
import tempfile
from urllib.parse import urlencode
import zipfile

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Value
from django.db.models.functions import Coalesce, NullIf
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from ..forms import BulkOrganizeForm, VersionNotesForm
from ..models import ArchiveGroup, Folder, Material, MaterialCategory, MaterialVersion
from ..permissions import (
    _UNSET,
    accessible_collections,
    accessible_groups,
    accessible_materials,
    can_edit_material,
    can_manage_group_membership,
    can_manage_material,
    can_publish_to_group,
    managed_group_id_set,
)
from ..services.bibliography import (
    AUTHOR_ROLE_FILTER_CHOICES,
    AUTHOR_ROLE_FILTER_VALUES,
)
from ..services.exports import export_response
from ..services.folders import folder_choices
from ..services.material_ops import (
    BulkOrganizeConflictError,
    BulkOrganizeNotFoundError,
    BulkOrganizePermissionError,
    BulkOrganizePublicConfirmationError,
    BulkOrganizeValidationError,
    execute_bulk_organize,
    restore_material_version,
)
from ..services.material_query import (
    PUBLICATION_SORT_CHOICES,
    PUBLICATION_SORT_KEYS,
    VALID_MATERIAL_STATUS_FILTERS,
    build_publication_queryset,
    parse_optional_bool_param,
    parse_tag_filter_values,
)
from ..services.validation import parse_ascii_int as _parse_ascii_int
from ..services.validation import strip_nul
from ..templatetags.library_extras import can_preview_version, split_tags
from . import search as search_views
from ._helpers import (
    _call_enqueue_index_materials,
    _call_enqueue_processing,
    _call_public_audit,
    _call_search_materials,
    _call_selected_materials,
    _version_token,
    audit,
    selected_materials,
)


@login_required
def projects(request, group_id=None):
    groups = accessible_groups(request.user).prefetch_related("managers")
    is_admin = bool(request.user.is_staff or request.user.is_superuser)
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
    return render(
        request,
        "library/project_detail.html",
        {
            "group": group,
            "collections": collections,
            "page_obj": page_obj,
            "material_count": page_obj.paginator.count,
            "can_manage_group": can_manage_group_membership(request.user, group),
        },
    )


@login_required
def restore_version(request, material_id, version_id):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    if not can_edit_material(request.user, material):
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
                or not can_edit_material(request.user, locked)
            ):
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

    for item in materials:
        item.expected_updated_at = _version_token(item.updated_at)

    organize_form = BulkOrganizeForm(
        request.POST if action == "organize" else None,
        category_queryset=categories_list,
        folder_queryset=folder_qs,
        group_queryset=groups_qs,
        collection_queryset=collections_qs,
    )
    if action == "organize":
        organize_form.fields["folder_id"].label_from_instance = lambda fld: (
            f"{fld.group.name} / {getattr(folders_map.get(fld.pk), 'display_path', fld.name)}"
        )
    else:
        organize_form.fields["folder_id"].label_from_instance = lambda fld: (
            f"{fld.group.name} / {getattr(folders_map.get(fld.pk), 'display_path', fld.name)}"
        )

    has_submitted_tokens = any(f"expected_updated_at_{m.pk}" in request.POST for m in materials)
    items_payload = [
        {
            "material_id": item.pk,
            "expected_updated_at": strip_nul(request.POST.get(f"expected_updated_at_{item.pk}", "")).strip()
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

            bulk_kwargs = {
                "folder_id": folder_obj.pk if folder_obj else _UNSET,
                "category_id": category_kwarg,
                "record_type": cleaned["record_type"] if cleaned.get("record_type") else _UNSET,
                "document_date": doc_date_kwarg,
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
                    return redirect("home")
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


_PUBLICATION_EXPORT_FORMATS = frozenset({"csv", "xlsx", "bib", "gbt7714", "apa"})


@login_required
def publications(request):
    params = {
        key: strip_nul(request.GET.get(key, "")).strip()[:200]
        for key in ("q", "year", "author", "journal", "group", "author_role", "sort", "starred", "has_file", "status")
    }
    raw_tags_inputs = [*request.GET.getlist("tag"), *request.GET.getlist("tags")]
    parsed_tags = parse_tag_filter_values(raw_tags_inputs)
    params["tags"] = ", ".join(parsed_tags)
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

    items = build_publication_queryset(request.user, params, search_fn=_call_search_materials)

    export_format = strip_nul(request.GET.get("format") or "").strip().lower()
    if export_format in _PUBLICATION_EXPORT_FORMATS:
        max_rows = max(1, int(getattr(settings, "PUBLICATION_EXPORT_MAX_ROWS", 2000)))
        export_qs = (
            items.select_related(None)
            .select_related("publication", "publication__journal")
            .only(
                "id",
                "title",
                "record_type",
                "created_at",
                "publication__authors",
                "publication__author_role",
                "publication__corresponding_authors",
                "publication__publication_year",
                "publication__publication_month",
                "publication__publication_date",
                "publication__journal_name",
                "publication__journal__name",
                "publication__journal__abbreviation",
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
        )
        .values(
            "publication__publication_year",
            "resolved_journal",
            "resolved_abbr",
            "resolved_role",
        )
        .annotate(total=Count("pk", distinct=True))
    )
    year_totals: dict[int, int] = {}
    journal_totals: dict[str, int] = {}
    journal_abbrs: dict[str, str] = {}
    role_counts: dict[str, int] = {}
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
    page_obj = Paginator(items, 20).get_page(request.GET.get("page"))
    for item in page_obj.object_list:
        item.is_previewable = bool(
            item.current_version_id
            and item.current_version.status != MaterialVersion.Status.FAILED
            and can_preview_version(item.current_version)
        )
        item.tag_list = split_tags(item.tags)
    return render(
        request,
        "library/publications.html",
        {
            "page_obj": page_obj,
            "filters": params,
            "filter_query": urlencode({k: v for k, v in params.items() if v and not (k == "sort" and v == "-year")}),
            "groups": accessible_groups(request.user),
            "year_summary": year_summary,
            "journal_summary": journal_summary,
            "role_summary": role_summary,
            "author_role_choices": AUTHOR_ROLE_FILTER_CHOICES,
            "sort_choices": PUBLICATION_SORT_CHOICES,
        },
    )
