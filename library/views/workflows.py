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

from ..models import ArchiveGroup, Folder, Material, MaterialCategory, MaterialVersion
from ..permissions import (
    accessible_collections,
    accessible_groups,
    accessible_materials,
    can_manage_material,
    can_publish_to_group,
    managed_group_id_set,
)
from ..services.bibliography import (
    AUTHOR_ROLE_FILTER_CHOICES,
    AUTHOR_ROLE_FILTER_VALUES,
)
from ..services.exports import export_response
from ..services.material_query import (
    PUBLICATION_SORT_CHOICES,
    PUBLICATION_SORT_KEYS,
    build_publication_queryset,
)
from ..services.search import sync_version_text_chunks
from ..services.validation import parse_ascii_int as _parse_ascii_int
from ..services.validation import strip_nul
from ..templatetags.library_extras import can_preview_version
from ._helpers import (
    _call_enqueue_index_materials,
    _call_enqueue_processing,
    _call_public_audit,
    _call_search_materials,
    _call_selected_materials,
    audit,
    selected_materials,
)


@login_required
def projects(request, group_id=None):
    groups = accessible_groups(request.user).prefetch_related("managers")
    if group_id is None:
        counts = dict(
            accessible_materials(request.user)
            .values("groups")
            .annotate(total=Count("pk", distinct=True))
            .values_list("groups", "total")
        )
        for group in groups:
            group.visible_material_count = counts.get(group.pk, 0)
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
        },
    )


@login_required
def restore_version(request, material_id, version_id):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    if not can_manage_material(request.user, material):
        raise Http404
    source = get_object_or_404(material.versions.defer("extracted_text"), pk=version_id)
    if request.method == "POST":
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
                or not can_manage_material(request.user, locked)
            ):
                raise Http404
            source = get_object_or_404(locked.versions.select_for_update(), pk=version_id)
            number = (
                locked.versions.order_by("-version_number").values_list("version_number", flat=True).first() or 0
            ) + 1
            version = MaterialVersion(
                material=locked,
                version_number=number,
                original_file=source.original_file.name,
                stored_file=source.stored_file,
                preview_file=source.preview_file.name,
                original_name=source.original_name,
                extension=source.extension,
                content_type=source.content_type,
                file_size=source.file_size,
                sha256=source.sha256,
                extracted_text=source.extracted_text,
                status=source.status,
                error_message=source.error_message,
                created_by=request.user,
            )
            version._skip_text_chunk_sync = True
            try:
                version.save()
            finally:
                version._skip_text_chunk_sync = False
            sync_version_text_chunks(version)
            locked.current_version = version
            locked.save(update_fields=["current_version", "updated_at"])
            _call_public_audit(
                audit,
                request.user,
                "material.version.restore",
                locked,
                source_version=source.version_number,
                new_version=number,
            )
            transaction.on_commit(lambda version_id=version.pk: _call_enqueue_processing(version_id))
        messages.success(request, f"已将 v{source.version_number} 恢复为新版本 v{number}，全部历史仍保留。")
        return redirect("material_detail", material_id=material.pk)
    return render(request, "library/restore_version.html", {"material": material, "source": source})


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
    context = {
        "materials": materials,
        "editable": editable,
        "categories": MaterialCategory.objects.filter(is_active=True),
        "collections": accessible_collections(request.user),
        "groups": accessible_groups(request.user),
        "action": action,
    }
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
        else:
            target_id = request.POST.get("target", "")
            target_pk = _parse_ascii_int(target_id)
            if action == "category":
                if target_id and target_pk is None:
                    context["error"] = "请选择有效分类。"
                else:
                    target = get_object_or_404(context["categories"], pk=target_pk) if target_pk is not None else None
            elif action.endswith("collection"):
                target = get_object_or_404(context["collections"], pk=target_pk) if target_pk is not None else None
                if target is None:
                    context["error"] = "请选择资料集合。"
                elif action == "add_collection" and any(
                    not item.groups.filter(pk__in=target.groups.values("pk")).exists() for item in materials
                ):
                    context["error"] = "所选集合与部分资料的项目组不匹配，请分开处理。"
            elif action.endswith("group"):
                target = get_object_or_404(context["groups"], pk=target_pk) if target_pk is not None else None
                if target is None:
                    context["error"] = "请选择项目组。"
                elif action == "add_group" and not can_publish_to_group(request.user, target):
                    raise Http404
                elif action == "remove_group":
                    for item in materials:
                        remaining = item.groups.exclude(pk=target.pk)
                        if (
                            (item.folder_id and item.folder.group_id == target.pk)
                            or not remaining.exists()
                            or item.collections.exclude(groups__in=remaining).exists()
                        ):
                            context["error"] = "移除后会有资料失去全部项目归属，或集合与项目不再匹配，请先逐项调整。"
                            break
            if "error" not in context:
                exposing_private_to_public = bool(
                    action == "add_group"
                    and target is not None
                    and target.is_public
                    and any(not any(g.is_public for g in item.groups.all()) for item in materials)
                )
                context.update(
                    confirm=True,
                    action_label=actions[action],
                    target=target,
                    exposing_private_to_public=exposing_private_to_public,
                )
                if request.POST.get("confirmed") == "yes":
                    if exposing_private_to_public and request.POST.get("confirm_public") != "yes":
                        context["error"] = "请先勾选下方的公开访问确认复选框，再执行公开操作。"
                    else:
                        needs_public_confirm_after_lock = False
                        with transaction.atomic():
                            material_pks = sorted(item.pk for item in materials)
                            group_ids_to_lock = sorted(
                                ({target.pk} if action.endswith("group") and target else set())
                                | set(
                                    ArchiveGroup.objects.filter(materials__in=material_pks).values_list("pk", flat=True)
                                )
                            )
                            if group_ids_to_lock:
                                list(
                                    ArchiveGroup.objects.select_for_update()
                                    .filter(pk__in=group_ids_to_lock)
                                    .order_by("pk")
                                )
                            if action.endswith("group") and target is not None:
                                target.refresh_from_db()
                            folder_ids_to_lock = sorted({item.folder_id for item in materials if item.folder_id})
                            if folder_ids_to_lock:
                                list(
                                    Folder.objects.select_for_update().filter(pk__in=folder_ids_to_lock).order_by("pk")
                                )
                            locked = list(
                                Material.objects.select_for_update(of=("self",))
                                .select_related("folder")
                                .prefetch_related("groups", "collections")
                                .filter(pk__in=material_pks, deleted_at__isnull=True)
                                .order_by("pk")
                            )
                            visible_ids = set(
                                accessible_materials(request.user)
                                .filter(pk__in=material_pks)
                                .values_list("pk", flat=True)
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
                            if action == "add_group" and (
                                target is None or not can_publish_to_group(request.user, target)
                            ):
                                raise Http404
                            if (
                                action == "add_group"
                                and target is not None
                                and target.is_public
                                and any(not any(g.is_public for g in item.groups.all()) for item in locked)
                                and request.POST.get("confirm_public") != "yes"
                            ):
                                needs_public_confirm_after_lock = True
                            else:
                                material_ids = []
                                version_ids = []
                                for item in locked:
                                    if (
                                        action == "add_collection"
                                        and not item.groups.filter(pk__in=target.groups.values("pk")).exists()
                                    ):
                                        raise Http404
                                    if action == "remove_group":
                                        remaining = item.groups.exclude(pk=target.pk)
                                        if (
                                            (item.folder_id and item.folder.group_id == target.pk)
                                            or not remaining.exists()
                                            or item.collections.exclude(groups__in=remaining).exists()
                                        ):
                                            raise Http404
                                    before_bulk = {}
                                    after_bulk = {}
                                    if action == "category":
                                        before_bulk = {"category_id": item.category_id}
                                        item.category = target
                                        after_bulk = {"category_id": target.pk if target else None}
                                    elif action == "add_collection":
                                        before_bulk = {"collection_ids": sorted(c.pk for c in item.collections.all())}
                                        item.collections.add(target)
                                        after_bulk = {
                                            "collection_ids": sorted(set(before_bulk["collection_ids"]) | {target.pk})
                                        }
                                    elif action == "remove_collection":
                                        before_bulk = {"collection_ids": sorted(c.pk for c in item.collections.all())}
                                        item.collections.remove(target)
                                        after_bulk = {
                                            "collection_ids": sorted(set(before_bulk["collection_ids"]) - {target.pk})
                                        }
                                    elif action == "add_group":
                                        before_bulk = {"group_ids": sorted(g.pk for g in item.groups.all())}
                                        item.groups.add(target)
                                        after_bulk = {"group_ids": sorted(set(before_bulk["group_ids"]) | {target.pk})}
                                    elif action == "remove_group":
                                        before_bulk = {"group_ids": sorted(g.pk for g in item.groups.all())}
                                        item.groups.remove(target)
                                        after_bulk = {"group_ids": sorted(set(before_bulk["group_ids"]) - {target.pk})}
                                    elif action == "delete":
                                        before_bulk = {"deleted_at": None}
                                        item.deleted_at = timezone.now()
                                        item.deleted_by = request.user
                                        after_bulk = {"deleted_at": item.deleted_at.isoformat()}
                                    changed_fields = ["updated_at"]
                                    if action == "category":
                                        changed_fields.append("category")
                                    elif action == "delete":
                                        changed_fields.extend(["deleted_at", "deleted_by"])
                                    item.save(update_fields=changed_fields)
                                    _call_public_audit(
                                        audit,
                                        request.user,
                                        f"material.bulk.{action}",
                                        item,
                                        target_id=target.pk if target else None,
                                        before=before_bulk,
                                        after=after_bulk,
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
                        if needs_public_confirm_after_lock:
                            context["exposing_private_to_public"] = True
                            context["error"] = "请先勾选下方的公开访问确认复选框，再执行公开操作。"
                        else:
                            messages.success(request, f"已完成：{actions[action]}，共 {len(materials)} 份资料。")
                            return redirect("home")
    return render(request, "library/bulk_materials.html", context)


_PUBLICATION_EXPORT_FORMATS = frozenset({"csv", "xlsx", "bib", "gbt7714", "apa"})


@login_required
def publications(request):
    params = {
        key: strip_nul(request.GET.get(key, "")).strip()[:200]
        for key in ("q", "year", "author", "journal", "group", "author_role", "sort")
    }
    if params["author_role"] not in AUTHOR_ROLE_FILTER_VALUES:
        params["author_role"] = ""
    if params["sort"] not in PUBLICATION_SORT_KEYS:
        params["sort"] = "-year"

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
