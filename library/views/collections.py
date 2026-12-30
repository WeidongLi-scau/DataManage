from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count, Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import NoReverseMatch, reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from ..forms import MaterialCollectionForm
from ..models import AuditLog, CollectionItem, MaterialCollection, MaterialVersion
from ..permissions import accessible_collections, accessible_materials, can_manage_collection, manageable_groups
from ..services.audit import scrub_sensitive_audit_value
from ..services.exports import MAX_COLLECTION_EXPORT_BYTES, MAX_COLLECTION_EXPORT_ITEMS, build_collection_zip
from ..services.material_ops import BulkOrganizeError, upsert_collection_item
from ..services.material_query import parse_optional_bool_param
from ..services.preview import can_preview_version
from ..services.result_navigation import ResultList
from ..services.validation import COLLECTION_CURATOR_NOTE_MAX_LENGTH, MAX_DB_INT32, parse_ascii_int, strip_nul
from ._helpers import _audit


def _visible_collection_for_user(user, collection_id):
    collection = get_object_or_404(
        accessible_collections(user).select_related("created_by").prefetch_related("groups"),
        pk=collection_id,
    )
    return collection


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def collections_index(request):
    groups = manageable_groups(request.user)
    form = MaterialCollectionForm(
        request.POST if request.method == "POST" else None,
        group_queryset=groups,
        initial={"is_personal": True},
    )
    if request.method == "POST" and form.is_valid():
        is_personal = bool(form.cleaned_data.get("is_personal")) or not groups.exists()
        selected_groups = [] if is_personal else list(form.cleaned_data["groups"])
        if not is_personal and not selected_groups:
            form.add_error("groups", "创建项目专题合集时请至少选择一个项目/课题组；或勾选“个人私密阅读清单”。")
        else:
            with transaction.atomic():
                col = MaterialCollection.objects.create(
                    name=form.cleaned_data["name"],
                    description=form.cleaned_data["description"],
                    created_by=request.user,
                )
                if selected_groups:
                    col.groups.set(selected_groups)
                _audit(
                    request,
                    "collection.create",
                    col,
                    name=col.name,
                    is_personal=not selected_groups,
                    group_ids=[g.pk for g in selected_groups],
                )
            messages.success(request, f"已创建「{col.name}」。")
            return redirect("collection_detail", collection_id=col.pk)

    accessible_mat_ids = accessible_materials(request.user).values("pk")
    all_collections = list(
        accessible_collections(request.user)
        .select_related("created_by")
        .prefetch_related("groups")
        .annotate(
            item_count=Count(
                "materials",
                filter=Q(materials__id__in=accessible_mat_ids),
                distinct=True,
            )
        )
        .order_by("name", "pk")
    )
    personal_collections = [c for c in all_collections if not c.groups.all()]
    group_collections = [c for c in all_collections if c.groups.all()]
    for c in all_collections:
        c.user_can_manage = can_manage_collection(request.user, c)

    return render(
        request,
        "library/collections_index.html",
        {
            "form": form,
            "has_managed_groups": groups.exists(),
            "personal_collections": personal_collections,
            "group_collections": group_collections,
        },
    )


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def collection_detail(request, collection_id):
    collection = _visible_collection_for_user(request.user, collection_id)
    user_can_manage = can_manage_collection(request.user, collection)
    is_personal = not collection.groups.exists()

    if request.method == "POST":
        if not user_can_manage:
            raise Http404
        action = (request.POST.get("action") or "").strip()
        if action == "delete_collection":
            with transaction.atomic():
                _audit(request, "collection.delete", collection, name=collection.name, is_personal=is_personal)
                collection.delete()
            messages.success(request, f"已删除阅读清单「{collection.name}」。")
            return redirect("collections_index")

        material_id = parse_ascii_int(request.POST.get("material_id"), min_value=1, max_value=MAX_DB_INT32)
        material = (
            accessible_materials(request.user).prefetch_related("groups").filter(pk=material_id).first()
            if material_id
            else None
        )
        if material is None:
            messages.error(request, "未找到指定资料或当前账户无访问权限。")
            return redirect("collection_detail", collection_id=collection.pk)

        if action in {"add_item", "update_item"}:
            if not is_personal:
                col_gids = {g.pk for g in collection.groups.all()}
                mat_gids = {g.pk for g in material.groups.all()}
                if col_gids and not (col_gids & mat_gids):
                    messages.error(request, "该资料不属于当前专题合集所关联的项目/课题组，无法加入。")
                    return redirect("collection_detail", collection_id=collection.pk)
            raw_pos = (request.POST.get("position") or "").strip()
            pos = None
            if raw_pos:
                pos = parse_ascii_int(raw_pos, min_value=0, max_value=MAX_DB_INT32)
                if pos is None:
                    messages.error(request, "排序序号必须为非负整数。")
                    return redirect("collection_detail", collection_id=collection.pk)
            note = strip_nul(request.POST.get("curator_note") or "").strip()[:COLLECTION_CURATOR_NOTE_MAX_LENGTH]
            try:
                with transaction.atomic():
                    item = upsert_collection_item(
                        collection,
                        material,
                        added_by=request.user,
                        position=pos,
                        curator_note=note if (action == "update_item" or "curator_note" in request.POST) else None,
                    )
                    AuditLog.objects.create(
                        actor=request.user,
                        action="collection.item.upsert",
                        object_type="MaterialCollection",
                        object_id=str(collection.pk),
                        details=scrub_sensitive_audit_value(
                            {
                                "collection_name": collection.name,
                                "material_id": material.pk,
                                "material_title": material.title,
                                "position": item.position,
                                "curator_note": item.curator_note,
                            }
                        ),
                    )
                messages.success(request, f"已更新「{material.title}」在清单中的排序与备注。")
            except BulkOrganizeError as exc:
                messages.error(request, str(exc))
            return redirect("collection_detail", collection_id=collection.pk)

        if action == "remove_item":
            with transaction.atomic():
                deleted, _ = CollectionItem.objects.filter(collection=collection, material=material).delete()
                material.collections.remove(collection)
                if deleted:
                    _audit(
                        request,
                        "collection.item.remove",
                        collection,
                        collection_name=collection.name,
                        material_id=material.pk,
                        material_title=material.title,
                    )
            messages.success(request, f"已从清单移除「{material.title}」。")
            return redirect("collection_detail", collection_id=collection.pk)

        if action in {"move_up", "move_down"}:
            with transaction.atomic():
                all_items = list(
                    CollectionItem.objects.select_for_update()
                    .filter(collection=collection)
                    .order_by("position", "added_at", "pk")
                )
                accessible_ids = (
                    set(
                        accessible_materials(request.user)
                        .select_related(None)
                        .prefetch_related(None)
                        .defer(None)
                        .filter(pk__in=[it.material_id for it in all_items])
                        .values_list("pk", flat=True)
                    )
                    if all_items
                    else set()
                )
                visible_items = [it for it in all_items if it.material_id in accessible_ids]
                idx = next((i for i, it in enumerate(visible_items) if it.material_id == material.pk), None)
                if idx is not None:
                    swap_idx = (
                        idx - 1
                        if (action == "move_up" and idx > 0)
                        else (idx + 1 if (action == "move_down" and idx < len(visible_items) - 1) else None)
                    )
                    if swap_idx is not None:
                        visible_items[idx], visible_items[swap_idx] = visible_items[swap_idx], visible_items[idx]
                        changed = []
                        for new_pos, it in enumerate(visible_items):
                            if it.position != new_pos:
                                it.position = new_pos
                                changed.append(it)
                        if changed:
                            CollectionItem.objects.bulk_update(changed, ["position"])
                        AuditLog.objects.create(
                            actor=request.user,
                            action="collection.item.reorder",
                            object_type="MaterialCollection",
                            object_id=str(collection.pk),
                            details=scrub_sensitive_audit_value(
                                {
                                    "collection_name": collection.name,
                                    "material_id": material.pk,
                                    "material_title": material.title,
                                    "direction": action,
                                    "from_index": idx,
                                    "to_index": swap_idx,
                                }
                            ),
                        )
                        messages.success(request, f"已调整「{material.title}」在清单中的顺序。")
            return redirect("collection_detail", collection_id=collection.pk)

    accessible_qs = accessible_materials(request.user)
    items = list(
        CollectionItem.objects.filter(collection=collection, material__in=accessible_qs)
        .select_related(
            "material",
            "material__current_version",
            "material__category",
            "material__uploaded_by",
            "added_by",
        )
        .defer("material__current_version__extracted_text")
        .prefetch_related("material__groups")
        .order_by("position", "added_at", "pk")
    )
    for item in items:
        ver = item.material.current_version if item.material.current_version_id else None
        item.material.is_previewable = bool(
            ver is not None and ver.status != MaterialVersion.Status.FAILED and can_preview_version(ver)
        )
    existing_ids = {item.material_id for item in items}

    # Backfill legacy M2M links lacking a CollectionItem row so older collections render completely
    legacy_only = list(
        collection.materials.filter(pk__in=accessible_qs.values("pk"))
        .exclude(pk__in=existing_ids)
        .select_related("current_version", "category", "uploaded_by")
        .defer("current_version__extracted_text")
        .prefetch_related("groups")
        .order_by("title", "pk")
    )
    for mat in legacy_only:
        ver = mat.current_version if mat.current_version_id else None
        mat.is_previewable = bool(
            ver is not None and ver.status != MaterialVersion.Status.FAILED and can_preview_version(ver)
        )

    navigation = ResultList(request, collection=collection.pk)
    navigation.attach([item.material for item in items] + legacy_only)
    addable_materials = []
    if user_can_manage:
        candidates_qs = accessible_qs.exclude(pk__in=existing_ids | {m.pk for m in legacy_only})
        if not is_personal:
            col_groups = list(collection.groups.all())
            if col_groups:
                candidates_qs = candidates_qs.filter(groups__in=col_groups).distinct()
        addable_materials = list(candidates_qs.order_by("-updated_at", "-pk")[:50])

    try:
        export_collection_url = reverse("collection_export", args=[collection.pk])
    except NoReverseMatch:
        export_collection_url = f"/collections/{collection.pk}/export/"

    return render(
        request,
        "library/collection_detail.html",
        {
            "collection": collection,
            "is_personal": is_personal,
            "user_can_manage": user_can_manage,
            "items": items,
            "legacy_materials": legacy_only,
            "total_item_count": len(items) + len(legacy_only),
            "zip_item_limit": MAX_COLLECTION_EXPORT_ITEMS,
            "zip_size_limit": MAX_COLLECTION_EXPORT_BYTES,
            "addable_materials": addable_materials,
            "export_collection_url": export_collection_url,
        },
    )


@login_required
@never_cache
@require_http_methods(["GET"])
def export_collection(request, collection_id=None, pk=None):
    target_id = collection_id if collection_id is not None else pk
    collection = _visible_collection_for_user(request.user, target_id)
    include_notes = bool(parse_optional_bool_param(request.GET.get("include_notes")))
    try:
        output, exported_items = build_collection_zip(collection, request.user, include_notes=include_notes)
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect("collection_detail", collection_id=collection.pk)
    _audit(
        request,
        "collection.export",
        collection,
        collection_name=collection.name,
        item_count=len(exported_items),
        include_notes=include_notes,
    )
    response = FileResponse(
        output,
        as_attachment=True,
        filename=f"collection-{collection.pk}.zip",
        content_type="application/zip",
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response
